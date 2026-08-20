'use strict';
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const el = (t, c, h) => { const n = document.createElement(t); if (c) n.className = c; if (h != null) n.innerHTML = h; return n; };
const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const nf = n => (n == null || Number.isNaN(n)) ? '–' : Number(n).toLocaleString('en-US');
const pctf = n => n == null ? '–' : (n < 1 ? n.toFixed(4) : n.toFixed(2)) + '%';

/* Artwork. BIG Games publishes an icon asset id for nearly every config item;
   `/img/<id>` fetches it once, caches it to disk, and answers immutable after
   that. `loading="lazy"` means a table of 300 rows only pulls what you scroll
   past, and an item with no published art simply renders nothing. */
const thumb = (id, cls) => id
  ? `<img class="mini ${cls || ''}" loading="lazy" decoding="async" src="/img/${id}" alt="">`
  : '';

/* Log timestamps are UTC (2.1). Everything on screen is your local clock. */
const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const T_HMS = new Intl.DateTimeFormat([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
const T_DMY = new Intl.DateTimeFormat([], { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
const clock = iso => { const d = new Date(iso); return isNaN(d) ? '–' : T_HMS.format(d); };
const stamp = iso => { const d = new Date(iso); return isNaN(d) ? '–' : T_DMY.format(d); };

/* ---------------- toasts: every write says so out loud ---------------- */
function toast(msg, kind = 'ok') {
  const t = el('div', 'toast ' + kind, esc(msg));
  $('#toasts').appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .3s'; }, 2600);
  setTimeout(() => t.remove(), 3000);
}

/* A click always does something visible: the button goes busy, then reports. */
async function act(btn, fn, okMsg) {
  const label = btn ? btn.innerHTML : null;
  if (btn) { btn.classList.add('busy'); btn.innerHTML = 'working…'; }
  try {
    const r = await fn();
    if (r && r.error) { toast(r.error, 'err'); }
    else if (okMsg) { toast(typeof okMsg === 'function' ? okMsg(r) : okMsg); }
    return r;
  } catch (e) {
    toast('failed: ' + e.message, 'err');
  } finally {
    if (btn) { btn.classList.remove('busy'); btn.innerHTML = label; }
  }
}

const api = async (p, body) => {
  const r = await fetch(p, body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  } : undefined);
  return r.json();
};

/* Fifty consecutive `hang` alerts saying the same sentence is one fact printed
   fifty times. Collapse a run of the same kind+text into one row carrying a
   count and the newest timestamp — the detail is never lost, it stops being
   repeated. */
function renderAlerts(alerts) {
  const al = $('#liveAlerts');
  if (!alerts.length) { al.innerHTML = '<div class="empty">all clear</div>'; return; }
  const rows = [];
  for (const a of alerts.slice().reverse()) {
    const last = rows[rows.length - 1];
    if (last && last.kind === a.kind && last.text === a.text) { last.n++; continue; }
    rows.push({ ...a, n: 1 });
  }
  al.innerHTML = rows.map(a => `<div class="alert ${esc(a.level)}">
    <b>${esc(a.kind)}</b><span>${esc(a.text)}</span>
    ${a.n > 1 ? `<em class="xn">&times;${a.n}</em>` : ''}
    <time>${esc(clock(a.ts))}</time></div>`).join('');
}

function busyTable(tbodySel, cols, msg) {
  const tb = $(tbodySel);
  // No message = still fetching (animated). A message = a settled empty state.
  if (tb) tb.innerHTML = `<tr><td class="${msg ? 'empty' : 'loading'}" colspan="${cols}">${msg || 'loading'}</td></tr>`;
}

/* ---------------- navigation ---------------- */
const TITLES = {
  live: ['Live', 'watchdog'], rank: ['Rank', 'board'], event: ['Fiesta', 'event'], loadout: ['Loadout', 'planner'],
  index: ['Item', 'index'], diag: ['Log', 'diagnostics'],
  recorder: ['Log', 'recorder'], shapes: ['Shape', 'catalog'], watch: ['Config', 'watcher'],
  auto: ['Automation', 'runner'],
  market: ['Market', '& wallet'],
  data: ['Account', '& settings'],
};
const loaders = {};
let currentPane = 'live';

function show(pane) {
  currentPane = pane;
  $$('.railbtn').forEach(b => b.classList.toggle('active', b.dataset.pane === pane));
  $$('.pane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + pane));
  const [a, b] = TITLES[pane] || [pane, ''];
  $('#title').innerHTML = `${esc(a)} <span>${esc(b)}</span>`;
  // Reload on every visit, not just the first: stale panels read as broken ones.
  if (loaders[pane]) loaders[pane]();
  layoutPane($('#pane-' + pane));
}
$$('.railbtn').forEach(b => b.onclick = () => show(b.dataset.pane));
$('#refreshBtn').onclick = () => { if (loaders[currentPane]) loaders[currentPane](); toast('refreshed'); };

$$('.subs').forEach(group => {
  group.querySelectorAll('.sub').forEach(s => s.onclick = () => {
    group.querySelectorAll('.sub').forEach(x => x.classList.remove('active'));
    s.classList.add('active');
    $$('.subpane').forEach(p => p.classList.toggle('active', p.id === 'sub-' + s.dataset.sub));
    if (subLoaders[s.dataset.sub]) subLoaders[s.dataset.sub]();
  });
});
const subLoaders = {};

/* ---------------- live (SSE) ---------------- */
let last = null;
function renderLive(s) {
  last = s;
  $('#dot').className = s.error ? 'err' : (s.running ? 'on' : '');
  $('#dot').title = s.error || (s.running ? 'tailing ' + (s.log ? s.log.name : '') : 'stopped');

  const st = s.stats || {};
  const alerts = (s.alerts || []).length;
  const chips = [
    ['runs', nf(st.runs || 0), ''],
    ['median', (st.median || 0) + 's', ''],
    ['lost', (st.lost_pct || 0) + '%', st.lost_pct > 15 ? 'warn' : 'good'],
    ['hangs', st.hangs || 0, st.hangs ? 'bad' : 'good'],
    ['runs/h', (s.yield && s.yield.runs_per_hour) || '–', ''],
    ['log lag', s.log_lag_s == null ? '–' : s.log_lag_s + 's',
      s.log_lag_s > 45 ? 'bad' : s.log_lag_s > 20 ? 'warn' : 'good'],
  ];
  const box = $('#stats'); box.innerHTML = '';
  chips.forEach(([k, v, c]) => box.appendChild(el('div', 'stat ' + c, `<i>${k}</i><b>${v}</b>`)));

  const pip = $$('.railbtn').find(b => b.dataset.pane === 'live');
  pip.querySelector('.pip')?.remove();
  if (alerts) pip.appendChild(el('span', 'pip', String(alerts)));

  const cur = s.current_run, thr = 90;
  $('#liveRun').innerHTML = cur
    ? `<div class="hero ${cur.elapsed_s > thr ? 'bad' : cur.elapsed_s > 75 ? 'warn' : ''}">${cur.elapsed_s ?? '–'}s
         <small>run #${cur.index}</small></div>
       <div class="bar"><i class="${cur.elapsed_s > thr ? 'bad' : cur.elapsed_s > 75 ? 'warn' : ''}"
         style="width:${Math.min(100, (cur.elapsed_s / thr) * 100)}%"></i></div>
       <div class="kv" style="margin-top:9px">
         <span>room 2 stalls</span><span>${cur.stuck_room2}</span>
         <span>unreachable loot</span><span>${cur.unreachable}</span>
         <span>recovered events</span><span>${cur.recovered}</span></div>`
    : '<div class="empty">no run in flight</div>';

  kv('#liveLoss', [
    ['session length', (st.total_min || 0) + ' min'],
    ['lost vs floor', `<span class="${st.lost_pct > 15 ? 'warn' : ''}">${st.lost_min || 0} min · ${st.lost_pct || 0}%</span>`],
    ['— in hangs', `<span class="bad">${st.hang_lost_min || 0} min</span>`],
    ['— in spread', (st.spread_lost_min || 0) + ' min'],
    ['floor / median', `${st.floor_s || '–'}s / ${st.median || '–'}s`],
    ['recoverable', `<span class="good">${st.hangs || 0} fixes → ${st.hang_lost_min || 0} min</span>`],
  ]);

  kv('#liveRates', [
    ['recovered / run', st.recovered_per_run ?? '–'],
    ['stuck / run', st.stuck_per_run ?? '–'],
    ['unreachable / run', st.unreachable_per_run ?? '–'],
    ['prize rooms', `${st.prize_rooms ?? 0} · ${st.prize_rate_pct ?? 0}%`],
    ['runs / hour', (s.yield && s.yield.runs_per_hour) ?? '–'],
    ['ideal runs / hour', (s.yield && s.yield.ideal_runs_per_hour) ?? '–'],
  ]);

  kv('#liveSession', [
    ['log', esc(s.log ? s.log.name.slice(0, 22) + '…' : '–')],
    ['client', esc(s.log ? s.log.version : '–')],
    ['lines read', nf(s.log ? s.log.lines : 0)],
    ['clock', TZ + ' (log is UTC)'],
    ['jobId', s.session && s.session.job_id ? '<span class="good">captured</span>' : '<span class="dim">–</span>'],
    ['rejoin', s.rejoin ? `<a href="${esc(s.rejoin)}" class="cyan">launch ▸</a>` : '<span class="dim">–</span>'],
  ]);

  renderAlerts(s.alerts || []);

  feedData = s.feed || [];
  renderFeed();

  kv('#ringBox', [
    ['lines held', nf(s.ring_lines || 0)],
    ['window', ($('#markMin').value || 10) + ' min'],
    ['tailing', s.running ? '<span class="good">yes</span>' : '<span class="bad">no</span>'],
    ['redact on export', '<span class="good">on</span>'],
  ]);
}

function kv(sel, pairs) {
  const n = $(sel); if (!n) return;
  n.innerHTML = '';
  for (const [k, v] of pairs) { n.appendChild(el('span', null, esc(k))); n.appendChild(el('span', null, v)); }
}

const es = new EventSource('/api/stream');
es.onmessage = m => { try { renderLive(JSON.parse(m.data)); } catch (e) { } };
es.onerror = () => { $('#dot').className = 'err'; };

$('#ackBtn').onclick = e => act(e.currentTarget, () => api('/api/alerts/ack', {}), 'alerts cleared');

const doMark = (btn) => act(btn, () => api('/api/mark', {
  note: $('#markNote').value || '', minutes: +$('#markMin').value || null
}), r => `saved ${nf(r.lines)} lines → ${(r.path || '').split(/[\\/]/).pop()}`)
  .then(() => { if (currentPane === 'recorder') loadMarks(); });
$('#markBtn').onclick = e => doMark(e.currentTarget);
$('#markBtn2').onclick = e => doMark(e.currentTarget);


/* ---------------- humanised live feed ---------------- */
/* The raw log is machine chatter; ps99/feed.py turns each event into a
   sentence. Times tick relative so "is this live?" is answerable at a glance. */
const FEED_ICON = {
  run: 'ic-flag', door: 'ic-door', prize: 'ic-gift', stall: 'ic-clock',
  walled: 'ic-brick', restart: 'ic-refresh', machine: 'ic-box',
  join: 'ic-plug', alert: 'ic-alert', hang: 'ic-alert',
};
const FEED_FILTERS = {
  all: () => true,
  points: e => e.points,
  trouble: e => e.level === 'bad' || e.level === 'warn',
  runs: e => e.icon === 'run' || e.icon === 'hang',
};
let feedData = [], feedFilter = 'all';

function ago(iso) {
  const d = (Date.now() - new Date(iso).getTime()) / 1000;
  if (!isFinite(d)) return '';
  if (d < 60) return Math.max(0, Math.round(d)) + 's ago';
  if (d < 3600) return Math.round(d / 60) + 'm ago';
  return Math.round(d / 3600) + 'h ago';
}

function renderFeed() {
  const box = $('#feed'); if (!box) return;
  const rows = feedData.filter(FEED_FILTERS[feedFilter] || FEED_FILTERS.all);
  if (!rows.length) { box.innerHTML = '<div class="empty">nothing matching yet</div>'; return; }
  box.innerHTML = '';
  rows.forEach(e => {
    const n = el('div', 'fe ' + e.level + (e.points ? ' pts' : ''));
    n.innerHTML = `<span class="fi"><svg><use href="#${FEED_ICON[e.icon] || 'ic-pulse'}"/></svg></span>
      <span class="ft">${esc(e.text)}${e.detail ? `<i>${esc(e.detail)}</i>` : ''}</span>
      <time data-iso="${esc(e.iso)}">${ago(e.iso)}</time>
      <span class="fr">${e.run ? '#' + e.run : ''}</span>`;
    box.appendChild(n);
  });
}
$$('#feedFilters .fl').forEach(b => b.onclick = () => {
  $$('#feedFilters .fl').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); feedFilter = b.dataset.f; renderFeed();
});
// keep "12s ago" honest without re-rendering the list
setInterval(() => $$('#feed time').forEach(t => t.textContent = ago(t.dataset.iso)), 1000);

/* ---------------- event: maze runs ---------------- */
function loadRuns() {
  busyTable('#runRows', 7);
  api('/api/runs').then(r => {
    const rows = r.runs || [];
    const sp = $('#spark'); sp.innerHTML = '';
    const data = rows.slice(-140);
    const max = Math.max(90, ...data.map(x => x.duration_s || 0));
    data.forEach(x => {
      const d = x.duration_s || 0, i = el('i');
      i.style.height = Math.max(3, (d / max) * 100) + '%';
      if (d >= 90) i.className = 'hang'; else if (d >= 75) i.className = 'slow';
      i.title = `#${x.index} · ${d}s · ${clock(x.iso)}`;
      sp.appendChild(i);
    });
    $('#sparkNote').textContent = `last ${data.length} runs · red = hang`;
    $('#runsNote').textContent = rows.length + ' runs';

    const tb = $('#runRows'); tb.innerHTML = '';
    if (!rows.length) { busyTable('#runRows', 7, 'no runs yet — is the game running?'); }
    rows.slice().reverse().forEach(x => {
      const cls = x.duration_s >= 90 ? 'bad' : x.duration_s >= 75 ? 'warn' : '';
      tb.appendChild(el('tr', null,
        `<td class="dim">${x.index}</td><td class="dim">${clock(x.iso)}</td>
         <td class="num ${cls}"><b>${x.duration_s == null ? '–' : x.duration_s.toFixed(1)}</b></td>
         <td class="num">${x.stuck_room2 || ''}</td><td class="num">${x.unreachable || ''}</td>
         <td class="num dim">${x.recovered || ''}</td><td class="num good">${x.prize_room || ''}</td>`));
    });

    const st = (last && last.stats) || {};
    kv('#runDist', [
      ['min', st.min + 's'], ['p10 (floor)', st.p10 + 's'], ['p25', st.p25 + 's'],
      ['median', `<b class="cyan">${st.median}s</b>`], ['p75', st.p75 + 's'],
      ['p90', st.p90 + 's'], ['max', `<span class="bad">${st.max}s</span>`], ['mean', st.mean + 's'],
    ]);
    kv('#runDefects', [
      ['hang threshold', st.hang_cut_s + 's'],
      ['hangs', `<span class="bad">${st.hangs || 0}</span>`],
      ['hang durations', `<span class="bad">${(st.hang_durations || []).join(', ') || 'none'}</span>`],
      ['room-2 stalls', st.counts ? (st.counts.stuck_room || 0) : '–'],
      ['unreachable loot', st.counts ? (st.counts.stray_breakable || 0) : '–'],
      ['eternal restarts', st.counts ? (st.counts.eternal_restart || 0) : '–'],
      ['prize rooms', `<span class="good">${st.prize_rooms || 0}</span>`],
    ]);
  });
}
subLoaders.runs = () => { loadRuns(); loadTier(); };

/* ---------------- event: odds ---------------- */
function loadOdds() {
  busyTable('#oddsRows', 9);
  const cat = $('#eggCat').value, luck = +$('#luck').value || 1;
  return api(`/api/odds?category=${encodeURIComponent(cat)}&luck=${luck}`).then(r => {
    const tb = $('#oddsRows'); tb.innerHTML = '';
    let sat = false;
    (r.eggs || []).forEach(e => {
      if (e.luck_saturated) sat = true;
      e.pets.forEach((p, i) => {
        const tags = [p.tag ? `<span class="tag ${p.tag === 'Insane' ? 'insane' : ''}">${esc(p.tag)}</span>` : '',
        p.fflag ? `<span class="tag flag" title="${esc(p.fflag)}">FFlag</span>` : ''].join(' ');
        const tr = el('tr', null,
          `<td>${i === 0 ? thumb(e.icon) : ''}</td><td class="dim">${i === 0 ? esc(e.name) : ''}</td>
           <td>${thumb(p.icon)}</td><td>${esc(p.pet)}</td>
           <td class="num">${pctf(p.pct_eff)}</td><td class="num">${nf(p.one_in)}</td>
           <td class="num">${nf(p.expected_cost)}</td><td class="num dim">${nf(p.eggs_for_90pct)}</td><td>${tags}</td>`);
        tr.style.cursor = 'pointer';
        tr.onclick = () => {
          $('#pullEgg').value = $('#calcEgg').value = e.name;
          $('#pullPet').value = $('#calcPet').value = p.pet;
          toast(`selected ${p.pet}`);
        };
        tb.appendChild(tr);
      });
    });
    $('#oddsNote').innerHTML = `${(r.eggs || []).length} eggs · 300 FiestaCoins each` +
      (sat ? ' · <span class="warn">luck saturates the pool</span>' : '');
    computeYield();
    return r;
  });
}
subLoaders.odds = () => { if (!$('#oddsRows').children.length) loadOdds(); };
$('#loadOdds').onclick = e => act(e.currentTarget, loadOdds, 'odds updated');

/* ---------------- event: yield + cost ---------------- */
function computeYield() {
  const st = (last && last.stats) || {}, y = (last && last.yield) || {};
  const cpr = +$('#coinsPerRun').value || 0;
  const rph = y.runs_per_hour || 0, iph = y.ideal_runs_per_hour || 0;
  const eggs = rph * cpr / 300, idealEggs = iph * cpr / 300;
  const lostEggs = (st.lost_min || 0) / 60 * idealEggs;
  kv('#yieldBox', [
    ['runs / hour', `${rph} <span class="dim">(ideal ${iph})</span>`],
    ['coins / hour', nf(Math.round(rph * cpr))],
    ['eggs / hour', eggs.toFixed(1)],
    ['eggs lost / hour', `<span class="warn">${(idealEggs - eggs).toFixed(1)}</span>`],
    ['eggs lost this session', `<span class="warn">${nf(Math.round(lostEggs))}</span>`],
    ['= share of a 1-in-2M', pctf(lostEggs / 2000000 * 100)],
  ]);
}
subLoaders.yield = computeYield;
$('#coinsPerRun').oninput = computeYield;
$('#calcGo').onclick = e => act(e.currentTarget, async () => {
  const r = await api(`/api/odds/cost?egg=${encodeURIComponent($('#calcEgg').value)}&pet=${encodeURIComponent($('#calcPet').value)}&luck=${+$('#luck').value || 1}`);
  if (r.error) return r;
  kv('#calcBox', [
    ['chance', pctf(r.effective_pct)], ['1 in', nf(r.one_in)],
    ['expected eggs', nf(r.expected_eggs)], ['expected cost', nf(r.expected_cost)],
    ['eggs for 90%', nf(r.eggs_for_confidence)], ['cost for 90%', nf(r.cost_for_confidence)],
    ['FFlag', r.fflag ? `<span class="tag flag">${esc(r.fflag)}</span>` : '<span class="dim">no</span>'],
  ]);
  if (r.warning) toast('FFlag pet — config odds may not be live', 'err');
  return r;
}, 'calculated');


/* ---------------- event: points ---------------- */
function loadPoints() {
  const st = (last && last.stats) || {}, c = st.counts || {};
  kv('#pointsBox', [
    ['prize rooms reached', `<span class="good">${st.prize_rooms || 0}</span>`],
    ['per run', (st.prize_rate_pct || 0) + '%'],
    ['prize rooms left', c.prize_leave || 0],
    ['luck machine seen', c.machine_tier || 0],
    ['eternal restarts', c.eternal_restart || 0],
    ['runs this session', st.runs || 0],
  ]);
  kv('#pointsRoutes', [
    ['authorised API', 'profile Goals + Statistics — exact totals, 48 pulls/day'],
    ['vision plane', 'read the HUD directly — live, but needs 7.1 capture + matching'],
  ]);
  api('/api/oauth').then(o => {
    $('#goalsBox').innerHTML = o.authorised
      ? '<div class="empty">authorised — goals wiring lands with the gain tracker (P4)</div>'
      : `<div class="empty">Fiesta Gift · HUGE Pet ×2 · TITANIC · GARG point totals live in
         <code>profile.Goals</code> and <code>profile.Statistics</code>.<br>
         They need the OAuth app registered first (9.5) — see the Account tab.</div>`;
  });
}
subLoaders.points = loadPoints;

/* ---------------- event: inference ---------------- */
function loadInfer() {
  busyTable('#inferRows', 5);
  return api('/api/infer').then(renderInfer);
}
function renderInfer(r) {
  const tb = $('#inferRows'); tb.innerHTML = '';
  const rows = (r && r.rows) || [];
  if (!rows.length) { busyTable('#inferRows', 5, 'no pulls logged yet'); return r; }
  rows.forEach(x => {
    const cls = x.verdict.includes('HIGHER') ? 'good' : x.verdict.includes('LOWER') ? 'bad' : 'dim';
    tb.appendChild(el('tr', null,
      `<td>${esc(x.pet)}</td><td class="num dim">${x.hits}/${x.pulls}</td>
       <td class="num"><b>${pctf(x.posterior_pct)}</b></td><td class="num dim">${pctf(x.stated_pct)}</td>
       <td class="${cls}">${esc(x.verdict)}</td>`));
  });
  return r;
}
subLoaders.pulls = loadInfer;
$('#addPull').onclick = e => act(e.currentTarget, async () => {
  if (!$('#pullEgg').value || !$('#pullPet').value) return { error: 'pick an egg and a pet first' };
  const r = await api('/api/pulls', {
    egg: $('#pullEgg').value, pet: $('#pullPet').value, count: +$('#pullN').value || 1
  });
  renderInfer(r);
  return r;
}, 'pull logged');

/* The maze tier: OCR readings in, a date out. Everything on this card is
   hedged on purpose — a forecast from four readings is arithmetic, not a
   prediction, and the server says which of the two rates it used. */
const hoursText = h => h == null ? '–'
  : h < 1 ? `${Math.round(h * 60)} min`
  : h < 48 ? `${h.toFixed(1)} h`
  : `${(h / 24).toFixed(1)} days`;

async function loadTier() {
  const target = parseAmount($('#tierTarget').value) || 400000;
  const t = await api(`/api/maze/tier?target=${target}`);
  kvRows('#tierBox', [
    ['tier now', t.tier == null ? '<span class="dim">no reading yet</span>' : `<b>${nf(t.tier)}</b>`],
    ['target', nf(t.target)],
    ['to go', t.remaining == null ? '–' : nf(Math.round(t.remaining))],
    ['per tier step', t.step_size ? `${nf(Math.round(t.step_size))} every ${hoursText((t.seconds_per_step || 0) / 3600)}` : '<span class="dim">–</span>'],
    ['per hour of play', t.per_hour ? nf(Math.round(t.per_hour)) : '<span class="dim">not measured yet</span>'],
    ['per maze run', t.per_run ? nf(Math.round(t.per_run)) : '<span class="dim">–</span>'],
    ['time to target', t.hours == null ? '<span class="dim">–</span>' : `<b>${hoursText(t.hours)}</b> of play`],
    ['that lands', t.eta ? stamp(t.eta) : '<span class="dim">–</span>'],
    ['from', `${nf(t.samples || 0)} reading(s)`
      + (t.keeper_adjusted ? `, ${nf(t.keeper_adjusted)} interval(s) dropped as keeper-adjusted` : '')],
    ['note', `<span class="dim">${esc(t.note || '')}</span>`],
  ]);
}
$('#tierGo').onclick = e => act(e.currentTarget, loadTier);

loaders.event = () => {
  const active = $('.subs .sub.active');
  const key = active ? active.dataset.sub : 'runs';
  if (subLoaders[key]) subLoaders[key]();
};

/* ---------------- loadout ---------------- */
function loadLoadout() {
  busyTable('#enchRows', 7); busyTable('#potRows', 6);
  $('#advice').innerHTML = '<div class="loading">loading</div>';
  return api('/api/loadout?mastery=' + (+$('#masteryLvl').value || 0)).then(r => {
    const a = r.advice || {};
    $('#advice').innerHTML =
      `<div class="row"><span class="dim">second copy is waste (threshold = power):</span>
         ${(a.second_copy_wasted || []).map(x => `<span class="tag flag">${esc(x.short)} · ${nf(x.power)}</span>`).join(' ')}</div>
       <div class="row"><span class="dim">one maxed copy is already past the cap:</span>
         ${(a.single_copy_past_cap || []).map(x => `<span class="tag insane">${esc(x.short)} ${nf(x.power)}/${nf(x.threshold)}</span>`).join(' ')}</div>
       <p class="note">${esc(a.caveat || '')}</p>`;
    const tb = $('#enchRows'); tb.innerHTML = '';
    (r.enchants || []).filter(e => e.damage_relevant).forEach(e => tb.appendChild(el('tr', null,
      `<td>${thumb(e.icon)}</td><td><b>${esc(e.short)}</b></td><td class="num dim">${e.tiers}</td>
       <td class="dim">${(e.ladder || []).join(' · ')}</td><td class="num">${e.max_power}</td>
       <td class="num">${Math.round(e.threshold * 10) / 10}</td>
       <td class="num ${e.second_copy_wasted ? 'bad' : e.self_capped ? 'warn' : 'good'}">${e.copies_before_cap ?? '–'}</td>`)));
    const p = r.potions || {};
    $('#potNote').textContent = `×${p.duration_multiplier} duration` + (p.magic_potion ? ' · tier-shift' : '');
    const pb = $('#potRows'); pb.innerHTML = '';
    (p.potions || []).forEach(pot => pot.tiers.forEach((t, i) => pb.appendChild(el('tr', null,
      `<td>${thumb(pot.icon)}</td><td>${esc(t.display)}</td>
       <td class="num">${t.effective_power}${t.tier_shifted ? ' <span class="tag flag">shift</span>' : ''}</td>
       <td class="num dim">${t.base_time_s}s</td><td class="num cyan"><b>${t.effective_time_s}s</b></td>`))));
    /* An icon row reads faster than a name in a list, and every one of these
       resolves through the index -- including Buffs, which ship no art of their
       own and borrow it from the item that grants them. */
    iconRows('#charmRows', (r.charms || []).map(c => ({
      icon: c.icon, name: c.short, value: (c.ladder || []).map(nf).join(' / ') })));
    iconRows('#boostRows', (r.boosts || []).map(b => ({
      icon: b.icon, name: b.display, value: b.max_pct == null ? '–' : b.max_pct + '%' })));
    iconRows('#buffRows', (r.buffs || []).map(b => ({
      icon: b.icon, name: b.display, value: dur(b.length_s) })));
    return r;
  });
}

function iconRows(sel, rows, max = 40) {
  const n = $(sel);
  if (!n) return;
  if (!rows.length) { n.innerHTML = '<div class="empty">nothing published</div>'; return; }
  n.innerHTML = rows.slice(0, max).map(r => `<div class="d ir">
    ${thumb(r.icon)}<span title="${esc(r.name)}">${esc(r.name)}</span><b>${esc(r.value)}</b></div>`).join('');
}
loaders.loadout = loadLoadout;
$('#loadLoadout').onclick = e => act(e.currentTarget, loadLoadout, 'loadout updated');

/* ---------------- recorder ---------------- */
function loadMarks() {
  busyTable('#markRows', 4);
  api('/api/marks').then(r => {
    const tb = $('#markRows'); tb.innerHTML = '';
    if (!(r.marks || []).length) return busyTable('#markRows', 4, 'nothing marked yet');
    r.marks.forEach(m => tb.appendChild(el('tr', null,
      `<td class="dim">${stamp(m.created)}</td><td>${esc(m.note || '')}</td>
       <td class="num">${nf(m.lines)}</td><td class="dim">${esc((m.path || '').split(/[\\/]/).pop())}</td>`)));
  });
  api('/api/quota').then(r => {
    const q = r.state || {};
    kv('#quotaBox', [
      ['tier', q.tier], ['used today', `${q.used} / ${q.per_day}`],
      ['remaining', `<span class="${q.remaining < 10 ? 'bad' : 'good'}">${q.remaining}</span>`],
      ['min interval', q.min_interval_min + ' min'],
      ['ready', q.ready ? '<span class="good">yes</span>' : '<span class="warn">cooling down</span>'],
    ]);
    const bar = $('#quotaBar');
    bar.style.width = (q.pct || 0) + '%';
    bar.className = q.pct > 80 ? 'bad' : q.pct > 50 ? 'warn' : '';
  });
}
loaders.recorder = loadMarks;
$('#capStart').onclick = e => act(e.currentTarget, () => api('/api/capture/start', {}), 'capturing — press Stop to save');
$('#capStop').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/capture/stop', { note: $('#markNote').value }); loadMarks(); return r;
}, r => `capture saved · ${nf(r.lines)} lines`);

/* ---------------- shapes ---------------- */
function loadShapes() {
  busyTable('#shapeRows', 4);
  return api('/api/shapes?q=' + encodeURIComponent($('#shapeQ').value || '')).then(r => {
    $('#shapeNote').innerHTML = `${nf(r.shapes)} shapes · ${nf(r.lines)} lines · baseline covers ${r.baseline_coverage_pct}%`;
    const tb = $('#shapeRows'); tb.innerHTML = '';
    if (!(r.rows || []).length) return busyTable('#shapeRows', 4, 'no matching shapes');
    r.rows.forEach(s => {
      const tr = el('tr', null,
        `<td class="num ${s.baseline ? 'dim' : ''}">${nf(s.count)}</td>
         <td title="${esc(s.sample || '')}">${esc(s.shape.slice(0, 96))}${s.baseline ? ' <span class="tag base">base</span>' : ''}</td>
         <td><input type="text" value="${esc(s.label || '')}" placeholder="label" style="width:110px"></td>
         <td><button>save</button></td>`);
      const inp = tr.querySelector('input'), btn = tr.querySelector('button');
      btn.onclick = () => act(btn, () => api('/api/shapes/label', { shape: s.shape, label: inp.value }),
        'label saved').then(() => btn.classList.add('ok'));
      inp.onkeydown = ev => { if (ev.key === 'Enter') btn.click(); };
      tb.appendChild(tr);
    });
    return r;
  });
}
loaders.shapes = loadShapes;
$('#shapeGo').onclick = e => act(e.currentTarget, loadShapes, r => `${nf((r.rows || []).length)} shown`);
$('#shapeQ').onkeydown = e => { if (e.key === 'Enter') $('#shapeGo').click(); };
$('#baseTop').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/shapes/baseline', { top_n: 20 }); await loadShapes(); return r;
}, r => `${r.marked} shapes marked as baseline`);
$('#baseClear').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/shapes/baseline', { clear: true }); await loadShapes(); return r;
}, 'baseline cleared');

/* ---------------- watch ---------------- */
function loadWatch() {
  busyTable('#changeRows', 5);
  api('/api/watcher').then(r => {
    const s = r.status || {};
    kv('#watchBox', [
      ['last scan', s.last_scan ? stamp(s.last_scan) : 'never'],
      ['tracked items', nf(s.tracked)], ['changes seen', nf(s.changes)],
      ['collections watched', (s.watched || []).length],
      ['cached', (r.cache || []).length + ' collections'],
    ]);
    const tb = $('#changeRows'); tb.innerHTML = '';
    if (!(r.changes || []).length) return busyTable('#changeRows', 5, 'no changes since the seed scan');
    r.changes.forEach(c => tb.appendChild(el('tr', null,
      `<td class="dim">${stamp(c.detected)}</td><td>${esc(c.collection)}</td><td>${esc(c.name)}</td>
       <td class="${c.kind === 'changed' ? 'warn' : c.kind === 'error' ? 'bad' : 'good'}">${esc(c.kind)}</td>
       <td class="dim">${esc(c.old_hash || '–')} → ${esc(c.new_hash || '–')}</td>`)));
  });
  api('/api/archive').then(a => kv('#archBox', [
    ['archived files', a.archived_files],
    ['size', (a.archived_bytes / 1048576).toFixed(1) + ' MB'],
    ['live logs', a.live_logs],
    ['last run', a.last_run ? stamp(a.last_run) : 'never'],
  ]));
}
loaders.watch = loadWatch;
$('#scanNow').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/watcher/scan', {}); loadWatch(); return r;
}, r => `${(r.changes || []).length} change(s) across ${nf(r.tracked)} items`);
$('#archRun').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/archive/run', {}); loadWatch(); return r;
}, r => `${(r.copied || []).length} archived, ${r.skipped} skipped`);

/* ---------------- data ---------------- */
const SET_FIELDS = [
  ['hang_threshold_s', 'number'], ['stuck_room2_threshold', 'number'], ['floor_s', 'number'],
  ['ring_minutes', 'number'], ['config_watch_hours', 'number'], ['quota_tier', 'text'],
  ['discord_webhook', 'text'], ['discord_digest_minutes', 'number'],
  ['oauth_client_id', 'text'], ['oauth_client_secret', 'text'], ['oauth_redirect', 'text'],
  ['archive_enabled', 'bool'], ['redact_exports', 'bool'], ['watchdog_actions', 'bool'],
];
function loadData() {
  api('/api/settings').then(r => {
    const box = $('#setBox'); box.innerHTML = '';
    SET_FIELDS.forEach(([k, t]) => {
      const v = r.settings[k];
      box.appendChild(el('div', 'row', t === 'bool'
        ? `<label><input type="checkbox" data-k="${k}" ${v ? 'checked' : ''}> ${k.replace(/_/g, ' ')}</label>`
        : `<label style="width:160px">${k.replace(/_/g, ' ')}</label>
           <input class="wide" type="${t}" data-k="${k}" value="${esc(v)}">`));
    });
  });
  api('/api/oauth').then(o => {
    kv('#authBox', [
      ['app registered', o.registered ? '<span class="good">yes</span>' : '<span class="warn">no</span>'],
      ['authorised', o.authorised ? '<span class="good">yes</span>' : '<span class="dim">no</span>'],
      ['days left', o.days_left ?? '–'],
      ['quota today', `${(o.quota || {}).used}/${(o.quota || {}).per_day}`],
    ]);
    $('#authNote').innerHTML = o.registered
      ? esc(o.renewal || 'tokens last 30 days; there is no refresh endpoint')
      : 'Register at <code>db.biggames.io/settings/developer-apps</code> with inventory, profile and itemIndex read scopes, then paste the id and secret into settings (9.5).';
  });
  busyTable('#logRows', 4);
  api('/api/logs').then(r => {
    const tb = $('#logRows'); tb.innerHTML = '';
    (r.logs || []).forEach(l => {
      const tr = el('tr', null,
        `<td class="dim">${esc(l.version)}</td><td>${stamp(l.started)}</td>
         <td class="num dim">${(l.size / 1024).toFixed(0)} kB</td><td><button>ingest</button></td>`);
      const b = tr.querySelector('button');
      b.onclick = () => act(b, () => api('/api/ingest', { path: l.path }),
        x => `${(x.stats || {}).runs} runs ingested`);
      tb.appendChild(tr);
    });
  });
}
loaders.data = loadData;
$('#saveSet').onclick = e => act(e.currentTarget, () => {
  const patch = {};
  $$('#setBox [data-k]').forEach(i => {
    patch[i.dataset.k] = i.type === 'checkbox' ? i.checked : (i.type === 'number' ? +i.value : i.value);
  });
  return api('/api/settings', patch);
}, 'settings saved');
$('#authStart').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/oauth/start', {});
  if (r.needs_registration) {
    // The old button claimed success and did nothing. Say what is missing.
    $('#authNote').innerHTML = `<span class="bad">${esc(r.error)}</span>`;
    const f = $('#setBox [data-k="oauth_client_id"]');
    if (f) { f.focus(); f.style.borderColor = 'var(--pink)'; }
    return r;
  }
  if (!r.error) pollAuth();
  return r;
}, 'browser opened — approve there, then come back');

function pollAuth(tries = 0) {
  api('/api/oauth/progress').then(p => {
    if (p.running && tries < 60) return setTimeout(() => pollAuth(tries + 1), 5000);
    const res = p.result || {};
    if (res.ok) { toast('authorised — token stored'); loadData(); }
    else if (res.error) { toast(res.error, 'err'); $('#authNote').innerHTML = `<span class="bad">${esc(res.error)}</span>`; }
  });
}
$('#authForget').onclick = e => act(e.currentTarget, async () => {
  const r = await api('/api/oauth/forget', {}); loadData(); return r;
}, 'token forgotten');

/* ---------------- keyboard ---------------- */
/* Read the order off the rail rather than repeating it: a hand-kept copy of
   the pane list silently drifts the moment a section is added. Keys 1-9 map to
   the first nine icons, top to bottom, which is the order on screen. */
const PANES = $$('.railbtn').map(b => b.dataset.pane);
document.addEventListener('keydown', e => {
  if (/input|select|textarea/i.test(e.target.tagName)) return;
  if (e.key === 'Escape') closeDrawer();
  if (e.ctrlKey || e.altKey || e.metaKey) return;
  const i = +e.key;
  if (i >= 1 && i <= Math.min(9, PANES.length)) show(PANES[i - 1]);
  if (e.key === 'm') doMark($('#markBtn'));
  if (e.key === 'r') $('#refreshBtn').click();
});

show('live');

/* ---------------- market & wallet (economy plane) ---------------- */
const money = n => n == null ? '–' : (
  Math.abs(n) >= 1e12 ? (n / 1e12).toFixed(2) + 'T' :
  Math.abs(n) >= 1e9 ? (n / 1e9).toFixed(2) + 'B' :
  Math.abs(n) >= 1e6 ? (n / 1e6).toFixed(2) + 'M' :
  Math.abs(n) >= 1e3 ? (n / 1e3).toFixed(1) + 'k' : String(Math.round(n)));

const kvRows = (box, pairs) => {
  const b = $(box); if (!b) return;
  b.innerHTML = pairs.map(([k, v, cls]) =>
    `<div><span>${esc(k)}</span><b class="${cls || ''}">${v}</b></div>`).join('');
};

async function loadMarket() {
  busyTable('#mispriceRows', 7); busyTable('#luckRows', 6);
  busyTable('#affordRows', 8); busyTable('#scarceRows', 5);

  api('/api/wallet').then(w => {
    const cur = w.currency || {};
    const rows = Object.entries(cur).slice(0, 12).map(([k, v]) => {
      // a saturated counter is a standing loss: every further unit is discarded
      const capped = /^9{12,}$/.test(String(Math.round(v)));
      return [k, money(v) + (capped ? ' <span class="bad">at cap</span>' : ''), capped ? 'bad' : ''];
    });
    rows.push(['fetched', w.fetched_at ? stamp(w.fetched_at) : '–']);
    kvRows('#walletBox', rows);
  });

  api('/api/public').then(p => {
    if (p.error) return kvRows('#publicBox', [['status', esc(p.error)]]);
    const pv = p.public || {};
    kvRows('#publicBox', [
      ['account', esc(p.username || p.slug || '–')],
      ...Object.entries(pv).map(([k, on]) =>
        [k, on ? '<span class="ok">on</span>' : '<span class="dim">off</span>']),
    ]);
    $('#mktNote').textContent = (p.missing && p.missing.length)
      ? `${p.missing.length} public view(s) still off — each one is a feature not running`
      : 'all public views enabled';
  });

  Promise.all([api('/api/market'), api('/api/tape')]).then(([m, t]) => {
    kvRows('#planeBox', [
      ['price snapshots', nf(m.snapshots)],
      ['assets tracked', nf(m.assets)],
      ['tape fills', nf(t.fills)],
      ['assets on tape', nf(t.assets)],
      ['players crawled', nf(t.crawled)],
      ['last snapshot', m.last_snapshot ? stamp(m.last_snapshot) : '–'],
    ]);
  });

  api('/api/tape/mispriced?min_fills=3').then(r => {
    const rows = r.rows || [];
    if (!rows.length) return busyTable('#mispriceRows', 7, 'no fills yet — run a tape sweep');
    $('#mispriceRows').innerHTML = rows.map(x => {
      const cls = x.premium > 1 ? 'ok' : 'bad';
      return `<tr><td>${esc(x.label)}</td><td>${nf(x.fills)}</td>
        <td class="r">${money(x.vwap)}</td><td class="r">${money(x.rap)}</td>
        <td class="r ${cls}">${x.premium.toFixed(2)}×</td>
        <td class="r dim">${money(x.lo)}</td><td class="r dim">${money(x.hi)}</td></tr>`;
    }).join('');
  });

  api('/api/audit/luck').then(r => {
    if (!r.ready) return busyTable('#luckRows', 6, r.note || 'needs the profile view');
    const rows = (r.eggs || []).filter(e => e.confident);
    if (!rows.length) return busyTable('#luckRows', 6, 'no egg has enough rare hits to fit yet');
    $('#luckRows').innerHTML = rows.map(e =>
      `<tr><td>${esc(e.egg)}</td><td class="r">${nf(e.trials)}</td>
       <td class="r">${nf(e.observed)}</td><td class="r">${e.expected.toFixed(2)}</td>
       <td class="r ok">${e.luck.toFixed(1)}×</td>
       <td class="dim">${e.lo ? e.lo.toFixed(1) + '–' + e.hi.toFixed(1) + '×' : '–'}</td></tr>`).join('');
  });

  api('/api/audit/affordable?luck=17').then(r => {
    const rows = (r.eggs || []).filter(e => e.opens_affordable > 0).slice(0, 18);
    if (!rows.length) return busyTable('#affordRows', 8, 'no egg is affordable from current balances');
    $('#affordRows').innerHTML = rows.map(e =>
      `<tr><td>${esc(e.egg)}</td><td class="r">${nf(e.price)}</td><td>${esc(e.currency)}</td>
       <td class="r">${money(e.opens_affordable)}</td><td>${esc(e.top_pet || '–')}</td>
       <td class="r">${e.top_one_in ? nf(Math.round(e.top_one_in)) : '–'}</td>
       <td class="r">${money(e.top_expected_cost)}</td>
       <td class="r ${e.covered >= 1 ? 'ok' : 'bad'}">${e.covered ? money(e.covered) + '×' : '–'}</td></tr>`).join('');
  });

  api('/api/market/scarcity?limit=20&min_rap=10000000').then(r => {
    const rows = r.rows || [];
    if (!rows.length) return busyTable('#scarceRows', 5, 'no snapshot yet');
    $('#scarceRows').innerHTML = rows.map(x => {
      const v = [x.name, x.pt === 1 ? 'golden' : x.pt === 2 ? 'rainbow' : '', x.sh ? 'shiny' : '']
        .filter(Boolean).join(' ');
      return `<tr><td>${esc(v)}</td><td class="dim">${esc(x.category)}</td>
        <td class="r">${money(x.rap)}</td><td class="r">${nf(x.supply)}</td>
        <td class="r">${money(x.rap_per_exist)}</td></tr>`;
    }).join('');
  });
}
loaders.market = loadMarket;

$('#mktSnap').onclick = e => act(e.currentTarget, () => api('/api/market/snapshot', {}),
  r => `snapshot stored — ${nf(r.assets)} assets, ${nf(r.snapshots)} in history`).then(loadMarket);
$('#mktSweep').onclick = e => act(e.currentTarget, () => api('/api/tape/sweep', { pages: 1, page_size: 60, budget_s: 90 }),
  r => `swept ${nf(r.visited)} players — ${nf(r.rows_added)} new fills`).then(loadMarket);
$('#mktWatch').onclick = e => act(e.currentTarget, () => api('/api/econwatch/tick', { force: true }),
  r => `watcher ran ${(r.ran || []).join(', ')} — ${(r.alerts || []).length} alert(s)`).then(loadMarket);

/* ---------------- automation ---------------- */
let WATCHLIST = JSON.parse(localStorage.getItem('ps99.watchlist') || '[]');
const saveWatchlist = () => localStorage.setItem('ps99.watchlist', JSON.stringify(WATCHLIST));

function renderWatchlist(fair) {
  const tb = $('#wlRows');
  if (!WATCHLIST.length) return busyTable('#wlRows', 5, 'nothing on the watchlist - the sniper will not arm');
  tb.innerHTML = WATCHLIST.map((w, i) => {
    const f = (fair || {})[w.item] || {};
    return `<tr><td>${esc(w.item)}</td>
      <td class="r">${w.max_price ? money(w.max_price) : '<span class="dim">discount</span>'}</td>
      <td class="r">${f.vwap ? money(f.vwap) : '-'}</td>
      <td class="r">${f.rap ? money(f.rap) : '-'}</td>
      <td class="r"><button data-wl="${i}" class="fl">remove</button></td></tr>`;
  }).join('');
  tb.querySelectorAll('[data-wl]').forEach(b => b.onclick = () => {
    WATCHLIST.splice(+b.dataset.wl, 1); saveWatchlist(); loadAuto(); toast('removed');
  });
}

/* "325k" is how people say it and how the panel prints it, so accept both that
   and 325000. Mirrors screen.parse_amount on the Python side. */
function parseAmount(t) {
  const s = String(t || '').trim().replace(/[, ]/g, '');
  const m = /^([\d.]+)([kmbt])?$/i.exec(s);
  if (!m) return null;
  const mult = { k: 1e3, m: 1e6, b: 1e9, t: 1e12 }[(m[2] || '').toLowerCase()] || 1;
  const n = parseFloat(m[1]);
  return Number.isFinite(n) ? n * mult : null;
}

function collectOpts() {
  const mins = +$('#optMins').value || 60;
  const spend = +$('#optSpend').value || 0;
  const level = parseAmount($('#optMazeTier').value);
  return {
    dry_run: $('#optDry').checked,
    max_seconds: mins * 60,
    max_passes: +$('#optPasses').value || 0,
    dwell_s: +$('#optDwell').value || 300,
    max_spend: spend > 0 ? spend : null,
    watchlist: WATCHLIST,
    maze_target_tier: level,
    maze_raise: $('#optMazeRaise').checked,
  };
}

async function loadAuto() {
  busyTable('#routineRows', 4); busyTable('#autoSteps', 4); busyTable('#autoHistory', 6);

  const a = await api('/api/automation');
  const r = a.runner || {};
  const sess = r.session || {};
  const hidst = r.hid || {};
  const mode = !r.running ? ['idle', 'idle'] : (sess.dry_run ? ['dry', 'dry run'] : ['live', 'live - sending input']);
  kvRows('#autoState', [
    ['state', `<span class="mode ${mode[0]}">${mode[1]}</span>`],
    ['routine', esc(r.routine || '-')],
    ['input events', `${nf(sess.events)} / ${nf(sess.max_events)}`],
    ['time left', r.running ? nf(sess.seconds_left) + 's' : '-'],
    ['hops this run', nf((r.progress || {}).hops)],
    ['maze tier', (r.progress || {}).tier == null ? '<span class="dim">–</span>'
      : `${nf(r.progress.tier)}${r.progress.presses ? ` <span class="dim">(${nf(r.progress.presses)} press(es))</span>` : ''}`],
    ['spent', money((r.progress || {}).spent || 0)],
    ['budget left', (r.progress || {}).budget_left == null ? 'uncapped' : money(r.progress.budget_left)],
    ['Roblox foreground', hidst.roblox_foreground ? '<span class="ok">yes</span>' : '<span class="bad">no</span>'],
    ['kill switch', hidst.kill ? '<span class="bad">latched</span>' : '<span class="dim">clear</span>'],
    ['error', r.error ? `<span class="bad">${esc(r.error)}</span>` : '<span class="dim">none</span>'],
  ]);
  $('#autoNote').textContent = r.running
    ? `running ${r.routine} - Scroll Lock stops everything`
    : 'idle';

  const sel = $('#optRoutine');
  const keep = sel.value;
  sel.innerHTML = (a.routines || []).map(x =>
    `<option value="${esc(x.name)}">${esc(x.name)}${x.ready ? '' : ' (not ready)'}</option>`).join('');
  if (keep) sel.value = keep;
  $('#routineRows').innerHTML = (a.routines || []).map(x =>
    `<tr><td><b>${esc(x.name)}</b></td>
      <td>${x.ready ? '<span class="ok">ready</span>' : '<span class="bad">blocked</span>'}
        ${(x.blockers || []).map(b => `<div class="dim" style="font-size:12px">- ${esc(b)}</div>`).join('')}</td>
      <td class="dim wrap" style="font-size:12px">${(x.steps || []).join(' → ')}</td>
      <td class="dim grow">${esc(x.describe)}</td></tr>`).join('');

  const v = a.vision || {};
  kvRows('#visionBox', [
    ['can read numbers', v.can_read_prices ? '<span class="ok">yes</span>'
      : `<span class="bad">no — ${(v.missing_glyphs || []).length ? 'missing ' + esc((v.missing_glyphs || []).join(', ')) : 'teach digits'}</span>`],
    ['templates', (v.templates || []).length ? esc((v.templates || []).join(', ')) : '<span class="dim">none</span>'],
    ['glyphs taught', nf((v.glyphs || []).length)],
    ['regions', nf(Object.keys(v.regions || {}).length)],
    ['window', v.window ? v.window.join(', ') : '<span class="dim">Roblox not found</span>'],
  ]);

  const steps = r.steps || [];
  if (!steps.length) busyTable('#autoSteps', 4, 'no steps yet');
  else $('#autoSteps').innerHTML = steps.slice().reverse().map(x =>
    `<tr><td class="dim">${clock(x.ts)}</td><td>${esc(x.step)}</td>
      <td class="st ${esc(x.state)}">${esc(x.state)}</td><td>${esc(x.detail)}</td></tr>`).join('');

  api('/api/automation/history?limit=15').then(h => {
    const rows = h.runs || [];
    if (!rows.length) return busyTable('#autoHistory', 6, 'no runs yet');
    $('#autoHistory').innerHTML = rows.map(x =>
      `<tr><td class="dim">${stamp(x.started)}</td><td>${esc(x.routine)}</td>
        <td><span class="mode ${x.dry_run ? 'dry' : 'live'}">${x.dry_run ? 'dry' : 'live'}</span></td>
        <td class="st ${esc(x.outcome)}">${esc(x.outcome)}</td>
        <td class="r">${money(x.spent || 0)}</td>
        <td>${esc(x.acquired || '-')}</td></tr>`).join('');
  });

  api('/api/tape/prices?min_fills=1&limit=800').then(t => {
    const fair = {}; (t.rows || []).forEach(x => { fair[x.name] = x; });
    renderWatchlist(fair);
  }).catch(() => renderWatchlist({}));
}
loaders.auto = loadAuto;

$('#wlAdd').onclick = () => {
  const item = $('#wlItem').value.trim();
  if (!item) return toast('type an item name first', 'err');
  const max = +$('#wlMax').value || null;
  WATCHLIST.push({ item, max_price: max });
  saveWatchlist(); $('#wlItem').value = ''; $('#wlMax').value = '';
  toast(`watching ${item}`); loadAuto();
};

$('#autoStart').onclick = e => act(e.currentTarget,
  () => api('/api/automation/start', { routine: $('#optRoutine').value, opts: collectOpts() }),
  r => r.error ? r.error : `started ${r.started}${r.dry_run ? ' (dry run)' : ' - LIVE'}`
).then(r => {
  if (r && r.blockers) r.blockers.forEach(b => toast(b, 'err'));
  loadAuto();
});
$('#autoStop').onclick = e => act(e.currentTarget, () => api('/api/automation/stop', {}),
  'stop requested').then(loadAuto);
$('#autoKill').onclick = e => act(e.currentTarget, () => api('/api/hid/kill', {}),
  'kill switch latched').then(loadAuto);
$('#autoRehearse').onclick = e => act(e.currentTarget, () => api('/api/automation/rehearse', {}),
  r => `rehearsed ${(r.results || []).length} scenario(s)`).then(r => {
    const rows = (r && r.results) || [];
    if (!rows.length) return busyTable('#rehearseRows', 5, 'no results');
    $('#rehearseRows').innerHTML = rows.map(x => {
      /* Each scenario judges itself, because the pass criteria differ per
         routine: the buy path is judged on whether it spent, the maze keeper on
         where it left the level. One caller-side rule cannot say both. */
      const did = x.tier != null
        ? `left it at <b>${nf(x.tier)}</b> after ${nf(x.presses)} press(es)`
        : ((x.bought || []).map(b => esc(b.name) + ' @ ' + money(b.price)).join(', ') || '-');
      return `<tr><td>${esc(x.scenario)}</td><td class="st ${esc(x.outcome)}">${esc(x.outcome)}</td>
        <td class="r">${money(x.spent || 0)}</td>
        <td>${did}</td>
        <td class="${x.ok ? 'ok' : 'bad'}">${x.ok ? 'correct' : 'UNEXPECTED'}
          <div class="dim" style="font-size:12px">${esc(x.expected || '')}</div></td></tr>`;
    }).join('');
  });

/* ==================================================================
   ITEM INDEX -- every published collection, with the art BIG Games ships.

   Two things keep 5,400 items civil in a browser:
     - the server pages the list, so a shelf change ships 120 rows not 3,000;
     - every tile is `loading="lazy"`, so only visible art is ever fetched,
       and /img/<id> answers immutable so a repaint costs nothing.
   ================================================================== */
const IX = {
  q: '', coll: 'Pets', rarity: '', sort: 'name',
  offset: 0, limit: 120, total: 0, facets: null,
};

const rcls = rn => 'r' + (rn == null ? 0 : rn);
const imgUrl = id => '/img/' + id;

/* Art is optional: plenty of configs ship none, and an empty frame carrying
   the item initial reads better than a broken-image icon. */
function artHTML(icon, name) {
  if (!icon) return `<div class="art noart">${esc((name || '?').trim()[0] || '?')}</div>`;
  return `<div class="art"><img loading="lazy" decoding="async" src="${imgUrl(icon)}" alt=""></div>`;
}

function ixTile(r) {
  const sub = r.tiers ? `${r.tiers} tier${r.tiers > 1 ? 's' : ''}`
            : (r.rarity && r.rarity !== r.coll ? r.rarity
            : (r.cat && r.cat !== r.coll ? r.cat : ''));
  return `<div class="ixt ${rcls(r.rn)}" data-key="${esc(r.key)}" title="${esc(r.desc || r.name)}">
    <span class="rr"></span>
    ${artHTML(r.icon, r.name)}
    <div class="nm">${esc(r.name)}</div>
    <div class="sub">${esc(sub)}</div>
  </div>`;
}

function ixShelfHTML() {
  const counts = {};
  (IX.facets.collections || []).forEach(c => { counts[c.name] = c.count; });
  const shelves = [{ name: 'Everything', colls: null }].concat(IX.facets.groups || []);
  return shelves.map(g => {
    const key = g.colls ? g.colls.join(',') : '*';
    const n = g.colls ? g.colls.reduce((a, c) => a + (counts[c] || 0), 0)
                      : Object.values(counts).reduce((a, b) => a + b, 0);
    return `<div class="shelf ${IX.coll === key ? 'active' : ''}" data-coll="${esc(key)}">${esc(g.name)}<b>${nf(n)}</b></div>`;
  }).join('');
}

function ixBindShelf() {
  $$('#ixShelf .shelf').forEach(b => {
    b.onclick = () => {
      IX.coll = b.dataset.coll;
      $$('#ixShelf .shelf').forEach(x => x.classList.toggle('active', x === b));
      ixLoad(false);
    };
  });
}

async function ixLoad(append) {
  if (!IX.facets) {
    IX.facets = await api('/api/index/facets');
    $('#ixShelf').innerHTML = ixShelfHTML();
    ixBindShelf();
    $('#ixRarity').innerHTML = '<option value="">any rarity</option>' +
      (IX.facets.rarities || []).map(r =>
        `<option value="${esc(r.name)}">${esc(r.name)} (${nf(r.count)})</option>`).join('');
  }
  if (!append) { IX.offset = 0; $('#ixGrid').innerHTML = '<div class="empty">loading</div>'; }

  const p = new URLSearchParams({
    q: IX.q, coll: IX.coll, rarity: IX.rarity, sort: IX.sort,
    limit: IX.limit, offset: IX.offset,
  });
  const r = await api('/api/index?' + p);
  IX.total = r.total || 0;
  const html = (r.rows || []).map(ixTile).join('');
  if (append) $('#ixGrid').insertAdjacentHTML('beforeend', html);
  else $('#ixGrid').innerHTML = html || '<div class="empty">nothing matches</div>';

  const shown = Math.min(IX.offset + IX.limit, IX.total);
  $('#ixCount').textContent = IX.total ? `${nf(shown)} of ${nf(IX.total)}` : '';
  $('#ixMore').style.display = shown < IX.total ? '' : 'none';
  $$('#ixGrid .ixt').forEach(t => { t.onclick = () => ixOpen(t.dataset.key, t); });
}

$('#ixMore').onclick = () => { IX.offset += IX.limit; ixLoad(true); };
$('#ixSort').onchange = e => { IX.sort = e.target.value; ixLoad(false); };
$('#ixRarity').onchange = e => { IX.rarity = e.target.value; ixLoad(false); };

/* Debounced: typing "huge" should search once, not four times. */
let ixTimer = null;
$('#ixq').oninput = e => {
  clearTimeout(ixTimer);
  const v = e.target.value;
  ixTimer = setTimeout(() => { IX.q = v; ixLoad(false); }, 220);
};

$('#ixWarm').onclick = e => act(e.currentTarget,
  () => api('/api/index/warm', { coll: IX.coll.includes(',') ? null : IX.coll, budget_s: 25 }),
  r => `cached ${nf(r.fetched)} new icons (${nf(r.cached)} on disk)`);

$('#ixRefresh').onclick = e => act(e.currentTarget, () => api('/api/index/refresh', {}),
  r => `re-read ${nf(r.items)} items from ${r.collections} collections`)
  .then(() => { IX.facets = null; ixLoad(false); });

/* ---- detail drawer ---- */
function closeDrawer() {
  $('#ixdrawer').classList.remove('open');
  $('#ixscrim').classList.remove('open');
  $$('#ixGrid .ixt.sel').forEach(t => t.classList.remove('sel'));
}
$('#ixdClose').onclick = closeDrawer;
$('#ixscrim').onclick = closeDrawer;

async function ixOpen(key, tile) {
  $$('#ixGrid .ixt.sel').forEach(t => t.classList.remove('sel'));
  if (tile) tile.classList.add('sel');
  $('#ixdrawer').classList.add('open');
  $('#ixscrim').classList.add('open');
  $('#ixdName').textContent = 'loading…';
  $('#ixdMeta').textContent = key;
  $('#ixdBody').innerHTML = '<div class="empty">loading</div>';
  const d = await api('/api/index/item?key=' + encodeURIComponent(key));
  if (d.error) { $('#ixdBody').innerHTML = `<div class="empty">${esc(d.error)}</div>`; return; }
  ixRender(d);
}

const dur = s => s == null ? '–'
  : s >= 3600 ? (s / 3600).toFixed(s % 3600 ? 1 : 0) + ' h'
  : s >= 60 ? (s / 60).toFixed(s % 60 ? 1 : 0) + ' min'
  : s + ' s';

function ixRender(d) {
  $('#ixdArt').innerHTML = d.icon
    ? `<img src="${imgUrl(d.icon)}" alt="">`
    : '<span class="dim">no art</span>';
  $('#ixdName').textContent = d.name;
  $('#ixdMeta').innerHTML =
    `${esc(d.coll)}${d.cat && d.cat !== d.coll ? ' · ' + esc(d.cat) : ''}` +
    (d.rarity ? ` · <span class="cyan">${esc(d.rarity)}</span>` : '') +
    (d.mod ? ` · changed ${esc(stamp(d.mod))}` : '');

  const out = [];
  if (d.desc) out.push(`<div class="desc">${esc(d.desc)}</div>`);

  /* Facts are chosen per collection. A blanket configData dump would bury the
     two numbers that matter under twenty that do not; raw is one scroll away. */
  const facts = Object.entries(d.facts || {});
  if (facts.length) {
    out.push('<h4>Facts</h4><div class="kv">' + facts.map(([k, v]) =>
      `<span>${esc(k)}</span><span>${esc(Array.isArray(v) ? v.join(', ') : v)}</span>`).join('') + '</div>');
  }

  /* The ladder. An enchant book or a potion tier power means nothing without
     the rest of the ladder next to it. */
  if ((d.tiers || []).length) {
    const timed = d.tiers.some(t => t.time_s != null);
    out.push(`<h4>Tier ladder — ${d.tiers.length} tiers</h4><div class="tbl" style="max-height:none">
      <table><thead><tr><th></th><th>tier</th><th class="num">power</th>
      ${timed ? '<th class="num">duration</th>' : ''}<th>rarity</th></tr></thead><tbody>` +
      d.tiers.map(t => `<tr>
        <td>${t.icon ? `<img class="mini" loading="lazy" src="${imgUrl(t.icon)}" alt="">` : ''}</td>
        <td>${esc(t.name)}</td><td class="num">${t.power == null ? '–' : nf(t.power)}</td>
        ${timed ? `<td class="num">${dur(t.time_s)}</td>` : ''}
        <td class="${t.rn ? 'cyan' : 'dim'}">${esc(t.rarity || '–')}</td></tr>`).join('') +
      '</tbody></table></div>');
  }

  /* Egg -> pets. The chance column is the published weight normalised, which is
     the only form the API gives; luck multipliers get applied in Odds. */
  if ((d.pets || []).length) {
    out.push(`<h4>Hatches — ${d.pets.length} pets</h4><div class="tbl" style="max-height:340px">
      <table><thead><tr><th></th><th>pet</th><th class="num">chance</th><th class="num">1 in</th></tr></thead><tbody>` +
      d.pets.map(p => `<tr data-key="${esc(p.key || '')}" class="lnk">
        <td>${p.icon ? `<img class="mini" loading="lazy" src="${imgUrl(p.icon)}" alt="">` : ''}</td>
        <td class="${p.huge ? 'warn' : ''}">${esc(p.pet)}</td>
        <td class="num">${pctf(p.chance)}</td>
        <td class="num dim">${p.one_in ? nf(p.one_in) : '–'}</td></tr>`).join('') +
      '</tbody></table></div>');
  }

  /* Pet -> eggs, built by inverting every egg pet list. It is the only place
     the drop-source link exists at all. */
  if ((d.from || []).length) {
    out.push(`<h4>Found in</h4><div class="tbl" style="max-height:220px">
      <table><thead><tr><th></th><th>egg</th><th class="num">chance</th></tr></thead><tbody>` +
      d.from.map(f => `<tr data-key="Eggs/${esc(f.egg)}" class="lnk">
        <td>${f.icon ? `<img class="mini" loading="lazy" src="${imgUrl(f.icon)}" alt="">` : ''}</td>
        <td>${esc(f.egg_name)}</td><td class="num">${pctf(f.chance)}</td></tr>`).join('') +
      '</tbody></table></div>');
  } else if (d.coll === 'Pets') {
    out.push('<h4>Found in</h4><p class="note">No egg in the published configs lists this pet — '
      + 'as far as the API says it is event, trade or reward only.</p>');
  }

  /* Golden / rainbow / shiny are separate assets with separate prices. One RAP
     for "the pet" is how a rainbow value silently lands on the plain one. */
  if ((d.market || []).length) {
    out.push(`<h4>Market</h4><div class="tbl" style="max-height:none">
      <table><thead><tr><th>variant</th><th class="num">RAP</th><th class="num">exists</th></tr></thead><tbody>` +
      d.market.map(m => `<tr><td>${esc(m.variant)}</td>
        <td class="num">${m.rap == null ? '–' : nf(m.rap)}</td>
        <td class="num dim">${m.exists == null ? '–' : nf(m.exists)}</td></tr>`).join('') +
      '</tbody></table></div><p class="note">RAP saturates at 1e12 and reads 0 for anything abundant.</p>');
  }

  out.push(`<h4>Raw config</h4><div class="rawjson">${esc(JSON.stringify(d.raw, null, 1))}</div>`);
  if (d.hash) out.push(`<p class="note">hashShort <code>${esc(d.hash)}</code> — the value the config watcher diffs.</p>`);

  $('#ixdBody').innerHTML = out.join('');
  $$('#ixdBody tr.lnk').forEach(tr => {
    if (!tr.dataset.key) return;
    tr.style.cursor = 'pointer';
    tr.onclick = () => ixOpen(tr.dataset.key);
  });
}

loaders.index = () => ixLoad(false);

/* ==================================================================
   LOG DIAGNOSTICS (6.5)

   The counters say a thing happened N times. These say which flavour of it,
   which is the half that tells you what to do about it.
   ================================================================== */
function distHTML(rows, tone) {
  if (!rows || !rows.length) return '<div class="empty">nothing seen</div>';
  const max = Math.max(...rows.map(r => r.count)) || 1;
  return rows.map(r => `<div class="d ${tone || ''}">
    <i style="width:${(100 * r.count / max).toFixed(1)}%"></i>
    <span title="${esc(r.name)}">${esc(r.name)}</span><b>${nf(r.count)}</b></div>`).join('');
}

const sumOf = rows => (rows || []).reduce((a, x) => a + x.count, 0);

async function loadDiag() {
  $('#diagHead').innerHTML = '<span class="dim">loading</span>';
  const r = await api('/api/diag');
  if (r.error) {
    $('#diagSession').textContent = r.error;
    $('#diagHead').innerHTML = `<span class="dim">${esc(r.error)}</span>`;
    return;
  }
  const d = r.diag;
  $('#diagSession').textContent = `${r.session || 'log'} — ${nf(r.runs)} runs`;

  const stalls = d.stall || {};
  const dropped = sumOf(d.remote_dropped);
  const head = [
    ['runs', r.runs, ''],
    ['empty rooms', sumOf(d.empty_rooms.rooms), 'warn'],
    ['walled loot', sumOf(d.stray.items), 'warn'],
    ['early aborts', d.stray.early_aborts, 'bad'],
    ['damage stalls', stalls.count, 'warn'],
    ['stalled min', stalls.lost_min, 'bad'],
    ['prize rooms', sumOf(d.prize_rooms), 'good'],
    ['events dropped', dropped, dropped > 1000 ? 'bad' : ''],
    ['portals taken', d.portal_taken, ''],
    ['sessions', d.sessions, ''],
  ];
  $('#diagHead').innerHTML = head.map(([k, v, c]) =>
    `<div class="stat ${c}"><b>${v == null ? '–' : nf(v)}</b><i>${esc(k)}</i></div>`).join('');

  $('#dEmpty').innerHTML = distHTML(d.empty_rooms.causes, 'warn');
  $('#dStallReason').innerHTML = distHTML(stalls.reasons, 'warn');
  $('#dStallWhere').innerHTML = distHTML(stalls.instances);
  $('#dStray').innerHTML = distHTML(d.stray.items, 'warn');
  $('#dPrize').innerHTML = distHTML(d.prize_rooms, 'good');
  $('#dRemote').innerHTML = distHTML(d.remote_dropped, 'bad');
  $('#dNet').innerHTML = distHTML((d.disconnect_codes || []).map(
    x => ({ name: 'disconnect code ' + x.name, count: x.count })), 'bad');
  $('#dAsset').innerHTML = distHTML(d.asset_fail);
  $('#dTele').innerHTML = distHTML(d.teleport_blocked);
  $('#dMachine').innerHTML = distHTML(d.machine_rows);
  $('#dCounts').innerHTML = distHTML(
    Object.entries(d.counts || {}).map(([k, v]) => ({ name: k, count: v })).slice(0, 30));
}

$('#diagLoad').onclick = e => act(e.currentTarget, loadDiag, 'recomputed');
loaders.diag = loadDiag;

/* ---------------- the rank board ----------------

   Four goals, ten stars, and one honest distinction running through the whole
   pane: what the API states, versus what we worked out. Every row carries its
   own certainty, so a guessed verb never wears the same face as a proven one. */

const CERT = {
  confirmed: ['ok', 'proven by a counter moving in lockstep'],
  labelled: ['ok', 'you named this one'],
  structural: ['warn', 'the config names the resource, not the verb'],
  guess: ['warn', 'a hypothesis with a stated basis — argue with it'],
  unknown: ['bad', 'no evidence yet — play a session with the watcher on'],
};
const certChip = c => {
  const [cls, title] = CERT[c] || ['dim', ''];
  return `<span class="cert ${cls}" title="${esc(title)}">${esc(c)}</span>`;
};
const hours = h => h == null ? '–' :
  h < 1 ? Math.round(h * 60) + 'm' : (h < 48 ? h.toFixed(1) + 'h' : (h / 24).toFixed(1) + 'd');

async function loadRank() {
  busyTable('#rkGoals', 8); busyTable('#rkRewards', 4);
  busyTable('#rkTypes', 6); busyTable('#rkHistory', 6);

  const s = await api('/api/rank');
  if (s.error) {
    kvRows('#rkWho', [['status', `<span class="bad">${esc(s.error)}</span>`],
      ['fix', esc(s.fix || 'in-game dashboard → make the profile view public')]]);
    busyTable('#rkGoals', 8, s.error);
    return;
  }

  const need = s.stars_left, board = s.stars_on_the_board;
  kvRows('#rkWho', [
    ['rank', `${nf(s.rank)} &middot; <b>${esc(s.title || '?')}</b>`],
    ['stars', `${nf(s.stars)} / ${nf(s.stars_target)}`, need === 0 ? 'ok' : ''],
    ['to next rank', need == null ? '–' :
      `${nf(need)} star(s) to <b>${esc(s.next_title || '?')}</b>`],
    ['on the board now', `${nf(board)} star(s)`,
      (need != null && board >= need) ? 'ok' : 'warn'],
    ['goals completed', nf(s.goals_completed)],
    ['slots unlocked next', s.unlocks ?
      `${nf(s.unlocks.pet_slots)} pet / ${nf(s.unlocks.egg_slots)} egg / ${nf(s.unlocks.max_enchants)} enchant` : '–'],
  ]);

  const sc = s.screen || {};
  kvRows('#rkClocks', [
    ['API snapshot', s.fetched_at ? stamp(s.fetched_at) : '–', s.stale ? 'warn' : 'ok'],
    ['API freshness', s.stale ? '<span class="warn">upstream calls it stale</span>' : 'current'],
    ['screen clock', sc.available
      ? `<span class="ok">reading ${Object.keys(sc.slots || {}).length} slot(s)</span>`
      : '<span class="dim">not calibrated</span>'],
    ['fallback', esc(sc.reason || 'live reads fill the gap between refreshes')],
    ['snapshots kept', nf(s.snapshots)],
    ['rate window', s.rates && s.rates.ready ? hours(s.rates.hours) + ' of play observed'
      : `<span class="dim">${esc((s.rates || {}).reason || 'not ready')}</span>`],
  ]);

  const goals = s.goals || [];
  if (!goals.length) busyTable('#rkGoals', 8, 'no goals on the board');
  else $('#rkGoals').innerHTML = goals.map(g => {
    const pct = g.pct == null ? 0 : Math.max(0, Math.min(100, g.pct));
    return `<tr>
      <td class="r"><b>${nf(g.stars)}&#9733;</b></td>
      <td class="grow"><b>${esc(g.task)}</b>
        ${g.live_read != null ? `<span class="dim" style="font-size:11px"> &middot; live ${nf(g.live_read)}</span>` : ''}
        <div class="bar"><i style="width:${pct.toFixed(1)}%"></i></div></td>
      <td>${certChip(g.certainty)}</td>
      <td class="r">${nf(Math.round(g.progress))} / ${nf(Math.round(g.amount))}</td>
      <td class="r">${nf(Math.round(g.remaining))}</td>
      <td class="r">${g.rate_per_h ? nf(Math.round(g.rate_per_h)) : '–'}</td>
      <td class="r">${hours(g.eta_h)}</td>
      <td class="grow dim" style="font-size:12px">
        ${g.automatable ? '<span class="cert ok">runner</span> ' : ''}${esc(g.tactic_label || g.tactic)}</td>
    </tr>`;
  }).join('');

  const unproven = goals.filter(g => g.certainty !== 'confirmed' && g.certainty !== 'labelled');
  $('#rkBasis').innerHTML = unproven.length
    ? 'Not yet proven: ' + unproven.map(g =>
      `<b>type ${g.type}</b> — ${esc(g.basis)}`).join('; ') + '.'
    : 'Every goal on this board is tied to a counter that was watched moving with it.';

  const rw = s.rewards || [];
  if (!rw.length) busyTable('#rkRewards', 4, 'this rank publishes no reward table');
  else $('#rkRewards').innerHTML = rw.map(r =>
    `<tr><td class="r">${nf(r.stars_required)}</td>
      <td class="grow">${esc(r.id || '?')}${r.tier ? ` <span class="dim">tier ${nf(r.tier)}</span>` : ''}</td>
      <td class="r">${r.amount == null ? '–' : nf(r.amount)}</td>
      <td>${r.claimed ? '<span class="cert ok">earned</span>' : '<span class="dim">locked</span>'}</td></tr>`).join('');

  api('/api/rank/lexicon').then(lx => {
    const stt = lx.status || {}, c = stt.certainty || {};
    const named = (c.confirmed || 0) + (c.labelled || 0);
    kvRows('#rkLearn', [
      ['types identified', `${nf(named)} / ${nf(stt.types)}`, named ? 'ok' : 'warn'],
      ['still a guess', nf(c.guess || 0), (c.guess || 0) ? 'warn' : ''],
      ['no evidence yet', nf(c.unknown || 0), (c.unknown || 0) ? 'bad' : ''],
      ['proven so far', (stt.confirmed || []).length
        ? (stt.confirmed || []).map(x => esc(x.label)).join(', ')
        : '<span class="dim">none — needs two snapshots with a goal moving between them</span>'],
      ['snapshots', nf(stt.snapshots) + (stt.last_snapshot ? ` &middot; last ${stamp(stt.last_snapshot)}` : '')],
      ['goals watched end to end', `${nf(stt.goals_completed_observed)} of ${nf(stt.goals_tracked)}`],
    ]);
    const order = { confirmed: 0, labelled: 1, structural: 2, guess: 3, unknown: 4 };
    const rows = (lx.types || []).slice().sort((a, b) =>
      (order[a.certainty] ?? 5) - (order[b.certainty] ?? 5) || a.type - b.type);
    $('#rkTypes').innerHTML = rows.map(t => {
      const st = t.structure || {};
      const grp = (st.group || []).length
        ? ` <span class="dim">always with ${st.group.join('/')}</span>` : '';
      return `<tr><td><b>${nf(t.type)}</b></td>
        <td class="grow">${esc(t.label)}${grp}
          ${t.stat ? `<div class="dim" style="font-size:11px">${esc(t.stat)}</div>` : ''}</td>
        <td>${certChip(t.certainty)}</td>
        <td class="grow dim" style="font-size:12px">${esc(t.basis)}
          ${t.candidates && t.candidates.length > 1
          ? `<div>${nf(t.candidates.length)} counters still in play</div>` : ''}</td>
        <td class="r dim">${nf(st.slots_in_configs)}</td>
        <td><button class="rkName" data-type="${t.type}">name</button></td></tr>`;
    }).join('');
    $$('.rkName').forEach(b => b.onclick = async () => {
      const t = b.dataset.type;
      const label = prompt(`What does goal type ${t} actually ask for?\n\nA verb and an object, e.g. "Break chests".`);
      if (!label) return;
      await act(b, () => api('/api/rank/label', { type: +t, label }), 'named');
      loadRank();
    });
  });

  api('/api/rank/history?limit=40').then(h => {
    const rows = h.goals || [];
    if (!rows.length) return busyTable('#rkHistory', 6, 'no goal has been watched end to end yet');
    $('#rkHistory').innerHTML = rows.map(g => {
      const a = Date.parse(g.first_seen), b = Date.parse(g.done || g.last_seen);
      const took = (a && b && b > a) ? hours((b - a) / 3.6e6) : '–';
      return `<tr><td class="dim">${stamp(g.first_seen)}</td><td>${nf(g.type)}</td>
        <td class="r">${nf(g.amount)}</td><td class="r">${nf(g.stars)}</td>
        <td>${g.outcome ? `<span class="cert ${g.outcome === 'completed' ? 'ok' : 'warn'}">${esc(g.outcome)}</span>`
          : '<span class="dim">open</span>'}</td>
        <td class="r">${took}</td></tr>`;
    }).join('');
  });

  api('/api/rank/plan').then(p => {
    $('#rkNote').textContent = p.error ? p.error : (p.note || '');
  });
}
loaders.rank = loadRank;

$('#rkRefresh').onclick = e => act(e.target.closest('button'),
  async () => { await api('/api/rank?force=1'); await loadRank(); return {}; },
  'board re-read from the API');

$('#rkSnap').onclick = e => act(e.target.closest('button'),
  () => api('/api/rank/snapshot', {}), r => {
    if (!r.stored) return 'upstream has not refreshed yet — nothing new to learn from';
    const got = (r.learned || []).length;
    loadRank();
    return got ? `snapshot stored, ${got} goal type(s) identified` : 'snapshot stored';
  });

$('#rkRun').onclick = e => act(e.target.closest('button'), async () => {
  const r = await api('/api/automation/start', { routine: 'rank_grind', opts: { dry_run: true } });
  if (!r.error) show('auto');
  return r;
}, 'rank_grind started in dry run — clear "dry run" in Automation to send input');



/* ==================================================================
   MASONRY

   `auto-fill` grid rows are as tall as the tallest card in them, so a short
   card sitting next to a tall one leaves a hole underneath it — which is most
   of the empty space on a page like Fiesta event. Real CSS masonry is not
   shipping broadly yet, so this does the standard thing: tiny 8px auto-rows
   plus a per-card `grid-row-end: span N` measured from its actual height.

   A ResizeObserver keeps it honest when content arrives later. It cannot loop:
   `align-items: start` means a card's height is content-driven, so changing
   its row span never changes its height.
   ================================================================== */
const MROW = 8, MGAP = 11;

function fitCard(card) {
  const g = card.parentElement;
  if (!g || !g.classList.contains('masonry')) return;
  const h = card.getBoundingClientRect().height;
  if (!h) return;
  card.style.gridRowEnd = 'span ' + Math.max(1, Math.ceil((h + MGAP) / (MROW + MGAP)));
}

const mObserver = new ResizeObserver(es => es.forEach(e => fitCard(e.target)));

function layoutPane(pane) {
  const root = pane || $('.pane.active');
  if (!root) return;
  root.querySelectorAll('.grid').forEach(g => {
    /* `.top` and `.bottom` belong to a `.fill` pane, where the whole point is
       that one row stretches to the window. Masonry would undo that. */
    if (g.classList.contains('top') || g.classList.contains('bottom')) return;
    g.classList.add('masonry');
    g.querySelectorAll(':scope > .card').forEach(c => { fitCard(c); mObserver.observe(c); });
  });
}

addEventListener('resize', () => layoutPane());

/* ---------------- calibration: teaching the vision plane ----------------

   Two of the four routines cannot arm until this screen has been used, and
   until now there was no way to use it: the endpoints existed and nothing
   drove them. Everything here is one shape — capture a frame, drag a box over
   something, name it — and the *test read* is what makes it honest, because a
   box that is slightly wrong fails silently and expensively.

   Boxes are kept as fractions of the window, which is why the drag is measured
   against the image's own rect rather than the page's. The frame is greyscale
   on purpose: it is the exact array the matcher sees. */

const CAL_PRESETS = {
  region: [
    ['maze_tier', 'the number in the "Maze Progress - Tier N" banner'],
    ['booth_price', 'the price on a booth sign'],
    ['confirm_price', 'the price on the buy dialog'],
  ],
  template: [
    ['maze_tier_down', 'the control that lowers the maze tier'],
    ['maze_tier_up', 'the control that raises it'],
    ['booth', 'a booth as it looks across the plaza'],
    ['interact', 'the interact prompt'],
    ['buy_button', 'the buy button on the dialog'],
    ['boss_door', 'the locked boss room door'],
    ['boss_pinata', 'the boss pinata itself'],
    ['no_keys', 'the "no keys" message, if the game shows one'],
  ],
  glyph: '0123456789.,KMB'.split('').map(c => [c, 'one ' + c]),
};

const CAL = { frac: null, drag: null };

function calPresets() {
  const kind = $('#calKind').value;
  $('#calPresets').innerHTML = (CAL_PRESETS[kind] || []).map(([n, why]) =>
    `<button class="fl" data-cal="${esc(n)}" title="${esc(why)}">${esc(n)}</button>`).join('');
  $$('#calPresets [data-cal]').forEach(b => b.onclick = () => {
    $('#calName').value = b.dataset.cal;
    $('#calName').focus();
  });
}

function calBox() {
  const box = $('#calBox');
  const img = $('#calImg');
  if (!box || !img || !CAL.frac) return;
  const [x0, y0, x1, y1] = CAL.frac;
  box.style.left = (x0 * 100) + '%';
  box.style.top = (y0 * 100) + '%';
  box.style.width = ((x1 - x0) * 100) + '%';
  box.style.height = ((y1 - y0) * 100) + '%';
  box.style.display = 'block';
}

async function calGrab() {
  const stage = $('#calStage');
  /* Cache-busted by hand: the browser must not reuse a frame from before the
     panel was opened, which is the whole reason to press the button. */
  stage.innerHTML = `<img id="calImg" alt="Roblox window" src="/api/vision/frame.png?t=${Date.now()}">
    <div id="calBox" class="calbox"></div>`;
  const img = $('#calImg');
  img.onerror = () => {
    stage.innerHTML = '<span class="dim">no Roblox window found — is the client running, '
      + 'and is the window bigger than 200×200?</span>';
  };
  CAL.frac = null;
  const on = (ev, fn) => img.addEventListener(ev, fn);
  const at = e => {
    const r = img.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)),
            Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))];
  };
  on('mousedown', e => { e.preventDefault(); CAL.drag = at(e); });
  on('mousemove', e => {
    if (!CAL.drag) return;
    const [x, y] = at(e), [sx, sy] = CAL.drag;
    CAL.frac = [Math.min(sx, x), Math.min(sy, y), Math.max(sx, x), Math.max(sy, y)];
    calBox();
  });
  const end = () => {
    CAL.drag = null;
    if (!CAL.frac) return;
    const [x0, y0, x1, y1] = CAL.frac;
    if (x1 - x0 < 0.002 || y1 - y0 < 0.002) { CAL.frac = null; $('#calBox').style.display = 'none'; }
  };
  on('mouseup', end);
  on('mouseleave', end);
}

async function calSave() {
  const kind = $('#calKind').value;
  const name = $('#calName').value.trim();
  if (!CAL.frac) return toast('drag a box on the capture first', 'err');
  if (!name) return toast('name it first', 'err');
  if (kind === 'glyph' && name.length !== 1) return toast('a glyph is exactly one character', 'err');
  const path = { region: '/api/vision/region', template: '/api/vision/template',
                 glyph: '/api/vision/glyph' }[kind];
  const body = kind === 'glyph' ? { glyph: name, frac: CAL.frac } : { name, frac: CAL.frac };
  const r = await api(path, body);
  if (r.error) return toast(r.error, 'err');
  toast(`saved ${kind} ${name}`);
  loadAuto();
}

async function calRead() {
  const name = $('#calName').value.trim();
  /* Read the box that is on screen right now if there is one, so a box can be
     checked before it is committed. Otherwise re-read whatever was saved under
     that name — a region gets read as a number, a template gets located. */
  if (!CAL.frac && !name) return toast('drag a box, or name a saved one', 'err');
  const r = await api('/api/vision/read', CAL.frac ? { name: name || null, frac: CAL.frac } : { name });
  if (r.error) return kvRows('#calResult', [['result', `<span class="bad">${esc(r.error)}</span>`]]);
  if (r.hits) {
    const top = r.hits[0];
    return kvRows('#calResult', [
      ['template', esc(r.template || name)],
      ['found', r.hits.length
        ? `<span class="ok">${r.hits.length} match(es)</span>`
        : '<span class="bad">not on screen right now</span>'],
      ['best score', top ? top.score.toFixed(3) : '–'],
      ['at', top ? `${(top.cx * 100).toFixed(1)}%, ${(top.cy * 100).toFixed(1)}%` : '–'],
    ]);
  }
  kvRows('#calResult', [
    ['reads as', r.value == null
      ? `<span class="bad">nothing — ${esc(r.reason || 'no glyph matched')}</span>`
      : `<b>${nf(r.value)}</b>`],
    ['raw glyphs', r.text ? `<code>${esc(r.text)}</code>` : '<span class="dim">–</span>'],
    ['confidence', r.confidence == null ? '–' :
      `<span class="${r.confidence >= 0.7 ? 'ok' : 'bad'}">${r.confidence.toFixed(2)}</span>`],
    ['box', (r.frac || CAL.frac || []).map(v => v.toFixed(3)).join(', ')],
  ]);
}

$('#calKind').onchange = calPresets;
$('#calGrab').onclick = e => act(e.currentTarget, calGrab, 'captured');
$('#calSave').onclick = e => act(e.currentTarget, calSave);
$('#calRead').onclick = e => act(e.currentTarget, calRead);
calPresets();
