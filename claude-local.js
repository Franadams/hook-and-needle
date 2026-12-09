/* Hook & Needle: the stand-in for claude.ai's page runtime.

   On claude.ai the page gets storage, Claude, read-aloud and downloads from `window.claude`.
   Anywhere else, this file provides the same calls, so index.html runs unchanged:

   - Full version (python3 server.py): the board is saved in a SQLite file on your computer,
     and Claude runs through your own Anthropic API key, which stays on the server.
   - Demo (a plain website such as GitHub Pages): the board is saved in this browser only,
     starts with a few example projects, and the Claude features are switched off.

   Read-aloud uses the browser's own voices. Downloads are ordinary file downloads. */
(function () {
  'use strict';
  if (window.claude && typeof window.claude.use === 'function') return; // on claude.ai: use the real one

  const script = document.currentScript;
  const REPO = script && /^https:\/\//.test(script.dataset.repo || '') ? script.dataset.repo : '';
  const API = { 'X-HN': '1' };
  const clone = v => (v == null ? v : JSON.parse(JSON.stringify(v)));
  const err = (code, message, extra) => Object.assign({ code, message: message || code }, extra || {});
  // claude.ai's storage answers an update of a missing document with invalid_argument; the page relies on it
  const missing = () => err('invalid_argument', 'That item doesn’t exist yet.');
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) { /* private mode: fine */ } },
  };

  // ---------- where are we running? ----------
  let homeP = null;
  function home() {
    if (!homeP && !/^(localhost|127\.0\.0\.1)$/.test(location.hostname)) homeP = Promise.resolve({ kind: 'static' });
    if (!homeP) {
      homeP = fetch('api/health', { headers: API, cache: 'no-store' })
        .then(r => (r.ok ? r.json() : null))
        .then(j => (j && j.app === 'hook-and-needle' ? Object.assign({ kind: 'server' }, j) : { kind: 'static' }))
        .catch(() => ({ kind: 'static' }));
    }
    return homeP;
  }

  // ---------- storage backends: list / set / update / remove ----------
  function serverBackend() {
    async function call(method, url, body) {
      let r;
      try {
        r = await fetch(url, {
          method, cache: 'no-store',
          headers: body ? Object.assign({ 'Content-Type': 'application/json' }, API) : API,
          body: body ? JSON.stringify(body) : undefined,
        });
      } catch (_) {
        throw err('unavailable', 'The Hook & Needle server isn’t running.');
      }
      let j = null;
      try { j = await r.json(); } catch (_) { /* not JSON */ }
      if (!r.ok) throw err((j && j.code) || 'unavailable', j && j.message);
      return j;
    }
    return {
      list: col => call('GET', 'api/db?col=' + encodeURIComponent(col)).then(j => j.docs),
      set: (col, id, data) => call('PUT', 'api/db/doc', { col, id, data }),
      update: (col, id, patch) => call('PATCH', 'api/db/doc', { col, id, patch }),
      remove: (col, id) => call('DELETE', 'api/db/doc?col=' + encodeURIComponent(col) + '&id=' + encodeURIComponent(id)),
    };
  }

  function idbBackend() {
    let dbp = null;
    function open() {
      if (!dbp) {
        dbp = new Promise((resolve, reject) => {
          const rq = indexedDB.open('hook-and-needle', 1);
          rq.onupgradeneeded = () => {
            const st = rq.result.createObjectStore('docs', { keyPath: ['col', 'id'] });
            st.createIndex('col', 'col');
          };
          rq.onsuccess = () => {
            const db = rq.result;
            db.onclose = () => { dbp = null; }; // closed by the browser: open again next time
            db.onversionchange = () => { db.close(); dbp = null; };
            resolve(db);
          };
          rq.onerror = () => { dbp = null; reject(rq.error); };
          rq.onblocked = () => { dbp = null; reject(new Error('blocked')); };
        });
      }
      return dbp;
    }
    function attempt(mode, fn) {
      return open().then(db => new Promise((resolve, reject) => {
        const t = db.transaction('docs', mode); // throws InvalidStateError on a closed connection
        let out;
        fn(t.objectStore('docs'), v => { out = v; });
        t.oncomplete = () => resolve(out);
        t.onerror = ev => reject((ev && ev.target && ev.target.error) || t.error); // the request's error, e.g. quota
        t.onabort = () => reject(t.error || new Error('aborted'));
      }));
    }
    function tx(mode, fn) {
      return attempt(mode, fn)
        .catch(e => {
          if (e && e.name === 'InvalidStateError') { dbp = null; return attempt(mode, fn); }
          throw e;
        })
        .catch(e => {
          throw err(e && e.name === 'QuotaExceededError' ? 'quota_exceeded' : 'unavailable', String((e && e.message) || e));
        });
    }
    return {
      ready: () => open(),
      list: col => tx('readonly', (st, out) => {
        const rq = st.index('col').getAll(col);
        rq.onsuccess = () => out(rq.result.map(r => ({ id: r.id, data: r.data })));
      }),
      set: (col, id, data) => tx('readwrite', st => { st.put({ col, id, data }); }),
      update: (col, id, patch) => tx('readwrite', (st, out) => {
        const rq = st.get([col, id]);
        rq.onsuccess = () => {
          if (!rq.result) { out(false); return; }
          st.put({ col, id, data: Object.assign(rq.result.data, patch) });
          out(true);
        };
      }).then(ok => { if (!ok) throw missing(); }),
      remove: (col, id) => tx('readwrite', st => { st.delete([col, id]); }),
    };
  }

  function memoryBackend() {
    const m = new Map(), key = (c, i) => c + '\u0000' + i;
    return {
      list: async col => [...m.values()].filter(r => r.col === col).map(r => ({ id: r.id, data: clone(r.data) })),
      set: async (col, id, data) => { m.set(key(col, id), { col, id, data: clone(data) }); },
      update: async (col, id, patch) => {
        const r = m.get(key(col, id));
        if (!r) throw missing();
        Object.assign(r.data, clone(patch));
      },
      remove: async (col, id) => { m.delete(key(col, id)); },
    };
  }

  let browserP = null;
  const browser = () => browserP || (browserP = browserBackend());
  async function browserBackend() {
    try {
      if (!window.indexedDB) throw new Error('no indexedDB');
      const b = idbBackend();
      await b.ready();
      return { backend: b, saved: true };
    } catch (_) {
      return { backend: memoryBackend(), saved: false };
    }
  }

  // ---------- the db API the page uses: collection(path).doc(id).set/update/delete, onSnapshot ----------
  function makeDb(backend, seed) {
    const cols = new Map();
    const chan = typeof BroadcastChannel === 'function' ? new BroadcastChannel('hook-and-needle-db') : null;
    let queue = Promise.resolve(); // one write at a time, in the order the page made them

    function state(path) {
      let c = cols.get(path);
      if (!c) { c = { path, docs: null, listeners: new Set(), loading: null, pending: [] }; cols.set(path, c); }
      return c;
    }
    function apply(map, op) {
      if (op.kind === 'set') map.set(op.id, clone(op.body));
      else if (op.kind === 'delete') map.delete(op.id);
      else if (map.has(op.id)) map.set(op.id, Object.assign(clone(map.get(op.id)), clone(op.body)));
    }
    function snapshot(c) {
      const docs = [...c.docs.entries()].map(([id, data]) => ({ id, exists: true, data: () => clone(data) }));
      return { docs, size: docs.length, empty: !docs.length, metadata: { fromCache: false, hasPendingWrites: c.pending.length > 0 } };
    }
    function emit(c) {
      if (!c.docs) return;
      const snap = snapshot(c);
      c.listeners.forEach(l => { try { l.next(snap); } catch (e) { console.error(e); } });
    }
    function fail(c, e) { c.listeners.forEach(l => { if (l.error) try { l.error(e); } catch (x) { console.error(x); } }); }
    async function load(c) {
      let list = await backend.list(c.path);
      if (seed && !list.length) {
        const seeded = await seed(c.path, backend);
        if (seeded.length) { list = seeded; if (chan) chan.postMessage({ col: c.path }); }
      }
      const docs = new Map(list.map(d => [d.id, d.data]));
      c.pending.forEach(op => apply(docs, op)); // writes from this tab that haven't been stored yet
      c.docs = docs;
      emit(c);
    }
    function reload(c) { return load(c).catch(e => fail(c, e)); }
    if (chan) chan.onmessage = ev => { const c = cols.get(ev.data && ev.data.col); if (c && c.listeners.size) reload(c); };

    function write(path, id, kind, payload) {
      const c = state(path), body = clone(payload);
      if (kind !== 'delete' && (!body || typeof body !== 'object' || Array.isArray(body))) {
        return Promise.reject(err('invalid_argument', 'A document must be an object.'));
      }
      const op = { id, kind, body };
      if (c.docs) {
        if (kind === 'update' && !c.docs.has(id)) return Promise.reject(missing());
        apply(c.docs, op);
        queueMicrotask(() => emit(c)); // the page sees its own change straight away
      }
      c.pending.push(op);
      const settle = () => { const i = c.pending.indexOf(op); if (i >= 0) c.pending.splice(i, 1); };
      const run = () => (kind === 'set' ? backend.set(path, id, body) : kind === 'update' ? backend.update(path, id, body) : backend.remove(path, id));
      const p = queue.then(run).then(
        () => { settle(); if (chan) chan.postMessage({ col: path }); },
        e => { settle(); if (c.listeners.size) reload(c); throw e; },
      );
      queue = p.catch(() => {});
      return p;
    }
    function docRef(path, id) {
      return {
        id, path: path + '/' + id,
        set: data => write(path, id, 'set', data),
        update: patch => write(path, id, 'update', patch),
        delete: () => write(path, id, 'delete'),
        async get() {
          const list = await backend.list(path), d = list.find(x => x.id === id);
          return { id, exists: !!d, data: () => (d ? clone(d.data) : undefined) };
        },
      };
    }
    function collection(path) {
      if (typeof path !== 'string' || path.split('/').length % 2 !== 1) throw err('invalid_argument', 'That isn’t a collection path.');
      return {
        path,
        doc: id => docRef(path, String(id)),
        onSnapshot(next, error) {
          const c = state(path), l = { next, error };
          c.listeners.add(l);
          if (c.docs) queueMicrotask(() => { if (c.listeners.has(l)) next(snapshot(c)); });
          else if (!c.loading) c.loading = load(c).catch(e => { c.loading = null; fail(c, e); });
          return () => { c.listeners.delete(l); };
        },
      };
    }
    return Object.freeze({
      collection,
      doc(p) { const i = String(p).lastIndexOf('/'); return docRef(String(p).slice(0, i), String(p).slice(i + 1)); },
    });
  }

  // the demo starts with a few example projects (demo-board.json), once per browser
  async function demoSeed(col, backend, remember) {
    if (remember && store.get('hn-demo-seeded')) return []; // emptied on purpose: leave it empty
    try {
      const r = await fetch('demo-board.json', { cache: 'no-cache' });
      if (!r.ok) return [];
      const seed = await r.json(), day = 86400000, now = Date.now();
      const docs = (seed.docs || []).map(d => {
        const data = clone(d.data);
        for (const k of ['createdAt', 'updatedAt', 'finishedAt']) {
          if (typeof data[k + 'DaysAgo'] === 'number') { data[k] = now - data[k + 'DaysAgo'] * day; delete data[k + 'DaysAgo']; }
        }
        return { id: d.id, data };
      });
      for (const d of docs) await backend.set(col, d.id, d.data);
      if (remember) store.set('hn-demo-seeded', '1');
      return docs;
    } catch (_) {
      return []; // try again next visit
    }
  }

  // ---------- Claude (full version only) ----------
  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => { const s = String(r.result); resolve(s.slice(s.indexOf(',') + 1)); };
      r.onerror = () => reject(r.error);
      r.readAsDataURL(blob);
    });
  }
  // the answer should be bare JSON; tolerate a code fence or a stray sentence around it
  function parseJson(text) {
    let t = text.trim();
    const fence = t.match(/^```[a-zA-Z]*\s*\n([\s\S]*?)\n?```$/);
    if (fence) t = fence[1].trim();
    try { return JSON.parse(t); } catch (_) { /* look for the value inside */ }
    const start = t.search(/[[{]/);
    if (start < 0) return undefined;
    const end = t.lastIndexOf(t[start] === '{' ? '}' : ']');
    if (end <= start) return undefined;
    try { return JSON.parse(t.slice(start, end + 1)); } catch (_) { return undefined; }
  }

  function makeSample() {
    async function run(input, opts, json) {
      opts = opts || {};
      const signal = opts.signal;
      let text = '';
      const cancelled = () => err('cancelled', 'Stopped.', { text });
      if (signal && signal.aborted) throw cancelled();
      const messages = typeof input === 'string' ? [{ role: 'user', content: input }] : input;
      const images = [];
      for (const b of opts.images || []) {
        if (!(b instanceof Blob)) throw err('image_rejected', 'That photo couldn’t be read.');
        images.push({ media_type: b.type || 'image/jpeg', data: await blobToBase64(b) });
      }
      const tier = opts.modelTier === 'quick' || opts.modelTier === 'complex' ? opts.modelTier : 'default';
      let r;
      try {
        r = await fetch('api/claude', {
          method: 'POST', signal, cache: 'no-store',
          headers: Object.assign({ 'Content-Type': 'application/json' }, API),
          body: JSON.stringify({ messages, images, tier, json: !!json }),
        });
      } catch (_) {
        if (signal && signal.aborted) throw cancelled();
        throw err('offline', 'The Hook & Needle server isn’t running.');
      }
      if (!r.ok) {
        let j = null;
        try { j = await r.json(); } catch (_) { /* not JSON */ }
        const e = err((j && j.code) || 'error', j && j.message);
        keyProblem(e);
        throw e;
      }
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = '', stop = null, failure = null;
      const line = raw => {
        const s = raw.trim();
        if (!s) return;
        let ev;
        try { ev = JSON.parse(s); } catch (_) { return; }
        if (ev.t === 'text') {
          text += ev.text;
          if (opts.onText) try { opts.onText({ text, delta: ev.text }); } catch (e) { console.error(e); }
        } else if (ev.t === 'done') stop = ev.stop_reason || 'end_turn';
        else if (ev.t === 'error') failure = err(ev.code || 'error', ev.message);
      };
      try {
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let nl;
          while ((nl = buf.indexOf('\n')) >= 0) { line(buf.slice(0, nl)); buf = buf.slice(nl + 1); }
        }
        line(buf + dec.decode());
      } catch (_) {
        if (signal && signal.aborted) throw cancelled();
        throw err('offline', 'The connection to the server dropped.', { text });
      }
      if (failure) { failure.text = text; keyProblem(failure); throw failure; }
      if (!stop) throw err('error', 'The answer stopped part-way.', { text });
      if (stop === 'refusal') throw err('refused', 'Claude couldn’t help with that one.', { text });
      return { text, truncated: stop === 'max_tokens' };
    }
    const sample = (input, opts) => run(input, opts, false);
    sample.json = async (input, opts) => {
      const { text, truncated } = await run(input, opts, true);
      if (!text.trim()) throw err('empty_completion', 'The answer was empty.');
      const v = parseJson(text);
      if (v === undefined) throw err('invalid_json', truncated ? 'The answer was cut off.' : 'The answer wasn’t valid JSON.', { text });
      return v;
    };
    sample.limits = async () => ({ images: true });
    return Object.freeze(sample);
  }

  // ---------- read aloud (the browser's own voices) ----------
  function makeTts() {
    const synth = window.speechSynthesis;
    if (!synth || typeof window.SpeechSynthesisUtterance !== 'function') return null;
    const stateFns = new Set(), lineFns = new Set();
    let state = 'idle', rate = 1, run = 0, current = null;
    const clampRate = r => Math.min(1.5, Math.max(0.7, Number(r) || 1));
    function setState(s, reason) {
      if (s === state) return;
      state = s;
      stateFns.forEach(f => { try { f({ state: s, reason }); } catch (e) { console.error(e); } });
    }
    function finish(reason, error) {
      const c = current;
      current = null;
      setState('idle', reason);
      if (c) { if (error) c.reject(error); else c.resolve(); }
    }
    function interrupt(reason) {
      run++;
      const c = current;
      current = null;
      try { synth.cancel(); } catch (_) { /* nothing to cancel */ }
      if (c) c.reject(err('stopped', 'Reading stopped.', { reason }));
    }
    function voiceFor(lang) {
      const l = (lang || 'en').toLowerCase(), vs = synth.getVoices() || [];
      const fits = v => v.lang && v.lang.toLowerCase().startsWith(l);
      return vs.find(v => v.default && fits(v)) || vs.find(v => v.localService && fits(v)) || vs.find(fits) || null;
    }
    function speak(input, opts) {
      opts = opts || {};
      const lines = (Array.isArray(input) ? input : [{ text: input }])
        .map(l => (typeof l === 'string' ? { text: l } : l))
        .filter(l => l && l.text);
      interrupt('interrupted'); // a new reading replaces the one speaking
      if (opts.rate) rate = clampRate(opts.rate);
      if (!lines.length) { setState('idle', 'completed'); return Promise.resolve(); }
      const my = run;
      setState('speaking'); // straight away, so Stop works before the first word is heard
      return new Promise((resolve, reject) => {
        current = { resolve, reject };
        let i = 0;
        // one line at a time, so a speed change applies from the next line
        const next = () => {
          if (my !== run) return;
          if (i >= lines.length) { finish('completed'); return; }
          const ln = lines[i], index = i++;
          const u = new SpeechSynthesisUtterance(String(ln.text).slice(0, 2000));
          u.lang = ln.language || opts.language || 'en';
          const v = voiceFor(u.lang);
          if (v) u.voice = v;
          u.rate = clampRate(ln.rate || rate);
          u.onstart = () => {
            if (my !== run) return;
            setState('speaking');
            lineFns.forEach(f => { try { f({ line: index, id: ln.id }); } catch (e) { console.error(e); } });
          };
          u.onend = () => next();
          u.onerror = e => {
            if (my !== run) return; // our own cancel (run was bumped first)
            run++;
            try { synth.cancel(); } catch (_) { /* already stopped */ }
            if (e.error === 'interrupted' || e.error === 'canceled') {
              // cut off by something else (another tab speaking, the system): end the reading cleanly
              finish('interrupted', err('stopped', 'Reading stopped.', { reason: 'interrupted' }));
              return;
            }
            const code = e.error === 'not-allowed' ? 'no_gesture' : e.error === 'synthesis-unavailable' ? 'unavailable' : 'error';
            finish(code, err(code, 'That couldn’t be read aloud.'));
          };
          synth.speak(u);
        };
        next();
      });
    }
    return Object.freeze({
      speak,
      add: (lines, opts) => speak(lines, opts),
      stop() { interrupt('viewer_stopped'); setState('idle', 'viewer_stopped'); return Promise.resolve(); },
      pause() { try { synth.pause(); } catch (_) { /* ignore */ } setState('paused'); return Promise.resolve(); },
      resume() { try { synth.resume(); } catch (_) { /* ignore */ } setState('speaking'); return Promise.resolve(); },
      setRate(r) { rate = clampRate(r); return Promise.resolve(); },
      onState(fn) { stateFns.add(fn); return () => stateFns.delete(fn); },
      onLine(fn) { lineFns.add(fn); return () => lineFns.delete(fn); },
      onPosition() { return () => {}; },
    });
  }

  // ---------- downloads and the viewer ----------
  const downloads = Object.freeze({
    async save(opts) {
      const { filename, data, mimeType } = opts || {};
      if (!filename || data == null) throw err('invalid_argument', 'Nothing to save.');
      const blob = data instanceof Blob ? data : new Blob([data], { type: mimeType || 'application/octet-stream' });
      const url = URL.createObjectURL(blob), a = document.createElement('a');
      a.href = url;
      a.download = String(filename).replace(/[\\/:*?"<>|]+/g, '-');
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      return { saved: true };
    },
  });
  const user = Object.freeze({
    id: async () => 'local',
    me: async () => ({ id: 'local', name: '' }),
    isOwner: () => true,
    canEdit: () => true,
    can: () => true,
    profiles: async ids => Object.fromEntries((ids || []).map(i => [i, { id: i, name: '' }])),
    search: async () => [],
  });

  // ---------- a small note in the corner: demo, or "add your API key" ----------
  let noteEl = null;
  function whenBody(fn) {
    if (document.body) fn();
    else document.addEventListener('DOMContentLoaded', fn, { once: true });
  }
  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'style') e.style.cssText = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v);
    }
    kids.flat().forEach(k => { if (k != null) e.append(k); });
    return e;
  }
  function showNote(build, onClose) {
    whenBody(() => {
      if (noteEl) noteEl.remove();
      const close = el('button', {
        type: 'button', 'aria-label': 'Close this note',
        style: 'position:absolute;top:6px;right:8px;border:0;background:none;font:700 20px/1 var(--f-display,sans-serif);color:var(--muted,#7d6570);cursor:pointer;padding:4px 6px',
        onclick: () => { if (noteEl) noteEl.remove(); noteEl = null; if (onClose) onClose(); },
      }, '×');
      noteEl = el('aside', {
        role: 'complementary', 'aria-label': 'About this version',
        style: 'position:fixed;left:16px;bottom:calc(16px + env(safe-area-inset-bottom,0px));z-index:39;max-width:min(380px,calc(100% - 32px));'
          + 'background:var(--paper,#fffdfd);color:var(--ink,#3b2a30);border:2px dashed var(--pink,#f7b9cb);border-radius:16px;'
          + 'padding:10px 34px 10px 14px;box-shadow:var(--shadow,0 6px 20px rgba(0,0,0,.12));font:13.5px/1.45 var(--f-body,sans-serif)',
      }, close, build());
      document.body.append(noteEl);
    });
  }
  const strong = t => el('strong', { style: 'font-family:var(--f-display,sans-serif);font-weight:600' }, t);
  const link = (href, t) => el('a', { href, target: '_blank', rel: 'noopener' }, t);

  function demoNote(saved) {
    if (saved && store.get('hn-demo-note') === 'closed') return;
    showNote(() => el('div', null,
      strong('Demo'),
      saved ? ' · Saved in this browser only. ' : ' · This browser isn’t saving, so changes last until you close the page. ',
      'Claude’s breakdowns and patterns need the full version. ',
      REPO ? link(REPO + '#readme', 'How to run it') : null,
    ), () => store.set('hn-demo-note', 'closed'));
  }

  function keyNote(message) {
    showNote(() => {
      const input = el('input', {
        type: 'password', autocomplete: 'off', spellcheck: 'false', placeholder: 'sk-ant-…', 'aria-label': 'Anthropic API key',
        style: 'flex:1 1 180px;min-width:0;font:inherit;padding:7px 10px;border:2px solid var(--line,#f5d3dd);border-radius:12px;background:var(--paper,#fff);color:inherit',
      });
      const msg = el('p', { role: 'status', style: 'margin:6px 0 0;font-size:13px;color:var(--danger,#c0392b)' }, message || '');
      const save = el('button', { type: 'submit', class: 'btn small' }, 'Save key');
      const form = el('form', {
        style: 'display:flex;flex-wrap:wrap;gap:8px;margin-top:8px',
        onsubmit: async e => {
          e.preventDefault();
          msg.textContent = '';
          save.disabled = true;
          try {
            const r = await fetch('api/key', {
              method: 'POST', cache: 'no-store',
              headers: Object.assign({ 'Content-Type': 'application/json' }, API),
              body: JSON.stringify({ key: input.value }),
            });
            const j = await r.json().catch(() => null);
            if (!r.ok) { msg.textContent = (j && j.message) || 'That key couldn’t be saved.'; save.disabled = false; return; }
            location.reload();
          } catch (_) {
            msg.textContent = 'The Hook & Needle server isn’t running.';
            save.disabled = false;
          }
        },
      }, input, save);
      return el('div', null,
        strong('Turn on the Claude features.'), ' ',
        'Paste your Anthropic API key. It’s saved in the .env file in your Hook & Needle folder and only ever sent to Anthropic. ',
        link('https://console.anthropic.com/settings/keys', 'Get a key'),
        form, msg);
    });
  }
  // a wrong key or an empty balance: bring the key note back with the reason
  function keyProblem(e) {
    if (e && (e.code === 'bad_key' || e.code === 'no_key' || e.code === 'billing' || e.code === 'bad_model')) keyNote(e.message);
  }

  // ---------- window.claude.use(name) ----------
  const made = new Map();
  async function build(name) {
    const h = await home();
    switch (name) {
      case 'db': {
        if (h.kind === 'server') return makeDb(serverBackend(), null);
        const b = await browser();
        return makeDb(b.backend, (col, be) => demoSeed(col, be, b.saved));
      }
      case 'user': return user;
      case 'sample':
        if (h.kind !== 'server') { demoNote((await browser()).saved); return null; }
        if (!h.sdk) { showNote(() => el('div', null, strong('Claude features are off.'), ' Start the app with start.command so it can install the Anthropic library.')); return null; }
        if (!h.ai) { keyNote(''); return null; }
        return makeSample();
      case 'tts': return makeTts();
      case 'downloads': return downloads;
      default: return null;
    }
  }
  function use(name) {
    if (!made.has(name)) made.set(name, build(String(name)).catch(e => { console.error(e); return null; }));
    return made.get(name);
  }
  window.claude = Object.freeze({ use });
})();
