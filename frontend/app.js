/* CineCompass front-end — vanilla JS, no build step. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const S = { films: [], seen: [], review: [], settings: null, status: null,
            sort: { field: 'score', asc: false }, bucket: 'ALL', dir: 'ALL', q: '', minutes: 120, wasRunning: false, lastErr: '' };

async function api(path, opts = {}) {
  const res = await fetch('/api' + path, { headers: { 'Content-Type': 'application/json' }, ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  return res.json();
}

function toast(msg, err = false) {
  const t = $('#toast'); t.textContent = msg; t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.className = 'toast'), 3800);
}

/* ---------- helpers ---------- */
const verdictOf = (f) => f.decision || f.bucket || 'KEEP';
const bClass = (b) => ({ 'MUST WATCH': 'b-must', WATCH: 'b-watch', KEEP: 'b-keep', DELETE: 'b-delete' }[b] || 'b-keep');
const bLabel = (b) => ({ 'MUST WATCH': '🔥 MUST WATCH', WATCH: '⭐ WATCH', KEEP: '💡 KEEP', DELETE: '🗑 DELETE' }[b] || b);
const badge = (f) => `<span class="badge ${bClass(verdictOf(f))}">${bLabel(verdictOf(f))}</span>`;
const isAI = (f) => (f.source || '').startsWith('llm:');
const srcTag = (f) => `<span class="src">${isAI(f) ? '✨ AI verdict' : 'auto note'}</span>`;
const ringColor = (s) => (s >= 65 ? 'var(--must)' : s >= 53 ? 'var(--watch)' : s >= 46 ? 'var(--keep)' : 'var(--del)');
const ring = (s) => `<div class="ring" style="--p:${Math.round(s || 0)};--c:${ringColor(s)}"><span>${Math.round(s || 0)}</span></div>`;
function posterStyle(title) {
  let h = 0; for (const c of title || '') h = (h * 31 + c.charCodeAt(0)) >>> 0;
  const a = h % 360, b = (a + 55) % 360;
  return `background:linear-gradient(135deg,hsl(${a} 55% 24%),hsl(${b} 60% 14%))`;
}
const bars = (bd) => (bd || []).map((b) => b.value == null
  ? `<div class="bar na"><span>${esc(b.label)}</span><div class="track"></div><span>–</span></div>`
  : `<div class="bar"><span>${esc(b.label)}</span><div class="track"><i style="width:${b.value}%"></i></div><span>${Math.round(b.value)}</span></div>`).join('');
const rtText = (m) => (m ? `${m} min` : '—');

/* ---------- navigation ---------- */
function show(view) {
  $$('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-' + view));
  $$('#nav button').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
  if (view === 'seen') renderSeen();
  if (view === 'review') renderReview();
  if (view === 'settings') renderSettings();
}
$('#nav').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) show(b.dataset.view); });

/* ---------- data ---------- */
async function loadAll() {
  [S.films, S.seen, S.review] = await Promise.all([api('/films?status=active'), api('/films?status=seen'), api('/films?status=review')]);
  S.settings = await api('/settings');
  S.categories = await api('/categories');
  $('#c-active').textContent = S.films.length; $('#c-seen').textContent = S.seen.length; $('#c-review').textContent = S.review.length;
  renderBacklog(); 
  if ($('#view-seen').classList.contains('active')) renderSeen();
  if ($('#view-review').classList.contains('active')) renderReview();
}

async function pollStatus() {
  try {
    S.status = await api('/status');
  } catch (_) { return; }
  const o = S.status.ollama;
  $('#ollamaDot').classList.toggle('on', o.online && o.model_ready);
  $('#ollamaTxt').textContent = o.online ? (o.model_ready ? `AI · ${o.model}` : `Pull ${o.model}`) : 'AI offline';
  const jobs = Object.values(S.status.jobs || {});
  const run = jobs.find((j) => j.running);
  const bar = $('#jobFill'), msg = $('#jobMsg');
  if (run) {
    bar.style.width = (run.total ? (run.done / run.total) * 100 : 8) + '%';
    msg.hidden = false; msg.innerHTML = `<span class="spin"></span>${esc(run.message || run.name)}`;
    $('#btnJudge').disabled = $('#btnScan').disabled = true;
  } else {
    bar.style.width = '0'; $('#btnJudge').disabled = $('#btnScan').disabled = false;
    const last = jobs.filter((j) => j.message || j.error).pop();
    if (last) { msg.hidden = false; msg.textContent = last.error ? '⚠ ' + last.error : '✓ ' + last.message; }
    if (last && last.error && last.error !== S.lastErr) { S.lastErr = last.error; toast(last.error, true); }
  }
  if (S.wasRunning && !run) await loadAll();
  S.wasRunning = !!run;
}

/* ---------- backlog ---------- */
function filtered() {
  const q = S.q.toLowerCase();
  let list = S.films.filter((f) => {
    if (S.dir !== 'ALL' && f.group !== S.dir) return false;
    if (S.bucket === 'FAST') { if (f.folder_film_count !== 1) return false; }
    else if (S.bucket !== 'ALL' && verdictOf(f) !== S.bucket) return false;
    if (!q) return true;
    return [f.title, f.director, f.group, f.year, f.note, f.legacy_verdict].some((x) => String(x ?? '').toLowerCase().includes(q));
  });
  const { field, asc } = S.sort;
  list.sort((a, b) => {
    let x = a[field], y = b[field];
    if (field === 'decision') { const o = ['DELETE', 'KEEP', 'WATCH', 'MUST WATCH']; x = o.indexOf(verdictOf(a)); y = o.indexOf(verdictOf(b)); }
    if (typeof x === 'string') { x = x.toLowerCase(); y = String(y ?? '').toLowerCase(); } else { x = x ?? -1; y = y ?? -1; }
    return (x < y ? -1 : x > y ? 1 : 0) * (asc ? 1 : -1);
  });
  return list;
}

function renderBacklog() {
  const fs = S.films;
  const count = (b) => fs.filter((f) => verdictOf(f) === b).length;
  const gb = (list) => (list.reduce((s, f) => s + (f.size_mb || 0), 0) / 1024).toFixed(1);
  const del = fs.filter((f) => verdictOf(f) === 'DELETE');
  const one = fs.filter((f) => f.folder_film_count === 1).sort((a, b) => (a.runtime_min || 999) - (b.runtime_min || 999));
  $('#stats').innerHTML = [
    [fs.length, 'Films left', 'var(--accent)', `${gb(fs)} GB`], [count('MUST WATCH'), 'Must watch', 'var(--must)', ''],
    [count('WATCH'), 'Watch', 'var(--watch)', ''], [count('KEEP'), 'Keep', 'var(--keep)', ''],
    [del.length, 'Delete candidates', 'var(--del)', `${gb(del)} GB reclaimable`],
    [S.status?.counts.llm_judged ?? 0, 'AI-judged', 'var(--accent-2)', `of ${fs.length}`],
  ].map(([n, l, c, s]) => `<div class="panel stat"><div class="n" style="color:${c}">${n}</div><div class="l">${l}</div><div class="sub">${s}</div></div>`).join('');

  $('#fastZone').innerHTML = `<h2 class="section-title" style="color:#fde047">⚡ Fast-Clear Queue</h2>
    <p class="sub">Groups (director / category) with exactly one film left — shortest first. Watch one, retire the whole group.</p>
    <div class="fastgrid">${one.slice(0, 8).map((f) => `<div class="fast" data-id="${f.id}"><b>${esc(f.title)}</b><span>${esc(f.group)} · ${rtText(f.runtime_min)} · ${Math.round(f.score)}</span></div>`).join('') || '<span class="sub">None — every folder has several films.</span>'}</div>`;

  const dirs = [...new Set(fs.map((f) => f.group).filter(Boolean))].sort();
  const sel = $('#dirSel'); const cur = S.dir;
  sel.innerHTML = `<option value="ALL">All groups (${dirs.length})</option>` + dirs.map((d) => `<option ${d === cur ? 'selected' : ''}>${esc(d)}</option>`).join('');

  const list = filtered();
  $('#tbody').innerHTML = list.length ? list.map((f) => `<tr data-id="${f.id}">
    <td><div class="t">${esc(f.group)}${f.category ? ' <span class="src">custom</span>' : ''}</div><div class="d">${f.folder_film_count === 1 ? '<span class="onefilm">1 left</span>' : (f.folder_film_count ?? '') + ' in group'}</div></td>
    <td><div class="t">${esc(f.title)}</div>${f.my_rating ? `<div class="d">★ ${f.my_rating}</div>` : ''}</td>
    <td>${rtText(f.runtime_min)}</td><td>${f.year ?? '—'}</td>
    <td><div class="scorecell">${Math.round(f.score ?? 0)}<div class="mini"><i style="width:${f.score ?? 0}%;background:${ringColor(f.score)}"></i></div></div></td>
    <td>${badge(f)}<div>${srcTag(f)}</div></td>
    <td class="snip">${esc((f.note || '').slice(0, 170))}</td></tr>`).join('')
    : `<tr><td colspan="7" class="empty">No films match. ${S.films.length ? '' : 'Click “Scan” to import your library.'}</td></tr>`;
}
$('#q').addEventListener('input', (e) => { S.q = e.target.value; renderBacklog(); });
$('#dirSel').addEventListener('change', (e) => { S.dir = e.target.value; renderBacklog(); });
$('#bucketRow').addEventListener('click', (e) => {
  const b = e.target.closest('.pill'); if (!b) return;
  S.bucket = b.dataset.b; $$('#bucketRow .pill').forEach((p) => p.classList.toggle('active', p === b)); renderBacklog();
});
$('thead').addEventListener('click', (e) => {
  const th = e.target.closest('th[data-s]'); if (!th) return;
  const f = th.dataset.s; S.sort = { field: f, asc: S.sort.field === f ? !S.sort.asc : f === 'score' || f === 'decision' ? false : true }; renderBacklog();
});
$('#view-backlog').addEventListener('click', (e) => {
  const el = e.target.closest('[data-id]'); if (el) openDrawer(+el.dataset.id);
});

/* ---------- tonight ---------- */
$('#timeRow').addEventListener('click', (e) => {
  const b = e.target.closest('.pill'); if (!b) return;
  S.minutes = b.dataset.min ? +b.dataset.min : null; $$('#timeRow .pill').forEach((p) => p.classList.toggle('active', p === b));
});
function pickCard(f, i) {
  return `<article class="card ${i === 0 ? 'first' : ''}">
    <div class="poster" style="${posterStyle(f.title)}"><span class="rankflag" style="color:${i === 0 ? 'var(--gold)' : '#fff'}">${i === 0 ? '★ Top pick' : '#' + (i + 1)}</span><div class="big">${esc(f.title)}</div></div>
    <div class="card-body">
      <div class="row" style="justify-content:space-between;flex-wrap:nowrap">
        <div class="meta"><b>${esc(f.director)}</b><span>${f.year ?? ''}</span><span>·</span><span>${rtText(f.runtime_min)}</span></div>${ring(f.score)}
      </div>
      <div>${badge(f)} ${srcTag(f)}</div>
      <p class="note">${esc(f.note)}</p>
      ${f.why_for_you ? `<p class="why">${esc(f.why_for_you)}</p>` : ''}
      <div class="bars">${bars(f.breakdown)}</div>
      <div class="card-actions"><button class="btn primary" data-act="open" data-id="${f.id}">▶ Play</button><button class="btn" data-id="${f.id}">Details</button></div>
    </div></article>`;
}
async function findTonight() {
  const out = $('#tonightOut'); const btn = $('#btnTonight');
  btn.disabled = true; out.innerHTML = '<div class="empty"><span class="spin"></span>Consulting the backlog…</div>';
  try {
    const r = await api('/tonight', { method: 'POST', body: { prompt: $('#tonightPrompt').value, minutes: S.minutes } });
    out.innerHTML = (r.picks.length ? `<div class="summary"><b>Curator:</b> ${esc(r.summary)} <span class="src">(${r.matched} films matched)</span></div>
      <div class="picks">${r.picks.map(pickCard).join('')}</div>` : `<div class="empty">${esc(r.summary)}</div>`);
  } catch (e) { out.innerHTML = ''; toast(e.message, true); }
  btn.disabled = false;
}
$('#btnTonight').addEventListener('click', findTonight);
$('#tonightPrompt').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); findTonight(); } });
$('#tonightOut').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-id]'); if (!b) return;
  if (b.dataset.act === 'open') doAction(+b.dataset.id, 'open'); else openDrawer(+b.dataset.id);
});

/* ---------- drawer ---------- */
async function openDrawer(id) {
  const f = await api('/films/' + id);
  const dr = $('#drawer');
  const scores = [['RT critics', f.rt_critics != null ? f.rt_critics + '%' : null], ['Metacritic', f.metacritic], ['IMDb', f.imdb], ['Letterboxd', f.letterboxd],
                  ['TSPDT', f.tspdt_rank ? '#' + f.tspdt_rank : null], ['S&S 2022', f.ss_2022 && f.ss_2022 !== 'Unranked' ? f.ss_2022.split(' ')[0] : null]]
    .filter(([, v]) => v != null).map(([k, v]) => `<div><small>${k}</small><b>${esc(v)}</b></div>`).join('');
  dr.innerHTML = `<button class="close" id="dClose" aria-label="Close">✕</button>
    <div class="poster" style="${posterStyle(f.title)}"><div class="big">${esc(f.title)}</div></div>
    <div class="inner">
      <div class="row" style="justify-content:space-between"><div class="meta"><b>${esc(f.director || 'Unknown director')}</b><span>${f.year ?? ''}</span><span>·</span><span>${rtText(f.runtime_min)}</span><span>·</span><span>${f.size_mb ? Math.round(f.size_mb) + ' MB' : ''}</span></div>${f.score != null ? ring(f.score) : ''}</div>
      ${f.status === 'active' ? `<div>${badge(f)} ${srcTag(f)}${f.bucket && verdictOf(f) !== f.bucket ? ` <span class="src">engine said ${esc(f.bucket)}</span>` : ''}</div>` : '<span class="badge b-watch">SEEN</span>'}
      ${f.note ? `<p class="note">${esc(f.note)}</p>` : ''}
      ${f.why_for_you ? `<p class="why">${esc(f.why_for_you)}${f.pair_with ? ` Pairs with <b>${esc(f.pair_with)}</b>.` : ''}</p>` : ''}
      ${f.breakdown ? `<div><h3 class="section-title">Why this score</h3><div class="bars">${bars(f.breakdown)}</div></div>` : ''}
      ${scores ? `<div class="kv">${scores}</div>` : ''}
      <div><h3 class="section-title">Category</h3><div class="row"><input class="field" id="catIn" list="catList" value="${esc(f.category ?? '')}" placeholder="${esc(f.director || f.folder || 'Category')} (default)" aria-label="Category" style="flex:1"><datalist id="catList">${(S.categories || []).map((c) => `<option value="${esc(c.name)}">`).join('')}</datalist><button class="btn" id="catSave">Save</button></div><p class="sub">Group films your way (e.g. "Noir", "Docs"). Leave empty to use the director or folder.</p></div>
      <div><h3 class="section-title">Your rating</h3><div class="stars" id="stars">${[1, 2, 3, 4, 5].map((n) => `<button class="star ${f.my_rating >= n ? 'on' : ''}" data-n="${n}" aria-label="${n} stars">★</button>`).join('')}</div></div>
      <div class="card-actions">
        <button class="btn primary" data-do="open">▶ Play</button>
        ${f.status === 'active' ? '<button class="btn" data-do="seen">✓ Mark seen</button><button class="btn danger" data-do="trash">🗑 Recycle</button>' : ''}
      </div>
      ${f.legacy_verdict ? `<details><summary class="sub" style="cursor:pointer">Earlier curated note (unverified)</summary><p class="sub" style="margin-top:.5rem">${esc(f.legacy_verdict)}</p></details>` : ''}
      <p class="src">${esc(f.filename || '')}</p>
    </div>`;
  $('#scrim').classList.add('open'); dr.classList.add('open');
  $('#dClose').onclick = closeDrawer;
  $('#catSave').onclick = async () => {
    try { await api('/films/' + id, { method: 'PATCH', body: { category: $('#catIn').value.trim() } });
      toast('Category saved'); await loadAll(); openDrawer(id); } catch (err) { toast(err.message, true); }
  };
  $('#stars').onclick = async (e) => {
    const b = e.target.closest('.star'); if (!b) return;
    const n = +b.dataset.n; const clear = f.my_rating === n;
    await api(`/films/${id}/rate`, { method: 'POST', body: { rating: clear ? null : n } });
    toast(clear ? 'Rating cleared' : `Rated ${n}★ — scores updated`); await loadAll(); openDrawer(id);
  };
  dr.onclick = async (e) => {
    const b = e.target.closest('[data-do]'); if (!b) return;
    const a = b.dataset.do;
    if (a === 'seen' && !confirm(`Move "${f.title}" into its Seen folder?`)) return;
    if (a === 'trash' && !confirm(`Send "${f.title}" to the Recycle Bin?`)) return;
    if (await doAction(id, a)) { if (a !== 'open') closeDrawer(); }
  };
}
function closeDrawer() { $('#drawer').classList.remove('open'); $('#scrim').classList.remove('open'); }
$('#scrim').addEventListener('click', closeDrawer);
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDrawer(); });

async function doAction(id, act) {
  try { await api(`/films/${id}/${act}`, { method: 'POST' }); if (act !== 'open') { toast(act === 'seen' ? 'Moved to #SEEN' : 'Sent to Recycle Bin'); await loadAll(); } return true; }
  catch (e) { toast(e.message, true); return false; }
}

/* ---------- seen & taste ---------- */
function renderSeen() {
  $('#seenGrid').innerHTML = S.seen.length ? S.seen.map((f) => `<div class="seen-card"><div><b>${esc(f.title)}</b><div class="sub">${esc(f.director || '')} ${f.year ? '· ' + f.year : ''}</div></div>
    <div class="stars" data-id="${f.id}">${[1, 2, 3, 4, 5].map((n) => `<button class="star ${f.my_rating >= n ? 'on' : ''}" data-n="${n}" aria-label="${n} stars">★</button>`).join('')}</div></div>`).join('')
    : '<div class="empty">Nothing in your #SEEN folder yet.</div>';
}
$('#seenGrid').addEventListener('click', async (e) => {
  const b = e.target.closest('.star'); if (!b) return;
  const id = +b.parentElement.dataset.id; const f = S.seen.find((x) => x.id === id); const n = +b.dataset.n;
  await api(`/films/${id}/rate`, { method: 'POST', body: { rating: f.my_rating === n ? null : n } });
  await loadAll(); renderSeen();
});

/* ---------- review ---------- */
function renderReview() {
  $('#reviewList').innerHTML = S.review.length ? S.review.map((f) => `<div class="review-row" data-id="${f.id}">
    <input class="field" data-k="title" value="${esc(f.title)}" aria-label="Title"><input class="field" data-k="year" value="${f.year ?? ''}" placeholder="Year" aria-label="Year">
    <input class="field" data-k="director" value="${esc(f.director ?? '')}" placeholder="Director" aria-label="Director"><button class="btn primary" data-save>Confirm</button>
    <div class="fn">${esc(f.filename)}</div></div>`).join('') : '<div class="empty">✓ Everything matched confidently.</div>';
}
$('#reviewList').addEventListener('click', async (e) => {
  const b = e.target.closest('[data-save]'); if (!b) return;
  const row = b.closest('.review-row'); const g = (k) => $(`[data-k=${k}]`, row).value.trim();
  const body = { title: g('title') || undefined, year: g('year') ? +g('year') : undefined, director: g('director') || undefined };
  try { await api('/films/' + row.dataset.id, { method: 'PATCH', body }); toast('Saved'); await loadAll(); renderReview(); } catch (err) { toast(err.message, true); }
});

/* ---------- settings ---------- */
function renderSettings() {
  const s = S.settings; if (!s) return; const o = S.status?.ollama;
  const w = s.weights;
  const sl = (k, label, dis) => `<div class="slider"><span>${label}</span><input type="range" min="0" max="100" value="${Math.round(w[k] * 100)}" data-w="${k}" ${dis ? 'disabled' : ''}><b>${Math.round(w[k] * 100)}</b></div>`;
  $('#settingsForm').innerHTML = `
    <div><h2 class="section-title">Library</h2><p class="sub">One folder per line. Each sub-folder is a group (a director, a year…); any sub-folder named <code>Seen</code> / <code>#SEEN</code> at any depth marks its films as watched. You can also set your own category per film.</p></div>
    <label>Library roots<textarea class="field" id="sRoots" rows="3">${esc(s.library_roots.join('\n'))}</textarea></label>
    <div><h2 class="section-title">Local AI (Ollama)</h2><p class="sub">${o?.online ? (o.model_ready ? '✓ Connected and model ready.' : `Connected, but model not installed. Run <code>ollama pull ${esc(s.ollama_model)}</code>`) : 'Ollama is not running. Start it to enable AI verdicts and smarter Tonight search — everything else works without it.'}</p></div>
    <div class="row"><label style="flex:1">Ollama URL<input class="field" id="sUrl" value="${esc(s.ollama_url)}"></label>
      <label style="flex:1">Model<input class="field" id="sModel" list="models" value="${esc(s.ollama_model)}"><datalist id="models">${(o?.models || []).map((m) => `<option>${esc(m)}</option>`).join('')}</datalist></label></div>
    <div><h2 class="section-title">Scoring weights</h2><p class="sub">Relative importance. Components with no data for a film are skipped automatically.</p></div>
    ${sl('critics', 'Critical consensus')}${sl('canon', 'Canon standing')}${sl('director', 'Director affinity')}${sl('practical', 'Practical fit')}
    <div class="slider"><span>Taste similarity</span><input type="range" disabled value="0"><b>soon</b></div>
    <div><h2 class="section-title">File actions</h2></div>
    <label class="switch"><input type="checkbox" id="sActions" ${s.allow_file_actions ? 'checked' : ''}> Allow Play, “Mark seen” (moves to #SEEN) and “Recycle” (Recycle Bin, never permanent delete)</label>
    <div class="row"><button class="btn primary" id="sSave">Save settings</button><span class="warn" id="sNote"></span></div>`;
  $$('#settingsForm [data-w]').forEach((r) => r.addEventListener('input', () => (r.nextElementSibling.textContent = r.value)));
  $('#sSave').onclick = async () => {
    const weights = { ...S.settings.weights }; $$('#settingsForm [data-w]').forEach((r) => (weights[r.dataset.w] = +r.value / 100));
    try {
      S.settings = await api('/settings', { method: 'PUT', body: { library_roots: $('#sRoots').value.split('\n').map((x) => x.trim()).filter(Boolean),
        ollama_url: $('#sUrl').value.trim(), ollama_model: $('#sModel').value.trim(), weights, allow_file_actions: $('#sActions').checked } });
      toast('Settings saved — scores recalculated'); await loadAll(); pollStatus();
    } catch (e) { toast(e.message, true); }
  };
}

/* ---------- top-bar actions ---------- */
$('#btnScan').addEventListener('click', async () => { await api('/scan', { method: 'POST' }); pollStatus(); });
$('#btnJudge').addEventListener('click', async () => {
  const o = S.status?.ollama;
  if (!o?.online || !o.model_ready) { toast(o?.online ? `Model missing — run: ollama pull ${o.model}` : 'Ollama is not running. Start it, then try again.', true); return; }
  await api('/judge', { method: 'POST', body: { force: false } }); pollStatus();
});

(async function init() {
  await pollStatus(); await loadAll();
  setInterval(pollStatus, 2000);
})();
