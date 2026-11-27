'use strict';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const PAGE = document.body.dataset.page || 'home';
const MODES = ['auto','approve','deny'];
const STATUSES = ['all','queued','approved','executing','done','failed','unknown','denied','expired','cancelled'];
const TONE = {done:'ok', allowed:'ok', queued:'warn', approved:'warn', executing:'warn', pending:'warn', failed:'bad', unknown:'bad',
  denied:'bad', expired:'bad', revoked:'bad', suspended:'bad'};
const LIMIT = 50;
let state = null, skew = 0, policyDirty = false, authed = false;
let lastPendKey = '', lastHistKey = '', lastPolKey = '', lastCliKey = '';
const openOut = new Map();  // request id -> loaded request; survives the 3 s refresh
const calls = {q: '', status: 'all', repo: '', offset: 0, total: 0, rows: [], loaded: false};

/* shared chrome: header, status strip, login/setup forms, toast */
const svg = d => `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="${d}"/></svg>`;
const IC = {pause: svg('M4 3h3v10H4zM9 3h3v10H9z'), play: svg('M5 2.5v11l9-5.5z'), x: svg('M3.5 4.6l1.1-1.1L8 6.9l3.4-3.4 1.1 1.1L9.1 8l3.4 3.4-1.1 1.1L8 9.1l-3.4 3.4-1.1-1.1L6.9 8z'),
  out: svg('M7 2H2v12h5v-1.6H3.6V3.6H7zM10.5 4.2L9.4 5.3l1.9 1.9H5.5v1.6h5.8l-1.9 1.9 1.1 1.1L14.3 8z')};
const cur = p => PAGE === p ? ' aria-current="page"' : '';
document.body.insertAdjacentHTML('afterbegin', `
<header class="top" id="top">
  <div class="wrap bar">
    <a class="brand" href="/">ghgate</a>
    <nav class="nav"><a href="/"${cur('home')}>Home</a><a href="/calls"${cur('calls')}>All calls</a></nav>
    <div class="hbtns"><button id="btn-pause" class="sq lab"></button><button id="btn-logout" class="sq lab ghost hidden" title="log out" aria-label="log out">${IC.out}<span class="lbl">log out</span></button></div>
  </div>
  <form id="pause-bar" class="wrap pausebar hidden">
    <span>Every gh call is rejected until resumed.</span>
    <input id="pause-reason" placeholder="reason (optional)" maxlength="200" aria-label="pause reason">
    <button class="bad" type="submit">pause</button><button class="ghost" type="button" id="pause-cancel">cancel</button>
  </form>
</header>
<div class="strip"><div class="wrap strip-in">
  <span id="st-paused" class="st"></span><span id="st-account" class="kv"></span>
  <span id="st-clients" class="kv"></span><span id="st-db" class="kv" title="audit database on disk / cap"></span>
</div></div>
<section id="login" class="auth hidden">
  <div class="card">
    <h2 id="login-title">Operator login</h2>
    <p id="login-msg"></p>
    <form id="login-form">
      <input id="pw" type="password" placeholder="UI password" autocomplete="current-password">
      <button class="primary" type="submit">Log in</button>
    </form>
    <form id="setup-form" class="hidden" autocomplete="off">
      <input id="setup-code" placeholder="setup code" autocapitalize="characters" spellcheck="false">
      <input id="pw-new" type="password" placeholder="new password (8+ characters)" autocomplete="new-password">
      <input id="pw-new2" type="password" placeholder="repeat password" autocomplete="new-password">
      <button class="primary" type="submit">Set password and log in</button>
    </form>
  </div>
</section>`);
document.body.insertAdjacentHTML('beforeend', '<div id="toast" class="toast" role="status" aria-live="polite"></div>');
new ResizeObserver(() => document.documentElement.style.setProperty('--hdr', $('#top').offsetHeight + 'px')).observe($('#top'));

let toastTimer = 0;
function toast(msg, err) {
  const t = $('#toast'); t.textContent = msg; t.classList.toggle('err', !!err); t.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), err ? 4000 : 2500);
}
async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json','X-Ghgate':'1'}, body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({error: 'bad response'}));
  if (!r.ok || j.error) throw new Error(j.error || r.statusText);
  return j;
}
const now = () => Date.now() / 1000 + skew;
function ago(ts) {
  const s = Math.max(0, Math.round(now() - ts));
  if (s < 60) return s + 's ago'; if (s < 3600) return Math.round(s/60) + 'm ago';
  if (s < 86400) return Math.round(s/3600) + 'h ago'; if (s < 7 * 86400) return Math.round(s/86400) + 'd ago';
  return new Date(ts*1000).toLocaleDateString();
}
const fullTime = ts => new Date(ts*1000).toLocaleString();
const tickTimes = () => $$('[data-ts]').forEach(e => { e.textContent = ago(+e.dataset.ts); });
const badge = (text, tone) => `<span class="badge ${tone || ''}">${esc(text)}</span>`;
const modeOpts = v => MODES.map(m => `<option${m === v ? ' selected' : ''}>${m}</option>`).join('');
function sel(id, value) { const e = $(id); e.innerHTML = modeOpts(value); e.className = 'm-' + value; }
function fmtSize(b) { if (b < 1048576) return Math.round(b / 1024) + ' KB'; if (b < 1073741824) return (b / 1048576).toFixed(1) + ' MB'; return (b / 1073741824).toFixed(2) + ' GB'; }

/* history rows, shared by the home history and the calls page */
function receiptPane(r) {
  if (!r.receipt) return '';
  const ok = r.receipt_valid;
  return `<div><div class="pane-l">receipt · signature ${ok ? '<span class="ok">valid</span>' : '<span class="bad">does not verify</span>'}</div><pre>${esc(JSON.stringify(r.receipt.receipt, null, 2))}</pre></div>`;
}
function outRow(r) {
  const long = r.cmdline && r.cmdline.length > 140;
  return `<tr class="out"><td colspan="6"><div class="panes">${receiptPane(r)}${long ? `<div><div class="pane-l">command</div><pre>${esc(r.cmdline)}</pre></div>` : ''}${(r.agent_text || []).map(x => `<div><div class="pane-l">agent text: ${esc(x.label)}</div><pre>${esc(x.text)}</pre></div>`).join('')}<div><div class="pane-l">output${r.output_truncated ? ' (truncated)' : ''}${r.evicted ? ' (evicted)' : ''}</div><pre>${esc(r.output_text || '(empty)')}</pre></div></div></td></tr>`;
}
function statusSub(r) {
  const parts = [];
  if (r.decision && r.decision !== r.status) parts.push(`<span>${esc(r.decision)}</span>`);
  if (r.decided_by) parts.push(`<span>by ${esc(r.decided_by)}</span>`);
  if (r.exit_code != null) parts.push(`<span${r.exit_code ? ' class="bad"' : ''}>exit ${r.exit_code}</span>`);
  return parts.length ? `<span class="sub">${parts.join(' · ')}</span>` : '';
}
function rowHtml(r) {
  const open = openOut.has(r.id);
  return `<tr${open ? ' class="is-open"' : ''}><td class="c-id">#${r.id}</td>
    <td class="c-when" title="${fullTime(r.created_at)}" data-ts="${r.created_at}">${ago(r.created_at)}</td>
    <td class="c-status">${badge(r.status, TONE[r.status])}${statusSub(r)}</td>
    <td class="c-repo">${r.repo ? `<code>${esc(r.repo)}</code>` : '<span class="muted">–</span>'}</td>
    <td class="c-cmd"><code class="cmdl" title="${esc(r.cmdline)}">${esc(r.cmdline)}</code>${r.reason ? `<span class="sub">${esc(r.reason)}</span>` : ''}</td>
    <td class="c-act"><button class="sq tog" data-show="${r.id}" aria-expanded="${open}" aria-label="${open ? 'hide output' : 'show output'}" title="${open ? 'hide output' : 'show output'}"></button></td></tr>` + (open ? outRow(openOut.get(r.id)) : '');
}
const rowsHtml = (rows, none) => rows.length ? rows.map(rowHtml).join('') : `<tr><td class="none" colspan="6">${none}</td></tr>`;
function rerenderRows() { if (PAGE === 'home') { if (state) render(); } else renderCalls(); }

/* header */
function renderHeader() {
  const s = state, p = $('#st-paused');
  p.textContent = s.paused ? 'paused' : 'active';
  p.className = 'st ' + (s.paused ? 'bad' : 'ok');
  p.title = s.paused && s.paused_info ? `by ${s.paused_info.by} ${s.paused_info.reason || ''}` : '';
  $('#st-account').innerHTML = '<em>gh</em>' + esc(s.account || '?');
  const cl = s.clients || [], waiting = cl.filter(c => c.status === 'pending'), c = $('#st-clients');
  c.innerHTML = '<em>callers</em>' + cl.filter(x => x.status === 'allowed').length + (waiting.length ? ` <b>· ${waiting.length} waiting</b>` : '');
  c.className = 'kv' + (waiting.length ? ' warn' : '');
  c.title = cl.map(x => `${x.name || x.host || x.node}: ${x.status}`).join('\n');
  $('#st-db').innerHTML = '<em>db</em>' + fmtSize(s.db_bytes || 0) + (s.db_cap_mb ? ' / ' + fmtSize(s.db_cap_mb * 1048576) : '');
  const b = $('#btn-pause');
  if (b.dataset.on !== String(s.paused)) {
    b.dataset.on = s.paused;
    b.innerHTML = (s.paused ? IC.play : IC.pause) + `<span class="lbl">${s.paused ? 'resume' : 'pause'}</span>`;
    b.className = 'sq lab' + (s.paused ? ' ok' : ' danger');
    b.title = s.paused ? 'resume the gateway' : 'pause the gateway'; b.setAttribute('aria-label', b.title);
  }
  if (s.paused) $('#pause-bar').classList.add('hidden');
}

/* home page */
function pendingHtml(r, s) {
  const self = !s.allow_self_approval && r.self;
  return `<article class="card attn req" id="req-${r.id}">
    <div class="req-h"><span class="rid">#${r.id}</span><span class="op">${esc(r.op)}</span><span class="arrow">→</span><span class="repo">${esc(r.repo || 'unscoped')}</span>${r.detail ? `<code>${esc(r.detail)}</code>` : ''}<span class="age" title="${fullTime(r.created_at)}" data-ts="${r.created_at}">${ago(r.created_at)}</span></div>
    <div class="facts">${factsHtml(r)}</div>
    <pre>${esc(r.cmdline)}</pre>
    ${agentHtml(r)}
    <div class="actions">
      <button class="ok" data-act="approve" data-id="${r.id}" data-digest="${esc(r.digest || '')}"${self ? ' disabled title="requested from this tailnet node"' : ''}>✓ approve</button>
      <span class="sp"></span>
      <input class="reason" data-reason="${r.id}" placeholder="deny reason (optional)" maxlength="200" aria-label="deny reason">
      <button class="danger" data-act="deny" data-id="${r.id}">✕ deny</button>
    </div>
    ${self ? '<p class="note">Requested from this tailnet node; self-approval is off, approve it from Telegram.</p>' : ''}
  </article>`;
}
/* gate-derived facts first, the agent's own words after, marked as unchecked */
function factsHtml(r) {
  const f = r.facts || {}, out = [];
  out.push(`<span><em>worker</em>${esc((r.caller || '?').replace(/^worker:/, ''))}</span>`);
  if (f.pr) out.push(`<span><em>pr</em>#${f.pr} ${esc(f.head || '')} → ${esc(f.base || '')}</span>`);
  else if (f.head) out.push(`<span><em>branch</em>${esc(f.head)} → ${esc(f.base || '')}</span>`);
  if (f.head_sha) out.push(`<span><em>head</em><code>${esc(String(f.head_sha).slice(0, 12))}</code></span>`);
  if (f.changed_files != null) out.push(`<span><em>diff</em>${f.changed_files} files +${f.additions} −${f.deletions}</span>`);
  if (r.reason) out.push(`<span><em>policy</em>${esc(r.reason)}</span>`);
  if (r.digest) out.push(`<span><em>digest</em><code>${esc(r.digest.slice(0, 16))}</code></span>`);
  if (r.expires_at) out.push(`<span><em>expires</em><span data-ts="${r.expires_at}">${ago(r.expires_at)}</span></span>`);
  return out.join('');
}
function agentHtml(r) {
  const t = r.agent_text || [];
  if (!t.length) return '';
  return `<details class="agent"><summary>agent text (not checked by the gate)</summary>${t.map(x => `<div class="pane-l">${esc(x.label)}</div><pre>${esc(x.text)}</pre>`).join('')}</details>`;
}
function unknownHtml(r) {
  return `<article class="card attn req" id="req-${r.id}">
    <div class="req-h"><span class="rid">#${r.id}</span><span class="op">${esc(r.op)}</span><span class="arrow">→</span><span class="repo">${esc(r.repo || 'none')}</span>${badge('unknown', 'bad')}<span class="age" data-ts="${r.created_at}">${ago(r.created_at)}</span></div>
    <pre>${esc(r.cmdline)}</pre>
    <div class="facts"><span><em>why</em>${esc(r.reason || '')}</span></div>
    <div class="actions">
      <button class="small ok" data-ract="done" data-id="${r.id}">it happened</button>
      <button class="small danger" data-ract="failed" data-id="${r.id}">it did not</button>
      <button class="small ghost" data-retry="${r.id}">retry as a new request</button>
    </div>
    <p class="note">The gate could not tell whether GitHub applied this. Check GitHub, then settle it.</p>
  </article>`;
}
function closedHtml(r) {
  return `<div class="closed">${badge(r.status, TONE[r.status])} <b>#${r.id}</b> <code>${esc(r.op)}</code> ${esc(r.repo || '')} <span class="muted">${esc(r.reason || '')}</span> <span class="age" data-ts="${r.created_at}">${ago(r.created_at)}</span></div>`;
}
function inboxHtml(s) {
  const groups = new Map();
  for (const r of s.inbox || []) { const k = r.caller || '?'; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); }
  if (!groups.size) return '<p class="empty">nothing waiting</p>';
  const callers = new Map((s.clients || []).map(c => [c.id || c.node, c]));
  return [...groups.entries()].map(([cid, rows]) => {
    const c = callers.get(cid) || {}, name = c.name || cid.replace(/^worker:/, ''), susp = c.status === 'suspended';
    const pend = rows.filter(r => r.status === 'queued'), unk = rows.filter(r => r.status === 'unknown'), rest = rows.filter(r => r.status !== 'queued' && r.status !== 'unknown');
    return `<section class="group"><div class="group-h"><b>${esc(name)}</b>${badge(c.status || '?', TONE[c.status])}<span class="muted">${pend.length} waiting · ${unk.length} unknown · ${rest.length} closed</span>
      <span class="end"><button class="small ${susp ? 'ok' : 'danger'}" data-cact="${susp ? 'resume' : 'suspend'}" data-node="${esc(cid)}">${susp ? 'resume' : 'suspend'}</button></span></div>
      ${pend.map(r => pendingHtml(r, s)).join('')}${unk.map(unknownHtml).join('')}${rest.length ? `<div class="closed-list">${rest.map(closedHtml).join('')}</div>` : ''}</section>`;
  }).join('');
}
function callerHtml(c) {
  return `<div class="card caller${c.status === 'pending' ? ' attn' : ''}">
    <div>
      <div class="caller-h"><b>${esc(c.name || c.host || c.node)}</b>${badge(c.status, TONE[c.status])}${c.user ? `<span class="muted">${esc(c.user)}</span>` : ''}${c.node.startsWith('ip:') ? '<span class="flag">⚠ not a tailscale node identity</span>' : ''}</div>
      <div class="facts"><span><code>${esc(c.node)}</code></span>${(c.ips || []).length ? `<span><em>ips</em>${esc(c.ips.join(', '))}</span>` : ''}${c.host ? `<span><em>host</em>${esc(c.host)}</span>` : ''}<span><em>first seen</em><span data-ts="${c.first_seen}">${ago(c.first_seen)}</span></span>${c.last_seen ? `<span><em>last call</em><span data-ts="${c.last_seen}">${ago(c.last_seen)}</span></span>` : ''}${c.decided_by ? `<span><em>${esc(c.status)} by</em>${esc(c.decided_by)}</span>` : ''}</div>
    </div>
    <div class="actions">
      ${c.status !== 'allowed' ? `<button class="small ok" data-cact="allow" data-node="${esc(c.node)}">✓ allow</button>` : ''}
      ${c.status !== 'denied' ? `<button class="small danger" data-cact="deny" data-node="${esc(c.node)}">✕ deny</button>` : ''}
      ${c.kind === 'worker' ? `<button class="small ${c.status === 'suspended' ? 'ok' : 'danger'}" data-cact="${c.status === 'suspended' ? 'resume' : 'suspend'}" data-node="${esc(c.node)}">${c.status === 'suspended' ? 'resume' : 'suspend'}</button>` : ''}
      <button class="small ghost" data-cact="forget" data-node="${esc(c.node)}">forget</button>
    </div>
  </div>`;
}
let hashDone = '';
function render() {
  const s = state, cl = s.clients || [], waiting = cl.filter(c => c.status === 'pending');
  renderHeader();
  $('#pending-count').textContent = s.pending.length ? `${s.pending.length} waiting` : '';
  $('#pending-count').className = 'count' + (s.pending.length ? ' warn' : '');

  const pendKey = JSON.stringify([s.inbox, s.allow_self_approval, (s.clients || []).map(c => [c.node, c.status])]);
  if (pendKey !== lastPendKey) {
    lastPendKey = pendKey;
    const reasons = new Map($$('[data-reason]').map(i => [i.dataset.reason, i.value]));
    const focused = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.reason : undefined;
    $('#pending').innerHTML = inboxHtml(s);
    $$('[data-reason]').forEach(i => { if (reasons.has(i.dataset.reason)) i.value = reasons.get(i.dataset.reason); if (i.dataset.reason === focused) i.focus(); });
  }

  $('#clients-count').textContent = waiting.length ? `${waiting.length} waiting` : '';
  $('#clients-count').className = 'count' + (waiting.length ? ' warn' : '');
  const cliKey = JSON.stringify(cl);
  if (cliKey !== lastCliKey) {
    lastCliKey = cliKey;
    $('#clients-list').innerHTML = cl.length ? cl.map(callerHtml).join('') : '<p class="empty">no node has called yet</p>';
  }
  if (location.hash && location.hash !== hashDone) {
    const t = document.getElementById(location.hash.slice(1));
    if (t) { hashDone = location.hash; t.scrollIntoView({behavior: 'smooth'}); }
  }

  const polKey = JSON.stringify(s.policy);
  if (!policyDirty && polKey !== lastPolKey) { lastPolKey = polKey; renderPolicy(s.policy); }

  const histKey = JSON.stringify(s.recent) + '|' + [...openOut.keys()].join(',');
  if (histKey !== lastHistKey) {
    lastHistKey = histKey;
    $('#history tbody').innerHTML = rowsHtml(s.recent, 'no calls yet');
  }
  tickTimes();
}
addEventListener('hashchange', () => { hashDone = ''; if (state && PAGE === 'home') render(); });

function setDirty(v) {
  policyDirty = v;
  if (PAGE !== 'home') return;
  $('#pol-dirty').classList.toggle('hidden', !v); $('#pol-revert').classList.toggle('hidden', !v);
}
function renderPolicy(p) {
  sel('#def-reads', p.default.reads); sel('#def-writes', p.default.writes);
  sel('#uns-reads', p.unscoped.reads); sel('#uns-writes', p.unscoped.writes);
  const names = Object.keys(p.repos).sort();
  $('#repos tbody').innerHTML = names.length ? names.map(name => `
    <tr data-repo="${esc(name)}"><td><code>${esc(name)}</code></td>
    <td><select class="r m-${esc(p.repos[name].reads)}" aria-label="reads">${modeOpts(p.repos[name].reads)}</select></td>
    <td><select class="w m-${esc(p.repos[name].writes)}" aria-label="writes">${modeOpts(p.repos[name].writes)}</select></td>
    <td><button class="sq ghost" data-rm="${esc(name)}" title="remove" aria-label="remove ${esc(name)}">${IC.x}</button></td></tr>`).join('')
    : '<tr><td class="none" colspan="4">no repo rules; unlisted defaults apply</td></tr>';
  $('#always-approve').value = p.always_approve.join(', ');
  $('#always-deny').value = p.always_deny.join(', ');
}
function collectPolicy() {
  const repos = {};
  $$('#repos tbody tr[data-repo]').forEach(tr => { repos[tr.dataset.repo] = {reads: tr.querySelector('.r').value, writes: tr.querySelector('.w').value}; });
  const list = v => v.split(',').map(x => x.trim()).filter(Boolean);
  return { default: {reads: $('#def-reads').value, writes: $('#def-writes').value}, unscoped: {reads: $('#uns-reads').value, writes: $('#uns-writes').value}, repos, always_approve: list($('#always-approve').value), always_deny: list($('#always-deny').value) };
}
function addRepo() {
  const name = $('#new-repo').value.trim();
  if (!/^[\w.-]+\/[\w.-]+$/.test(name)) return toast('owner/repo expected', true);
  const p = collectPolicy(); p.repos[name] = p.repos[name] || {reads:'auto', writes:'approve'};
  renderPolicy(p); $('#new-repo').value = ''; setDirty(true);
}

/* calls page */
function readQuery() {
  const p = new URLSearchParams(location.search);
  calls.q = p.get('q') || ''; calls.repo = p.get('repo') || '';
  calls.status = STATUSES.includes(p.get('status')) ? p.get('status') : 'all';
  calls.offset = Math.max(0, parseInt(p.get('offset'), 10) || 0);
}
function callParams() {
  const p = new URLSearchParams();
  if (calls.q) p.set('q', calls.q);
  if (calls.status !== 'all') p.set('status', calls.status);
  if (calls.repo) p.set('repo', calls.repo);
  if (calls.offset) p.set('offset', calls.offset);
  return p;
}
let callSeq = 0;
async function loadCalls() {
  const p = callParams(), qs = p.toString(), seq = ++callSeq;
  history.replaceState(null, '', location.pathname + (qs ? '?' + qs : ''));
  p.set('offset', calls.offset); p.set('limit', LIMIT);
  $('#main').classList.add('busy');
  try {
    const j = await api('/api/calls?' + p);
    if (seq !== callSeq) return;
    if (!j.rows.length && calls.offset > 0 && j.total > 0) { calls.offset = Math.floor((j.total - 1) / LIMIT) * LIMIT; return loadCalls(); }
    calls.rows = j.rows; calls.total = j.total; calls.offset = j.offset ?? calls.offset; calls.loaded = true;
    renderCalls();
  } catch (e) { if (seq === callSeq) toast(e.message, true); }
  finally { if (seq === callSeq) $('#main').classList.remove('busy'); }
}
function renderCalls() {
  const a = calls.offset + 1, b = calls.offset + calls.rows.length, filtered = calls.q || calls.repo || calls.status !== 'all';
  $('#calls tbody').innerHTML = calls.loaded ? rowsHtml(calls.rows, filtered ? 'no calls match these filters' : 'no calls yet') : '';
  $('#calls-count').textContent = calls.loaded ? `${calls.total} total` : '';
  const info = calls.total ? `<i>showing </i><b>${a}–${b}</b> of ${calls.total}` : (calls.loaded ? 'no results' : 'loading…');
  $$('[data-pager]').forEach(el => {
    el.innerHTML = `<button class="sq pg" data-page="-1" aria-label="previous page" title="previous page"${calls.offset <= 0 ? ' disabled' : ''}></button><span>${info}</span><button class="sq pg" data-page="1" aria-label="next page" title="next page"${b >= calls.total ? ' disabled' : ''}></button>`;
  });
  tickTimes();
}
function initCalls() {
  readQuery();
  $('#f-status').innerHTML = STATUSES.map(s => `<option value="${s}"${s === calls.status ? ' selected' : ''}>${s === 'all' ? 'all statuses' : s}</option>`).join('');
  $('#f-q').value = calls.q; $('#f-repo').value = calls.repo;
  renderCalls();
  let t = 0;
  const later = () => { clearTimeout(t); t = setTimeout(() => { calls.q = $('#f-q').value.trim(); calls.repo = $('#f-repo').value.trim(); calls.offset = 0; loadCalls(); }, 300); };
  $('#f-q').addEventListener('input', later); $('#f-repo').addEventListener('input', later);
  $('#f-status').addEventListener('change', () => { calls.status = $('#f-status').value; calls.offset = 0; loadCalls(); });
  $('#calls-form').addEventListener('submit', ev => { ev.preventDefault(); clearTimeout(t); calls.q = $('#f-q').value.trim(); calls.repo = $('#f-repo').value.trim(); calls.offset = 0; loadCalls(); });
  document.addEventListener('keydown', ev => {
    if (ev.key === '/' && !/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) { ev.preventDefault(); $('#f-q').focus(); }
  });
  setInterval(() => { if (!document.hidden) tickTimes(); }, 15000);
}

/* auth + refresh */
function showLogin(mode) {
  authed = false; document.body.classList.remove('authed');
  $('#login').classList.remove('hidden'); $('#main').classList.add('hidden'); $('#btn-logout').classList.add('hidden');
  const setup = mode === 'unset';
  $('#login-form').classList.toggle('hidden', setup); $('#setup-form').classList.toggle('hidden', !setup);
  $('#login-title').textContent = setup ? 'First access' : 'Operator login';
  $('#login-msg').textContent = setup ? 'No operator password yet. Enter the setup code the gateway sent to Telegram (or journalctl -u ghgate on the gate) and choose a password.' : 'This gateway relays gh for the tailnet. Log in to review and approve calls.';
}
async function refresh(withCalls) {
  try {
    const s = await api('/api/state');
    if (s.auth === 'unset' || s.auth === 'required') { state = null; return showLogin(s.auth); }
    state = s; skew = (s.now || Date.now() / 1000) - Date.now() / 1000;
    const first = !authed;
    authed = true; document.body.classList.add('authed');
    $('#login').classList.add('hidden'); $('#main').classList.remove('hidden'); $('#btn-logout').classList.remove('hidden');
    if (PAGE === 'home') render();
    else { renderHeader(); if (first || withCalls) loadCalls(); }
  } catch (e) { toast('refresh failed: ' + e.message, true); }
}
async function act(fn) { try { await fn(); } catch (e) { toast(e.message, true); } }

$('#login-form').addEventListener('submit', ev => { ev.preventDefault(); act(async () => { await api('/api/login', {password: $('#pw').value}); $('#pw').value = ''; refresh(); }); });
$('#setup-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const pw = $('#pw-new').value, pw2 = $('#pw-new2').value;
  if (pw.length < 8) return toast('password needs at least 8 characters', true);
  if (pw !== pw2) return toast('passwords differ', true);
  act(async () => { await api('/api/setup', {code: $('#setup-code').value.trim(), password: pw}); $('#pw-new').value = $('#pw-new2').value = $('#setup-code').value = ''; toast('password set'); refresh(); });
});
$('#btn-logout').addEventListener('click', () => act(async () => { await api('/api/logout', {}); refresh(); }));
$('#btn-pause').addEventListener('click', () => {
  if (!state) return;
  if (state.paused) return act(async () => { await api('/api/pause', {paused: false}); toast('resumed'); refresh(); });
  const bar = $('#pause-bar'); bar.classList.toggle('hidden');
  if (!bar.classList.contains('hidden')) $('#pause-reason').focus();
});
$('#pause-cancel').addEventListener('click', () => $('#pause-bar').classList.add('hidden'));
$('#pause-bar').addEventListener('submit', ev => {
  ev.preventDefault();
  act(async () => { await api('/api/pause', {paused: true, reason: $('#pause-reason').value.trim()}); $('#pause-reason').value = ''; $('#pause-bar').classList.add('hidden'); toast('paused'); refresh(); });
});
document.addEventListener('click', ev => {
  const b = ev.target.closest('button'); if (!b || b.disabled) return;
  act(async () => {
    if (b.dataset.cact) { const r = await api('/api/client', {node: b.dataset.node, action: b.dataset.cact}); toast(r.msg || 'done'); refresh(); }
    else if (b.dataset.ract) { const r = await api('/api/reconcile', {id: +b.dataset.id, outcome: b.dataset.ract}); toast(r.msg || 'done'); refresh(); }
    else if (b.dataset.retry) { const r = await api('/api/retry', {id: +b.dataset.retry}); toast(r.msg || 'done'); refresh(); }
    else if (b.dataset.act) {
      const inp = $(`[data-reason="${b.dataset.id}"]`);
      const r = await api('/api/' + b.dataset.act, {id: +b.dataset.id, digest: b.dataset.digest || '', reason: b.dataset.act === 'deny' && inp ? inp.value.trim() : ''});
      toast(r.msg || 'done'); refresh();
    }
    else if (b.dataset.show) {
      const id = +b.dataset.show;
      if (openOut.has(id)) openOut.delete(id);
      else { b.disabled = true; try { const j = await api('/api/request/' + id); openOut.set(id, j.request); } finally { b.disabled = false; } }
      rerenderRows();
    }
    else if (b.dataset.page) { calls.offset = Math.max(0, calls.offset + (+b.dataset.page) * LIMIT); await loadCalls(); if (b.closest('.bottom')) $('#main').scrollIntoView(); }
    else if (b.dataset.rm) {
      const tb = b.closest('tbody'); b.closest('tr').remove(); setDirty(true);
      if (!tb.children.length) renderPolicy(collectPolicy());
    }
    else if (b.id === 'add-repo') addRepo();
    else if (b.id === 'pol-revert') { setDirty(false); lastPolKey = ''; if (state) render(); }
    else if (b.id === 'save-policy') { const r = await api('/api/policy', {policy: collectPolicy()}); setDirty(false); lastPolKey = JSON.stringify(r.policy); renderPolicy(r.policy); toast('policy saved'); }
    else if (b.id === 'calls-refresh') await refresh(true);
  });
});
document.addEventListener('change', ev => {
  if (!ev.target.closest('#policy')) return;
  if (ev.target.tagName === 'SELECT') { ev.target.className = ev.target.className.replace(/\bm-\w+/, '').trim() + ' m-' + ev.target.value; setDirty(true); }
});
document.addEventListener('input', ev => { if (ev.target.closest('#policy') && ev.target.id !== 'new-repo' && ev.target.tagName === 'INPUT') setDirty(true); });
document.addEventListener('keydown', ev => {
  if (ev.key !== 'Enter') return;
  if (ev.target.id === 'new-repo') { ev.preventDefault(); addRepo(); }
  else if (ev.target.dataset && ev.target.dataset.reason) { ev.preventDefault(); $(`button[data-act="deny"][data-id="${ev.target.dataset.reason}"]`).click(); }
});

if (PAGE === 'calls') initCalls();
refresh();
if (PAGE === 'home') {
  setInterval(() => { if (!document.hidden) refresh(); }, 3000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
}
