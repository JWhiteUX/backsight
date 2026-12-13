(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const api = async (url, opts = {}) => {
    const r = await fetch(url, opts);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
    return data;
  };
  const pad6 = n => String(n).padStart(6, '0');
  const fmtT = t => { const m = Math.floor(t / 60), s = t - m * 60; return `${m}:${s.toFixed(3).padStart(6, '0')}`; };
  const parseT = s => { if (!s) return null; const p = s.split(':').map(Number); if (p.some(isNaN)) return null; return p.reduce((a, v) => a * 60 + v, 0); };
  const bytes = n => n > 1e9 ? (n / 1e9).toFixed(2) + ' GB' : n > 1e6 ? (n / 1e6).toFixed(1) + ' MB' : n > 1e3 ? (n / 1e3).toFixed(0) + ' kB' : n + ' B';

  // ------------------------------------------------------------ state
  const S = {
    info: null, cases: [], caseId: null, c: null, item: 0, F: null, cur: 1,
    marks: [], playing: false, timer: null,
    mirror: false, roll: 0, zoom: 1, panX: 0, panY: 0,
    jobs: new Map(),
  };
  const cache = new Map();

  // ------------------------------------------------------------ ingest form
  const HELP = {
    telegram: 'Public post link, e.g. <code>https://t.me/channel/1234</code>. Albums download every video when "Every video" is ticked. Private channels (<code>t.me/c/…</code>) can\'t be fetched; save from Telegram Desktop and upload.',
    youtube: 'Video, Shorts or live replay URL. Age-restricted or members-only videos need "Cookies from browser".',
    slack: 'The file\'s own link (<code>files.slack.com/files-pri/…</code>), not a message link. Needs a Slack token or cookies from a browser signed in to that workspace.',
    discord: 'Right-click the video in Discord → Copy Link to get a <code>cdn.discordapp.com/attachments/…</code> URL. These links expire; copy a fresh one if you get HTTP 403.',
    web: 'Any page yt-dlp supports (X/Twitter, TikTok, Instagram, Facebook, VK, Rumble and ~1,800 more), a direct .mp4 link, or an .m3u8 stream. Falls back to a direct download.',
    'local-upload': 'Copies the file into a new case. The original on disk is not changed.',
    'local-path': 'Path on the machine running backsight. The file is copied into the case and its original path and modified time are recorded.',
  };
  const SHOW = {
    telegram: ['url', 'net', 'ytdlp'], youtube: ['url', 'net', 'ytdlp'], web: ['url', 'net', 'ytdlp'],
    slack: ['url', 'net', 'token'], discord: ['url', 'net'], 'local-upload': ['upload'], 'local-path': ['path'],
  };
  const form = $('ingest');
  function syncForm() {
    const t = form.type.value, show = SHOW[t];
    form.querySelectorAll('[data-for]').forEach(el => { el.hidden = !show.includes(el.dataset.for); });
    $('help').innerHTML = HELP[t];
    form.all_items.checked = t === 'telegram';
    localStorage.setItem('fs-type', t);
  }
  form.type.value = localStorage.getItem('fs-type') || 'telegram';
  form.type.addEventListener('change', syncForm);
  form.url.addEventListener('input', () => {
    const u = form.url.value;
    const guess = /\/\/(www\.)?(t\.me|telegram\.me)\//.test(u) ? 'telegram' : /youtu\.?be/.test(u) ? 'youtube'
      : /slack(-edge)?\.com/.test(u) ? 'slack' : /discord(app)?\.(com|net)/.test(u) ? 'discord' : null;
    if (guess && guess !== form.type.value && !['local-upload', 'local-path'].includes(form.type.value)) { form.type.value = guess; syncForm(); }
  });
  const drop = $('drop');
  form.file.addEventListener('change', () => { $('dropt').textContent = form.file.files[0]?.name || 'Choose or drop a video file'; });
  ['dragover', 'dragenter'].forEach(e => drop.addEventListener(e, ev => { ev.preventDefault(); drop.classList.add('over'); }));
  ['dragleave', 'drop'].forEach(e => drop.addEventListener(e, ev => { ev.preventDefault(); drop.classList.remove('over'); }));
  drop.addEventListener('drop', ev => { if (ev.dataTransfer.files.length) { form.file.files = ev.dataTransfer.files; form.file.dispatchEvent(new Event('change')); } });

  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    $('ferr').textContent = '';
    const t = form.type.value;
    const o = {
      type: t.startsWith('local') ? 'local' : t, url: form.url.value.trim(), path: form.path.value.trim(),
      label: form.label.value.trim(), cookies: form.cookies.value, token: form.token.value, headers: form.headers.value,
      all_items: form.all_items.checked, format: form.single.checked ? 'single' : '',
      mode: form.mode.value, fps: form.mode.value === 'fps' ? form.fps.value : '',
      start: form.start.value.trim(), end: form.end.value.trim(), max_width: form.max_width.value, max_frames: form.max_frames.value,
    };
    $('go').disabled = true;
    try {
      let res;
      if (t === 'local-upload') {
        const f = form.file.files[0];
        if (!f) throw new Error('Choose a file first.');
        const { token, headers, ...rest } = o;
        res = await api('/api/upload', { method: 'POST', body: f, headers: {
          'X-Filename': encodeURIComponent(f.name), 'X-Options': encodeURIComponent(JSON.stringify(rest)) } });
      } else {
        if (t === 'local-path' && !o.path) throw new Error('Enter a path.');
        if (!t.startsWith('local') && !o.url) throw new Error('Enter a URL.');
        res = await api('/api/ingest', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(o) });
      }
      form.token.value = ''; form.headers.value = '';
      S.jobs.set(res.job, { id: res.job, case: res.case, state: 'queued', log: [] });
      renderJobs(); pollJobs(); loadCases();
    } catch (e) { $('ferr').textContent = e.message; }
    finally { $('go').disabled = false; }
  });

  // ------------------------------------------------------------ jobs
  let polling = false;
  async function pollJobs() {
    if (polling) return; polling = true;
    while ([...S.jobs.values()].some(j => j.state === 'queued' || j.state === 'running')) {
      for (const j of S.jobs.values()) {
        if (j.state !== 'queued' && j.state !== 'running') continue;
        try {
          const v = await api(`/api/jobs/${j.id}`);
          S.jobs.set(j.id, v);
          if (v.state === 'done') { await loadCases(); openCase(v.case); setTimeout(() => { S.jobs.delete(v.id); renderJobs(); }, 4000); }
          if (v.state === 'error') loadCases();
        } catch { j.state = 'error'; j.error = 'Lost contact with the server.'; }
      }
      renderJobs();
      await new Promise(r => setTimeout(r, 800));
    }
    polling = false;
  }
  function renderJobs() {
    $('jobs').innerHTML = [...S.jobs.values()].map(j => `
      <div class="job ${j.state === 'error' ? 'error' : ''}">
        <div class="t"><b>${esc(j.stage || j.state)}</b><span>${esc(j.case || '')}</span>
          ${j.state === 'error' ? `<button class="link" data-dismiss="${j.id}">✕</button>` : ''}</div>
        ${j.state === 'error' ? `<div class="e">${esc(j.error)}</div>` : `<progress value="${j.progress || 0}" max="1"></progress>`}
        <pre>${esc((j.log || []).slice(-8).join('\n'))}</pre>
      </div>`).join('');
    $('jobs').querySelectorAll('[data-dismiss]').forEach(b => b.onclick = () => { S.jobs.delete(b.dataset.dismiss); renderJobs(); });
  }

  // ------------------------------------------------------------ cases
  async function loadCases() {
    try { S.cases = await api('/api/cases'); } catch { S.cases = []; }
    renderCases();
  }
  function renderCases() {
    const q = $('filter').value.toLowerCase();
    const list = S.cases.filter(c => !q || `${c.label} ${c.url} ${c.id}`.toLowerCase().includes(q));
    $('cases').innerHTML = list.length ? list.map(c => `
      <div class="case ${c.id === S.caseId ? 'cur' : ''}" data-id="${esc(c.id)}" title="${esc(c.url || c.id)}">
        <div class="l">${esc(c.label)}</div>
        <div class="s"><span class="pill ${esc(c.status)}">${esc(c.status)}</span><span>${esc(S.info?.sources[c.type] || c.type)}</span>
          <span>${(c.created_utc || '').slice(0, 16).replace('T', ' ')}</span></div>
      </div>`).join('') : '<p class="dim">No cases yet.</p>';
    $('cases').querySelectorAll('.case').forEach(el => el.onclick = () => openCase(el.dataset.id));
  }
  $('filter').oninput = renderCases;
  $('refresh').onclick = loadCases;

  async function openCase(id, item = 0) {
    play(false);
    S.caseId = id; S.c = await api(`/api/cases/${encodeURIComponent(id)}`);
    S.marks = S.c.status === 'ready' ? await api(`/api/cases/${encodeURIComponent(id)}/marks`) : [];
    history.replaceState(null, '', `#${encodeURIComponent(id)}`);
    $('ctitle').textContent = S.c.label;
    const src = S.c.source || {};
    $('csrc').textContent = src.url ? (() => { try { return decodeURI(src.url); } catch { return src.url; } })().replace(/^https?:\/\//, '') : '';
    $('csrc').title = src.url || '';
    $('csrc').href = src.url || '#';
    const items = S.c.items || [];
    $('item').hidden = items.length < 2;
    $('item').innerHTML = items.map(it => `<option value="${it.index}">Item ${it.index + 1}: ${esc(it.name)}</option>`).join('');
    renderCases(); renderCaseTab();
    if (S.c.status === 'ready' && items.length) await openItem(Math.min(item, items.length - 1));
    else {
      S.F = null; $('frame').removeAttribute('src'); $('hud').textContent = '';
      $('empty').hidden = false;
      $('empty').textContent = S.c.status === 'error' ? `This case failed: ${S.c.error}` : `Case is ${S.c.status}…`;
      $('meta').innerHTML = ''; renderMarks(true);
    }
  }
  async function openItem(i) {
    S.item = i; $('item').value = i;
    S.F = await api(`/api/cases/${encodeURIComponent(S.caseId)}/frames/${i}`);
    cache.clear();
    $('scrub').max = S.F.count; $('goto').max = S.F.count;
    $('empty').hidden = true;
    const it = S.c.items[i], v = it.probe.video;
    $('cmeta').textContent = `${S.F.count} frames · ${S.F.width}×${S.F.height} · ${it.probe.duration.toFixed(2)} s · ${S.F.mode === 'all' ? 'every frame' : S.F.fps + ' fps'} · ${v.codec}`;
    applyView(); renderMeta(); renderMarks(true); show(1);
  }
  $('item').onchange = e => openItem(+e.target.value);

  // ------------------------------------------------------------ frames
  const frameUrl = i => `/cases/${encodeURIComponent(S.caseId)}/items/${S.item}/frames/f${pad6(i)}.jpg`;
  function preload(center) {
    for (let i = Math.max(1, center - 20); i <= Math.min(S.F.count, center + 60); i++) {
      if (!cache.has(i)) { const im = new Image(); im.src = frameUrl(i); cache.set(i, im); }
    }
    if (cache.size > 400) for (const k of [...cache.keys()]) if (Math.abs(k - center) > 150) cache.delete(k);
  }
  function show(i) {
    if (!S.F) return;
    S.cur = Math.max(1, Math.min(S.F.count, i));
    $('frame').src = frameUrl(S.cur);
    $('scrub').value = S.cur; $('goto').value = S.cur;
    preload(S.cur); hud(); renderMarks(false);
  }
  function hud() {
    if (!S.F) { $('hud').textContent = ''; return; }
    const t = S.F.pts[S.cur - 1], dt = S.cur > 1 ? (t - S.F.pts[S.cur - 2]) * 1000 : 0;
    const flags = [];
    if (S.mirror) flags.push('MIRRORED');
    if (S.roll) flags.push(`ROLL ${S.roll}°`);
    if (filterCss() !== 'none') flags.push('ENHANCED');
    if (S.marks.some(m => m.item === S.item && m.frame === S.cur)) flags.push('★');
    $('hud').innerHTML = `frame ${S.cur} / ${S.F.count} · t ${t.toFixed(3)} s (${fmtT(t)}) · Δ ${dt.toFixed(1)} ms` +
      (flags.length ? ` · <span class="flag">${flags.join(' · ')}</span>` : '');
  }
  function play(on) {
    S.playing = on && !!S.F; $('play').textContent = S.playing ? '❚❚ Pause' : '▶ Play';
    clearTimeout(S.timer); if (S.playing) tick();
  }
  function tick() {
    if (!S.playing) return;
    let next = S.cur + 1;
    if (next > S.F.count) { if ($('loop').checked) next = 1; else return play(false); }
    const gap = next === 1 ? 0.033 : S.F.pts[next - 1] - S.F.pts[S.cur - 1];
    S.timer = setTimeout(() => { show(next); tick(); }, Math.max(gap, 0.001) * 1000 / +$('speed').value);
  }
  const step = d => { play(false); show(S.cur + d); };
  function gotoTime(t) {
    if (!S.F || t == null) return;
    let best = 0;
    for (let i = 0; i < S.F.pts.length; i++) if (Math.abs(S.F.pts[i] - t) < Math.abs(S.F.pts[best] - t)) best = i;
    step(best + 1 - S.cur);
  }

  // ------------------------------------------------------------ view
  const stage = $('stage'), wrap = $('wrap');
  const fit = () => S.F ? Math.min(stage.clientWidth / S.F.width, stage.clientHeight / S.F.height) : 1;
  function filterCss() {
    const f = [];
    if (+$('bright').value !== 1) f.push(`brightness(${$('bright').value})`);
    if (+$('contrast').value !== 1) f.push(`contrast(${$('contrast').value})`);
    if ($('gray').checked) f.push('grayscale(1)');
    if ($('invert').checked) f.push('invert(1)');
    return f.join(' ') || 'none';
  }
  function applyView() {
    if (!S.F) return;
    const s = fit() * S.zoom;
    wrap.style.width = S.F.width + 'px'; wrap.style.height = S.F.height + 'px';
    wrap.style.transform = `translate(${S.panX}px,${S.panY}px) scale(${s}) rotate(${S.roll}deg) scaleX(${S.mirror ? -1 : 1}) translate(${-S.F.width / 2}px,${-S.F.height / 2}px)`;
    $('frame').style.filter = filterCss();
    $('zoomv').textContent = S.zoom === 1 ? 'fit' : S.zoom.toFixed(1) + '×';
    $('rollv').textContent = S.roll + '°';
    $('mirror').classList.toggle('on', S.mirror);
    hud();
  }
  ['bright', 'contrast', 'gray', 'invert'].forEach(id => $(id).addEventListener('input', applyView));
  stage.addEventListener('wheel', e => {
    if (!S.F) return; e.preventDefault();
    const z = Math.max(1, Math.min(16, S.zoom * (e.deltaY < 0 ? 1.15 : 1 / 1.15)));
    const r = stage.getBoundingClientRect(), mx = e.clientX - r.left - r.width / 2, my = e.clientY - r.top - r.height / 2;
    S.panX = mx - (mx - S.panX) * z / S.zoom; S.panY = my - (my - S.panY) * z / S.zoom; S.zoom = z;
    if (S.zoom === 1) S.panX = S.panY = 0;
    applyView();
  }, { passive: false });
  let drag = null;
  stage.addEventListener('mousedown', e => { drag = { x: e.clientX - S.panX, y: e.clientY - S.panY }; stage.classList.add('drag'); });
  addEventListener('mousemove', e => { if (drag) { S.panX = e.clientX - drag.x; S.panY = e.clientY - drag.y; applyView(); } });
  addEventListener('mouseup', () => { drag = null; stage.classList.remove('drag'); });
  addEventListener('resize', applyView);

  // ------------------------------------------------------------ marks
  let saveT = null;
  function saveMarks() {
    clearTimeout(saveT);
    const id = S.caseId, data = JSON.stringify(S.marks);
    saveT = setTimeout(() => api(`/api/cases/${encodeURIComponent(id)}/marks`, { method: 'PUT', body: data, headers: { 'Content-Type': 'application/json' } })
      .catch(e => alert('Could not save marks: ' + e.message)), 400);
  }
  function toggleMark() {
    if (!S.F) return;
    const i = S.marks.findIndex(m => m.item === S.item && m.frame === S.cur);
    if (i >= 0) S.marks.splice(i, 1);
    else S.marks.push({ item: S.item, frame: S.cur, t: +S.F.pts[S.cur - 1].toFixed(6), note: '', updated_utc: new Date().toISOString().slice(0, 19) + 'Z' });
    S.marks.sort((a, b) => a.item - b.item || a.frame - b.frame);
    saveMarks(); renderMarks(true); hud();
    if (i < 0) setTimeout(() => document.querySelector(`.mk[data-f="${S.cur}"] textarea`)?.focus(), 30);
  }
  function jumpMark(dir) {
    const mine = S.marks.filter(m => m.item === S.item).map(m => m.frame);
    const t = dir > 0 ? mine.find(f => f > S.cur) : mine.reverse().find(f => f < S.cur);
    if (t) step(t - S.cur);
  }
  function renderMarks(full) {
    const box = $('marks');
    const mine = S.marks.filter(m => m.item === S.item);
    if (full) {
      box.innerHTML = !S.F ? '' : mine.length ? '' : '<p class="dim">No marked frames. Press B to mark the current frame and add a note.</p>';
      mine.forEach(m => {
        const d = document.createElement('div'); d.className = 'mk'; d.dataset.f = m.frame;
        d.innerHTML = `<img loading="lazy" src="${frameUrl(m.frame)}" alt=""><div><div class="t"><span>#${m.frame} · ${fmtT(m.t)}</span><button class="x" title="Remove">✕</button></div><textarea placeholder="What this frame shows"></textarea></div>`;
        const ta = d.querySelector('textarea'); ta.value = m.note;
        ta.addEventListener('input', () => { m.note = ta.value; m.updated_utc = new Date().toISOString().slice(0, 19) + 'Z'; saveMarks(); });
        d.querySelector('.x').onclick = e => { e.stopPropagation(); S.marks = S.marks.filter(x => x !== m); saveMarks(); renderMarks(true); hud(); };
        d.onclick = e => { if (e.target.tagName !== 'TEXTAREA') step(m.frame - S.cur); };
        box.appendChild(d);
      });
      const tk = $('ticks'); tk.innerHTML = '';
      if (S.F) mine.forEach(m => {
        const i = document.createElement('i'); i.style.left = `calc(${(m.frame - 1) / Math.max(1, S.F.count - 1) * 100}% - 1px)`;
        i.title = `#${m.frame} ${m.note}`; i.onclick = () => step(m.frame - S.cur); tk.appendChild(i);
      });
    }
    box.querySelectorAll('.mk').forEach(d => d.classList.toggle('cur', +d.dataset.f === S.cur));
  }
  $('expmd').onclick = () => {
    if (!S.c) return;
    const rows = S.marks.map(m => `| ${m.item + 1} | ${m.frame} | ${fmtT(m.t)} | ${(m.note || '').replace(/\|/g, '\\|').replace(/\n/g, ' ')} |`);
    const md = `Source: ${S.c.source.url || S.c.label}\nCase: ${S.c.id}\n\n| Item | Frame | Time | Note |\n|---|---|---|---|\n${rows.join('\n')}\n`;
    navigator.clipboard.writeText(md).then(() => { $('expmd').textContent = 'Copied'; setTimeout(() => $('expmd').textContent = 'Copy as Markdown', 1200); });
  };
  $('imp').onchange = async e => {
    const f = e.target.files[0]; if (!f || !S.F) return;
    try {
      const d = JSON.parse(await f.text());
      const list = Array.isArray(d) ? d : d.marks;
      if (!Array.isArray(list)) throw new Error('No marks list in that file.');
      let n = 0;
      for (const m of list) {
        const item = Number.isInteger(m.item) ? m.item : S.item;
        if (!m.frame || S.marks.some(x => x.item === item && x.frame === m.frame)) continue;
        S.marks.push({ item, frame: +m.frame, t: +(m.t ?? 0), note: String(m.note || ''), updated_utc: new Date().toISOString().slice(0, 19) + 'Z' }); n++;
      }
      S.marks.sort((a, b) => a.item - b.item || a.frame - b.frame);
      saveMarks(); renderMarks(true); hud();
      alert(`Imported ${n} mark(s).`);
    } catch (err) { alert('Import failed: ' + err.message); }
    e.target.value = '';
  };

  // ------------------------------------------------------------ metadata + case tabs
  const kv = (caption, rows) => {
    const r = rows.filter(([, v]) => v !== undefined && v !== null && v !== '');
    return r.length ? `<table class="kv"><caption>${esc(caption)}</caption>${r.map(([k, v]) => `<tr><th>${esc(k)}</th><td>${esc(v)}</td></tr>`).join('')}</table>` : '';
  };
  function renderMeta() {
    const it = S.c.items[S.item], p = it.probe, v = p.video, pf = it.platform || {}, fr = it.frames || {};
    const plat = Object.entries(pf).filter(([k]) => !['kind', 'file', 'timestamp', 'release_timestamp', 'modified_timestamp'].includes(k))
      .map(([k, val]) => [k, Array.isArray(val) ? val.join(', ') : val]);
    $('meta').innerHTML =
      kv('File', [['name', it.name], ['size', bytes(it.size)], ['sha256', it.sha256], ['md5', it.md5]]) +
      kv(`Platform (${pf.kind || 'none'})`, plat) +
      kv('Container', [['format', p.container], ['duration', p.duration.toFixed(3) + ' s'], ['bit rate', p.bit_rate ? Math.round(p.bit_rate / 1000) + ' kb/s' : '']]) +
      kv('Video stream', [['codec', `${v.codec} ${v.profile || ''}`], ['size', `${v.width}×${v.height}`], ['r_frame_rate', v.r_frame_rate],
        ['avg_frame_rate', v.avg_frame_rate], ['nb_frames', v.nb_frames], ['pix_fmt', v.pix_fmt], ['rotation', v.rotation]]) +
      (p.audio ? kv('Audio stream', [['codec', p.audio.codec], ['sample rate', p.audio.sample_rate], ['channels', p.audio.channels]]) : '') +
      kv('Embedded tags', Object.entries(p.tags || {})) +
      kv('Extraction', [['frames', fr.count], ['mode', fr.mode === 'all' ? 'every frame' : `${fr.fps} fps`], ['native fps', fr.native_fps],
        ['start', fr.start], ['end', fr.end], ['max width', fr.max_width]]);
  }
  function renderCaseTab() {
    const c = S.c, id = encodeURIComponent(c.id), r = c.retrieval || {};
    const originals = (c.items || []).map(it => `<a class="btn" href="/cases/${id}/${it.file.split('/').map(encodeURIComponent).join('/')}?dl=1">⬇ ${esc(it.name)} (${bytes(it.size)})</a>`).join('');
    $('casebox').innerHTML = `
      <div class="stack">
        <label class="field">Label <input id="lbl" value="${esc(c.label)}"></label>
        ${originals}
        <a class="btn" href="/api/cases/${id}/report.md">⬇ Report (Markdown)</a>
        <a class="btn" href="/api/cases/${id}/package.zip">⬇ Evidence package (zip, with video)</a>
        <a class="btn" href="/api/cases/${id}/package.zip?video=0">⬇ Evidence package (zip, no video)</a>
      </div>
      ${kv('Retrieval', [['status', c.status], ['method', r.method], ['started', r.started_utc], ['finished', r.finished_utc],
        ['original path', r.original_path], ['yt-dlp', r.tools?.['yt-dlp']], ['ffmpeg', r.tools?.ffmpeg], ['case folder', `${S.info?.cases_dir}/${c.id}`]])}
      ${r.command?.length ? `<pre class="log">${esc(r.command.join(' '))}</pre>` : ''}
      ${(c.warnings || []).length ? kv('Warnings', c.warnings.map((w, i) => [i + 1, w])) : ''}
      <details><summary>Log</summary><pre class="log" id="clog">loading…</pre></details>
      <div class="stack" style="margin-top:14px"><button class="danger" id="del">Delete case…</button></div>`;
    const lbl = $('lbl');
    lbl.onchange = async () => { await api(`/api/cases/${id}/label`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ label: lbl.value }) }); S.c.label = lbl.value; $('ctitle').textContent = lbl.value; loadCases(); };
    lbl.onkeydown = e => e.stopPropagation();
    $('casebox').querySelector('details').ontoggle = async e => {
      if (e.target.open) $('clog').textContent = await (await fetch(`/api/cases/${id}/log`)).text();
    };
    const del = $('del');
    del.onclick = async () => {
      if (del.dataset.arm !== '1') { del.dataset.arm = '1'; del.textContent = 'Click again to delete this case and its files'; setTimeout(() => { del.dataset.arm = ''; del.textContent = 'Delete case…'; }, 4000); return; }
      try { await api(`/api/cases/${id}`, { method: 'DELETE' }); S.caseId = null; S.c = null; S.F = null; location.hash = '';
        $('frame').removeAttribute('src'); $('empty').hidden = false; $('empty').textContent = 'Case deleted.'; $('ctitle').textContent = 'No case open';
        $('csrc').textContent = ''; $('cmeta').textContent = ''; $('hud').textContent = ''; $('meta').innerHTML = ''; $('casebox').innerHTML = ''; $('item').hidden = true;
        renderMarks(true); loadCases();
      } catch (err) { alert(err.message); }
    };
  }
  document.querySelectorAll('.tabs button').forEach(b => b.onclick = () => {
    document.querySelectorAll('.tabs button').forEach(x => x.classList.toggle('on', x === b));
    document.querySelectorAll('.tab').forEach(t => t.classList.toggle('on', t.id === 'tab-' + b.dataset.tab));
  });

  function saveFrame() {
    if (!S.F) return;
    const a = document.createElement('a');
    a.href = frameUrl(S.cur);
    a.download = `${S.caseId}_item${S.item + 1}_f${pad6(S.cur)}_t${S.F.pts[S.cur - 1].toFixed(3)}.jpg`;
    document.body.appendChild(a); a.click(); a.remove();
  }

  // ------------------------------------------------------------ controls
  $('first').onclick = () => step(-1e9); $('last').onclick = () => step(1e9);
  $('back1').onclick = () => step(-1); $('fwd1').onclick = () => step(1);
  $('back10').onclick = () => step(-10); $('fwd10').onclick = () => step(10);
  $('play').onclick = () => play(!S.playing);
  $('scrub').oninput = e => { play(false); show(+e.target.value); };
  $('goto').onchange = e => step(+e.target.value - S.cur);
  $('gotot').onchange = e => gotoTime(parseT(e.target.value.trim()));
  $('mirror').onclick = () => { S.mirror = !S.mirror; applyView(); };
  $('roll').oninput = e => { S.roll = +e.target.value; applyView(); };
  $('gridb').onclick = () => $('gridb').classList.toggle('on', stage.classList.toggle('on-grid'));
  $('hlineb').onclick = () => $('hlineb').classList.toggle('on', stage.classList.toggle('on-level'));
  $('reset').onclick = () => {
    S.mirror = false; S.roll = 0; S.zoom = 1; S.panX = S.panY = 0; $('roll').value = 0;
    $('bright').value = 1; $('contrast').value = 1; $('gray').checked = $('invert').checked = false; applyView();
  };
  $('save').onclick = saveFrame;
  $('mark').onclick = toggleMark;

  addEventListener('keydown', e => {
    if ((e.target instanceof Element && e.target.closest('input, textarea, select')) || e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key, big = e.shiftKey ? 10 : 1;
    const map = {
      ' ': () => play(!S.playing), ArrowRight: () => step(big), ArrowLeft: () => step(-big),
      Home: () => step(-1e9), End: () => step(1e9), m: () => $('mirror').click(), g: () => $('gridb').click(),
      h: () => $('hlineb').click(), b: () => toggleMark(), s: () => saveFrame(), 0: () => $('reset').click(),
      n: () => jumpMark(1), p: () => jumpMark(-1),
      '[': () => { S.roll = Math.max(-90, S.roll - 1); $('roll').value = S.roll; applyView(); },
      ']': () => { S.roll = Math.min(90, S.roll + 1); $('roll').value = S.roll; applyView(); },
    };
    const fn = map[k] || map[k.toLowerCase()];
    if (fn) { e.preventDefault(); fn(); }
  });

  // ------------------------------------------------------------ boot
  (async () => {
    try {
      S.info = await api('/api/info');
      $('ver').textContent = `v${S.info.version}`;
      form.cookies.innerHTML = '<option value="">none</option>' + S.info.browsers.map(b => `<option>${b}</option>`).join('');
      $('maxf').placeholder = S.info.max_frames;
    } catch (e) { $('ferr').textContent = 'Server not reachable: ' + e.message; }
    syncForm();
    await loadCases();
    const running = await api('/api/jobs').catch(() => []);
    running.forEach(j => S.jobs.set(j.id, j)); if (running.length) { renderJobs(); pollJobs(); }
    const h = decodeURIComponent(location.hash.slice(1));
    if (h && S.cases.some(c => c.id === h)) openCase(h);
    else renderMarks(true);
  })();
})();
