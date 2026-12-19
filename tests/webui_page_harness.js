// Run the web UI's REAL page script in Node, against a DOM shim and a fake
// server that mirrors WebRun's line semantics.
//
// The Python suites only ever inspected the server's line buffer. Every
// rendering defect the operator hit lived in the page: how it keys nodes, what
// it does with a line that grows in place, what it does when a new run restarts
// the index at 0, and what a RELOADED page does with a run already going (the
// reload used to post its message, which the server turned into a steer, so the
// operator saw their own message twice and their old one shoved away). So the
// page's own script runs here, unmodified, pulled straight out of tinycmdr.py's
// WEB_PAGE - and a "reload" step re-instantiates it against a fresh DOM the way
// a browser would.
//
// The shim is deliberately small but it must cover everything the page actually
// touches, or a green run here means nothing: the page renders each run into its
// own container (div.run) and reconciles the lines inside it by uid, so the shim
// needs dataset, insertBefore and remove. And the fake server's lines MUST carry
// the same uid the real WebRun._line() emits - the page skips lines without one,
// so a stale harness would report the page as broken (or, worse, as fine).
//
// usage: node webui_page_harness.js scenario.json page_script.js
// prints one JSON object: {rendered, runs, events, note, pages, errors}

const fs = require('fs');

const scenario = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
// the server stamps its version into the page; do the same, so the stale-client
// banner stays out of these scenarios (it is its own check)
const pageScript = fs.readFileSync(process.argv[3], 'utf8')
  .replace(/\{\{VERSION\}\}/g, 'harness');

const errors = [];
const events = [];
let pages = 0;

// ---------------------------------------------------------------- DOM shim
class El {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.parent = null;
    this._text = '';
    this._cls = new Set();
    this.style = {};
    this.dataset = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.value = '';
    this.placeholder = '';
    this.listeners = {};
    const self = this;
    this.classList = {
      add(c) { self._cls.add(c); },
      remove(c) { self._cls.delete(c); },
      contains(c) { return self._cls.has(c); },
      // the real toggle FLIPS when `on` is absent; this used to always delete,
      // so a plain classList.toggle('x') never added anything (found 2026-10-04)
      toggle(c, on) { const want = (on === undefined) ? !self._cls.has(c) : !!on;
        if (want) { self._cls.add(c); } else { self._cls.delete(c); } },
    };
  }
  get className() { return [...this._cls].join(' '); }
  set className(v) { this._cls = new Set(String(v).split(/\s+/).filter(Boolean)); }
  appendChild(n) { this.children.push(n); n.parent = this; return n; }
  insertBefore(n, ref) {
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) { this.children.push(n); } else { this.children.splice(at, 0, n); }
    n.parent = this;
    return n;
  }
  remove() {
    if (!this.parent) { return; }
    const i = this.parent.children.indexOf(this);
    if (i >= 0) { this.parent.children.splice(i, 1); }
    this.parent = null;
  }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  // the page asks whether a click landed on a link (a row's text is an <a>)
  closest(sel) {
    let n = this;
    while (n) {
      if (sel === 'a' && n.tagName === 'a') { return n; }
      n = n.parent;
    }
    return null;
  }
  getAttribute(name) { return this._attrs ? this._attrs[name] : undefined; }
  setAttribute(name, value) { (this._attrs = this._attrs || {})[name] = String(value); }
  focus() {}
  click() {
    // an offered download draws an anchor with a name; this is how a page suite sees
    // which name the browser would have saved
    if (this.download) { (globalThis.__downloads = globalThis.__downloads || []).push(this.download); }
    for (const fn of this.listeners.click || []) { fn({ preventDefault() {} }); }
  }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() {
    if (this.children.length === 0) { return this._text; }
    return this.children.map((c) => c.textContent).join('');
  }
  set scrollTop(v) { this._scrollTop = v; }
  get scrollTop() { return this._scrollTop || 0; }
}

// every id the page looks up at load; a missing one makes getElementById return
// null and the page dies on the next property write
const IDS = ['log', 'in', 'send', 'stop', 'ver',
             'note', 'notetext', 'noteact',
             // the rail, the meter and the panel drawer: a missing id makes
             // getElementById null and the page dies on its first write
             'rail', 'sessions', 'title', 'model', 'meterfill', 'drawer', 'panel',
             'pal', 'host', 'allclients', 'menu', 'tools', 'newchat', 'tabs',
             'panelclose', 'lanewarn',
             // the page's composer gained a file button and a hidden input
             'clip', 'file',
             // the lane banner: its text span and its dismiss button
             'lanetext', 'lanedismiss',
             // the live surfaces: the lane banner's detail/actions, the amber config notice,
             // and the empty state with its two actions
             'lanedetail', 'laneretry', 'lanemore',
             'configwarn', 'configtext', 'configdismiss',
             'empty', 'emptymark',  // freshDom writes its src from the markup
             'emptynew', 'emptylast',
             'stage-status', 'stage-state',
             // the page shell: the rail's filter, the host card, the hero's stats and
             // the stage header's state
             'filter', 'hits', 'hostver', 'stage-state', 'logwrap',
             'stat-session', 'stat-context', 'stat-model',
             // the legion: the linked boxes and the header's channel label
             'legion', 'cohorts', 'chan', 'legionstat'];
const byId = {};
function freshDom() {
  for (const id of IDS) { byId[id] = new El(id === 'in' ? 'textarea' : 'div'); }
  // the page's own markup gives the empty state its art (`<img id=emptymark src=...>`) and
  // the lane detail starts closed (`<span id=lanedetail hidden>`); the shim has no HTML
  // parser, so put the two attributes the driver reads back
  byId.emptymark.setAttribute('src', '/mark.png');
  byId.lanedetail.hidden = true;
  // the legion section starts hidden in the markup (it is shown when the rail
  // draws), so the shim says so too
  byId.legion.hidden = true;
  globalThis.document.body = new El('body');
}

function findById(n, id) {
  // what a browser's getElementById really does: the nodes the page CREATES are in
  // the document too (the ADD COHORT dialog below lives under document.body), so
  // this searches the tree, not just the markup's static ids
  if (!n) { return null; }
  if (n.id === id) { return n; }
  for (const k of (n.children || [])) { const hit = findById(k, id); if (hit) { return hit; } }
  return null;
}

function findInDocument(id) {
  // Every static id is a root of its own subtree in this shim (a real page has them
  // all under <body>), and the page also creates nodes under body. Search both, or a
  // control the page DRAWS into a static section (a cohort row's ×) is invisible to
  // the click step.
  const inBody = findById(globalThis.document.body, id);
  if (inBody) { return inBody; }
  for (const root of Object.values(byId)) {
    const hit = findById(root, id);
    if (hit) { return hit; }
  }
  return null;
}

globalThis.document = {
  addEventListener: () => {},
  title: '',
  getElementById: (id) => byId[id] || findInDocument(id),
  createElement: (tag) => new El(tag),
  createTextNode: (t) => { const e = new El('#text'); e._text = String(t); return e; },
  body: new El('body'),
};
const store = {};
// scenario.store seeds what the browser remembers for THIS origin (the way-back
// address, a session key). The LOGIN is not in there any more: it is an HttpOnly
// cookie, so `res.token` is what localStorage holds, and it must stay empty.
Object.assign(store, scenario.store || {});
store.removeItem = (k) => { delete store[k]; };
globalThis.localStorage = store;
// The cookie the page cannot read and the server can. A profile that signed in before
// has one (the default); scenario.no_token is a fresh browser, which has none unless
// scenario.login_ok says its cookie already authenticates.
let cookieAuth = scenario.no_token ? !!scenario.login_ok : true;
// the page remembers a reload attempt per version in sessionStorage; a plain object
// carries property reads and writes the same way the browser object does. `removeItem`
// is what the HUB link and an explicit empty `from` use to consume the way back.
globalThis.sessionStorage = {};
globalThis.sessionStorage.removeItem = (k) => { delete globalThis.sessionStorage[k]; };
// a reload of the same tab keeps its sessionStorage: `scenario.session` is what a
// second run of this page sees after the first run of it stored something
Object.assign(globalThis.sessionStorage, scenario.session || {});
let reloads = 0;
let promptCalls = 0;
let promptMsg = '';
globalThis.prompt = (msg) => { promptCalls++; promptMsg = String(msg); return 'test-token'; };
const openedPages = [];
// A real tab is opened blank and then pointed at a URL. `replace` is what keeps its
// history at ONE entry (the page the hub sent it to); assigning instead leaves the
// blank page behind as the only thing the Back button can reach. Model both doors so
// a page that assigns reads as the extra entry it really leaves.
globalThis.window = { addEventListener() {},
  open() {
    const loc = { href: 'about:blank', history: ['about:blank'], how: '',
                  replace(u) { this.how = 'replace'; this.href = u; this.history[0] = u; },
                  assign(u) { this.how = 'assign'; this.href = u; this.history.push(u); } };
    const w = { closed: false, close() { this.closed = true; } };
    Object.defineProperty(w, 'location', {
      get() { return loc; },
      set(v) { loc.assign(v); },
    });
    openedPages.push(w);
    return w;
  } };
globalThis.setInterval = () => 0;
// The page takes its token from the link (?token=...) first and strips it from
// the address bar again, so it reads location.search at load and calls
// history.replaceState. A shim missing either one throws at load and the page
// reads as dead - which is what the real defect looked like in a browser.
// scenario.no_token starts the browser with no cookie, which is the install whose
// page has to ASK (see `cookieAuth` above).
globalThis.location = { search: scenario.query || '', hash: scenario.hash || '',
                        pathname: '/',
                        // a browser always has an origin; the page hands it to a
                        // cohort it opens as the way back
                        origin: 'http://127.0.0.1:8790',
                        reload: () => { reloads++; },
                        href: 'http://127.0.0.1:8790/' + (scenario.query || '') };
const replaced = [];
globalThis.history = { replaceState: (_s, _t, url) => { replaced.push(url); } };
// The page makes blob URLs for downloads (Node's URL.createObjectURL refuses a plain
// object) and parses a return address with `new URL`. Keep Node's real constructor and
// add the two static methods the download path calls.
const RealURL = globalThis.URL;
globalThis.URL = function (u) { return new RealURL(u); };
globalThis.URL.createObjectURL = () => 'blob:harness';
globalThis.URL.revokeObjectURL = () => {};

const authSeen = [];
let authFlaked = false;
const loginCalls = [];
const handoffs = [];                   // every one-time code the page claimed
const uploads = [];
let healthFetches = 0;
let legionFetches = 0;
const legionAdds = [];                 // every add-remote POST body the page sent
const legionUpdates = [];              // every update-remote POST body the page sent
const legionRemovals = [];             // every remove-remote POST body the page sent
const legionOpens = [];                // every open POST body the page sent
const sessionOpens = [];
const sessionClaims = [];               // every conversation the page opened on the host
const navigations = [];                // every in-tab link followed
const openedLinks = [];                // every link opened in a new tab (cmd/ctrl-click)
const modelPosts = [];                 // every model switch the header control sent
let modelCurrent = null;               // what /api/models calls current (the POST moves it)
const ROSTER_MAIN = { name: 'main', url: 'http://127.0.0.1:1/v1', local: true,
                      alias: false, send_as: 'main' };
// Does a node or any descendant carry this class? (`dot`/`work`/`bad`/`tabdot` sit
// on children of the rail rows and the tabs, and the report serializes the parent.)
function deepHas(n, cls) {
  if (!n) { return false; }
  if (String(n.className || '').split(' ').indexOf(cls) >= 0) { return true; }
  return (n.children || []).some((k) => deepHas(k, cls));
}

// -------------------------------------------------------- fake web server
// Mirrors tinycmdr.py's WebRun: growth follows an explicit "streaming line"
// pointer, an identical fragment is a no-op, growth in place keeps the index,
// and a tool call ends the turn (the next text starts a new line).
const runs = [];
let runSeq = 0;
let active = null;

// Mirrors WebRun._line(): the uid is the page's identity for a line - stable
// for the life of the run. Without it here the page's reconciler skips every
// line it is handed (it only draws lines that carry a uid).
function line(r, kind, text) {
  const i = r.lines.length;
  return { i, uid: r.id + '#' + i, kind, text, r: ++r.rev, t: i };
}

function grow(r, kind, text) {
  const t = (r.stream_i === null || r.stream_i === undefined) ? null : r.lines[r.stream_i];
  if (t) {
    const same = ((t.kind === 'say' || t.kind === 'final') && (kind === 'say' || kind === 'final'))
      || t.kind === kind;
    if (same) {
      if (text === t.text) { return null; }
      if (text.indexOf(t.text) === 0) {
        t.text = text; t.kind = kind; t.r = ++r.rev;
        events.push({ run: r.id, kind: 'grow', i: t.i, text });
        return t;
      }
    }
  }
  const l = line(r, kind, text);
  r.lines.push(l);
  r.stream_i = l.i;
  events.push({ run: r.id, kind: 'add', i: l.i, text });
  if (kind === 'tool' || kind === 'tool_done' || kind === 'tool_fail') { r.stream_i = null; }
  return l;
}

function startRun(spec, conv) {
  const r = { id: 'r' + (++runSeq), conv: conv || 'web', spec, cursor: 0, lines: [],
              rev: 0, stream_i: null, done: false };
  runs.push(r); active = r;
  return r;
}

// Mirrors WebRun.add(): always a new line. It does NOT move the streaming
// pointer (except after a tool line), which is exactly why a mid-run steer does
// not break the line the model is still growing.
function addLine(r, kind, text) {
  const l = line(r, kind, text);
  r.lines.push(l);
  if (kind === 'tool' || kind === 'tool_done' || kind === 'tool_fail') { r.stream_i = null; }
  events.push({ run: r.id, kind: 'add', i: l.i, text });
  return l;
}

function pollRun(id, since, rev) {
  const r = runs.find((x) => x.id === id);
  if (!r) { return null; }
  // one scripted fragment per poll: that is how the real callbacks arrive
  if (r.cursor < r.spec.length) {
    const [k, t, ui] = r.spec[r.cursor++];
    const l = grow(r, k, t);
    if (ui && l) { l.ui = ui; }        // a card line carries its payload, like WebRun._line
  }
  const done = r.cursor >= r.spec.length;
  r.done = done;
  // mirror WebRun.view(): lines at/after the index, PLUS lines the caller has
  // already passed whose text grew in place since rev
  const lines = r.lines.filter((l) => l.i >= since);
  const updates = r.lines.filter((l) => l.i < since && l.r > rev);
  return { lines, updates, rev: r.rev, done, elapsed: 1.0, status: 'working', steps: 1 };
}

const jres = (o) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(o) });

// the conversations the fake host knows about. One to start with, the same way
// a real host has the shared conversation; the page is expected to read the list
// at boot, open one, and paint it from /api/session.
let convSeq = 0;
const sessions = [{ key: 'web', title: 'the shared conversation', created: 0,
                    last_active: 0, exchanges: 0, tokens: 0, model: 'main',
                    owner: 'shared', live: null }];
// scenario.conversations adds rows to the host's list (the boot/session-hint checks
// need a conversation that is not the shared one).
for (const c of (scenario.conversations || [])) {
  sessions.push(Object.assign({ created: 0, last_active: 0, exchanges: 0,
                                tokens: 0, model: 'main', owner: 'other', live: null }, c));
}

// ---------------------------------------------------------------- the legion
function fetchShim(url, opts) {
  const body = (opts && typeof opts.body === 'string') ? JSON.parse(opts.body) : {};
  const hdrs = (opts && opts.headers) || {};
  if ('X-Tinycmdr-Token' in hdrs) { authSeen.push(hdrs['X-Tinycmdr-Token']); }
  if (url.indexOf('/api/download') === 0) {
    // what _web_filename_header sends: an ASCII fallback plus filename*=UTF-8''.
    const nm = scenario.download_name || 'report.pdf';
    const ascii = scenario.download_ascii || nm.replace(/[^\x20-\x7e]/g, '_');
    return Promise.resolve({ ok: true, status: 200,
      headers: { get: (h) => (String(h).toLowerCase() === 'content-disposition'
        ? "attachment; filename=" + ascii + "; filename*=UTF-8''" + encodeURIComponent(nm)
        : null) },
      blob: () => Promise.resolve({}), json: () => Promise.resolve({}) });
  }
  if (url.indexOf('/api/upload') === 0) {
    // the page POSTs the File itself; only the name and the token matter here
    const name = decodeURIComponent((url.split('name=')[1] || 'x').split('&')[0]);
    uploads.push({ name: name, token: hdrs['X-Tinycmdr-Token'] || '' });
    return jres({ path: 'uploads/123_' + name, name: '123_' + name, bytes: 12,
                  note: '[attachment saved to uploads/123_' + name + ']' });
  }
  // the scenario may carry a health payload, so the page's lane banner is gradeable
  if (url.indexOf('/api/health') === 0) {
    healthFetches++;
    return jres(scenario.health || { ok: true, version: 'harness' });
  }
  if (url.indexOf('/api/search') === 0) {
    // the operator's search INSIDE conversations: the scenario carries the hits
    return jres({ query: (url.split('q=')[1] || ''), matches: scenario.search_hits || [] });
  }
  if (url.indexOf('/api/sessions') === 0) {
    // scenario.auth_401_once: the FIRST list call is refused, which is the stale
    // token a browser wakes up with; the page must ask once and retry the GET.
    if (scenario.auth_401_once && !authFlaked) {
      authFlaked = true;
      return Promise.resolve({ ok: false, status: 401,
                               json: () => Promise.resolve({ error: 'unauthorized' }) });
    }
    if (opts && opts.method === 'POST') {
      if (body.op === 'new') {
        const k = 'web-new' + (++convSeq);
        sessions.unshift({ key: k, title: 'a new campaign', created: 0,
                           last_active: 0, exchanges: 0, tokens: 0, model: 'main',
                           owner: 'mine', live: null });
        return jres({ key: k, sessions: sessions });
      }
      if (body.op === 'open') { sessionOpens.push(body.key);
                               return jres({ open: body.key }); }
      if (body.op === 'claim') {
        if (scenario.claim_busy) {
          return Promise.resolve({ ok: false, status: 409,
            json: () => Promise.resolve({ error: 'a run is still going in that campaign in another browser - wait for it to finish' }) });
        }
        sessionClaims.push(body.key);
        const s = sessions.find((x) => x.key === body.key);
        if (s) { s.owner = 'mine'; }
        return jres({ claimed: body.key, sessions: sessions });
      }
      if (body.op === 'rename') { return jres({ ok: true, sessions: sessions }); }
      if (body.op === 'delete') { return jres({ deleted: body.key, sessions: [] }); }
      return jres({ error: 'unknown op' });
    }
    return jres({ sessions: sessions, open: 'web', budget: 200000,
                  host: 'harness', version: 'harness',
                  legion: (scenario.legion_cohorts || []).length });
  }
  if (url.indexOf('/api/session?') === 0) {
    // what a reload paints: THIS conversation's runs, in order. scenario.session_status
    // >= 400 makes the load fail, which the page must show as a card with a way out.
    if (scenario.session_status >= 400) {
      return Promise.resolve({ ok: false, status: scenario.session_status,
                               json: () => Promise.resolve({}) });
    }
    const key = (url.split('key=')[1] || 'web').split('&')[0];
    const mine = runs.filter((r) => r.conv === key);
    const reply = jres({ key: key, runs: mine.map((r) => ({ run_id: r.id, lines: r.lines,
                                                            live: !r.done })) });
    if (scenario.session_delay) {
      // hold the reply for N driver ticks: the switch-mid-flight race needs the first
      // open's reply to land AFTER the second open has run
      return new Promise((res) => {
        let n = scenario.session_delay;
        const step = () => (n-- <= 0 ? res(reply) : setImmediate(step));
        step();
      });
    }
    return reply;
  }
  if (url.indexOf('/api/commands') === 0) {
    return jres({ commands: [{ cmd: '/new', help: 'fresh conversation' },
                             { cmd: '/status', help: 'this host' }] });
  }
  if (url.indexOf('/api/models') === 0) {
    // the header's model control: the GET fills it, the POST switches (the page sends
    // {name, global, session}) - the scenario carries the roster, and the switch moves
    // `current` the way the real route does after config.json is written
    if (opts && opts.method === 'POST') {
      modelPosts.push(body);
      modelCurrent = body.name;
      return jres({ reply: 'Global model for ALL conversations: `' + body.name
                           + '` — saved to config.json.', session: body.session });
    }
    const roster = scenario.models || { models: [ROSTER_MAIN] };
    return jres({ current: modelCurrent || roster.current || 'main',
                  models: roster.models || [ROSTER_MAIN] });
  }
  if (url.indexOf('/api/tasks') === 0) { return jres({ items: [], next_id: 1 }); }
  if (url.indexOf('/api/jobs') === 0) { return jres({ jobs: [], scheduler: false }); }
  if (url.indexOf('/api/login') === 0) {
    // A #code= link from another box's rail claims in a HEADER, never a token:
    // record it so the suite can prove the page sent it and that it never reached
    // localStorage. scenario.handoff_bad is a used/expired code, which must fall
    // through to the token prompt rather than leave the page stuck.
    const hcode = (opts && opts.headers && opts.headers['X-Tinycmdr-Handoff']) || '';
    if (hcode) { handoffs.push(hcode); }
    loginCalls.push(((opts && opts.method) || 'GET') + ':' + ((opts && opts.headers && opts.headers['X-Tinycmdr-Token']) ? 'hdr' : 'no-hdr'));
    if ((opts && opts.method) === 'POST' && hcode && scenario.handoff_bad) {
      return Promise.resolve({ ok: false, status: 401,
                               json: () => Promise.resolve({ error: 'unauthorized' }) });
    }
    // GET is the page's "does this browser already authenticate?" probe (the HttpOnly
    // cookie is unreadable to the page, readable to the server). A fresh profile has
    // no cookie and is refused; scenario.login_ok marks one whose cookie works.
    if ((opts && opts.method) === 'GET' && scenario.login_status) {
      // a server that refuses the page itself (the Host/Origin check): the page must
      // name the address, not the token
      return Promise.resolve({ ok: false, status: scenario.login_status,
                               json: () => Promise.resolve({ error: 'refused' }) });
    }
    if ((opts && opts.method) === 'GET' && !cookieAuth) {
      return Promise.resolve({ ok: false, status: 401,
                               json: () => Promise.resolve({ error: 'unauthorized' }) });
    }
    // A POST is the handover itself: it answers with the cookie, so this browser is
    // authenticated from here on.
    cookieAuth = true;
    return jres({ ok: true });
  }
  if (url.indexOf('/api/log') === 0) { return jres({ lines: [], path: 'tinycmdr.log' }); }
  if (url.indexOf('/api/inventory') === 0) {
    return jres({ skills: [], tools: [], spill: { files: 0, bytes: 0 } });
  }
  if (url.indexOf('/api/live') === 0) {
    // a page that just loaded asks who is running instead of posting a message
    // and having the server turn that into a steer of the run already going
    return jres({ run_id: (active && !active.done) ? active.id : null });
  }
  if (url.indexOf('/api/legion') === 0) {
    legionFetches++;
    // The linked boxes: the rail reads the overview, the page POSTs one of the
    // config ops, and OPEN answers the other box's own URL with the token in the
    // fragment. Nothing is relayed and there are no runs or tabs.
    if (opts && opts.method === 'POST') {
      if (body.op === 'open') {
        legionOpens.push({ name: body.remote });
        return jres({ name: body.remote,
                      url: 'http://' + body.remote + ':8790/#code=hub-code-' + body.remote });
      }
      if (body.op === 'add-remote') {
        legionAdds.push({ name: body.remote, url: body.url, token: body.token });
        if (scenario.legion_add_error) {
          // the hub refused it: the page must show the words and change nothing
          return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve(
            { error: scenario.legion_add_error }) });
        }
        const row = { name: body.remote,
                      numeral: (scenario.legion_cohorts || []).length + 2,
                      host: String(body.url || '').replace(/^https?:\/\//, ''),
                      state: 'ready', error: '', version: '9.9.9' };
        scenario.legion_cohorts = (scenario.legion_cohorts || []).concat([row]);
        return jres({ cohorts: scenario.legion_cohorts,
                      praetorium: { host: 'harness', version: 'harness' },
                      added: { ok: true, name: body.remote,
                               card: { name: 'tinycmdr', version: '9.9.9' } } });
      }
      if (body.op === 'update-remote') {
        legionUpdates.push({ name: body.remote, url: body.url, token: body.token });
        if (scenario.legion_update_error) {
          return Promise.resolve({ ok: false, status: 409, json: () => Promise.resolve(
            { error: scenario.legion_update_error }) });
        }
        const row = (scenario.legion_cohorts || []).find((c) => c.name === body.remote);
        if (row) {
          row.url = body.url;
          row.host = String(body.url || '').replace(/^https?:\/\//, '');
        }
        return jres({ cohorts: scenario.legion_cohorts,
                      praetorium: { host: 'harness', version: 'harness' },
                      updated: { ok: true, name: body.remote, url: body.url,
                                 token_updated: !!body.token,
                                 card: { name: 'tinycmdr', version: '9.9.9' } } });
      }
      if (body.op === 'remove-remote') {
        legionRemovals.push({ name: body.remote });
        if (scenario.legion_remove_error) {
          // the hub refused it: the page must keep the row and show its words
          return Promise.resolve({ ok: false, status: 409, json: () => Promise.resolve(
            { error: scenario.legion_remove_error }) });
        }
        scenario.legion_cohorts = (scenario.legion_cohorts || [])
          .filter((c) => c.name !== body.remote);
        return jres({ cohorts: scenario.legion_cohorts,
                      praetorium: { host: 'harness', version: 'harness' },
                      removed: { ok: true, name: body.remote,
                                 token_removed: true } });
      }
      return jres({ error: 'unknown op' });
    }
    return jres({ cohorts: scenario.legion_cohorts || [],
                  praetorium: { host: 'harness', version: 'harness' } });
  }
  if (url.indexOf('/api/events') === 0) {
    const q = {};
    url.split('?')[1].split('&').forEach((p) => { const kv = p.split('='); q[kv[0]] = kv[1]; });
    const v = pollRun(q.run_id, parseInt(q.since || '0', 10), parseInt(q.rev || '0', 10));
    if (v === null) { return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: 'no such run' }) }); }
    return jres(v);
  }
  if (url.indexOf('/api/steer') === 0) {
    const r = runs.find((x) => x.id === body.run_id);
    if (r && !r.done) { addLine(r, 'you', body.message + '   (mid-run)'); }
    return jres({ queued: true });
  }
  if (url.indexOf('/api/stop') === 0) { return jres({ stopping: true }); }
  if (url.indexOf('/api/run') === 0) {
    if (scenario.run_error_status) {
      return Promise.resolve({ ok: false, status: scenario.run_error_status,
        json: () => Promise.resolve({ error: scenario.run_error_text || 'server error' }) });
    }
    const targetSess = sessions.find((x) => x.key === body.session);
    if (targetSess && targetSess.owner === 'other') {
      return Promise.resolve({ ok: false, status: 403,
        json: () => Promise.resolve({ error: 'that campaign belongs to another browser on this host - you may read it in the shared view, not run in it' }) });
    }
    // the real server answers a '/' command inline with a reply and starts no run -
    // the page's command path posts to the same route (its comment says so)
    if (body.message && body.message[0] === '/') {
      return jres({ reply: scenario.command_reply || 'ok', session: body.session });
    }
    if (scenario.busy_reply && active && !active.done) {
      addLine(active, 'you', body.message + '   (mid-run)');
      return jres({ run_id: active.id, busy: true, steered: true });
    }
    const spec = scenario.runs[runs.length];
    const r = startRun(spec, body.session);
    addLine(r, 'you', body.message);
    return jres({ run_id: r.id, busy: false });
  }
  if (url.indexOf('/api/chat') === 0) { return jres({ reply: 'command reply' }); }
  return jres({});
}
globalThis.fetch = fetchShim;

// ---------------------------------------- the clipboard a plain-http page has
// navigator does not exist in Node, and the LAN page is served over http:// (not a
// secure context), so the path that really runs there is the document one. Capture
// what the selection would have copied, the way execCommand would have.
const copied = [];
globalThis.document.execCommand = (cmd) => {
  const kids = (globalThis.document.body && globalThis.document.body.children) || [];
  const ta = kids[kids.length - 1];
  if (cmd === 'copy' && ta && ta.value !== undefined) { copied.push(ta.value); }
  return true;
};

// -------------------------------------------------------------- fake clock
let timers = [];
globalThis.setTimeout = (fn) => { timers.push(fn); return timers.length; };
globalThis.clearTimeout = () => {};

async function tick() {
  const t = timers; timers = [];
  for (const f of t) { await f(); }
  await new Promise((r) => setImmediate(r));
  return t.length;
}

// --------------------------------------------------------- run the page
// The script is evaluated as the body of a function (so a "reload" can
// re-evaluate it cleanly) and exports the two functions the driver drives. The
// page source itself is untouched: this appended line is the whole difference.
const EXPORTS = "\n;globalThis.__page={send:send,stop:stop,"
  + "newConversation:newConversation,openSession:openSession,fetchFile:fetchFile,"
  + "uploadFiles:uploadFiles,versionCheck:versionCheck,"
  + "switchModel:switchModel,loadModels:loadModels,"
  + "renameSession:renameSession,state:function(){return {sessionKey:sessionKey,"
  + "sessions:sessions,legion:{on:legion.on,cohorts:legion.cohorts,"
  + "praetorium:legion.praetorium}};}};";

function loadPage() {
  pages++;
  freshDom();
  timers = [];                      // a reload kills the old page's poll loop
  globalThis.__page = null;
  try {
    new Function(pageScript + EXPORTS)();
  } catch (e) {
    errors.push('page script threw at load: ' + e.message);
  }
  return globalThis.__page || {};
}
loadPage();

// Each run draws into its own container (div.run, display:contents), so a line
// is that container's child - not a direct child of #log.
function logNodes() {
  const out = [];
  for (const c of byId.log.children) {
    const kids = (c.className === 'run' && c.children.length) ? c.children : [c];
    for (const k of kids) { out.push(k); }
  }
  return out;
}

function rendered() {
  return logNodes().map((k) => ({
    cls: k.className,
    text: k.textContent,
    // the copy button is a child element, so it survives in the render report
    hasCopy: (k.children || []).some((c) => c.className === 'copyb'),
    // an offered download draws an anchor (the click fetches with the token)
    hasFileLink: (k.children || []).some((c) => c.tagName === 'a'),
  }));
}

function noteState() {
  return { text: byId.notetext.textContent, shown: byId.note.className.indexOf('show') >= 0 };
}

async function main() {
  await new Promise((r) => setImmediate(r));
  for (const step of scenario.steps) {
    const page = () => globalThis.__page || {};
    if (step.kind === 'message') {
      byId.in.value = step.text;
      await page().send();
      for (let i = 0; i < (step.polls || 12); i++) { await tick(); }
    } else if (step.kind === 'type') {
      // type into the box during a run and press send: the steer path
      byId.in.value = step.text;
      await page().send();
      for (let i = 0; i < (step.polls || 4); i++) { await tick(); }
    } else if (step.kind === 'reload') {
      // a browser reload: fresh DOM, the transcript comes back from the SERVER
      // (/api/session), and the page has to work out on its own that a run is
      // still going and re-attach to it
      loadPage();
      const n = step.polls || 3;
      for (let i = 0; i < n; i++) { await tick(); }
    } else if (step.kind === 'call') {
      // drive the rail the way a click does
      const fn = page()[step.fn];
      if (typeof fn === 'function') {
        const p = fn.apply(null, step.args || []);
        if (!step.fire) { await p; }   // fire: leave it in flight (a race is the subject)
      }
      for (let i = 0; i < (step.polls || 4); i++) { await tick(); }
    } else if (step.kind === 'input') {
      // type into a field and fire its handler (the rail's search box, or a field
      // inside a dialog the page drew - both looked up the way a browser would)
      const el = byId[step.id] || globalThis.document.getElementById(step.id);
      if (!el) { errors.push('input step: no element #' + step.id); }
      else {
        el.value = step.text;
        if (typeof el.oninput === 'function') { await el.oninput({}); }
        for (let i = 0; i < (step.polls || 4); i++) { await tick(); }
      }
    } else if (step.kind === 'change') {
      // a select's change: set the value and fire the handler a browser would (the
      // header's model control is the one such element)
      const el = byId[step.id] || globalThis.document.getElementById(step.id);
      if (!el) { errors.push('change step: no element #' + step.id); }
      else {
        el.value = step.value;
        if (typeof el.onchange === 'function') { await el.onchange({}); }
        for (let i = 0; i < (step.polls || 4); i++) { await tick(); }
      }
    } else if (step.kind === 'click') {
      // click an element by id: either wiring works (`onclick=`, or addEventListener)
      const el = byId[step.id] || globalThis.document.getElementById(step.id);
      if (!el) {
        errors.push('click step: no element #' + step.id);
      } else if (typeof el.onclick === 'function') {
        await el.onclick({ preventDefault() {} });
      } else {
        for (const fn of (el.listeners.click || [])) { await fn({ preventDefault() {} }); }
      }
      for (let i = 0; i < (step.polls || 2); i++) { await tick(); }
    } else if (step.kind === 'health') {
      // swap the health payload mid-scenario (a lane that fails differently)
      scenario.health = step.value;
      for (let i = 0; i < (step.polls || 2); i++) { await tick(); }
    } else if (step.kind === 'polls') {
      for (let i = 0; i < (step.n || 1); i++) { await tick(); }
    } else if (step.kind === 'clickrow') {
      // click a dynamically drawn row: the first descendant of #<id> whose text
      // contains <text> and which carries a handler (a rail cohort row, a tab)
      const root = byId[step.id];
      // A row or its real <a> (the rib's SELECT door): either carries the click.
      const isLink = (n) => n && n.tagName === 'a' && typeof n.href === 'string' && n.href;
      const find = (n) => {
        if (!n) { return null; }
        const live = (typeof n.onclick === 'function')
          || (n.listeners && n.listeners.click && n.listeners.click.length)
          || isLink(n);
        if (live && String(n.textContent || '').indexOf(step.text) >= 0) { return n; }
        for (const k of (n.children || [])) { const hit = find(k); if (hit) { return hit; } }
        return null;
      };
      const linkIn = (n) => {
        if (!n) { return null; }
        if (isLink(n)) { return n; }
        for (const k of (n.children || [])) { const hit = linkIn(k); if (hit) { return hit; } }
        return null;
      };
      const el = root ? find(root) : null;
      // `meta` is a modified click (cmd/ctrl/shift): an anchor opens a NEW tab and
      // leaves this page alone; anything else follows the link like the browser.
      const ev = { preventDefault() {}, metaKey: !!step.meta,
                   target: el ? (linkIn(el) || el) : null };
      if (!el) {
        errors.push('clickrow step: nothing in #' + step.id + ' matches ' + JSON.stringify(step.text));
      } else {
        if (typeof el.onclick === 'function') {
          await el.onclick(ev);
        } else {
          for (const fn of (el.listeners.click || [])) { await fn(ev); }
        }
        const link = linkIn(el);
        if (link) {
          if (step.meta) { openedLinks.push(link.href); }
          else { navigations.push(link.href); globalThis.location.href = link.href; }
        }
      }
      for (let i = 0; i < (step.polls || 2); i++) { await tick(); }
    } else if (step.kind === 'copy') {
      // click the copy button on the box that contains <text>: the real path
      const target = logNodes().find((k) => (step.cls === undefined || k.className.indexOf(step.cls) >= 0)
        && k.textContent.indexOf(step.text) >= 0);
      if (!target) {
        errors.push('copy step: no box contains ' + JSON.stringify(step.text));
      } else {
        const b = (target.children || []).find((c) => c.className === 'copyb');
        if (!b) { errors.push('copy step: that box has no copy button'); }
        else { for (const fn of (b.listeners.click || [])) { await fn({ stopPropagation() {} }); } }
      }
    }
  }
  const out = {
    state: (globalThis.__page && globalThis.__page.state)
      ? globalThis.__page.state() : {},
    rendered: rendered(),
    runs: runs.map((r) => ({ id: r.id, lines: r.lines.map((l) => ({ i: l.i, kind: l.kind, text: l.text })) })),
    events,
    note: noteState(),
    pages,
    copied,
    prompts: promptCalls,
    bodyCls: (globalThis.document.body || {}).className || '',
    hits: (byId.hits || {}).textContent || '',
    hitsShown: !(byId.hits || {}).hidden,
    stage: (byId['stage-state'] || {}).textContent || null,
    stageS: (byId['stage-status'] || {dataset:{}}).dataset.s,
    logins: loginCalls,
    promptMsg: promptMsg,
    replaced: replaced,
    auth: authSeen,
    handoffs: handoffs,
    token: store.fb_token,
    uploads: uploads,
    modelPosts: modelPosts,
    modelValues: (byId.model && byId.model.children || []).map((o) => o.value),
    modelValue: (byId.model || {}).value || '',
    downloads: (globalThis.__downloads || []),
    composer: byId.in.value,
    ver: { cls: byId.ver.className, title: byId.ver.title },
    warn: { cls: byId.lanewarn.className, text: byId.lanetext.textContent,
            detail: byId.lanetext ? byId.lanedetail.textContent : '',
            detailShown: byId.lanedetail ? !byId.lanedetail.hidden : false },
    config: { cls: byId.configwarn.className, text: byId.configtext.textContent },
    empty: { hidden: !!byId.empty.hidden, text: byId.empty.textContent,
             img: byId.emptymark.getAttribute('src') },
    // the legion surfaces: what the rail's linked-box section and the stage
    // header actually show, and the page each row opened
    chan: byId.chan ? byId.chan.textContent : null,
    stitle: byId.title ? byId.title.textContent : null,
    legionHidden: !!(byId.legion || {}).hidden,
    legionStat: byId.legionstat ? byId.legionstat.textContent : '',
    legionFetches: legionFetches,
    legionAdds: legionAdds,
    legionUpdates: legionUpdates,
    legionRemovals: legionRemovals,
    legionOpens: legionOpens,
    sessionOpens: sessionOpens,
    sessionClaims: sessionClaims,
    navigations: navigations,
    openedLinks: openedLinks,
    groups: (byId.sessions ? byId.sessions.children : [])
      .filter((c) => (c.className || '').indexOf('campaign-group') >= 0)
      .map((c) => c.textContent),
    archive: (byId.sessions ? byId.sessions.children : [])
      .filter((c) => (c.className || '').indexOf('campaign-group') < 0)
      .map((c) => ({ key: c.dataset.key || '', cls: c.className || '',
                     text: c.textContent || '' })),
    opened: openedPages.map((w) => w.location.href),
    openedHow: openedPages.map((w) => w.location.how),
    openedHistory: openedPages.map((w) => w.location.history),
    session: Object.assign({}, globalThis.sessionStorage),
    local: Object.assign({}, store),
    addcohort: (globalThis.document.body.children || [])
      .filter((c) => c.id === 'addcohort').map((c) => c.textContent),
    addcohortFields: (() => {
      const g = (id) => globalThis.document.getElementById(id);
      const nm = g('addcohort-name');
      if (!nm) { return null; }
      return { name: nm.value, url: (g('addcohort-url') || {}).value || '',
               token: (g('addcohort-token') || {}).value || '',
               go: ((g('addcohort-go') || {}).textContent || ''),
               readOnly: !!nm.readOnly };
    })(),
    cohorts: (byId.cohorts ? byId.cohorts.children : []).map((c) => ({
      cls: c.className, text: c.textContent, title: c.title || '',
      dot: deepHas(c, 'dot'), bad: deepHas(c, 'bad'),
      del: deepHas(c, 'campaign-del'), edit: deepHas(c, 'campaign-edit') })),
    retryLabel: byId.laneretry.textContent,
    healthFetches: healthFetches,
    reloads: reloads,
    title: globalThis.document.title,
    href: globalThis.location.href,
    errors,
  };
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => {
  errors.push('driver failed: ' + e.message);
  process.stdout.write(JSON.stringify({ rendered: rendered(), runs: [], events,
                                        note: noteState(), pages, copied, errors }));
});
