/* Claude Hub UI: vanilla JS, no build step, no CDN. Hash routes:
 *   #/            sessions grouped by account     #/s/<profile>/<id>  session detail (+ resume / restart)
 *   #/dispatch    new job: now, later, repeating  #/jobs              the dispatcher's jobs (#/new = #/dispatch)
 *   #/search?q=&p= full-text search               #/alerts            alert feed
 *   #/stats       ingest + usage
 * Live updates arrive over SSE (/api/events). All text from the API is escaped. */
'use strict';
(() => {
  // ------------------------------------------------------------------ utils
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ESC[c]);
  const enc = encodeURIComponent;
  const coarse = matchMedia('(pointer: coarse)').matches;

  const S = {
    authed: false, profiles: [], sessions: null, sessionsErr: null, filter: 'active', openEnded: new Set(),
    unread: 0, es: null, route: null, nav: 0, detail: null, alerts: null, alertsMode: 'unread',
    stats: null, charts: [], seq: 0, searchSeq: 0, timers: {}, pending: new Map(), capacity: null,
    sel: null, dinfo: null, dinfoErr: null, dform: null, jobs: null, jobsErr: null, jobsFilter: 'active', activeJobs: 0,
  };

  const svg = (d) => `<svg viewBox="0 0 24 24" aria-hidden="true">${d}</svg>`;
  const IC = {
    plus: svg('<path d="M12 5v14M5 12h14"/>'),
    refresh: svg('<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3"/><path d="M19.5 4.5v4h-4"/>'),
    send: svg('<path d="M12 19V5M6 11l6-6 6 6"/>'),
    check: svg('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
    lock: svg('<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>'),
    search: svg('<circle cx="10.5" cy="10.5" r="6"/><path d="M15 15l5 5"/>'),
    logout: svg('<path d="M14 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4"/><path d="M9 8l-4 4 4 4M5 12h10"/>'),
    play: svg('<path d="M8 5.5v13l10.5-6.5z"/>'),
    x: svg('<path d="M6 6l12 12M18 6L6 18"/>'),
    copy: svg('<rect x="8.5" y="8.5" width="11" height="11" rx="2"/><path d="M15.5 8.5V6a1.5 1.5 0 0 0-1.5-1.5H6A1.5 1.5 0 0 0 4.5 6v8A1.5 1.5 0 0 0 6 15.5h2.5"/>'),
  };

  // The DB stores naive UTC; a timestamp without a zone designator is UTC, not local time.
  const parseTs = (ts) => {
    if (!ts) return null;
    let s = String(ts);
    if (/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?$/.test(s)) s = s.replace(' ', 'T') + 'Z';
    const d = new Date(s);
    return isNaN(d) ? null : d;
  };
  function ago(ts) {
    const d = parseTs(ts); if (!d) return '';
    const s = (Date.now() - d) / 1000;
    if (s < 45) return 'now';
    if (s < 3600) return Math.round(s / 60) + 'm';
    if (s < 86400) return Math.round(s / 3600) + 'h';
    if (s < 6 * 86400) return d.toLocaleDateString(undefined, { weekday: 'short' });
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }
  function clock(ts) {
    const d = parseTs(ts); if (!d) return '';
    if (new Date().toDateString() === d.toDateString()) return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    return d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  }
  const home = (p) => String(p || '').replace(/^[A-Za-z]:\\Users\\[^\\]+/, '~').replace(/^\/(?:Users|home)\/[^/]+/, '~');
  const oneLine = (s, n = 240) => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1) + '\u2026' : s; };
  const tryJson = (s) => { if (typeof s !== 'string' || !/^\s*[{[]/.test(s)) return null; try { return JSON.parse(s); } catch { return null; } };
  const nfc = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 });
  const nfi = new Intl.NumberFormat();
  const num = (x) => (x == null ? '\u2013' : nfc.format(x));
  const int = (x) => (x == null ? '\u2013' : nfi.format(x));
  const usd = (x) => (x == null ? '\u2013' : '$' + (x >= 1000 ? nfc.format(x) : x >= 100 ? Math.round(x) : x.toFixed(2)));
  const gb = (b) => (b == null ? '\u2013' : b >= 1e9 ? (b / 1e9).toFixed(1) + ' GB' : (b / 1e6).toFixed(0) + ' MB');

  // one state per session, from the hub's canonical ui_state / ui_reason (the same words as
  // hub_sessions, the digest and the Drive reports: hub/state_words.py)
  const STATE = { needs_you: 'Needs you', working: 'Working', idle: 'Idle', ended: 'Ended' };
  const ORDER = { needs_you: 0, working: 1, idle: 2, ended: 3 };
  const REASON = {
    permission_prompt: 'permission prompt', elicitation_dialog: 'question dialog', agent_needs_input: 'needs your input',
    question: 'asked you something', blocked: 'job blocked on you', waiting: 'waiting for input',
    stop_failure: 'turn failed', desktop_blocked: 'blocked in the desktop app', idle_prompt: 'waiting for your reply',
  };
  const stateOf = (r) => r.ui_state || (r.needs_attention ? 'needs_you' : r.live ? 'idle' : 'ended');
  const reasonOf = (r) => { const k = r.ui_reason || r.attention_reason; return stateOf(r) === 'needs_you' && k ? (REASON[k] || String(k).replace(/_/g, ' ')) : ''; };
  const badge = (st) => `<span class="badge b-${esc(st)}">${esc(STATE[st] || st)}</span>`;
  // a long turn that ended is not a finished session (older alerts say "Finished after ...")
  const alertTitle = (a) => {
    let t = a.title || kindLabel(a.kind);
    if (a.kind === 'long_turn_done') t = String(t).replace(/^finished after/i, 'Long turn ended after');
    return t;
  };
  const titleOf = (r) => r.title || r.name || oneLine(r.last_text, 70) || 'Session ' + String(r.session_id || '').slice(0, 8);
  const KIND = {
    permission_prompt: 'Permission needed', idle_prompt: 'Waiting for you', agent_needs_input: 'Needs input',
    elicitation_dialog: 'Question for you', long_turn_done: 'Long turn ended', stop_failure: 'Turn failed',
    session_error: 'Ended with an error', session_end_error: 'Ended with an error',
    job_failed: 'Job failed', job_done: 'Job finished', usage_limit: 'Usage limit hit',
    token_budget: 'Token budget used up', account_paused: 'Account paused',
  };
  // where an alert leads: its session, or Jobs for the dispatcher's (session_id job:<id>, or none)
  const alertHref = (a) => (a.session_id && !String(a.session_id).startsWith('job:') ? `#/s/${enc(a.profile)}/${enc(a.session_id)}`
    : /^(job_|usage_limit|token_budget|account_paused)/.test(a.kind || '') ? '#/jobs' : '');
  const kindLabel = (k) => KIND[k] || String(k || 'alert').replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());

  function debounce(key, fn, ms = 700) {
    clearTimeout(S.timers[key]);
    S.timers[key] = setTimeout(fn, ms);
  }

  // ------------------------------------------------------------------ api
  class HttpError extends Error { constructor(status, msg, body) { super(msg); this.status = status; this.body = body; } }
  async function api(path, opts = {}) {
    const init = {
      method: opts.method || (opts.json !== undefined ? 'POST' : 'GET'),
      credentials: 'same-origin', headers: { 'X-Hub-UI': '1', Accept: 'application/json' },
    };
    if (opts.json !== undefined) { init.body = JSON.stringify(opts.json); init.headers['Content-Type'] = 'application/json'; }
    let res;
    try { res = await fetch(path, init); } catch { throw new HttpError(0, "Can't reach the hub. Check Tailscale, or whether the hub is running."); }
    const ct = res.headers.get('content-type') || '';
    const body = ct.includes('json') ? await res.json().catch(() => null) : await res.text();
    if (res.status === 401 && !opts.public) { showLogin(); throw new HttpError(401, 'Signed out'); }
    if (!res.ok) throw new HttpError(res.status, (body && body.error) || (typeof body === 'string' && body) || res.statusText, body);
    return body;
  }
  async function ensureProfiles() {
    if (!S.profiles.length) S.profiles = await api('/api/profiles');
    return S.profiles;
  }
  const errBox = (msg) => `<div class="err-box">${esc(msg)}</div>`;

  // ------------------------------------------------------------------ shell
  function setTop({ title = '', sub = '', back = false, actions = '' }) {
    $('#title').textContent = title;
    $('#subtitle').textContent = sub;
    $('#back').hidden = !back;
    $('#actions').innerHTML = actions;
    document.title = (S.unread ? `(${S.unread}) ` : '') + 'Claude Hub';
  }
  function setLive(on) {
    const el = $('#live');
    el.classList.toggle('on', on);
    el.setAttribute('aria-label', on ? 'Live updates on' : 'Live updates off');
    el.title = on ? 'Live updates on' : 'Live updates off: reconnecting';
  }
  function setUnread(n) {
    S.unread = Math.max(0, n | 0);
    const b = $('#unread');
    b.textContent = S.unread > 99 ? '99+' : String(S.unread);
    b.hidden = !S.unread;
    document.title = (S.unread ? `(${S.unread}) ` : '') + 'Claude Hub';
    try { if (navigator.setAppBadge) S.unread ? navigator.setAppBadge(S.unread) : navigator.clearAppBadge(); } catch { /* unsupported */ }
  }
  function toast(msg, kind = '', onClick = null) {
    const box = $('#toasts');
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = msg;
    if (onClick) el.addEventListener('click', () => { el.remove(); onClick(); });
    box.appendChild(el);
    while (box.children.length > 3) box.firstElementChild.remove();
    setTimeout(() => el.remove(), kind === 'alert-t' ? 7000 : 3500);
  }

  // ------------------------------------------------------------------ routing
  function parseRoute() {
    const raw = location.hash.replace(/^#\/?/, '');
    const qi = raw.indexOf('?');
    const path = qi < 0 ? raw : raw.slice(0, qi);
    const q = new URLSearchParams(qi < 0 ? '' : raw.slice(qi + 1));
    const seg = path.split('/').filter(Boolean).map((s) => { try { return decodeURIComponent(s); } catch { return s; } });
    if (seg[0] === 's' && seg[1] && seg[2]) return { view: 'detail', profile: seg[1], sid: seg[2], q };
    if (seg[0] === 'new') return { view: 'dispatch', q };
    if (['dispatch', 'jobs', 'search', 'alerts', 'stats'].includes(seg[0])) return { view: seg[0], q };
    return { view: 'sessions', q };
  }
  function route() {
    if (!S.authed) return;
    const r = parseRoute();
    const prev = S.route;
    S.route = r;
    S.seq++;
    if (r.view !== 'sessions') S.sel = null;
    if (r.view !== 'detail') S.detail = null;
    const tab = r.view === 'detail' ? 'sessions' : r.view === 'jobs' ? 'dispatch' : r.view;
    $$('#tabs a').forEach((a) => a.classList.toggle('on', a.dataset.tab === tab));
    $('#app').classList.toggle('no-tabs', r.view === 'detail');
    if (!prev || prev.view !== r.view || r.view === 'detail') window.scrollTo(0, 0);
    VIEWS[r.view](r);
  }
  function goBack() {
    if (S.nav > 1) history.back(); else location.hash = '#/';
  }

  // ------------------------------------------------------------------ capacity (RAM recommendation, never a cap)
  function capacityHtml() {
    const c = S.capacity;
    if (!c || !c.level || c.level === 'unknown') return '';
    const n = c.recommended_additional_sessions;
    const free = c.available_gb != null ? ` \u00b7 ${c.available_gb} GB free` : '';
    const text = c.level === 'critical' ? `Memory critical${free}`
      : `Room for ~${n} more session${n === 1 ? '' : 's'}${free}`;
    return `<button type="button" class="cap cap-${esc(c.level)}" data-act="cap-info" title="${esc(c.advice || '')}">
      <span class="cap-dot" aria-hidden="true"></span><span class="cap-t">${esc(text)}</span>
      <span class="cap-l">${esc(c.level === 'ok' ? 'OK' : c.level === 'tight' ? 'Tight' : 'Critical')}</span></button>`;
  }
  function renderCapacity() {
    for (const el of $$('.cap-slot')) el.innerHTML = capacityHtml();
    const adv = $('#cap-advice');
    if (adv) {
      const c = S.capacity || {};
      adv.textContent = c.advice || '';
      adv.className = 'cap-advice' + (c.level === 'critical' ? ' crit' : '');
      adv.hidden = !c.advice || c.level === 'ok';
    }
  }
  async function loadCapacity() {
    try { S.capacity = await api('/api/capacity'); } catch { return; }
    renderCapacity();
  }

  // ------------------------------------------------------------------ sessions
  function viewSessions() {
    setTop({
      title: 'Sessions',
      actions: `<button type="button" class="btn small" data-act="select" aria-pressed="${!!S.sel}">${S.sel ? 'Done' : 'Select'}</button>
                <button type="button" class="icon-btn" data-act="reload" aria-label="Refresh">${IC.refresh}</button>
                <button type="button" class="icon-btn accent" data-act="new" aria-label="New session (Dispatch)">${IC.plus}</button>`,
    });
    renderSessions();
    loadSessions();
    loadCapacity();
  }
  async function loadSessions() {
    try {
      const [rows] = await Promise.all([api('/api/sessions?days=7'), ensureProfiles()]);
      S.sessions = rows;
      S.sessionsErr = null;
    } catch (e) {
      if (e.status === 401) return;
      S.sessionsErr = e.message;
    }
    if (S.route && S.route.view === 'sessions') renderSessions();
  }
  function cmpSessions(a, b) {
    const d = ORDER[stateOf(a)] - ORDER[stateOf(b)];
    if (d) return d;
    return String(b.last_activity || b.started_at || '').localeCompare(String(a.last_activity || a.started_at || ''));
  }
  function groups(rows) {
    const map = new Map(S.profiles.map((p) => [p.id, { id: p.id, account: p.account, rows: [] }]));
    for (const r of rows) {
      if (!map.has(r.profile)) map.set(r.profile, { id: r.profile, account: '', rows: [] });
      map.get(r.profile).rows.push(r);
    }
    return [...map.values()];
  }
  function sessionCard(r) {
    const st = stateOf(r);
    const tags = [];
    if (!r.can_send) tags.push('<span class="tag">View-only</span>');
    if (r.kind && r.kind !== 'interactive') tags.push(`<span class="tag">${esc(r.kind)}</span>`);
    if (st !== 'ended' && !r.live) tags.push(`<span class="tag">${r.parked ? 'parked, no process' : 'no process'}</span>`);
    if (st === 'idle' && r.ui_note) tags.push(`<span class="tag">${esc(r.ui_note)}</span>`);
    if (r.git_branch && r.git_branch !== 'HEAD') tags.push(`<span class="tag">${esc(r.git_branch)}</span>`);
    const why = reasonOf(r);
    const attn = [why, r.attention_detail].filter(Boolean).join(': ');
    const key = keyOf(r);
    const open = st !== 'ended';
    const on = !!(S.sel && S.sel.has(key));
    if (r.closed_at) tags.push('<span class="tag">closed</span>');
    if (open && !S.sel) tags.push(`<button type="button" class="close-btn" data-act="close-one" data-key="${esc(key)}" aria-label="Close ${esc(titleOf(r))}">${IC.x}Close</button>`);
    return `<a class="card s-card st-${esc(st)}${on ? ' sel' : ''}" href="#/s/${enc(r.profile)}/${enc(r.session_id)}"${S.sel && open ? ` data-act="pick" data-key="${esc(key)}" role="checkbox" aria-checked="${on}"` : ''}>
      <div class="r1">${S.sel && open ? `<span class="box" aria-hidden="true">${on ? IC.check : ''}</span>` : ''}${badge(st)}<span class="t">${esc(titleOf(r))}</span><span class="time">${esc(ago(r.last_activity || r.started_at))}</span></div>
      ${r.cwd ? `<div class="cwd mono">${esc(home(r.cwd))}</div>` : ''}
      ${st === 'needs_you' && attn ? `<div class="last attn${r.ask ? ' ask' : ''}">${esc(oneLine(attn, r.ask ? 640 : 320))}</div>`
        : r.last_text ? `<div class="last">${esc(oneLine(r.last_text, 320))}</div>` : ''}
      <div class="tags">${tags.join('')}</div></a>`;
  }
  function renderSessions() {
    const v = $('#view');
    if (!S.sessions) {
      v.innerHTML = S.sessionsErr ? errBox(S.sessionsErr) : '<div class="skeleton"></div>'.repeat(4);
      return;
    }
    const all = S.sessions;
    const counts = { active: 0, needs_you: 0, working: 0, all: all.length };
    for (const r of all) {
      const st = stateOf(r);
      if (st !== 'ended') counts.active++;
      if (st === 'needs_you') counts.needs_you++;
      if (st === 'working') counts.working++;
    }
    const f = S.filter;
    const keep = (r) => { const st = stateOf(r); return f === 'all' || (f === 'active' ? st !== 'ended' : st === f); };
    const chips = [['active', 'Active'], ['needs_you', 'Needs you'], ['working', 'Working'], ['all', 'Last 7 days']]
      .map(([k, l]) => `<button type="button" class="chip${f === k ? ' on' : ''}" data-act="filter" data-f="${k}">${l}<span class="n">${counts[k]}</span></button>`).join('');
    let html = (S.sessionsErr ? errBox(S.sessionsErr) : '') + `<div class="cap-slot">${capacityHtml()}</div><div class="chips" role="tablist">${chips}</div>`;
    let shown = 0;
    for (const g of groups(all)) {
      const rows = g.rows.filter(keep).sort(cmpSessions);
      const ended = f === 'active' ? g.rows.filter((r) => stateOf(r) === 'ended').sort(cmpSessions) : [];
      if (!rows.length && f !== 'active') continue;
      shown += rows.length;
      const open = S.openEnded.has(g.id);
      html += `<section class="group"><div class="group-h"><b>${esc(g.id)}</b><span class="acct">${esc(g.account)}</span><span class="n">${rows.length}</span></div>`;
      html += rows.length ? rows.map(sessionCard).join('') : '<div class="none">Nothing active</div>';
      if (ended.length) {
        if (open) html += ended.map(sessionCard).join('');
        html += `<button type="button" class="quiet-btn" data-act="toggle-ended" data-g="${esc(g.id)}" aria-expanded="${open}">${open ? 'Hide ended sessions' : `${ended.length} ended this week`}</button>`;
      }
      html += '</section>';
    }
    if (!all.length) html += '<div class="empty"><b>No sessions yet</b>They appear as the hub ingests transcripts and hooks fire.</div>';
    else if (!shown && f !== 'active') html += `<div class="empty"><b>Nothing here</b>No sessions are ${esc((STATE[f] || '').toLowerCase())} right now.</div>`;
    if (S.sel) {
      const open = new Set(all.filter((r) => stateOf(r) !== 'ended').map(keyOf));
      for (const k of S.sel) if (!open.has(k)) S.sel.delete(k);     // ended meanwhile
      const n = S.sel.size;
      html += `<div class="selbar"><span class="n">${n} selected</span>
        <button type="button" class="btn small" data-act="pick-all">All shown</button>
        <button type="button" class="btn small primary" data-act="close-sel"${n ? '' : ' disabled'}>Close selected</button></div>`;
    }
    v.innerHTML = html;
  }

  // ------------------------------------------------------------------ close
  // Closing ends a session's process if it has one and shows it as ended; the conversation stays and
  // can be resumed. The sheet first asks the hub what closing would do (`check`) and lists every
  // warning and ask; the confirmation then covers exactly what was shown (`seen`).
  const keyOf = (r) => r.profile + '/' + r.session_id;
  const NOT_CLOSED = { refused: "Can't be closed from here", failed: 'Not closed', unknown: 'Not found', already_ended: 'Already ended' };
  function sheet() {
    let el = $('#sheet');
    if (!el) {
      el = document.createElement('dialog');
      el.id = 'sheet';
      el.className = 'sheet';
      el.setAttribute('aria-labelledby', 'sheet-t');
      el.addEventListener('click', (e) => { if (e.target === el && !S.closing) el.close(); });
      el.addEventListener('cancel', (e) => { if (S.closing) e.preventDefault(); });
      document.body.appendChild(el);
    }
    if (!el.open) el.showModal();
    return el;
  }
  function closeItem(r) {
    const can = r.result === 'can_close' || r.result === 'needs_confirm';
    return `<div class="sh-item${can ? '' : ' off'}"><div class="sh-t"><b>${esc(r.title || String(r.session_id || '').slice(0, 8))}</b><span class="tag">${esc(r.profile)}</span></div>
      ${r.ask ? `<div class="sh-ask"><span class="lbl">Still asking</span>${esc(r.ask)}</div>` : ''}
      ${(r.warnings || []).filter((w) => w.code !== 'ask' || !r.ask).map((w) => `<div class="sh-w">${esc(w.text)}</div>`).join('')}
      ${can && r.note ? `<div class="sh-w">${esc(r.note)}</div>` : ''}
      ${can ? '' : `<div class="sh-w">${esc(NOT_CLOSED[r.result] || r.result)}: ${esc(r.detail || '')}.</div>`}</div>`;
  }
  function closeSheet(rows, note = '') {
    const can = rows.filter((r) => r.result === 'can_close' || r.result === 'needs_confirm');
    S.closeRows = can;
    const n = can.length;
    sheet().innerHTML = `<h2 id="sheet-t">${n ? `Close ${n === 1 ? 'this session' : n + ' sessions'}?` : 'Not closed'}</h2>
      <p class="sh-n">${esc(note || (n ? 'The conversation is kept, and Resume brings it back.' : ''))}</p>
      <div class="sh-list">${rows.map(closeItem).join('')}</div>
      <div class="sh-act"><button type="button" class="btn" data-act="sheet-x">${n ? 'Cancel' : 'OK'}</button>
      ${n ? `<button type="button" class="btn primary" data-act="close-go">${can.some((r) => r.warnings && r.warnings.length) ? 'Close anyway' : 'Close'}</button>` : ''}</div>`;
  }
  async function askClose(keys) {
    if (!keys.length) return;
    sheet().innerHTML = '<h2 id="sheet-t">Checking\u2026</h2><div class="skeleton"></div><div class="sh-act"><button type="button" class="btn" data-act="sheet-x">Cancel</button></div>';
    try {
      const res = await api('/api/sessions/close', { json: { check: true, sessions: keys.map((k) => { const i = k.indexOf('/'); return { profile: k.slice(0, i), session_id: k.slice(i + 1) }; }) } });
      if ($('#sheet').open) closeSheet(res.results);
    } catch (e) {
      $('#sheet').close();
      if (e.status !== 401) toast(e.message, 'error');
    }
  }
  async function doClose(btn) {
    const rows = S.closeRows || [];
    if (!rows.length || S.closing) return;
    S.closing = true;
    $$('#sheet .btn').forEach((b) => { b.disabled = true; });
    btn.textContent = 'Closing\u2026';
    try {
      const res = await api('/api/sessions/close', { json: { confirm: true, sessions: rows.map((r) => ({ profile: r.profile, session_id: r.session_id, seen: r.seen })) } });
      const left = res.results.filter((r) => !r.ok);
      const done = res.results.length - left.length;
      const windows = res.results.filter((r) => r.ok && r.note).length;
      const one = done === 1 ? res.results.find((r) => r.ok) : null;
      if (done) toast(one ? String(one.detail || 'Closed').replace(/^./, (c) => c.toUpperCase()) : `${done} sessions closed` + (windows ? `; ${windows} terminal window${windows === 1 ? ' stays' : 's stay'} open on the PC` : ''));
      S.sel = null;
      if (left.length) closeSheet(left, 'Something changed or went wrong with ' + (left.length === 1 ? 'this one' : 'these') + (done ? `; ${done} closed.` : '.'));
      else $('#sheet').close();
    } catch (e) {
      $('#sheet').close();
      if (e.status !== 401) toast(e.message, 'error');
    }
    S.closing = false;
    if (!S.authed || !S.route) return;
    if (S.route.view === 'sessions') viewSessions();
    else if (S.route.view === 'detail') { S.sessions = null; loadTranscript(); loadControl(); }
  }

  // ------------------------------------------------------------------ session detail
  function viewDetail(r) {
    const row = (S.sessions || []).find((x) => x.profile === r.profile && x.session_id === r.sid) || null;
    // messages sent from here stay visible (per session, ~10 min) until the transcript shows them
    const pk = r.profile + '/' + r.sid;
    if (!S.pending.has(pk)) S.pending.set(pk, []);
    const pend = S.pending.get(pk);
    const fresh = pend.filter((p) => Date.now() - p.at < 600000);
    pend.splice(0, pend.length, ...fresh);
    S.detail = { profile: r.profile, sid: r.sid, session: row, msgs: [], hasMore: false, loaded: false, pending: pend, err: null, ctl: null };
    setTop({ title: row ? titleOf(row) : 'Session', sub: r.profile, back: true });
    $('#view').innerHTML = `<div class="detail"><div class="meta" id="d-meta"></div><div class="ctl" id="d-ctl" hidden></div>
      <div class="msgs" id="d-msgs"><div class="skeleton"></div><div class="skeleton"></div></div>
      <div id="d-composer" class="composer"></div></div>`;
    renderMeta();
    renderComposer();
    loadTranscript({ initial: true });
    loadControl();
  }

  // what the hub can do with this session: resume (ended), restart under the hub's control (live,
  // not controllable or not in the hub's permission mode), and the attach command of a background
  // session. The mode a resumed / restarted session gets comes from the hub's config (auto or bypass).
  const modeWord = (m) => (m === 'bypassPermissions' ? 'bypass' : m === 'auto' ? 'auto' : '');
  const inMode = (m) => (modeWord(m) ? ` in ${modeWord(m)} mode` : '');
  async function loadControl() {
    const d = S.detail;
    if (!d) return;
    try {
      const c = await api(`/api/sessions/${enc(d.profile)}/${enc(d.sid)}/control`);
      if (S.detail !== d) return;
      d.ctl = c;
    } catch (e) {
      if (e.status === 401 || S.detail !== d) return;
      d.ctl = { err: e.message };
    }
    renderControl();
  }
  function renderControl() {
    const d = S.detail;
    const el = $('#d-ctl');
    if (!d || !el) return;
    const c = d.ctl;
    if (!c || c.err || c.dispatchable === false || d.busyCtl) { el.hidden = !d.busyCtl; return; }
    const pm = c.permission_mode;
    const target = c.target_mode || c.hub_permission_mode;   // the mode the hub starts sessions in
    const modeOk = c.mode_ok != null ? !!c.mode_ok : (target ? pm === target : pm === 'bypassPermissions');
    let html = pm ? `<span class="tag${modeOk ? ' tag-ok' : ''}">${esc(modeWord(pm) || pm)}</span>` : '';
    if (c.live) html += `<span class="tag${c.controllable ? ' tag-ok' : ''}">${c.controllable ? 'controllable' : 'not reachable from the hub'}</span>`;
    let act = '';
    if (!c.live && c.can_resume) {
      act = `<button type="button" class="btn small primary" data-act="resume">${IC.play}Resume live</button>
        <p class="ctl-n">Brings it back as a live background session${esc(inMode(target))}. Text in the message box goes along as its first message.</p>`;
    } else if (c.live && c.can_restart) {
      act = `<button type="button" class="btn small" data-act="restart">${IC.refresh}Restart under the hub</button>
        <p class="ctl-n">${c.controllable ? `It is not running in the hub's permission mode${modeWord(target) ? ` (${esc(modeWord(target))})` : ''}.` : "The hub can't message it."} Restarting stops its process and brings the conversation back live${esc(inMode(target))}, controllable from here.</p>`;
    } else if (c.reason) {
      act = `<p class="ctl-n">${esc(c.reason.charAt(0).toUpperCase() + c.reason.slice(1))}.</p>`;
    }
    if (c.attach) {
      // the profile's alias command when config.json has one, else a command that works as typed
      const cmd = c.attach.alias_command || c.attach.full_command || c.attach.command;
      act += `<div class="attach"><span class="lbl">Attach on the PC</span><code class="mono">${esc(cmd)}</code>
        <button type="button" class="icon-btn" data-act="copy" data-text="${esc(cmd)}" aria-label="Copy command" title="${esc(c.attach.note || c.attach.command)}">${IC.copy}</button></div>`;
    }
    el.innerHTML = html + act;
    el.hidden = !(html + act);
  }
  async function sessionAction(kind, btn) {
    const d = S.detail;
    if (!d) return;
    let body = {};
    if (kind === 'restart') {
      const target = d.ctl && (d.ctl.target_mode || d.ctl.hub_permission_mode);
      if (!window.confirm(`Restart this session${inMode(target)}?\n\nIts process is stopped and the conversation comes back as a live background session that the hub can message. Only works while it is idle.`)) return;
    } else {
      const ta = $('#d-text');
      const text = ta ? ta.value.trim() : '';
      if (text) body = { prompt: text };
    }
    d.busyCtl = true;
    btn.disabled = true;
    btn.textContent = kind === 'restart' ? 'Restarting…' : 'Resuming…';
    try {
      const res = await api(`/api/sessions/${enc(d.profile)}/${enc(d.sid)}/${kind === 'restart' ? 'restart-bypass' : 'resume'}`, { json: body });
      const ta = $('#d-text');
      if (body.prompt && ta) { ta.value = ''; autosize(ta); }
      toast(res.detail || (kind === 'restart' ? 'Restarted' + inMode(res.permission_mode) : 'Resumed'));
      S.sessions = null;
      d.busyCtl = false;
      if (res.session_id && res.session_id !== d.sid && S.detail === d) {
        location.hash = `#/s/${enc(d.profile)}/${enc(res.session_id)}`;
        return;
      }
      for (const ms of [2500, 9000, 17000]) setTimeout(() => { if (S.detail === d) { loadControl(); loadTranscript(); } }, ms);
    } catch (e) {
      d.busyCtl = false;
      if (e.status === 401) return;
      toast(e.message, 'error');
    }
    if (S.detail === d) loadControl();
  }
  const msgKey = (m) => (m.seq != null ? 's' + m.seq : m.uuid + ':' + m.type + ':' + (m.tool_use_id || ''));
  const cmpMsg = (a, b) => String(a.ts || '').localeCompare(String(b.ts || '')) || (a.seq || 0) - (b.seq || 0);
  const nearBottom = () => window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 160;
  const scrollBottom = () => window.scrollTo(0, document.documentElement.scrollHeight);

  async function loadTranscript({ initial = false, older = false } = {}) {
    const d = S.detail;
    if (!d) return;
    let url = `/api/sessions/${enc(d.profile)}/${enc(d.sid)}/transcript?limit=${older ? 100 : 80}`;
    if (older && d.msgs.length) {
      const first = d.msgs[0];
      url += `&before=${enc(first.ts || '')}` + (first.seq != null ? `&before_seq=${first.seq}` : '');
    }
    const stick = initial || nearBottom();
    const prevH = document.documentElement.scrollHeight;
    try {
      const data = await api(url);
      if (S.detail !== d) return;
      d.err = null;
      if (data.session) d.session = data.session;
      const map = new Map(d.msgs.map((m) => [msgKey(m), m]));
      for (const m of data.messages || []) map.set(msgKey(m), m);
      d.msgs = [...map.values()].sort(cmpMsg);
      if (older || initial) d.hasMore = !!data.has_more;
      // a pending (just sent) message disappears once the transcript shows it
      const shown = d.pending.filter((p) => !p.failed && d.msgs.some((m) => m.role === 'user' && [p.text, p.sent].includes(String(m.text || '').trim())));
      for (const p of shown) d.pending.splice(d.pending.indexOf(p), 1);
      d.loaded = true;
    } catch (e) {
      if (e.status === 401 || S.detail !== d) return;
      d.err = e.message;
    }
    renderMeta();
    renderComposer();
    renderMsgs();
    if (older) window.scrollTo(0, window.scrollY + document.documentElement.scrollHeight - prevH);
    else if (stick) scrollBottom();
  }

  function renderMeta() {
    const d = S.detail;
    const el = $('#d-meta');
    if (!d || !el) return;
    const s = d.session;
    setTop({
      title: s ? titleOf(s) : 'Session', sub: s ? `${s.profile} \u00b7 ${home(s.cwd)}` : d.profile, back: true,
      actions: `${s && stateOf(s) !== 'ended' ? `<button type="button" class="btn small" data-act="close-one" data-key="${esc(d.profile + '/' + d.sid)}">${IC.x}Close</button>` : ''}
        <button type="button" class="icon-btn" data-act="reload" aria-label="Refresh">${IC.refresh}</button>`,
    });
    if (!s) { el.innerHTML = `<span class="tag">${esc(d.profile)}</span><span class="mono">${esc(d.sid)}</span>`; return; }
    const st = stateOf(s);
    const when = s.live ? (s.started_at ? 'started ' + ago(s.started_at) : '') : (s.last_activity ? 'last active ' + ago(s.last_activity) : '');
    el.innerHTML = `${badge(st)}${s.can_send ? '' : '<span class="tag">View-only</span>'}`
      + (s.closed_at ? '<span class="tag">closed</span>' : '')
      + (st === 'idle' && s.ui_note ? `<span class="tag">${esc(s.ui_note)}</span>` : '')
      + (s.kind && s.kind !== 'interactive' ? `<span class="tag">${esc(s.kind)}</span>` : '')
      + (s.git_branch && s.git_branch !== 'HEAD' ? `<span class="tag">${esc(s.git_branch)}</span>` : '')
      + (s.model ? `<span class="tag">${esc(String(s.model).replace(/^claude-/, ''))}</span>` : '')
      + (when ? `<span>${esc(when)}</span>` : '')
      + (!s.live && st !== 'ended' ? `<span class="tag">${s.parked ? 'parked, no process' : 'no process'}</span>` : '')
      + (st === 'needs_you' && (reasonOf(s) || s.attention_detail) ? `<div class="attn-line">${esc([reasonOf(s), s.attention_detail].filter(Boolean).join(': '))}</div>` : '')
      + (s.cwd ? `<span class="mono">${esc(s.cwd)}</span>` : '');
  }

  function buildItems(msgs) {
    const items = [];
    const byId = new Map();
    let group = null;
    const flush = () => { if (group) items.push(group); group = null; };
    for (const m of msgs) {
      const isTool = m.role === 'tool' || m.type === 'tool_use' || m.type === 'tool_result' || m.type === 'thinking';
      if (isTool) {
        if (m.type === 'tool_result' && m.tool_use_id && byId.has(m.tool_use_id)) {
          const t = byId.get(m.tool_use_id);
          t.output = m.text; t.error = !!m.is_error;
          continue;
        }
        if (!group) group = { kind: 'tools', k: 'g' + msgKey(m), tools: [] };
        if (m.type === 'tool_result') {
          group.tools.push({ k: 'r' + msgKey(m), name: m.tool_name || 'result', output: m.text, error: !!m.is_error });
        } else {
          const t = { k: m.tool_use_id || 't' + msgKey(m), name: m.type === 'thinking' ? 'thinking' : m.tool_name || 'tool', input: m.text, thinking: m.type === 'thinking', output: null };
          if (m.tool_use_id) byId.set(m.tool_use_id, t);
          group.tools.push(t);
        }
        continue;
      }
      flush();
      if (m.role === 'user' && m.type === 'text') items.push({ kind: 'user', m });
      else if (m.role === 'assistant' && m.type === 'text') items.push({ kind: 'assistant', m });
      else items.push({ kind: 'system', m });
    }
    flush();
    return items;
  }
  function toolArg(t) {
    if (t.thinking) return oneLine(t.input, 140);
    const j = tryJson(t.input);
    if (j && typeof j === 'object') {
      for (const k of ['command', 'file_path', 'path', 'pattern', 'url', 'query', 'description', 'prompt', 'skill', 'subject', 'name']) {
        if (typeof j[k] === 'string' && j[k]) return oneLine(j[k], 160);
      }
    }
    return oneLine(t.input ?? t.output, 160);
  }
  function prettyInput(s) {
    const j = tryJson(s);
    return j ? JSON.stringify(j, null, 2) : String(s ?? '');
  }
  function toolHtml(t) {
    const both = t.input != null && t.output != null;
    return `<details class="tool" data-k="${esc(t.k)}"><summary><span class="tn">${esc(t.name)}</span><span class="ta">${esc(toolArg(t))}</span>${t.error ? '<span class="err">error</span>' : ''}</summary>`
      + (t.input != null && t.input !== '' ? `${both ? '<div class="lbl">Input</div>' : ''}<pre>${esc(prettyInput(t.input))}</pre>` : '')
      + (t.output != null ? `<div class="lbl">Output</div><pre>${esc(t.output || '(empty)')}</pre>` : '')
      + '</details>';
  }
  function longText(text, limit, render) {
    const s = String(text ?? '');
    if (s.length <= limit) return render(s);
    const cut = s.lastIndexOf('\n', limit) > limit * 0.6 ? s.lastIndexOf('\n', limit) : limit;
    return render(s.slice(0, cut)) + `<details class="more"><summary class="muted">Show ${int(s.length - cut)} more characters</summary>${render(s.slice(cut))}</details>`;
  }
  function itemHtml(it) {
    if (it.kind === 'tools') {
      const calls = it.tools.filter((t) => !t.thinking);
      const names = [...new Set(calls.map((t) => t.name))];
      const label = calls.length ? `${calls.length} tool call${calls.length === 1 ? '' : 's'}` : 'Thinking';
      return `<details class="tools" data-k="${esc(it.k)}"><summary><span>${label}</span><span class="names">${esc(names.join(', '))}</span>`
        + `${it.tools.some((t) => t.error) ? '<span class="err">error</span>' : ''}</summary><div class="tools-list">${it.tools.map(toolHtml).join('')}</div></details>`;
    }
    const m = it.m;
    if (it.kind === 'user') {
      return `<div class="msg user"><div class="when">${esc(clock(m.ts))}</div><div class="body">${longText(m.text, 1500, esc)}</div></div>`;
    }
    if (it.kind === 'assistant') {
      return `<div class="msg assistant"><div class="when">${esc(clock(m.ts))}</div><div class="body">${longText(m.text, 6000, md)}</div></div>`;
    }
    if (m.type === 'compact_summary') {
      return `<details class="tools" data-k="c${esc(msgKey(m))}"><summary><span>Conversation compacted</span></summary><div class="tools-list"><pre class="tool">${esc(m.text)}</pre></div></details>`;
    }
    const text = oneLine(m.text, 200) || String(m.type || '').replace(/_/g, ' ');
    return `<div class="msg system">${m.type === 'command' ? '\u203a ' : ''}${esc(text)}</div>`;
  }
  function renderMsgs() {
    const d = S.detail;
    const box = $('#d-msgs');
    if (!d || !box) return;
    const open = new Set($$('details[open]', box).map((el) => el.dataset.k).filter(Boolean));
    let html = d.err ? errBox(d.err) : '';
    if (d.hasMore) html += '<button type="button" class="btn small more-btn" data-act="older">Load earlier messages</button>';
    const items = buildItems(d.msgs);
    html += items.map(itemHtml).join('');
    html += d.pending.map((p) => `<div class="msg user pending"><div class="when">${esc(p.status)}</div><div class="body">${esc(p.text)}</div></div>`).join('');
    if (!items.length && !d.pending.length && d.loaded) {
      html += `<div class="empty"><b>No transcript yet</b>${d.session && d.session.live
        ? 'Messages show up here once the hub ingests them (about a minute behind).' : 'Nothing has been ingested for this session yet.'}</div>`;
    }
    box.innerHTML = html;
    for (const el of $$('details[data-k]', box)) if (open.has(el.dataset.k)) el.open = true;
  }
  function renderComposer() {
    const d = S.detail;
    const el = $('#d-composer');
    if (!d || !el) return;
    const s = d.session;
    if (!s || !s.can_send) {
      const why = !s
        ? 'This session is not in the hub roster yet.'
        : s.live
          ? 'This live session has no messaging endpoint registered with the hub (it probably started before the hub hooks were installed). Reply from its terminal, or use Restart under the hub above.'
          : "This session can't be messaged from here.";
      el.className = 'composer locked';
      el.dataset.ready = '';
      el.innerHTML = `<div class="why">${IC.lock}<div><b>View-only.</b> ${esc(why)}</div></div>`;
      return;
    }
    const prof = S.profiles.find((p) => p.id === s.profile) || {};
    const hint = s.send_via === 'pipe' || s.live
      ? 'Goes straight into the live session.'
      : prof.logged_in === false
        ? `Not running, and the ${s.profile} account's Claude CLI is not signed in on the PC: resuming it will likely fail.`
        : 'Not running: sending brings it back with your message as a live background session, in the mode the hub starts sessions in.';
    if (el.dataset.ready === '1') { $('#d-hint').textContent = hint; return; }
    el.className = 'composer';
    el.dataset.ready = '1';
    el.innerHTML = `<form class="row" data-form="send"><label class="sr" for="d-text">Message</label>
      <textarea id="d-text" rows="1" placeholder="Message Claude\u2026" enterkeyhint="send"></textarea>
      <button class="send" type="submit" aria-label="Send" disabled>${IC.send}</button></form><div class="hint" id="d-hint">${esc(hint)}</div>`;
  }
  function autosize(ta) {
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight + 2, window.innerHeight * 0.4) + 'px';
  }
  async function doSend(form) {
    const d = S.detail;
    const ta = $('#d-text');
    const btn = $('.send', form);
    const text = ta.value.trim();
    if (!d || !text) return;
    btn.disabled = true;
    const p = { text, status: 'Sending\u2026', failed: false, at: Date.now() };
    d.pending.push(p);
    ta.value = '';
    autosize(ta);
    renderMsgs();
    scrollBottom();
    try {
      const res = await api(`/api/sessions/${enc(d.profile)}/${enc(d.sid)}/send`, { json: { text } });
      p.sent = String(res.text || text).trim();   // with the hub's first line, as the transcript will show it
      p.status = res.via === 'pipe' ? 'Delivered' : res.via === 'resume' ? 'Resumed with it' : 'Sent';
      if (res.via === 'resume' && res.session_id && res.session_id !== d.sid && S.detail === d) {
        d.pending.splice(d.pending.indexOf(p), 1);   // it continues as a copy under a new id
        toast(res.detail || 'Resumed');
        S.sessions = null;
        location.hash = `#/s/${enc(d.profile)}/${enc(res.session_id)}`;
        return;
      }
    } catch (e) {
      if (e.status === 401) return;
      p.status = 'Not sent: ' + e.message;
      p.failed = true;
      if (!ta.value) { ta.value = text; autosize(ta); }
      toast('Not sent: ' + e.message, 'error');
    }
    if (S.detail !== d) return;
    renderMsgs();
    btn.disabled = !ta.value.trim();
    setTimeout(() => S.detail === d && loadTranscript(), 5000);
  }

  // ------------------------------------------------------------------ markdown (safe subset)
  function inline(s) {
    return String(s).split(/(`[^`\n]+`)/).map((part, i) => {
      if (i % 2) return `<code>${esc(part.slice(1, -1))}</code>`;
      return esc(part)
        .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
        .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    }).join('');
  }
  const LIST_RE = /^\s*([-*+]|\d+[.)])\s+/;
  function md(src) {
    const lines = String(src ?? '').replace(/\r\n?/g, '\n').split('\n');
    let html = '';
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const fence = line.match(/^\s*(`{3,}|~{3,})/);
      if (fence) {
        const buf = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith(fence[1])) buf.push(lines[i++]);
        i++;
        html += `<pre><code>${esc(buf.join('\n'))}</code></pre>`;
        continue;
      }
      if (!line.trim()) { i++; continue; }
      const h = line.match(/^\s*#{1,6}\s+(.*)$/);
      if (h) { html += `<h4>${inline(h[1])}</h4>`; i++; continue; }
      if (/^\s*\|/.test(line)) {
        const buf = [];
        while (i < lines.length && /^\s*\|/.test(lines[i])) buf.push(lines[i++]);
        html += `<pre>${esc(buf.join('\n'))}</pre>`;
        continue;
      }
      if (LIST_RE.test(line)) {
        const ordered = /^\s*\d/.test(line);
        const lis = [];
        while (i < lines.length && LIST_RE.test(lines[i])) {
          let item = lines[i++].replace(LIST_RE, '');
          while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !LIST_RE.test(lines[i])) item += ' ' + lines[i++].trim();
          lis.push(`<li>${inline(item)}</li>`);
        }
        html += ordered ? `<ol>${lis.join('')}</ol>` : `<ul>${lis.join('')}</ul>`;
        continue;
      }
      const buf = [lines[i++]];
      while (i < lines.length && lines[i].trim() && !/^\s*(`{3}|~{3}|#{1,6}\s|\|)/.test(lines[i]) && !LIST_RE.test(lines[i])) buf.push(lines[i++]);
      html += `<p>${buf.map(inline).join('<br>')}</p>`;
    }
    return html;
  }

  // ------------------------------------------------------------------ dispatch: new job (now, later, repeating) + jobs
  // Every job runs as a live background session under one of the accounts the hub may dispatch to
  // (GET /api/dispatch, from the hub's config.json: profiles with dispatch on), in the permission mode
  // the hub is configured for (auto or bypass). The queue waits for RAM, board claims and pauses.
  const JSTATE = { queued: 'Queued', starting: 'Starting', running: 'Running', done: 'Done', failed: 'Failed', cancelled: 'Cancelled' };
  const JACTIVE = ['queued', 'starting', 'running'];
  const jbadge = (st) => `<span class="badge j-${esc(st)}">${esc(JSTATE[st] || st || '?')}</span>`;
  const WHENS = [['now', 'Now'], ['later', 'Later'], ['repeat', 'Repeat']];
  const LATER = [['in 1h', 'In 1 hour'], ['in 2h', 'In 2 hours'], ['tonight', 'Tonight']];
  const REPEATS = [['hourly', 'Every hour'], ['daily', 'Daily at\u2026'], ['weekdays', 'Weekdays at\u2026']];
  const PRIOS = [['-1', 'Low'], ['0', 'Normal'], ['1', 'High']];
  const PRIO_LABEL = { '-1': 'low', '1': 'high' };
  const MODELS = [['', 'Account default'], ['opus', 'Opus'], ['sonnet', 'Sonnet'], ['haiku', 'Haiku']];
  const DF0 = { profile: '', cwd: '', prompt: '', title: '', when: 'now', atPreset: '', at: '', repeat: 'daily', rtime: '09:00', priority: '0', maxrt: '', retries: '0', model: '' };
  // the Folder field's hint until the account's recent folders load (then the most recent one is
  // the placeholder and is used when the field is left empty); the hint itself is never submitted
  const CWD_HINT = 'C:\\Users\\you\\project';
  const dform = () => (S.dform || (S.dform = { ...DF0 }));
  const radios = (name, opts, cur, extra = '') => `<div class="seg tight${extra}" role="radiogroup">${opts.map(([v, l]) => `<label>
      <input type="radio" name="${esc(name)}" value="${esc(v)}"${String(cur) === v ? ' checked' : ''}><span class="opt"><b>${esc(l)}</b></span></label>`).join('')}</div>`;

  function setJobsCount(n) {
    S.activeJobs = Math.max(0, n | 0);
    const b = $('#jobs-n');
    if (!b) return;
    b.textContent = S.activeJobs > 99 ? '99+' : String(S.activeJobs);
    b.hidden = !S.activeJobs;
  }
  function dswitch(which) {
    return `<div class="chips dsw" role="tablist"><a class="chip${which === 'new' ? ' on' : ''}" href="#/dispatch" role="tab">New job</a>
      <a class="chip${which === 'jobs' ? ' on' : ''}" href="#/jobs" role="tab">Jobs${S.activeJobs ? `<span class="n">${S.activeJobs}</span>` : ''}</a></div>`;
  }
  function pausedHtml() {
    const i = S.dinfo;
    let html = '';
    if (S.dinfoErr) html += errBox(S.dinfoErr);
    else if (i && i.available === false) html += errBox('The dispatcher queue is not available on the hub' + (i.error ? ` (${i.error})` : '') + '. Start now still works from Sessions.');
    else if (i && i.enabled === false) html += '<div class="note warn-note">The dispatcher is off (<code>dispatch_enabled</code> is false in config.json): jobs are queued but nothing starts until it is turned back on.</div>';
    const ps = (i && i.pauses) || [];
    if (ps.length) {
      html += `<div class="paused-box">${ps.map((p) => `<div class="paused"><span class="pz-dot" aria-hidden="true"></span>
        <div class="pz-main"><b>${esc(p.profile)}</b> paused until ${esc(clock(p.until_ts || p.until) || '?')}
        ${p.reason ? `<div class="pz-r">${esc(oneLine(p.reason, 180))}</div>` : ''}</div>
        <button type="button" class="btn small" data-act="unpause" data-p="${esc(p.profile)}">Lift</button></div>`).join('')}</div>`;
    }
    return html;
  }
  async function loadDinfo() {
    try {
      const [info, active] = await Promise.all([api('/api/dispatch'), api('/api/jobs?status=active&limit=200').catch(() => null)]);
      S.dinfo = info;
      S.dinfoErr = null;
      if (info && info.capacity) S.capacity = info.capacity;
      if (Array.isArray(active)) setJobsCount(active.length);
    } catch (e) {
      if (e.status === 401) return;
      S.dinfoErr = e.message;
    }
  }
  // the accounts the hub may dispatch to: the Dispatch info when it is loaded, else the profile
  // list's own `dispatch` flag (both come from the hub's config.json)
  function dprofiles() {
    if (S.dinfo && Array.isArray(S.dinfo.profiles)) return S.dinfo.profiles;
    return S.profiles.filter((p) => p.dispatch !== false);
  }
  function accountsHtml() {
    const f = dform();
    const profs = dprofiles();
    const usable = profs.filter((p) => p.logged_in !== false);
    if (!usable.some((p) => p.id === f.profile)) f.profile = (usable[0] || {}).id || '';
    if (!profs.length) {
      return `<div class="seg" id="f-accounts"><div class="note warn-note">No account is set up for dispatch. On the PC, set <code>"dispatch": true</code> for a profile in the hub's config.json.</div></div>`;
    }
    return `<div class="seg" id="f-accounts">${profs.map((p) => {
      const off = p.logged_in === false;
      const sub = off ? 'CLI not signed in on this PC' : p.paused ? `paused until ${clock(p.paused.until_ts || p.paused.until)}` : (p.account || p.alias || '');
      return `<label><input type="radio" name="profile" value="${esc(p.id)}"${p.id === f.profile ? ' checked' : ''}${off ? ' disabled' : ''}>
        <span class="opt${off ? ' off' : ''}${p.paused ? ' pz' : ''}"><b>${esc(p.id)}</b><span>${esc(sub)}</span></span></label>`;
    }).join('')}</div>`;
  }
  // what the note under the Dispatch form says about the permission mode (from GET /api/dispatch)
  function modeNoteHtml() {
    const m = modeWord(S.dinfo && S.dinfo.permission_mode);
    const how = m === 'bypass' ? 'in <b>bypass</b> mode under the chosen account: no permission stops'
      : m === 'auto' ? 'in <b>auto</b> mode under the chosen account: Claude Code runs what it judges safe by itself and can still stop on a permission prompt (it then shows as Needs you)'
        : 'under the chosen account, in the permission mode set in the hub\u2019s config.json';
    return `Runs as a live background session ${how}; the hub can message it, and <code>claude attach &lt;id&gt;</code> opens it in a terminal on the PC. Queued jobs wait for free memory, a free folder on the board and an account that isn't paused.`;
  }
  function goLabel(f) {
    return f.when === 'later' ? 'Schedule' : f.when === 'repeat' ? 'Create repeating job' : 'Start now';
  }
  function renderDispatch() {
    const v = $('#view');
    const f = dform();
    v.innerHTML = `${dswitch('new')}<div class="cap-slot">${capacityHtml()}</div><div id="f-paused">${pausedHtml()}</div>
      <form class="form" data-form="dispatch" autocomplete="off" novalidate>
      <div class="field"><span class="label">Account</span>${accountsHtml()}</div>
      <div class="field"><label for="f-cwd">Folder</label>
        <input class="input mono" id="f-cwd" name="cwd" value="${esc(f.cwd)}" placeholder="${esc(CWD_HINT)}" autocapitalize="off" autocorrect="off" spellcheck="false">
        <div class="recent" id="f-recent" hidden></div></div>
      <div class="field"><label for="f-prompt">Prompt</label>
        <textarea id="f-prompt" name="prompt" placeholder="What should Claude do?">${esc(f.prompt)}</textarea></div>
      <div class="field"><label for="f-title">Title <span class="opt-l">optional</span></label>
        <input class="input" id="f-title" name="title" maxlength="200" value="${esc(f.title)}" placeholder="Shown in Sessions and Jobs"></div>
      <div class="field"><span class="label">When</span>${radios('when', WHENS, f.when)}
        <div class="when-box" id="f-later"${f.when === 'later' ? '' : ' hidden'}>
          <div class="chips">${LATER.map(([v2, l]) => `<button type="button" class="chip${f.atPreset === v2 ? ' on' : ''}" data-act="at-preset" data-v="${esc(v2)}">${esc(l)}</button>`).join('')}</div>
          <label class="sr" for="f-at">Date and time</label>
          <input class="input" type="datetime-local" id="f-at" name="at" value="${esc(f.at)}">
          <p class="hint-s">Pick a preset or a date and time (this phone's time zone).</p></div>
        <div class="when-box" id="f-repeat"${f.when === 'repeat' ? '' : ' hidden'}>${radios('repeat', REPEATS, f.repeat)}
          <div id="f-rtime-box"${f.repeat === 'hourly' ? ' hidden' : ''}><label class="sr" for="f-rtime">Time</label>
          <input class="input" type="time" id="f-rtime" name="rtime" value="${esc(f.rtime || '09:00')}">
          <p class="hint-s">PC local time. Each run is its own job in Jobs.</p></div></div></div>
      <div class="field"><span class="label">Priority</span>${radios('priority', PRIOS, f.priority)}</div>
      <details class="adv"${f.maxrt || f.model || f.retries !== '0' ? ' open' : ''}><summary>More options</summary>
        <div class="row2">
          <div class="field"><label for="f-maxrt">Max runtime (min)</label>
            <input class="input" type="number" inputmode="numeric" min="1" max="10080" id="f-maxrt" name="maxrt" value="${esc(f.maxrt)}" placeholder="No limit"></div>
          <div class="field"><label for="f-retries">Retries</label>
            <select id="f-retries" name="retries">${['0', '1', '2', '3'].map((n) => `<option value="${n}"${f.retries === n ? ' selected' : ''}>${n === '0' ? 'None' : n}</option>`).join('')}</select></div>
        </div>
        <div class="field"><label for="f-model">Model</label>
          <select id="f-model" name="model">${MODELS.map(([v2, l]) => `<option value="${esc(v2)}"${f.model === v2 ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select></div>
      </details>
      <button class="btn primary block" type="submit" id="f-go">${esc(goLabel(f))}</button>
      <p class="note" id="f-mode-note">${modeNoteHtml()}</p></form>`;
    loadRecentDirs(f.profile);
  }
  function refreshDispatchBits() {
    for (const el of $$('.cap-slot')) el.innerHTML = capacityHtml();
    const p = $('#f-paused');
    if (p) p.innerHTML = pausedHtml();
    const acc = $('#f-accounts');
    if (acc) acc.outerHTML = accountsHtml();
    const note = $('#f-mode-note');
    if (note) note.innerHTML = modeNoteHtml();
    const sw = $('.dsw');
    if (sw) sw.outerHTML = dswitch(S.route && S.route.view === 'jobs' ? 'jobs' : 'new');
  }
  async function viewDispatch() {
    setTop({ title: 'Dispatch', actions: `<button type="button" class="icon-btn" data-act="reload" aria-label="Refresh">${IC.refresh}</button>` });
    const seq = S.seq;
    if (!S.profiles.length) await ensureProfiles().catch(() => {});
    if (seq !== S.seq) return;
    renderDispatch();
    await loadDinfo();
    if (seq !== S.seq) return;
    refreshDispatchBits();
  }
  async function loadRecentDirs(profile) {
    const box = $('#f-recent');
    if (!box) return;
    try {
      const rows = await api(`/api/cwds?limit=8&profile=${enc(profile || '')}`);
      const b = $('#f-recent');
      if (!b) return;
      const cur = ($('#f-cwd') || {}).value || '';
      b.innerHTML = rows.map((r) => `<button type="button" data-act="pick-cwd" data-cwd="${esc(r.cwd)}"${r.cwd === cur ? ' class="on"' : ''}>${esc(home(r.cwd))}</button>`).join('');
      b.hidden = !rows.length;
      if (!cur && rows.length) $('#f-cwd').placeholder = rows[0].cwd;
    } catch { box.hidden = true; }
  }
  function saveDform(form) {
    const f = dform();
    const fd = new FormData(form);
    for (const k of ['profile', 'cwd', 'prompt', 'title', 'when', 'at', 'repeat', 'rtime', 'priority', 'maxrt', 'retries', 'model']) {
      const val = fd.get(k);
      if (val !== null) f[k] = String(val);
    }
    return f;
  }
  function syncDispatchForm(form) {
    const f = saveDform(form);
    const later = $('#f-later');
    const rep = $('#f-repeat');
    if (later) later.hidden = f.when !== 'later';
    if (rep) rep.hidden = f.when !== 'repeat';
    const rt = $('#f-rtime-box');
    if (rt) rt.hidden = f.repeat === 'hourly';
    const go = $('#f-go');
    if (go && !go.disabled) go.textContent = goLabel(f);
  }
  function dispatchBody() {
    const f = dform();
    const ph = ($('#f-cwd') || {}).placeholder || '';
    const body = {
      profile: f.profile, cwd: f.cwd.trim() || (ph === CWD_HINT ? '' : ph), prompt: f.prompt.trim(),
      priority: parseInt(f.priority, 10) || 0, retries: parseInt(f.retries, 10) || 0,
    };
    if (f.title.trim()) body.title = f.title.trim();
    if (f.maxrt && parseInt(f.maxrt, 10) > 0) body.max_runtime_min = parseInt(f.maxrt, 10);
    if (f.model) body.model = f.model;
    if (!body.profile) return { error: 'Pick an account.' };
    if (!body.cwd || !body.prompt) return { error: 'Pick a folder and write a prompt.' };
    if (f.when === 'later') {
      if (f.atPreset) body.when = f.atPreset;
      else if (f.at) {
        const d = new Date(f.at);
        if (isNaN(d)) return { error: 'That date and time is not valid.' };
        if (d.getTime() < Date.now() - 60000) return { error: 'That time is in the past.' };
        body.when = d.toISOString();
      } else return { error: 'Pick when it should run.' };
    } else if (f.when === 'repeat') {
      if (f.repeat === 'hourly') body.recurrence = 'every 1h';
      else {
        if (!/^\d{1,2}:\d\d$/.test(f.rtime || '')) return { error: 'Pick a time for the repeating job.' };
        body.recurrence = `${f.repeat} ${f.rtime}`;
      }
    }
    return { body };
  }
  async function doDispatch(form) {
    saveDform(form);
    const { body, error } = dispatchBody();
    if (error) { toast(error, 'error'); return; }
    const cap = S.capacity || {};
    if (!body.when && !body.recurrence && cap.level === 'critical'
        && !window.confirm(`Memory is critical (${cap.available_gb} GB free).\n${cap.advice || ''}\n\nQueue it anyway? It starts once memory frees up.`)) return;
    const btn = $('#f-go');
    btn.disabled = true;
    btn.textContent = body.when || body.recurrence ? 'Saving\u2026' : 'Starting\u2026';
    try {
      const res = await api('/api/dispatch', { json: body });
      const job = res.job || {};
      const f = dform();
      f.prompt = ''; f.title = ''; f.atPreset = ''; f.at = '';
      S.jobs = null;
      S.sessions = null;
      if (res.started && job.session_id) {
        toast(`Started job #${job.id}` + (job.title ? `: ${oneLine(job.title, 60)}` : ''));
        location.hash = `#/s/${enc(job.profile || body.profile)}/${enc(job.session_id)}`;
        return;
      }
      toast(`Job #${job.id}: ${res.detail || job.status}`, job.status === 'failed' ? 'error' : '');
      S.jobsFilter = job.status === 'failed' ? 'failed' : 'active';
      location.hash = '#/jobs';
    } catch (e) {
      if (e.status === 401) return;
      toast(e.message, 'error');
      btn.disabled = false;
      btn.textContent = goLabel(dform());
    }
  }

  // ------------------------------------------------------------------ jobs
  function viewJobs() {
    setTop({
      title: 'Jobs',
      actions: `<button type="button" class="icon-btn" data-act="reload" aria-label="Refresh">${IC.refresh}</button>
                <a class="icon-btn accent" href="#/dispatch" aria-label="New job">${IC.plus}</a>`,
    });
    renderJobs();
    loadJobs();
    loadDinfo().then(() => { if (S.route && S.route.view === 'jobs') refreshDispatchBits(); });
  }
  async function loadJobs() {
    const f = S.jobsFilter;
    try {
      const rows = await api(`/api/jobs?limit=100${f === 'all' ? '' : '&status=' + enc(f)}`);
      if (f !== S.jobsFilter) return;
      S.jobs = rows;
      S.jobsErr = null;
      if (f === 'active') setJobsCount(rows.length);
    } catch (e) {
      if (e.status === 401) return;
      S.jobsErr = e.message;
    }
    if (S.route && S.route.view === 'jobs') renderJobs();
  }
  function jobWhen(j) {
    if (j.status === 'queued') return j.not_before ? 'starts ' + clock(j.not_before) : 'next up';
    if (j.status === 'running' || j.status === 'starting') return j.started_at ? 'started ' + ago(j.started_at) : 'starting';
    return ago(j.finished_at || j.updated_at || j.created_at);
  }
  function jobCard(j) {
    const st = j.status || '?';
    const title = j.title || oneLine(j.prompt, 90) || 'Job #' + j.id;
    const bits = [`#${j.id}`, j.profile];
    if (j.recurrence) bits.push('repeats ' + j.recurrence);
    if (j.priority) bits.push('priority ' + (PRIO_LABEL[String(j.priority)] || j.priority));
    if (j.max_runtime_min) bits.push(`max ${j.max_runtime_min} min`);
    if (j.retries) bits.push(`attempt ${j.attempts || 0} of ${(j.retries || 0) + 1}`);
    if (j.mode === 'headless') bits.push('headless');
    const live = st === 'running' || st === 'starting';
    let act = '';
    if (j.session_id) act += `<a class="btn small" href="#/s/${enc(j.profile)}/${enc(j.session_id)}">Open session</a>`;
    if (JACTIVE.includes(st)) act += `<button type="button" class="btn small" data-act="job-cancel" data-id="${esc(j.id)}">${st === 'queued' ? 'Cancel' : 'Cancel job'}</button>`;
    if (live && j.session_id) act += `<button type="button" class="btn small danger" data-act="job-stop" data-id="${esc(j.id)}">Cancel + stop session</button>`;
    return `<div class="card job st-${esc(st)}">
      <div class="r1">${jbadge(st)}<span class="t">${esc(title)}</span><span class="time">${esc(jobWhen(j))}</span></div>
      ${j.cwd ? `<div class="cwd mono">${esc(home(j.cwd))}</div>` : ''}
      <div class="jmeta">${esc(bits.filter(Boolean).join(' \u00b7 '))}</div>
      ${j.waiting_reason && (st === 'queued' || st === 'starting') ? `<div class="last attn">Waiting: ${esc(oneLine(j.waiting_reason, 240))}</div>` : ''}
      ${j.error ? `<div class="last bad">${esc(oneLine(j.error, 320))}</div>` : j.result ? `<div class="last">${esc(oneLine(j.result, 320))}</div>` : ''}
      ${live && j.bg_id ? `<div class="jmeta mono">claude attach ${esc(j.bg_id)}</div>` : ''}
      ${act ? `<div class="jact">${act}</div>` : ''}</div>`;
  }
  function renderJobs() {
    const v = $('#view');
    const chips = [['active', 'Active'], ['done', 'Done'], ['failed', 'Failed'], ['all', 'All']]
      .map(([k, l]) => `<button type="button" class="chip${S.jobsFilter === k ? ' on' : ''}" data-act="jobs-filter" data-f="${k}">${l}${k === 'active' && S.activeJobs ? `<span class="n">${S.activeJobs}</span>` : ''}</button>`).join('');
    let body;
    if (S.jobsErr && !S.jobs) body = errBox(S.jobsErr);
    else if (!S.jobs) body = '<div class="skeleton"></div>'.repeat(3);
    else if (!S.jobs.length) {
      body = `<div class="empty"><b>${S.jobsFilter === 'active' ? 'Nothing queued or running' : 'No jobs here'}</b>Start work on the PC from <a class="lnk" href="#/dispatch">New job</a>: now, later or on a schedule.</div>`;
    } else body = (S.jobsErr ? errBox(S.jobsErr) : '') + S.jobs.map(jobCard).join('');
    v.innerHTML = `${dswitch('jobs')}<div class="cap-slot">${capacityHtml()}</div><div id="f-paused">${pausedHtml()}</div>
      <div class="chips">${chips}</div>${body}`;
  }
  async function cancelJob(id, stop) {
    const msg = stop ? `Cancel job #${id} and stop its session?\n\nThe conversation stays resumable from Sessions.`
      : `Cancel job #${id}?` + ((S.jobs || []).some((j) => String(j.id) === String(id) && j.recurrence) ? '\n\nA repeating job stops repeating.' : '');
    if (!window.confirm(msg)) return;
    try {
      const res = await api(`/api/jobs/${enc(id)}/cancel`, { json: { stop_session: !!stop } });
      toast(`Job #${id} cancelled` + (res.detail ? ': ' + oneLine(res.detail, 120) : ''));
    } catch (e) { if (e.status !== 401) toast(e.message, 'error'); return; }
    loadJobs();
    loadDinfo().then(() => { if (S.route && (S.route.view === 'jobs' || S.route.view === 'dispatch')) refreshDispatchBits(); });
  }
  async function unpause(profile) {
    if (!window.confirm(`Lift the pause on ${profile}? Queued jobs for it can start again right away.`)) return;
    try {
      await api('/api/pauses', { json: { profile, action: 'unpause' } });
      toast(`${profile} is no longer paused`);
    } catch (e) { if (e.status !== 401) toast(e.message, 'error'); return; }
    await loadDinfo();
    if (S.route && (S.route.view === 'jobs' || S.route.view === 'dispatch')) refreshDispatchBits();
  }

  // ------------------------------------------------------------------ search
  function viewSearch(r) {
    const q = r.q.get('q') || '';
    const p = r.q.get('p') || '';
    setTop({ title: 'Search' });
    $('#view').innerHTML = `<div class="searchbar"><form class="wrap" data-form="search" role="search">${IC.search}
      <label class="sr" for="q">Search transcripts</label>
      <input class="input" id="q" type="search" placeholder="Search every transcript" value="${esc(q)}" enterkeyhint="search" autocomplete="off" autocapitalize="off" spellcheck="false"></form>
      <div class="chips" id="s-chips"></div></div><div id="s-results"></div>`;
    renderSearchChips(p);
    ensureProfiles().then(() => renderSearchChips(p)).catch(() => {});
    if (q) runSearch(q, p);
    else $('#s-results').innerHTML = '<div class="empty"><b>Search all sessions</b>Every account, every transcript. Try a file name, an error message or a phrase.</div>';
    if (!q && !coarse) $('#q').focus();
  }
  function renderSearchChips(p) {
    const box = $('#s-chips');
    if (!box) return;
    box.innerHTML = [['', 'All accounts'], ...S.profiles.map((x) => [x.id, x.id])]
      .map(([id, l]) => `<button type="button" class="chip${id === p ? ' on' : ''}" data-act="sprofile" data-p="${esc(id)}">${esc(l)}</button>`).join('');
  }
  function searchState() {
    const q = ($('#q') || {}).value || '';
    const on = $('#s-chips .chip.on');
    return { q: q.trim(), p: on ? on.dataset.p : '' };
  }
  function syncSearchHash({ q, p }) {
    const qs = new URLSearchParams();
    if (q) qs.set('q', q);
    if (p) qs.set('p', p);
    const h = '#/search' + (qs.toString() ? '?' + qs : '');
    if (location.hash !== h) history.replaceState(null, '', h);
  }
  function highlight(text, q) {
    const terms = q.split(/[^\p{L}\p{N}]+/u).filter((t) => t.length > 1 && !/^(AND|OR|NOT)$/.test(t));
    let out = esc(text);
    if (!terms.length) return out;
    const rx = new RegExp('(' + terms.map((t) => esc(t).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'gi');
    return out.replace(rx, '<mark>$1</mark>');
  }
  async function runSearch(q, p) {
    const box = $('#s-results');
    if (!box) return;
    if (!q) { box.innerHTML = ''; return; }
    const seq = ++S.searchSeq;
    box.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div>';
    try {
      const rows = await api(`/api/search?limit=50&q=${enc(q)}${p ? '&profile=' + enc(p) : ''}`);
      if (seq !== S.searchSeq || !$('#s-results')) return;
      if (!rows.length) { box.innerHTML = `<div class="empty"><b>No matches</b>Nothing found for \u201c${esc(q)}\u201d.</div>`; return; }
      box.innerHTML = `<p class="muted">${rows.length}${rows.length >= 50 ? '+' : ''} match${rows.length === 1 ? '' : 'es'}</p>` + rows.map((r) => `
        <a class="card hit" href="#/s/${enc(r.profile)}/${enc(r.session_id)}">
          <div class="r1"><span class="t">${esc(r.title || 'Session ' + String(r.session_id).slice(0, 8))}</span><span class="time muted">${esc(ago(r.ts))}</span></div>
          <div class="meta2">${esc(r.profile)} \u00b7 ${esc(r.role || '')}${r.cwd ? ' \u00b7 ' + esc(home(r.cwd)) : ''}</div>
          <div class="snip">${highlight(oneLine(r.snippet, 600), q)}</div></a>`).join('');
    } catch (e) {
      if (e.status === 401 || seq !== S.searchSeq) return;
      box.innerHTML = errBox(e.message);
    }
  }

  // ------------------------------------------------------------------ alerts
  function viewAlerts() {
    setTop({ title: 'Alerts', actions: `<button type="button" class="btn small" data-act="ack-all">Ack all</button>` });
    renderAlerts();
    loadAlerts();
  }
  async function loadAlerts() {
    const mode = S.alertsMode;
    try {
      if (!S.sessions) loadSessions();  // for session titles on the cards
      const rows = await api(`/api/alerts?limit=200${mode === 'unread' ? '&unread=1' : ''}`);
      if (mode !== S.alertsMode) return;
      S.alerts = rows;
      if (mode === 'unread') setUnread(rows.length);
    } catch (e) {
      if (e.status === 401) return;
      S.alerts = { err: e.message };
    }
    if (S.route && S.route.view === 'alerts') renderAlerts();
  }
  const sessionFor = (a) => (S.sessions || []).find((r) => r.profile === a.profile && r.session_id === a.session_id);
  function alertCard(a) {
    const read = !!(a.acked_at || a.acked || a.resolved_at);
    const where = [a.profile, a.cwd ? home(a.cwd) : '', ago(a.ts)].filter(Boolean).join(' \u00b7 ');
    const sess = sessionFor(a);
    return `<div class="card alert${read ? ' read' : ''}${a.needs_user === false ? ' info' : ''}" data-act="open-alert" data-href="${esc(alertHref(a))}" role="link" tabindex="0">
      <span class="dot" aria-hidden="true"></span>
      <div class="main"><div class="k">${esc(alertTitle(a))}</div>
        ${sess ? `<div class="t">${esc(titleOf(sess))}</div>` : ''}
        ${a.detail ? `<div class="m">${esc(oneLine(a.detail, 400))}</div>` : ''}
        <div class="sub2">${esc(where)}</div></div>
      ${read ? '' : `<button type="button" class="btn small ack" data-act="ack" data-id="${esc(a.id)}" aria-label="Acknowledge">${IC.check}</button>`}</div>`;
  }
  function renderAlerts() {
    const v = $('#view');
    const chips = [['unread', 'Unread'], ['all', 'All']].map(([k, l]) => `<button type="button" class="chip${S.alertsMode === k ? ' on' : ''}" data-act="alerts-mode" data-m="${k}">${l}${k === 'unread' && S.unread ? `<span class="n">${S.unread}</span>` : ''}</button>`).join('');
    let body;
    if (!S.alerts) body = '<div class="skeleton"></div>'.repeat(3);
    else if (S.alerts.err) body = errBox(S.alerts.err);
    else if (!S.alerts.length) body = `<div class="empty"><b>${S.alertsMode === 'unread' ? 'All caught up' : 'No alerts yet'}</b>Permission prompts, idle sessions and failures show up here.</div>`;
    else body = S.alerts.map(alertCard).join('');
    v.innerHTML = `<div class="chips">${chips}</div>${body}`;
  }
  async function ack(id) {
    try {
      await api(`/api/alerts/${enc(id)}/ack`, { method: 'POST' });
    } catch (e) { if (e.status !== 401) toast(e.message, 'error'); return; }
    if (Array.isArray(S.alerts)) {
      if (S.alertsMode === 'unread') S.alerts = S.alerts.filter((a) => String(a.id) !== String(id));
      else S.alerts = S.alerts.map((a) => (String(a.id) === String(id) ? { ...a, acked_at: new Date().toISOString() } : a));
    }
    setUnread(S.unread - 1);
    if (S.route && S.route.view === 'alerts') renderAlerts();
  }
  async function ackAll() {
    try { await api('/api/alerts/ack-all', { method: 'POST' }); } catch (e) { if (e.status !== 401) toast(e.message, 'error'); return; }
    setUnread(0);
    S.alerts = null;
    renderAlerts();
    loadAlerts();
  }
  async function refreshUnread() {
    try { setUnread((await api('/api/alerts?unread=1&limit=1000')).length); } catch { /* ignore */ }
  }
  function alertToast(a) {
    const sess = sessionFor(a);
    const label = (a.title || kindLabel(a.kind)) + (sess ? ': ' + oneLine(titleOf(sess), 80) : a.detail ? ': ' + oneLine(a.detail, 80) : '');
    toast(label, 'alert-t', () => { location.hash = alertHref(a) || '#/alerts'; });
  }

  // ------------------------------------------------------------------ stats
  function viewStats() {
    setTop({ title: 'Stats', actions: `<button type="button" class="icon-btn" data-act="logout" aria-label="Sign out" title="Sign out">${IC.logout}</button>` });
    renderStats();
    loadStats();
  }
  async function loadStats() {
    try { S.stats = await api('/api/stats'); } catch (e) { if (e.status === 401) return; S.stats = { err: e.message }; }
    if (S.route && S.route.view === 'stats') renderStats();
  }
  function renderStats() {
    const v = $('#view');
    const st = S.stats;
    if (!st) { v.innerHTML = '<div class="skeleton"></div>'.repeat(3); return; }
    if (st.err) { v.innerHTML = errBox(st.err); return; }
    const pr = st.progress || {};
    const ing = st.ingest || {};
    const c = st.counts || {};
    const pct = typeof pr.percent === 'number' ? pr.percent : null;
    const totals = st.totals || [];
    const cost30 = totals.reduce((s, t) => s + (t.cost_usd_30d || 0), 0);
    let html = `<section class="panel"><h2>Ingest</h2>
      <div class="sub">${pct == null ? 'Waiting for the first pass' : pct >= 99.95 ? 'Up to date' : 'Backfilling in the background, about 20 s per minute'}</div>
      <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct == null ? 0 : pct.toFixed(1)}"><i id="ing-bar"></i></div>
      <dl class="kv">
        <dt>Progress</dt><dd>${pct == null ? '\u2013' : pct.toFixed(1) + '%'} \u00b7 ${gb(pr.bytes_done)} of ${gb(pr.bytes_total)}</dd>
        <dt>Files</dt><dd>${int(pr.files_done)} of ${int(pr.files_total)}</dd>
        <dt>Last pass</dt><dd>${ing.last_finished ? esc(ago(ing.last_finished)) + (ing.last_finished && ago(ing.last_finished) !== 'now' ? ' ago' : '') + (ing.last_seconds != null ? ` \u00b7 ${ing.last_seconds} s` : '') : (ing.running ? 'running\u2026' : '\u2013')}</dd>
        ${ing.last_error ? `<dt>Error</dt><dd>${esc(ing.last_error)}</dd>` : ''}
        <dt>Hooks</dt><dd>${int((st.hooks || {}).received || 0)} received${(st.hooks || {}).errors ? ` \u00b7 ${int(st.hooks.errors)} errors` : ''}</dd>
      </dl></section>
      <div class="tiles">
        <div class="tile"><div class="l">Sessions</div><div class="v">${num(c.sessions)}</div></div>
        <div class="tile"><div class="l">Messages</div><div class="v">${num(c.messages)}</div></div>
        <div class="tile"><div class="l">Unread alerts</div><div class="v">${num(c.alerts_unread)}</div></div>
        <div class="tile"><div class="l">Cost, 30 days</div><div class="v">${usd(cost30)}</div></div>
      </div>`;
    html += memoryPanel(st.capacity);
    html += costPanel(st);
    v.innerHTML = html;
    const bar = $('#ing-bar');
    if (bar && pct != null) bar.style.width = Math.max(1, Math.min(100, pct)) + '%';
    drawCharts();
  }
  function memoryPanel(c) {
    if (!c || !c.level || c.level === 'unknown') return '';
    S.capacity = c;
    const procs = Object.entries(c.claude_processes || {}).sort((a, b) => b[1].mb - a[1].mb)
      .map(([k, v]) => `${esc(k)} ${int(v.count)} (${int(v.mb)} MB)`).join(' \u00b7 ');
    return `<section class="panel"><h2>Memory</h2><div class="sub">${esc(c.advice || '')}</div>
      <div class="cap-slot">${capacityHtml()}</div>
      <dl class="kv">
        <dt>Free RAM</dt><dd>${esc(c.available_gb)} GB of ${esc(c.total_gb)} GB (reserve ${esc(c.reserve_gb)} GB)</dd>
        <dt>Per session</dt><dd>~${int(c.per_session_mb)} MB (p75 of ${int(c.measured_from_sessions)} running)</dd>
        ${procs ? `<dt>Claude</dt><dd>${procs}</dd>` : ''}
      </dl></section>`;
  }
  function costPanel(st) {
    const daily = st.daily || [];
    const days = st.day_list || [];
    if (!days.length) return '';
    S.charts = [];
    const totals = new Map((st.totals || []).map((t) => [t.profile, t]));
    const profs = [...new Set([...S.profiles.map((p) => p.id), ...daily.map((d) => d.profile)])];
    let html = `<section class="panel"><h2>Cost per day</h2><div class="sub">Estimated API-equivalent cost, last ${days.length} days, per account</div>`;
    for (const p of profs) {
      const rows = new Map(daily.filter((d) => d.profile === p).map((d) => [d.day, d]));
      const series = days.map((day) => {
        const r = rows.get(day) || {};
        return { day, v: r.cost_usd || 0, r };
      });
      const tot = series.reduce((s, x) => s + x.v, 0);
      const t = totals.get(p) || {};
      const i = S.charts.push({ p, series }) - 1;
      const acct = (S.profiles.find((x) => x.id === p) || {}).account || '';
      const sub = [acct, t.cost_usd_all != null ? usd(t.cost_usd_all) + ' all time' : ''].filter(Boolean).join(' \u00b7 ');
      html += `<div class="acct-chart"><div class="h"><b>${esc(p)}</b><span class="tot">${usd(tot)} in ${days.length} days</span></div>
        <div class="h2">${esc(sub)}</div>
        <div class="chart" data-chart="${i}"></div></div>`;
    }
    const tableRows = daily.slice().sort((a, b) => b.day.localeCompare(a.day) || a.profile.localeCompare(b.profile));
    html += `<details class="tbl"><summary>Show as table</summary><div class="tbl-wrap"><table>
      <thead><tr><th>Day</th><th>Account</th><th>Cost</th><th>Input</th><th>Output</th><th>Cache read</th><th>Cache write</th></tr></thead><tbody>
      ${tableRows.map((r) => `<tr><td>${esc(r.day)}</td><td>${esc(r.profile)}</td><td>${usd(r.cost_usd)}</td><td>${num(r.input_tokens)}</td><td>${num(r.output_tokens)}</td><td>${num(r.cache_read_tokens)}</td><td>${num(r.cache_write_tokens)}</td></tr>`).join('')}
      </tbody></table></div></details></section>`;
    return html;
  }
  function niceMax(m) {
    if (m <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(m)));
    for (const k of [1, 2, 2.5, 5, 10]) if (k * p >= m) return k * p;
    return 10 * p;
  }
  const shortDay = (day) => { const d = new Date(day + 'T12:00:00'); return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }); };
  function colPath(x, y0, w, y1) {
    const r = Math.max(0, Math.min(4, w / 2, y0 - y1));
    return `M${x},${y0}V${y1 + r}Q${x},${y1} ${x + r},${y1}H${x + w - r}Q${x + w},${y1} ${x + w},${y1 + r}V${y0}Z`;
  }
  function drawCharts() {
    for (const el of $$('.chart[data-chart]')) {
      const c = S.charts[+el.dataset.chart];
      if (!c) continue;
      const W = Math.max(200, el.clientWidth);
      const H = 110, top = 14, bottom = 20;
      const n = c.series.length;
      const slot = W / n;
      const bw = Math.max(3, Math.min(24, slot - 2));
      const max = niceMax(Math.max(...c.series.map((s) => s.v)));
      const y0 = H - bottom;
      const y = (v) => y0 - (y0 - top) * (v / max);
      let s = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Daily cost for ${esc(c.p)}">`;
      s += `<line class="grid" x1="0" x2="${W}" y1="${top + 0.5}" y2="${top + 0.5}"/><text x="0" y="${top - 4}">${usd(max)}</text>`;
      c.series.forEach((d, i) => {
        const x = i * slot + (slot - bw) / 2;
        const y1 = d.v > 0 ? Math.min(y(d.v), y0 - 2) : y0 - 2;
        s += `<path class="bar${d.v > 0 ? '' : ' zero'}" d="${colPath(x, y0, bw, y1)}"/>`;
      });
      s += `<line class="grid" x1="0" x2="${W}" y1="${y0 + 0.5}" y2="${y0 + 0.5}"/>`;
      const labels = n > 1 ? [0, Math.floor((n - 1) / 2), n - 1] : [0];
      for (const i of labels) {
        const anchor = i === 0 ? 'start' : i === n - 1 ? 'end' : 'middle';
        const x = i === 0 ? i * slot + (slot - bw) / 2 : i === n - 1 ? i * slot + (slot + bw) / 2 : i * slot + slot / 2;
        s += `<text x="${x}" y="${H - 4}" text-anchor="${anchor}">${esc(shortDay(c.series[i].day))}</text>`;
      }
      c.series.forEach((d, i) => { s += `<rect class="hit-r" x="${i * slot}" y="0" width="${slot}" height="${H}" data-i="${i}"/>`; });
      el.innerHTML = s + '</svg><div class="tip" hidden></div>';
      const tip = $('.tip', el);
      const show = (i) => {
        const d = c.series[i];
        if (!d) { tip.hidden = true; return; }
        const r = d.r;
        tip.innerHTML = `<b>${esc(shortDay(d.day))}</b> \u00b7 ${usd(d.v)}<br>${num((r.input_tokens || 0) + (r.output_tokens || 0))} in/out \u00b7 ${num(r.cache_read_tokens || 0)} cached`;
        tip.hidden = false;
        const cx = i * slot + slot / 2;
        const tw = tip.offsetWidth;
        tip.style.left = Math.max(tw / 2, Math.min(W - tw / 2, cx)) + 'px';
        tip.style.top = Math.max(0, (d.v > 0 ? y(d.v) : y0) - 6) + 'px';
      };
      el.addEventListener('pointermove', (e) => { const i = e.target.dataset && e.target.dataset.i; if (i != null) show(+i); });
      el.addEventListener('click', (e) => { const i = e.target.dataset && e.target.dataset.i; if (i != null) show(+i); });
      el.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') tip.hidden = true; });
    }
  }

  // ------------------------------------------------------------------ login
  async function showLogin(health) {
    S.authed = false;
    if (S.es) { S.es.close(); S.es = null; }
    $('#app').hidden = true;
    $('#login').hidden = false;
    let h = health;
    if (h === undefined) { try { h = await (await fetch('/api/health', { credentials: 'same-origin' })).json(); } catch { h = null; } }
    const hint = $('#login-hint');
    if (!h) hint.textContent = "Can't reach the hub right now. Check Tailscale and try again.";
    else if (!h.login_configured) hint.innerHTML = 'No passcode is set yet. On the PC, run <code>python -m hub passcode</code>.';
    else hint.textContent = 'Enter your passcode to continue.';
    if (!coarse) setTimeout(() => $('#passcode').focus(), 50);
  }
  async function doLogin(e) {
    e.preventDefault();
    const btn = $('#login-btn');
    const err = $('#login-error');
    const pw = $('#passcode').value;
    if (!pw) return;
    btn.disabled = true;
    err.textContent = '';
    try {
      const res = await fetch('/api/login', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-Hub-UI': '1' },
        body: JSON.stringify({ passcode: pw }),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        $('#passcode').value = '';
        startApp();
      } else if (res.status === 429) {
        const mins = Math.max(1, Math.ceil((body.retry_after || 600) / 60));
        err.textContent = `Too many attempts. Try again in ${mins} minute${mins === 1 ? '' : 's'}.`;
      } else if (res.status === 401) {
        err.textContent = 'Wrong passcode.' + (body.attempts_left != null ? ` ${body.attempts_left} attempt${body.attempts_left === 1 ? '' : 's'} left.` : '');
        $('#passcode').select();
      } else {
        err.textContent = body.error || `Sign-in failed (${res.status}).`;
      }
    } catch {
      err.textContent = "Can't reach the hub.";
    } finally {
      btn.disabled = false;
    }
  }
  async function logout() {
    try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin', headers: { 'X-Hub-UI': '1' } }); } catch { /* ignore */ }
    S.sessions = null; S.alerts = null; S.stats = null; S.profiles = [];
    showLogin();
  }

  // ------------------------------------------------------------------ live updates
  function connectEvents() {
    if (S.es) S.es.close();
    const es = new EventSource('/api/events');
    S.es = es;
    const on = (name, fn) => es.addEventListener(name, (e) => { let d = {}; try { d = JSON.parse(e.data) || {}; } catch { /* keep {} */ } fn(d); });
    on('hello', (d) => { setLive(true); if (d.unread >= 0) setUnread(d.unread); });
    on('alert', (a) => {
      setUnread(S.unread + 1);
      alertToast(a);
      if (S.route && S.route.view === 'alerts') debounce('alerts', loadAlerts, 300);
      debounce('sessions', refreshSessions);
    });
    on('alerts', () => { if (!(S.route && S.route.view === 'alerts')) debounce('unread', refreshUnread); });
    on('hook', (d) => {
      debounce('sessions', refreshSessions);
      if (S.detail && d.profile === S.detail.profile && d.session_id === S.detail.sid) {
        debounce('detail', () => loadTranscript(), 1500);
        debounce('ctl', loadControl, 2500);
      }
      if (S.route && S.route.view === 'jobs') debounce('jobs', loadJobs, 2000);
    });
    on('sessions', () => {
      debounce('sessions', refreshSessions);
      if (S.detail) debounce('ctl', loadControl, 1500);
      if (S.route && S.route.view === 'jobs') debounce('jobs', loadJobs, 1500);
    });
    on('jobs', () => {
      if (S.route && S.route.view === 'jobs') debounce('jobs', loadJobs, 500);
      else if (S.route && S.route.view === 'dispatch') debounce('dinfo', () => loadDinfo().then(refreshDispatchBits), 800);
      else debounce('jobs-n', () => api('/api/jobs?status=active&limit=200').then((r) => setJobsCount(r.length)).catch(() => {}), 1500);
    });
    on('capacity', (c) => { S.capacity = c; renderCapacity(); });
    on('ingest', () => {
      if (S.route && S.route.view === 'stats') debounce('stats', loadStats, 300);
      if (S.detail) debounce('detail', () => loadTranscript(), 500);
    });
    es.onopen = () => setLive(true);
    es.onerror = () => {
      setLive(false);
      if (es.readyState === EventSource.CLOSED) {
        S.es = null;
        setTimeout(checkAuth, 4000);
      }
    };
  }
  function refreshSessions() {
    if (!S.authed) return;
    if (S.route && S.route.view === 'sessions') loadSessions();
    else S.sessionsStale = true;
  }
  async function checkAuth() {
    if (document.hidden) return;
    let h = null;
    try { h = await (await fetch('/api/health', { credentials: 'same-origin' })).json(); } catch { /* offline */ }
    if (h && !h.authenticated) { showLogin(h); return; }
    if (S.authed && !S.es) connectEvents();
    if (!h) setTimeout(checkAuth, 8000);
  }

  // ------------------------------------------------------------------ events
  const ACTIONS = {
    reload: () => {
      if (!S.route) return;
      if (S.route.view === 'detail') { loadTranscript(); loadControl(); }
      else if (S.route.view === 'sessions') loadSessions();
      else if (S.route.view === 'jobs') { loadJobs(); loadDinfo().then(refreshDispatchBits); }
      else if (S.route.view === 'dispatch') loadDinfo().then(refreshDispatchBits);
    },
    new: () => { location.hash = '#/dispatch'; },
    resume: (el) => sessionAction('resume', el),
    restart: (el) => sessionAction('restart', el),
    select: () => { S.sel = S.sel ? null : new Set(); viewSessions(); },
    pick: (el) => { const k = el.dataset.key; if (S.sel.has(k)) S.sel.delete(k); else S.sel.add(k); renderSessions(); },
    'pick-all': () => { $$('.s-card[data-act="pick"]').forEach((c) => S.sel.add(c.dataset.key)); renderSessions(); },
    'close-one': (el) => askClose([el.dataset.key]),
    'close-sel': () => askClose([...S.sel]),
    'close-go': (el) => doClose(el),
    'sheet-x': () => $('#sheet').close(),
    copy: (el) => {
      const text = el.dataset.text || '';
      const done = () => toast('Copied: ' + text);
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, () => toast(text));
      else toast(text);
    },
    'at-preset': (el) => {
      const f = dform();
      f.atPreset = f.atPreset === el.dataset.v ? '' : el.dataset.v;
      if (f.atPreset) { f.at = ''; const at = $('#f-at'); if (at) at.value = ''; }
      $$('#f-later .chip').forEach((c) => c.classList.toggle('on', c.dataset.v === f.atPreset));
    },
    'jobs-filter': (el) => { S.jobsFilter = el.dataset.f; S.jobs = null; renderJobs(); loadJobs(); },
    'job-cancel': (el) => cancelJob(el.dataset.id, false),
    'job-stop': (el) => cancelJob(el.dataset.id, true),
    unpause: (el) => unpause(el.dataset.p),
    filter: (el) => { S.filter = el.dataset.f; renderSessions(); },
    'toggle-ended': (el) => {
      const g = el.dataset.g;
      if (S.openEnded.has(g)) S.openEnded.delete(g); else S.openEnded.add(g);
      renderSessions();
    },
    older: () => loadTranscript({ older: true }),
    'pick-cwd': (el) => {
      const inp = $('#f-cwd');
      if (!inp) return;
      inp.value = el.dataset.cwd;
      dform().cwd = el.dataset.cwd;
      $$('#f-recent button').forEach((b) => b.classList.toggle('on', b === el));
    },
    sprofile: (el) => {
      $$('#s-chips .chip').forEach((c) => c.classList.toggle('on', c === el));
      const s = searchState();
      syncSearchHash(s);
      runSearch(s.q, s.p);
    },
    'alerts-mode': (el) => { S.alertsMode = el.dataset.m; S.alerts = null; renderAlerts(); loadAlerts(); },
    ack: (el) => ack(el.dataset.id),
    'ack-all': () => ackAll(),
    'open-alert': (el) => { if (el.dataset.href) location.hash = el.dataset.href; },
    logout: () => logout(),
    'cap-info': () => { if (S.capacity && S.capacity.advice) toast(S.capacity.advice); },
  };
  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || !ACTIONS[t.dataset.act]) return;
    e.preventDefault();
    ACTIONS[t.dataset.act](t, e);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target.matches && e.target.matches('.alert[data-act]')) ACTIONS['open-alert'](e.target);
    if (e.key === 'Enter' && !e.shiftKey && !coarse && e.target.id === 'd-text') {
      e.preventDefault();
      const f = e.target.closest('form');
      if (f) doSend(f);
    }
  });
  document.addEventListener('submit', (e) => {
    const f = e.target;
    if (f.id === 'login-form') return doLogin(e);
    e.preventDefault();
    if (f.dataset.form === 'send') doSend(f);
    else if (f.dataset.form === 'dispatch') doDispatch(f);
    else if (f.dataset.form === 'search') {
      const s = searchState();
      syncSearchHash(s);
      runSearch(s.q, s.p);
      if (coarse) $('#q').blur();
    }
  });
  document.addEventListener('input', (e) => {
    const t = e.target;
    if (t.id === 'd-text') { autosize(t); const b = $('#d-composer .send'); if (b) b.disabled = !t.value.trim(); }
    if (t.id === 'q') debounce('search', () => { const s = searchState(); syncSearchHash(s); runSearch(s.q, s.p); }, 450);
    const df = t.closest && t.closest('form[data-form="dispatch"]');
    if (df) {
      if (t.id === 'f-at' && t.value) { dform().atPreset = ''; $$('#f-later .chip').forEach((c) => c.classList.remove('on')); }
      saveDform(df);
    }
  });
  document.addEventListener('change', (e) => {
    const df = e.target.closest && e.target.closest('form[data-form="dispatch"]');
    if (!df) return;
    if (e.target.id === 'f-at' && e.target.value) { dform().atPreset = ''; $$('#f-later .chip').forEach((c) => c.classList.remove('on')); }
    syncDispatchForm(df);
    if (e.target.name === 'profile') loadRecentDirs(e.target.value);
  });
  $('#back').addEventListener('click', goBack);
  window.addEventListener('hashchange', () => { S.nav++; route(); });
  window.addEventListener('scroll', () => $('#top').classList.toggle('scrolled', window.scrollY > 4), { passive: true });
  window.addEventListener('resize', () => debounce('resize', () => { if (S.route && S.route.view === 'stats') drawCharts(); }, 200));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden || !S.authed) return;
    if (!S.es || S.es.readyState === EventSource.CLOSED) connectEvents();
    if (!S.route) return;
    if (S.route.view === 'sessions') loadSessions();
    else if (S.route.view === 'detail') { loadTranscript(); loadControl(); }
    else if (S.route.view === 'alerts') loadAlerts();
    else if (S.route.view === 'stats') loadStats();
    else if (S.route.view === 'jobs') loadJobs();
    else if (S.route.view === 'dispatch') loadDinfo().then(refreshDispatchBits);
  });
  setInterval(() => {
    if (document.hidden || !S.authed || !S.route) return;
    if (S.route.view === 'sessions') loadSessions();
    else if (S.route.view === 'detail' && S.detail && S.detail.session && S.detail.session.live) loadTranscript();
    else if (S.route.view === 'jobs') loadJobs();
  }, 30000);
  setInterval(() => {   // jobs move on their own (the runner); keep an active list fresh
    if (document.hidden || !S.authed || !S.route || S.route.view !== 'jobs') return;
    if ((S.jobs || []).some((j) => j.status === 'starting' || j.status === 'running')) loadJobs();
  }, 10000);

  // ------------------------------------------------------------------ boot
  const VIEWS = { sessions: viewSessions, detail: viewDetail, dispatch: viewDispatch, jobs: viewJobs, search: viewSearch, alerts: viewAlerts, stats: viewStats };
  function startApp() {
    S.authed = true;
    $('#login').hidden = true;
    $('#app').hidden = false;
    connectEvents();
    ensureProfiles().catch(() => {});
    api('/api/jobs?status=active&limit=200').then((r) => setJobsCount(r.length)).catch(() => {});
    S.nav = 0;
    route();
  }
  async function boot() {
    if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }
    let h = null;
    try { h = await (await fetch('/api/health', { credentials: 'same-origin' })).json(); } catch { /* offline */ }
    if (h && h.authenticated) startApp(); else showLogin(h);
  }
  boot();
})();
