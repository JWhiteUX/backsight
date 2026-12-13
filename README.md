# Backsight

> In surveying, a *backsight* is a reading taken back to a known point to fix your own position.

Frame-by-frame video review for OSINT investigators. Paste a link or drop a file. Backsight keeps the original with hashes and retrieval metadata, extracts frames with their real timestamps, and gives you a viewer to step through them, flip and level the image, mark frames with notes, and export an evidence package.

Everything runs on your machine. The server listens on `127.0.0.1` only.

![Backsight viewer: FPV drone footage at frame 901 with level lines on, flight telemetry visible, five marked frames with notes in the side panel, and the new-case form set to a Wikimedia Commons link](docs/viewer.jpg)

<details>
<summary>Metadata tab and contrast enhancement on a hazy frame</summary>

![Backsight showing a hazy frame with contrast raised (the HUD flags it ENHANCED) and the Metadata tab with hashes and the platform title and description pulled by yt-dlp](docs/metadata.jpg)

</details>

<sub>Example footage: Security Service of Ukraine (SBU), Operation Spiderweb, one FPV drone from launch to strike on an aircraft, 2025. <a href="https://commons.wikimedia.org/wiki/File:%D0%A1%D0%91%D0%A3_%D0%BF%D0%BE%D0%BA%D0%B0%D0%B7%D0%B0%D0%BB%D0%B0_%D0%BD%D0%BE%D0%B2%D0%B5_%D0%B2%D1%96%D0%B4%D0%B5%D0%BE_%D0%BE%D0%BF%D0%B5%D1%80%D0%B0%D1%86%D1%96%D1%97_%C2%AB%D0%9F%D0%B0%D0%B2%D1%83%D1%82%D0%B8%D0%BD%D0%B0%C2%BB-_%D1%88%D0%BB%D1%8F%D1%85_%D0%BE%D0%B4%D0%BD%D0%BE%D0%B3%D0%BE_%D0%B7_FPV-%D0%B4%D1%80%D0%BE%D0%BD%D1%96%D0%B2_%D0%B2%D1%96%D0%B4_%D0%B2%D0%B8%D0%BB%D1%8C%D0%BE%D1%82%D1%83_%D0%B4%D0%BE_%D1%83%D1%80%D0%B0%D0%B6%D0%B5%D0%BD%D0%BD%D1%8F_%D0%BB%D1%96%D1%82%D0%B0%D0%BA%D0%B0.webm">Wikimedia Commons</a>, <a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>. Fetched by Backsight at 10 fps, 1280 px wide. Mark notes are illustrative.</sub>

## Requirements

- Python 3.9+ (standard library only, nothing to `pip install`)
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) and [`ffmpeg`](https://ffmpeg.org/) (with `ffprobe`) on your `PATH`

```sh
brew install yt-dlp ffmpeg        # macOS
sudo apt install ffmpeg && pipx install yt-dlp   # Debian/Ubuntu
```

Keep yt-dlp up to date (`yt-dlp -U` or `brew upgrade yt-dlp`). Sites change often, and most failed downloads are fixed by a newer version.

## Run

```sh
python3 backsight.py              # opens http://127.0.0.1:8567
python3 backsight.py serve --port 9000 --no-open
```

Or from the command line, without the UI:

```sh
python3 backsight.py ingest https://t.me/channel/1234
python3 backsight.py ingest https://youtu.be/VIDEO --start 1:20 --end 1:45
python3 backsight.py ingest ~/Downloads/clip.mp4 --fps 5 --label "Clip from tip line"
python3 backsight.py ingest --help
```

Cases are written to `./cases/`. Set `BACKSIGHT_CASES=/path/to/evidence` to keep them somewhere else, for example on an encrypted volume.

## Sources

| Source | What to paste | How it is fetched |
|---|---|---|
| Telegram | Public post link `https://t.me/<channel>/<post>` | yt-dlp. "Every video" (on by default) pulls all videos in an album. Private channels (`t.me/c/…`) are not reachable: save from Telegram Desktop and upload. |
| YouTube | Video, Shorts or live-replay URL | yt-dlp. Use "Cookies from browser" for age-restricted or members-only videos. |
| Slack | The file's own link, `files.slack.com/files-pri/…` | Direct download with a Slack token (`xoxp-`/`xoxb-` with `files:read`), or yt-dlp with cookies from a browser signed in to the workspace. Message links are rejected with instructions. |
| Discord | Attachment link from right-click → Copy Link, `cdn.discordapp.com/attachments/…` | Direct download. These links are signed and expire, so copy a fresh one if you get HTTP 403. Message links are rejected with instructions. |
| Generic web | Any page yt-dlp supports (X/Twitter, TikTok, Instagram, Facebook, VK, Rumble and more), a direct `.mp4`, or an `.m3u8` stream | yt-dlp, then a direct download if yt-dlp can't handle the link. |
| Local file | Upload in the browser, or a path on the machine running Backsight | Copied into the case. For a path, the original location, size and modified time are recorded. |

**Access options:** *Cookies from browser* lets yt-dlp read your signed-in session from Chrome, Firefox, Safari, Edge, Brave and others. *Extra headers* adds custom request headers. Tokens and headers are used for the request only. They are never written to the case, the log or the report, and the recorded command shows them as `<redacted>`.

**Frame options:** every frame (default), or a fixed rate. You can also limit to a start/end time, a maximum width, and a frame limit (default 6,000). Long videos stop with a message instead of filling your disk. With a time range, frame times still count from the start of the original video.

## Viewer

| Key | Action |
|---|---|
| Space | Play / pause, at the real frame timing (variable frame rate aware) |
| ← → | Step one frame. Shift steps 10 |
| Home / End | First / last frame |
| B | Mark the current frame (then type a note) |
| N / P | Next / previous mark |
| M | Mirror horizontally, to test whether a repost was flipped |
| `[` `]` | Roll ±1° to level a banked horizon (or use the slider) |
| G / H | Grid / level and centre lines |
| S | Save the current frame (original pixels, named with frame number and time) |
| 0 | Reset the view |
| Scroll / drag | Zoom / pan |

Brightness, contrast, greyscale and invert help with dark or washed-out footage. **All view changes are display only.** The HUD flags `MIRRORED`, `ROLL` and `ENHANCED` so a screenshot never hides that the view was altered. Saved frames and exports are always the unmodified extracted frames.

Jump to a frame number or a time (`83.2` or `1:23.2`). Marks appear as ticks on the scrubber. Click a tick or a mark to jump to it.

**Metadata tab:** file hashes, container and stream details (codec, frame rates, rotation), embedded tags such as `creation_time` and `encoder`, and platform metadata from yt-dlp (uploader, channel, post timestamp, title, description, view counts) or the HTTP response headers (`Last-Modified`, `ETag`, final URL).

**Case tab:** download the original file(s), a Markdown report, or an evidence package. You can also see the retrieval method, tool versions, the exact (redacted) command and the full log, rename the case, or delete it.

## What a case contains

```
cases/20261213T021142Z_t.me-examplechannel-1234/
├── case.json          source, options (secrets redacted), retrieval times, tool versions, per-item hashes and probe
├── marks.json         your marks: item, frame, time, note, updated time
├── log.txt            timestamped log of every step and command
├── original/          downloaded or copied files, yt-dlp .info.json, HTTP headers, SHA256SUMS
└── items/0/
    ├── frames.json    frame count, size, extraction settings, PTS of every frame
    └── frames/f000001.jpg …
```

The **evidence package** (zip) holds `report.md`, `case.json`, `marks.json`, `log.txt`, the originals (optional) and every marked frame, plus a `SHA256SUMS` covering every file in the zip.

## Things to keep in mind

- **Frame times are presentation timestamps (PTS)** of the downloaded file. They are positions in the video, not clock times.
- **Platforms re-encode uploads.** A hash identifies *this downloaded copy*. The same video fetched from another repost, or in another format, will hash differently. Use the hash to show your copy wasn't changed after retrieval, not to match it against an uploader's original.
- **Stream merging.** By default yt-dlp downloads the best video and audio and merges them, which creates a new file. Tick "Prefer a single file" to keep a file exactly as the platform served it, when one exists.
- **Embedded `creation_time`** usually records when the platform or the last editor encoded the file, not when the footage was shot.
- **Telegram post time** in the metadata can be the edit time rather than the first-post time. Check it against the channel.
- Only fetch content you are permitted to access, and follow the terms of the platforms and your organisation's collection policy. Signed-in fetches act as your account.

## Security

- The server binds to `127.0.0.1`. It rejects requests whose `Host` isn't localhost (DNS rebinding) and non-GET requests from other origins.
- URLs must be `http(s)`. They are passed to yt-dlp after `--`, so a URL can't become an option. Nothing runs through a shell.
- File serving is limited to `original/` and `items/` inside a case folder. Case IDs are validated and paths are resolved before use.
- Treat downloaded files as untrusted. Backsight only probes and decodes them with ffmpeg, but keep ffmpeg updated too.

## Layout

```
backsight.py   server, CLI and processing pipeline (standard library only)
web/           viewer UI (vanilla HTML, CSS, JS)
docs/          README screenshots
cases/         your cases (git-ignored)
```

## License

MIT. See [LICENSE](LICENSE).
