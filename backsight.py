#!/usr/bin/env python3
"""backsight: local frame-by-frame video review for OSINT investigators.

Fetches a video from Telegram, YouTube, Slack, Discord, a generic web page or
a local file, keeps the original with hashes and retrieval metadata, extracts
frames with their real timestamps, and serves a review UI on 127.0.0.1.

    python3 backsight.py                       start the UI (http://127.0.0.1:8567)
    python3 backsight.py ingest URL [options]  fetch and extract from the command line
    python3 backsight.py --help

Standard library only. Needs yt-dlp, ffmpeg and ffprobe on PATH.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.server
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

VERSION = "0.1.0"
ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
CASES = Path(os.environ.get("BACKSIGHT_CASES", ROOT / "cases")).resolve()
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

SOURCES = {
    "telegram": "Telegram post",
    "youtube": "YouTube",
    "slack": "Slack file",
    "discord": "Discord attachment",
    "web": "Generic web page or direct link",
    "local": "Local file",
}
BROWSERS = {"chrome", "chromium", "firefox", "safari", "edge", "brave", "opera", "vivaldi", "whale"}
SKIP_SUFFIXES = {".json", ".part", ".ytdl", ".txt", ".jpg", ".jpeg", ".png", ".webp", ".vtt", ".srt", ".description"}
TIME_RE = re.compile(r"^(\d+(\.\d+)?|(\d{1,2}:)?\d{1,2}:\d{2}(\.\d+)?)$")
CASE_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
SHOWINFO_RE = re.compile(r"\bn:\s*\d+\b.*?\bpts_time:\s*([-\d.e+]+)")
MAX_ITEMS = 25
DEFAULT_MAX_FRAMES = 6000


# ---------------------------------------------------------------- helpers

def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(text: str, n: int = 60) -> str:
    s = re.sub(r"^https?://", "", text or "")
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-.")
    return (s[:n] or "case").strip("-.")


def tool_version(cmd: list[str]) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
        return out.strip().splitlines()[0] if out.strip() else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "not found"


def hashes(path: Path) -> dict:
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
    return {"sha256": sha.hexdigest(), "md5": md5.hexdigest()}


def ffprobe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "--", str(path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}


def rate(s: str | None) -> float:
    try:
        a, b = (s or "0/1").split("/")
        return float(a) / float(b) if float(b) else 0.0
    except ValueError:
        return 0.0


def secs(t: str | None) -> float | None:
    if not t:
        return None
    parts = [float(p) for p in t.split(":")]
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


def host_of(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower()


def host_in(url: str, domains: tuple[str, ...]) -> bool:
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in domains)


class FetchError(Exception):
    """A problem the investigator can fix, with a message that says how."""


# ---------------------------------------------------------------- jobs

class Job:
    def __init__(self, case_dir: Path):
        self.id = uuid.uuid4().hex[:12]
        self.case = case_dir.name
        self.case_dir = case_dir
        self.state = "queued"
        self.stage = "queued"
        self.progress = 0.0
        self.error = ""
        self.lines: list[str] = []
        self.lock = threading.Lock()

    def log(self, msg: str) -> None:
        line = f"{utcnow()}  {msg}"
        with self.lock:
            self.lines.append(line)
            del self.lines[:-400]
        with (self.case_dir / "log.txt").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def view(self) -> dict:
        with self.lock:
            return {"id": self.id, "case": self.case, "state": self.state, "stage": self.stage,
                    "progress": round(self.progress, 3), "error": self.error, "log": self.lines[-40:]}


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


# ---------------------------------------------------------------- cases

def case_path(case_id: str) -> Path:
    if not CASE_RE.match(case_id or ""):
        raise FetchError("Bad case id.")
    p = (CASES / case_id).resolve()
    if p.parent != CASES or not p.is_dir():
        raise FetchError("No such case.")
    return p


def read_case(d: Path) -> dict:
    try:
        return json.loads((d / "case.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_case(d: Path, data: dict) -> None:
    tmp = d / "case.json.tmp"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "case.json")


def new_case(opts: dict) -> Path:
    CASES.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    label = opts.get("label") or opts.get("url") or opts.get("path") or opts.get("filename") or "case"
    base = f"{stamp}_{slug(label, 50)}"
    d, n = CASES / base, 1
    while d.exists():
        n += 1
        d = CASES / f"{base}-{n}"
    (d / "original").mkdir(parents=True)
    (d / "items").mkdir()
    write_case(d, {
        "id": d.name, "label": opts.get("label") or label, "created_utc": utcnow(), "status": "queued",
        "backsight": VERSION,
        "source": {"type": opts.get("type"), "url": opts.get("url") or "", "path": opts.get("path") or "",
                   "filename": opts.get("filename") or ""},
        "options": redact(opts), "retrieval": {}, "items": [], "warnings": [],
    })
    (d / "marks.json").write_text("[]", encoding="utf-8")
    return d


def redact(opts: dict) -> dict:
    out = {}
    for k, v in opts.items():
        if k in ("headers", "token"):
            out[k] = "<redacted>" if v else ""
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------- fetching

def validate_source(o: dict) -> None:
    t, url = o.get("type"), (o.get("url") or "").strip()
    if t not in SOURCES:
        raise FetchError("Choose a source type.")
    if t == "local":
        return
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise FetchError("Enter a full http(s) URL.")
    if t == "telegram":
        if not host_in(url, ("t.me", "telegram.me", "telegram.dog")):
            raise FetchError("Telegram needs a public post link like https://t.me/<channel>/<post>.")
        if "/c/" in urllib.parse.urlparse(url).path:
            raise FetchError("t.me/c/... links are private-channel links. yt-dlp can only fetch public posts; "
                             "for private channels, save the video from Telegram Desktop and use Local file.")
    elif t == "youtube":
        if not host_in(url, ("youtube.com", "youtu.be", "youtube-nocookie.com")):
            raise FetchError("That isn't a YouTube URL. Use Generic web for other sites.")
    elif t == "slack":
        if not host_in(url, ("slack.com", "slack-edge.com")):
            raise FetchError("Slack needs a file URL from slack.com.")
        if "/archives/" in url:
            raise FetchError("That is a message link. Open the file in Slack and copy the file's own link "
                             "(files.slack.com/files-pri/...), or download it and use Local file.")
        if not (o.get("token") or o.get("cookies")):
            raise FetchError("Slack files need authorisation: give a Slack token, or pick the browser you are "
                             "signed in to Slack with under 'Cookies from browser'.")
    elif t == "discord":
        if host_in(url, ("discord.com", "discordapp.com")) and "/channels/" in url:
            raise FetchError("That is a message link. Right-click the video in Discord, choose 'Copy Link' to get "
                             "the cdn.discordapp.com attachment URL, and paste that.")
        if not host_in(url, ("discordapp.com", "discordapp.net", "discord.com")):
            raise FetchError("Discord needs an attachment URL from cdn.discordapp.com or media.discordapp.net.")
    if o.get("cookies") and o["cookies"] not in BROWSERS:
        raise FetchError("Unknown browser for cookies.")
    for k in ("start", "end"):
        if o.get(k) and not TIME_RE.match(str(o[k])):
            raise FetchError(f"{k.title()} time must be seconds or HH:MM:SS.")


def run_ytdlp(job: Job, o: dict, dest: Path) -> list[str]:
    cmd = ["yt-dlp", "--newline", "--no-warnings", "--write-info-json", "--restrict-filenames",
           "--user-agent", UA, "-o", str(dest / "%(autonumber)02d_%(id).80s.%(ext)s")]
    if o.get("format") == "single":
        cmd += ["-f", "b/bv*+ba"]
    else:
        cmd += ["-f", "bv*+ba/b"]
    if o.get("all_items"):
        cmd += ["--yes-playlist", "--playlist-items", f"1:{MAX_ITEMS}"]
    else:
        cmd += ["--no-playlist"]
    if o.get("cookies"):
        cmd += ["--cookies-from-browser", o["cookies"]]
    shown = list(cmd)
    for name, value in header_pairs(o):
        cmd += ["--add-header", f"{name}:{value}"]
        shown += ["--add-header", f"{name}:<redacted>"]
    cmd += ["--", o["url"]]
    shown += ["--", o["url"]]
    job.log("$ " + " ".join(shown))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    tail, bucket = [], -1
    for line in p.stdout:  # type: ignore[union-attr]
        line = line.rstrip()
        if not line:
            continue
        tail = (tail + [line])[-15:]
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m:
            pct = float(m.group(1))
            job.progress = pct / 100 * 0.5
            if int(pct // 20) == bucket:
                continue  # log download progress every 20 %
            bucket = int(pct // 20)
        job.log(line)
    if p.wait() != 0:
        hint = ""
        joined = "\n".join(tail).lower()
        if "login" in joined or "sign in" in joined or "cookies" in joined or "403" in joined:
            hint = " The site may need you to be signed in: try 'Cookies from browser'."
        elif "unsupported url" in joined:
            hint = " yt-dlp doesn't recognise this page. If it is a direct media link, the direct download fallback will be tried."
        raise FetchError(f"yt-dlp failed.{hint}")
    return shown


def header_pairs(o: dict) -> list[tuple[str, str]]:
    pairs = []
    if o.get("token"):
        tok = o["token"].strip()
        pairs.append(("Authorization", tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"))
    for line in (o.get("headers") or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip() and re.match(r"^[A-Za-z0-9-]+$", k.strip()):
                pairs.append((k.strip(), v.strip()))
    return pairs


def direct_download(job: Job, o: dict, dest: Path) -> dict:
    url = o["url"]
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    for k, v in header_pairs(o):
        req.add_header(k, v)
    job.log(f"direct GET {url}")
    try:
        resp = urllib.request.urlopen(req, timeout=60)  # noqa: S310 (scheme checked in validate_source)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise FetchError(f"HTTP {e.code}: not authorised. Signed links (Discord, Slack) expire; copy a fresh link, "
                             "or supply a token.") from e
        raise FetchError(f"HTTP {e.code} from server.") from e
    except urllib.error.URLError as e:
        raise FetchError(f"Could not connect: {e.reason}") from e
    ctype = resp.headers.get("Content-Type", "")
    if ctype.startswith("text/html"):
        raise FetchError("The link returned a web page, not a video. For Slack this usually means the token or "
                         "cookies were not accepted; for other sites, try Generic web.")
    name = ""
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    if m:
        name = urllib.parse.unquote(m.group(1))
    if not name:
        name = Path(urllib.parse.urlparse(resp.geturl()).path).name or "download"
    name = slug(name, 120) or "download"
    if not Path(name).suffix:
        name += mimetypes.guess_extension(ctype.split(";")[0].strip()) or ".bin"
    total = int(resp.headers.get("Content-Length") or 0)
    out = dest / f"01_{name}"
    got = 0
    with out.open("wb") as f:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total:
                job.progress = got / total * 0.5
    meta = {"final_url": resp.geturl(), "status": resp.status, "content_type": ctype, "content_length": total,
            "last_modified": resp.headers.get("Last-Modified", ""), "etag": resp.headers.get("ETag", ""),
            "server": resp.headers.get("Server", "")}
    (dest / f"01_{name}.http.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    job.log(f"saved {out.name} ({got:,} bytes, {ctype or 'no content type'})")
    return meta


def fetch(job: Job, o: dict, dest: Path) -> dict:
    t = o["type"]
    info = {"method": "", "command": [], "started_utc": utcnow()}
    if t == "local":
        if o.get("uploaded"):
            info["method"] = "browser upload"
            info["original_name"] = o.get("filename", "")
        else:
            src = Path(os.path.expanduser(o.get("path", ""))).resolve()
            if not src.is_file():
                raise FetchError(f"No file at {src}.")
            st = src.stat()
            info.update(method="local copy", original_path=str(src), original_size=st.st_size,
                        original_mtime_utc=dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat())
            job.log(f"copying {src}")
            shutil.copy2(src, dest / f"01_{slug(src.name, 120)}")
    elif t in ("discord",) or (t == "slack" and o.get("token") and not o.get("cookies")):
        info["method"] = "direct HTTP"
        info["http"] = direct_download(job, o, dest)
    else:
        info["method"] = "yt-dlp"
        try:
            info["command"] = run_ytdlp(job, o, dest)
        except FetchError:
            if t in ("web", "slack"):
                job.log("yt-dlp could not fetch it; trying a direct download")
                for p in dest.iterdir():
                    if p.suffix in (".part", ".ytdl"):
                        p.unlink()
                info["method"] = "direct HTTP (after yt-dlp failed)"
                info["http"] = direct_download(job, o, dest)
            else:
                raise
    info["finished_utc"] = utcnow()
    return info


# ---------------------------------------------------------------- frames

def extract(job: Job, src: Path, out: Path, o: dict, probe: dict, base: float, span: float) -> dict:
    v = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    dur = float(probe.get("format", {}).get("duration") or v.get("duration") or 0)
    fps_native = rate(v.get("avg_frame_rate")) or rate(v.get("r_frame_rate")) or 30.0
    start, end = secs(o.get("start")), secs(o.get("end"))
    length = max(0.0, (end if end is not None else dur) - (start or 0.0))
    fps = float(o.get("fps") or 0) if o.get("mode") == "fps" else 0.0
    estimate = int(length * (fps or fps_native)) + 1
    cap = int(o.get("max_frames") or DEFAULT_MAX_FRAMES)
    if estimate > cap:
        raise FetchError(f"This would extract about {estimate:,} frames ({length:.0f} s at "
                         f"{fps or fps_native:.2f} fps), over the limit of {cap:,}. Set a lower frame rate, "
                         "a start/end range, or raise the frame limit.")
    frames = out / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if end is not None:
        cmd += ["-to", str(end)]
    if start is not None or end is not None:
        cmd += ["-copyts"]
    cmd += ["-i", str(src), "-map", "0:v:0"]
    vf = []
    if fps:
        vf.append(f"fps={fps}")
    if int(o.get("max_width") or 0) > 0:
        vf.append(f"scale='min({int(o['max_width'])},iw)':-2")
    vf.append("showinfo")
    cmd += ["-vf", ",".join(vf), "-fps_mode", "passthrough", "-q:v", "2", "-f", "image2",
            str(frames / "f%06d.jpg")]
    job.log("$ " + " ".join(cmd[:4] + ["..."] + cmd[cmd.index("-i"):]))
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True, errors="replace")
    pts: list[float] = []
    errs: list[str] = []
    for line in p.stderr:  # type: ignore[union-attr]
        m = SHOWINFO_RE.search(line)
        if m:
            pts.append(round(float(m.group(1)), 6))
            job.progress = base + span * min(1.0, len(pts) / max(estimate, 1))
        elif "error" in line.lower():
            errs.append(line.strip())
    if p.wait() != 0:
        raise FetchError("ffmpeg failed: " + (errs[-1] if errs else "see log"))
    files = sorted(frames.glob("f*.jpg"))
    warn = ""
    if len(files) != len(pts):
        warn = f"frame/timestamp count mismatch ({len(files)} files, {len(pts)} timestamps)"
        pts = (pts + [pts[-1] if pts else 0.0] * len(files))[:len(files)]
    w = h = 0
    if files:
        fp = ffprobe(files[0])
        s0 = (fp.get("streams") or [{}])[0]
        w, h = int(s0.get("width") or 0), int(s0.get("height") or 0)
    index = {"count": len(files), "width": w, "height": h, "pts": pts, "mode": "fps" if fps else "all",
             "fps": fps or None, "native_fps": round(fps_native, 3), "start": start, "end": end,
             "max_width": int(o.get("max_width") or 0) or None, "pattern": "frames/f%06d.jpg"}
    (out / "frames.json").write_text(json.dumps(index), encoding="utf-8")
    if warn:
        index["warning"] = warn
    return index


def summarise_probe(probe: dict) -> dict:
    fmt = probe.get("format", {})
    v = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), {})
    tags = dict(fmt.get("tags") or {})
    for k, val in (v.get("tags") or {}).items():
        tags.setdefault(f"video.{k}", val)
    rot = None
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    return {
        "container": fmt.get("format_long_name") or fmt.get("format_name"),
        "duration": float(fmt.get("duration") or 0),
        "size": int(fmt.get("size") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
        "video": {"codec": v.get("codec_name"), "profile": v.get("profile"), "width": v.get("width"),
                  "height": v.get("height"), "r_frame_rate": v.get("r_frame_rate"),
                  "avg_frame_rate": v.get("avg_frame_rate"), "nb_frames": v.get("nb_frames"),
                  "pix_fmt": v.get("pix_fmt"), "rotation": rot},
        "audio": {"codec": a.get("codec_name"), "sample_rate": a.get("sample_rate"),
                  "channels": a.get("channels")} if a else None,
        "tags": tags,
    }


INFO_KEYS = ("id", "title", "description", "uploader", "uploader_id", "uploader_url", "channel", "channel_id",
             "channel_url", "timestamp", "release_timestamp", "upload_date", "modified_timestamp", "webpage_url",
             "original_url", "extractor", "extractor_key", "view_count", "like_count", "comment_count", "duration",
             "playlist_index", "playlist_title", "location", "tags")


def platform_info(video: Path) -> dict:
    stem = video.with_suffix("")
    for cand in (Path(str(stem) + ".info.json"), Path(str(video) + ".http.json")):
        if cand.exists():
            try:
                d = json.loads(cand.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if cand.name.endswith(".info.json"):
                out = {k: d[k] for k in INFO_KEYS if d.get(k) not in (None, "", [])}
                for k in ("timestamp", "release_timestamp", "modified_timestamp"):
                    if isinstance(out.get(k), (int, float)):
                        out[k + "_utc"] = dt.datetime.fromtimestamp(out[k], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                return {"kind": "yt-dlp info.json", "file": cand.name, **out}
            return {"kind": "HTTP response", "file": cand.name, **d}
    return {}


# ---------------------------------------------------------------- pipeline

def run_job(job: Job, o: dict) -> None:
    d = job.case_dir
    case = read_case(d)
    try:
        job.state, job.stage = "running", "fetching"
        case["status"] = "fetching"
        write_case(d, case)
        case["retrieval"] = {**fetch(job, o, d / "original"),
                             "tools": {"yt-dlp": tool_version(["yt-dlp", "--version"]),
                                       "ffmpeg": tool_version(["ffmpeg", "-version"]),
                                       "backsight": VERSION}}
        vids = []
        for p in sorted((d / "original").iterdir()):
            if p.is_file() and p.suffix.lower() not in SKIP_SUFFIXES and not p.name.endswith(".http.json"):
                pr = ffprobe(p)
                if any(s.get("codec_type") == "video" for s in pr.get("streams", [])):
                    vids.append((p, pr))
                else:
                    job.log(f"skipping {p.name}: no video stream")
        if not vids:
            raise FetchError("Nothing with a video stream was downloaded.")
        job.log(f"{len(vids)} video file(s)")
        job.stage = "hashing"
        items = []
        for i, (p, pr) in enumerate(vids):
            job.log(f"hashing {p.name}")
            items.append({"index": i, "file": f"original/{p.name}", "name": p.name, "size": p.stat().st_size,
                          **hashes(p), "probe": summarise_probe(pr), "platform": platform_info(p)})
        case["items"] = items
        case["status"] = "extracting"
        write_case(d, case)
        (d / "original" / "SHA256SUMS").write_text(
            "".join(f"{it['sha256']}  {it['name']}\n" for it in items), encoding="utf-8")
        job.stage = "extracting frames"
        n = len(vids)
        for i, (p, pr) in enumerate(vids):
            job.log(f"extracting frames from {p.name}")
            idx = extract(job, p, d / "items" / str(i), o, pr, 0.5 + 0.5 * i / n, 0.5 / n)
            items[i]["frames"] = {k: v for k, v in idx.items() if k != "pts"}
            if idx.get("warning"):
                case["warnings"].append(f"{p.name}: {idx['warning']}")
            job.log(f"{idx['count']} frames, {idx['width']}x{idx['height']}")
        case["status"] = "ready"
        case["ready_utc"] = utcnow()
        write_case(d, case)
        job.state, job.stage, job.progress = "done", "ready", 1.0
        job.log("ready")
    except FetchError as e:
        job.state, job.stage, job.error = "error", "failed", str(e)
        job.log("ERROR " + str(e))
        case["status"], case["error"] = "error", str(e)
        write_case(d, case)
    except Exception as e:  # keep the server alive and say what broke
        job.state, job.stage, job.error = "error", "failed", f"{type(e).__name__}: {e}"
        job.log("ERROR " + job.error)
        case["status"], case["error"] = "error", job.error
        write_case(d, case)


def start_job(o: dict, case_dir: Path | None = None, wait: bool = False) -> Job:
    validate_source(o)
    d = case_dir or new_case(o)
    job = Job(d)
    with JOBS_LOCK:
        JOBS[job.id] = job
    job.log(f"case {d.name}: {SOURCES[o['type']]} {o.get('url') or o.get('path') or o.get('filename') or ''}")
    if wait:
        run_job(job, o)
    else:
        threading.Thread(target=run_job, args=(job, o), daemon=True).start()
    return job


# ---------------------------------------------------------------- reports

def fmt_ts(t: float) -> str:
    m, s = divmod(t, 60)
    h, m = divmod(int(m), 60)
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def report_md(d: Path) -> str:
    c = read_case(d)
    marks = json.loads((d / "marks.json").read_text(encoding="utf-8") or "[]")
    src, r = c.get("source", {}), c.get("retrieval", {})
    L = [f"# Video review: {c.get('label', d.name)}", "",
         f"Case `{c.get('id')}` · created {c.get('created_utc')} · backsight {c.get('backsight')}", "",
         "## Source", "", "| Field | Value |", "|---|---|",
         f"| Type | {SOURCES.get(src.get('type'), src.get('type'))} |"]
    if src.get("url"):
        L.append(f"| URL | {src['url']} |")
    if r.get("original_path"):
        L.append(f"| Local path | `{r['original_path']}` |")
    L += [f"| Retrieved (UTC) | {r.get('started_utc', '')} to {r.get('finished_utc', '')} |",
          f"| Method | {r.get('method', '')} |",
          f"| Tools | yt-dlp {r.get('tools', {}).get('yt-dlp', '')}; {r.get('tools', {}).get('ffmpeg', '')} |", ""]
    if r.get("command"):
        L += ["Command (secrets redacted):", "", "```", " ".join(r["command"]), "```", ""]
    for it in c.get("items", []):
        pr, pf, fr = it.get("probe", {}), it.get("platform", {}), it.get("frames", {})
        vv = pr.get("video", {})
        L += [f"## Item {it['index'] + 1}: `{it['name']}`", "", "| Field | Value |", "|---|---|",
              f"| SHA-256 | `{it['sha256']}` |", f"| MD5 | `{it['md5']}` |", f"| Size | {it['size']:,} bytes |",
              f"| Container | {pr.get('container')} |",
              f"| Video | {vv.get('codec')} {vv.get('width')}x{vv.get('height')}, avg {vv.get('avg_frame_rate')} fps |",
              f"| Duration | {pr.get('duration', 0):.3f} s |",
              f"| Frames extracted | {fr.get('count')} ({'every frame' if fr.get('mode') == 'all' else str(fr.get('fps')) + ' fps'}"
              f"{', from ' + str(fr.get('start')) + ' s' if fr.get('start') is not None else ''}"
              f"{', to ' + str(fr.get('end')) + ' s' if fr.get('end') is not None else ''}) |"]
        for k in ("uploader", "channel", "title", "timestamp_utc", "upload_date", "modified_timestamp_utc",
                  "webpage_url", "view_count", "last_modified", "final_url", "content_type"):
            if pf.get(k) not in (None, ""):
                L.append(f"| {k} | {str(pf[k]).replace('|', '/').replace(chr(10), ' ')[:300]} |")
        for k, v in (pr.get("tags") or {}).items():
            L.append(f"| tag `{k}` | {str(v).replace('|', '/')[:200]} |")
        L.append("")
        mk = [m for m in marks if m.get("item", 0) == it["index"]]
        if mk:
            L += ["| Frame | Time | File | Note |", "|---|---|---|---|"]
            for m in sorted(mk, key=lambda m: m["frame"]):
                note = (m.get("note") or "").replace("|", "\\|").replace("\n", " ")
                L.append(f"| {m['frame']} | {fmt_ts(m.get('t', 0))} | items/{it['index']}/frames/f{m['frame']:06d}.jpg | {note} |")
            L.append("")
    if c.get("warnings"):
        L += ["## Warnings", ""] + [f"- {w}" for w in c["warnings"]] + [""]
    L += ["## Notes on method", "",
          "- Frame times are the decoded presentation timestamps (PTS) of the downloaded file, not wall-clock times.",
          "- Platforms re-encode uploads. The hash identifies this downloaded copy, not the uploader's original.",
          "- When yt-dlp merges separate video and audio streams, the file is a remux made at download time.",
          "- Mirror, roll and enhancement in the viewer change the display only. Saved frames are unmodified.", ""]
    return "\n".join(L)


def build_package(d: Path, include_video: bool) -> Path:
    c = read_case(d)
    marks = json.loads((d / "marks.json").read_text(encoding="utf-8") or "[]")
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    sums = []
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        def add_bytes(name: str, data: bytes) -> None:
            z.writestr(name, data)
            sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}")

        def add_file(name: str, path: Path, stored: bool = False) -> None:
            z.write(path, name, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
            sums.append(f"{hashes(path)['sha256']}  {name}")

        add_bytes("report.md", report_md(d).encode())
        add_file("case.json", d / "case.json")
        add_file("marks.json", d / "marks.json")
        if (d / "log.txt").exists():
            add_file("log.txt", d / "log.txt")
        for p in sorted((d / "original").iterdir()):
            is_video = any(it["name"] == p.name for it in c.get("items", []))
            if is_video and not include_video:
                continue
            add_file(f"original/{p.name}", p, stored=is_video)
        for m in marks:
            f = d / "items" / str(m.get("item", 0)) / "frames" / f"f{int(m['frame']):06d}.jpg"
            if f.exists():
                add_file(f"marked-frames/item{int(m.get('item', 0)) + 1}_f{int(m['frame']):06d}_t{m.get('t', 0):.3f}.jpg", f, True)
        z.writestr("SHA256SUMS", "\n".join(sums) + "\n")
    return Path(tmp)


# ---------------------------------------------------------------- HTTP

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"backsight/{VERSION}"

    def log_message(self, fmt, *args):  # quiet; errors still go to stderr
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            sys.stderr.write("%s %s\n" % (self.command, fmt % args))

    # -- guards
    def allowed_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost", "[::1]"):
            return False
        origin = self.headers.get("Origin")
        if origin and self.command != "GET":
            return host_of(origin) in ("127.0.0.1", "localhost", "::1")
        return True

    def send_json(self, data, code: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, download: bool = False, ctype: str | None = None, name: str | None = None) -> None:
        size = path.stat().st_size
        ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and (m := re.match(r"bytes=(\d*)-(\d*)$", rng)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            elif m.group(2):
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f"attachment; filename=\"{name or path.name}\"")
        self.send_header("Cache-Control", "no-cache" if path.suffix in (".html", ".js", ".css", ".json") else "max-age=3600")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1 << 20:
            raise FetchError("Request too large.")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError as e:
            raise FetchError("Bad JSON.") from e

    def handle_errors(fn):  # noqa: N805
        def wrap(self):
            if not self.allowed_host():
                return self.send_json({"error": "Requests are accepted from localhost only."}, 403)
            try:
                fn(self)
            except FetchError as e:
                self.send_json({"error": str(e)}, 400)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:  # noqa: BLE001
                self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
        return wrap

    # -- routes
    @handle_errors
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        parts = [urllib.parse.unquote(p) for p in u.path.strip("/").split("/") if p]
        if not parts:
            return self.send_file(WEB / "index.html")
        if parts[0] == "web" and len(parts) == 2:
            f = (WEB / parts[1]).resolve()
            if f.parent == WEB and f.is_file():
                return self.send_file(f)
        if parts == ["api", "info"]:
            return self.send_json({"version": VERSION, "sources": SOURCES, "browsers": sorted(BROWSERS),
                                   "cases_dir": str(CASES), "max_frames": DEFAULT_MAX_FRAMES,
                                   "tools": {"yt-dlp": tool_version(["yt-dlp", "--version"]),
                                             "ffmpeg": tool_version(["ffmpeg", "-version"])}})
        if parts == ["api", "cases"]:
            out = []
            if CASES.is_dir():
                for d in sorted(CASES.iterdir(), reverse=True):
                    c = read_case(d) if d.is_dir() else {}
                    if c:
                        out.append({k: c.get(k) for k in ("id", "label", "created_utc", "status", "error")} |
                                   {"type": c.get("source", {}).get("type"), "url": c.get("source", {}).get("url"),
                                    "items": len(c.get("items", []))})
            return self.send_json(out)
        if parts == ["api", "jobs"]:
            with JOBS_LOCK:
                return self.send_json([j.view() for j in JOBS.values() if j.state in ("queued", "running")
                                        or j.id in q.get("id", [])])
        if len(parts) == 3 and parts[:2] == ["api", "jobs"]:
            j = JOBS.get(parts[2])
            return self.send_json(j.view()) if j else self.send_json({"error": "No such job."}, 404)
        if len(parts) >= 3 and parts[:2] == ["api", "cases"]:
            d = case_path(parts[2])
            if len(parts) == 3:
                return self.send_json(read_case(d))
            if parts[3] == "marks":
                return self.send_json(json.loads((d / "marks.json").read_text(encoding="utf-8") or "[]"))
            if parts[3] == "frames" and len(parts) == 5 and parts[4].isdigit():
                return self.send_file(d / "items" / str(int(parts[4])) / "frames.json")
            if parts[3] == "log":
                f = d / "log.txt"
                return self.send_file(f, ctype="text/plain; charset=utf-8") if f.exists() else self.send_json("")
            if parts[3] == "report.md":
                body = report_md(d).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename=\"{d.name}-report.md\"")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if parts[3] == "package.zip":
                tmp = build_package(d, q.get("video", ["1"])[0] != "0")
                try:
                    return self.send_file(tmp, download=True, ctype="application/zip", name=f"{d.name}.zip")
                finally:
                    tmp.unlink(missing_ok=True)
        if parts[0] == "cases" and len(parts) >= 3:
            d = case_path(parts[1])
            f = (d / Path(*parts[2:])).resolve()
            if d in f.parents and f.is_file() and parts[2] in ("original", "items"):
                return self.send_file(f, download="dl" in q)
        self.send_json({"error": "Not found."}, 404)

    @handle_errors
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/ingest":
            o = self.body_json()
            job = start_job(clean_opts(o))
            return self.send_json({"job": job.id, "case": job.case})
        if u.path == "/api/upload":
            o = clean_opts(json.loads(urllib.parse.unquote(self.headers.get("X-Options") or "{}")))
            name = slug(urllib.parse.unquote(self.headers.get("X-Filename") or "upload.bin"), 120)
            o.update(type="local", uploaded=True, filename=name)
            validate_source(o)
            d = new_case(o)
            n = int(self.headers.get("Content-Length") or 0)
            with (d / "original" / f"01_{name}").open("wb") as f:
                while n > 0:
                    chunk = self.rfile.read(min(1 << 20, n))
                    if not chunk:
                        break
                    f.write(chunk)
                    n -= len(chunk)
            job = start_job(o, case_dir=d)
            return self.send_json({"job": job.id, "case": job.case})
        self.send_json({"error": "Not found."}, 404)

    @handle_errors
    def do_PUT(self):
        parts = [p for p in urllib.parse.urlparse(self.path).path.strip("/").split("/") if p]
        if len(parts) == 4 and parts[:2] == ["api", "cases"] and parts[3] in ("marks", "label"):
            d = case_path(parts[2])
            data = self.body_json() if parts[3] == "label" else json.loads(
                self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"[]")
            if parts[3] == "label":
                c = read_case(d)
                c["label"] = str(data.get("label", ""))[:200] or c.get("label")
                write_case(d, c)
                return self.send_json({"ok": True})
            if not isinstance(data, list):
                raise FetchError("Marks must be a list.")
            clean = [{"item": int(m.get("item", 0)), "frame": int(m["frame"]), "t": float(m.get("t", 0)),
                      "note": str(m.get("note", ""))[:4000], "updated_utc": m.get("updated_utc") or utcnow()}
                     for m in data if isinstance(m, dict) and "frame" in m]
            tmp = d / "marks.json.tmp"
            tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(d / "marks.json")
            return self.send_json({"ok": True, "count": len(clean)})
        self.send_json({"error": "Not found."}, 404)

    @handle_errors
    def do_DELETE(self):
        parts = [p for p in urllib.parse.urlparse(self.path).path.strip("/").split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "cases"]:
            d = case_path(parts[2])
            with JOBS_LOCK:
                if any(j.case == d.name and j.state in ("queued", "running") for j in JOBS.values()):
                    raise FetchError("A job is still running for this case.")
            shutil.rmtree(d)
            return self.send_json({"ok": True})
        self.send_json({"error": "Not found."}, 404)


def clean_opts(o: dict) -> dict:
    keys = ("type", "url", "path", "label", "cookies", "token", "headers", "all_items", "format", "mode", "fps",
            "start", "end", "max_width", "max_frames")
    out = {k: o.get(k) for k in keys if o.get(k) not in (None, "")}
    for k in ("url", "path", "label", "start", "end"):
        if k in out:
            out[k] = str(out[k]).strip()
    for k in ("fps",):
        if k in out:
            out[k] = max(0.01, min(240.0, float(out[k])))
    for k in ("max_width", "max_frames"):
        if k in out:
            out[k] = max(0, int(out[k]))
    out["all_items"] = bool(o.get("all_items"))
    return out


# ---------------------------------------------------------------- CLI

def check_tools() -> list[str]:
    return [t for t in ("yt-dlp", "ffmpeg", "ffprobe") if not shutil.which(t)]


def main() -> None:
    ap = argparse.ArgumentParser(prog="backsight", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    sv = sub.add_parser("serve", help="start the review UI (default)")
    sv.add_argument("--port", type=int, default=8567)
    sv.add_argument("--no-open", action="store_true", help="don't open a browser")
    ig = sub.add_parser("ingest", help="fetch a video and extract frames without the UI")
    ig.add_argument("source", help="URL, or a file path with --type local")
    ig.add_argument("--type", choices=list(SOURCES), help="source type (guessed from the URL if omitted)")
    ig.add_argument("--label")
    ig.add_argument("--cookies-from-browser", dest="cookies", choices=sorted(BROWSERS))
    ig.add_argument("--token", help="bearer token (Slack); never written to disk")
    ig.add_argument("--header", action="append", default=[], help="extra 'Name: value' header, repeatable")
    ig.add_argument("--all-items", action="store_true", help="every video in the post or playlist (max %d)" % MAX_ITEMS)
    ig.add_argument("--single-file", action="store_true", help="prefer a single pre-muxed file (no stream merge)")
    ig.add_argument("--fps", type=float, help="extract at this rate instead of every frame")
    ig.add_argument("--start"), ig.add_argument("--end")
    ig.add_argument("--max-width", type=int)
    ig.add_argument("--max-frames", type=int, default=DEFAULT_MAX_FRAMES)
    a = ap.parse_args()

    missing = check_tools()
    if missing:
        sys.exit("Missing tools: " + ", ".join(missing) + ". Install them (macOS: brew install yt-dlp ffmpeg).")

    if a.cmd == "ingest":
        t = a.type or guess_type(a.source)
        o = clean_opts({"type": t, "url": a.source if t != "local" else "", "path": a.source if t == "local" else "",
                        "label": a.label, "cookies": a.cookies, "token": a.token, "headers": "\n".join(a.header),
                        "all_items": a.all_items or t == "telegram", "format": "single" if a.single_file else "",
                        "mode": "fps" if a.fps else "all", "fps": a.fps, "start": a.start, "end": a.end,
                        "max_width": a.max_width, "max_frames": a.max_frames})
        try:
            job = start_job(o, wait=True)
        except FetchError as e:
            sys.exit(str(e))
        print(f"{job.state}: {CASES / job.case}" + (f"\n{job.error}" if job.error else ""))
        sys.exit(0 if job.state == "done" else 1)

    port = getattr(a, "port", 8567)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"backsight {VERSION} on {url}  (cases in {CASES})  Ctrl+C to stop")
    if not getattr(a, "no_open", False):
        threading.Timer(0.6, lambda: subprocess.run(
            ["open" if sys.platform == "darwin" else "xdg-open", url], capture_output=True)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()


def guess_type(s: str) -> str:
    if not re.match(r"^https?://", s):
        return "local"
    if host_in(s, ("t.me", "telegram.me", "telegram.dog")):
        return "telegram"
    if host_in(s, ("youtube.com", "youtu.be", "youtube-nocookie.com")):
        return "youtube"
    if host_in(s, ("slack.com", "slack-edge.com")):
        return "slack"
    if host_in(s, ("discordapp.com", "discordapp.net", "discord.com")):
        return "discord"
    return "web"


if __name__ == "__main__":
    main()
