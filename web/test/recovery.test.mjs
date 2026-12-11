import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import vm from 'node:vm';
import { requestJson, subscribeEvents, paths } from '../src/api.mjs';
import { RunStores, EventBatcher, visibleRange } from '../src/stores.mjs';

// Run the real app in a tiny DOM/IPC fixture, without a browser, server, DOM
// dependency, or network. Only the two static imports are supplied by the test.
const source = (await readFile(new URL('../src/app.mjs', import.meta.url), 'utf8'))
  .replace(/^import .* from '\.\/(api|stores)\.mjs';\n/gm, '');
const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve)); };
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });
const run = (id = 'r1', version = 1) => ({ run_id: id, task_id: `task-${id}`, status: 'running_explore', version });
const ready = (port, token) => ({ running: true, state: 'running', base_url: `http://127.0.0.1:${port}`, token });
const stopped = { running: false, state: 'stopped', base_url: '', token: null };
const starting = { ...stopped, state: 'starting' };

async function fixture(t, { desktop = false, fetch, invoke, search = '' } = {}) {
  const original = { fetch: globalThis.fetch, setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  const timers = new Map(), frames = new Map(), requests = [], ipc = [], streams = [], historyCalls = [], storageWrites = [], logs = [], confirmations = [];
  const rootListeners = new Map(), windowListeners = new Map();
  let id = 0, fetchImpl = fetch, invokeImpl = invoke;
  const content = { scrollTop: 0 }, viewport = { scrollTop: 0, clientHeight: 300 }, space = { style: {}, innerHTML: '' };
  const inputs = { '#backend-url': { value: 'http://127.0.0.1:8787' }, '#backend-token': { value: '' } };
  const root = {
    innerHTML: '',
    addEventListener(type, fn) { rootListeners.set(type, fn); },
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
  const document = {
    activeElement: null, documentElement: {}, addEventListener() {}, getElementById() { return null; },
    querySelector(selector) {
      if (selector === '#app') return root;
      if (selector === '.content' || selector === '.drawer-body') return content;
      if (selector === '#node-viewport') return root.innerHTML.includes('id="node-viewport"') ? viewport : null;
      if (selector === '#node-space') return root.innerHTML.includes('id="node-space"') ? space : null;
      return inputs[selector] || null;
    },
  };
  const window = {
    addEventListener(type, fn) { windowListeners.set(type, fn); },
    confirm(message) { confirmations.push(message); return true; },
  };
  if (desktop) window.__TAURI_INTERNALS__ = {
    async invoke(command, args) {
      assert.ok(['backend_status', 'start_backend', 'stop_backend'].includes(command), 'only fixed backend operations may cross IPC');
      ipc.push({ command, args });
      if (!invokeImpl) throw new Error('Unexpected IPC');
      return invokeImpl(command, args);
    },
  };
  const makeStream = (text = '') => {
    let controller, cancelled = false;
    const body = new ReadableStream({
      start(value) { controller = value; if (text) value.enqueue(new TextEncoder().encode(text)); },
      cancel() { cancelled = true; },
    });
    const stream = { body, response: new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }), get cancelled() { return cancelled; }, fail(error) { controller.error(error); } };
    streams.push(stream); return stream;
  };
  globalThis.setTimeout = (fn, delay) => { timers.set(++id, { fn, delay }); return id; };
  globalThis.clearTimeout = timer => timers.delete(timer);
  globalThis.fetch = async (url, options) => {
    requests.push({ url, options });
    if (fetchImpl) return fetchImpl(new URL(url), options);
    const path = new URL(url).pathname;
    if (path === '/api/harnesses' || path === '/api/tasks') return json({ items: [] });
    if (path === '/api/runs') return json({ items: [run()] });
    const match = /^\/api\/runs\/([^/]+)(\/topology|\/events)?$/.exec(path);
    assert.ok(match, `Unexpected fetch ${path}; no network is allowed`);
    if (match[2] === '/topology') return json({ items: [{ node_id: `node-${match[1]}`, score: 0.5 }], next_cursor: null });
    if (match[2] === '/events') return makeStream().response;
    return json(run(match[1]));
  };
  const context = vm.createContext({
    requestJson, subscribeEvents, paths, RunStores, EventBatcher, visibleRange,
    document, window, location: new URL(`http://127.0.0.1:4173/${search}`),
    history: { replaceState(...args) { historyCalls.push(args); } },
    localStorage: { getItem() { return null; }, setItem(...args) { storageWrites.push(args); } },
    console: Object.fromEntries(['log', 'warn', 'error', 'info'].map(level => [level, (...args) => logs.push(args)])),
    URL, URLSearchParams, AbortController, DOMException, TypeError, crypto: globalThis.crypto,
    setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout,
    requestAnimationFrame(fn) { frames.set(++id, fn); return id; }, cancelAnimationFrame(frame) { frames.delete(frame); },
  });
  const evaluate = expression => vm.runInContext(expression, context);
  t.after(async () => {
    windowListeners.get('pagehide')?.(); await settle();
    Object.assign(globalThis, original);
    assert.equal(timers.size, 0, 'page teardown must leave no retry, polling, or batch timers');
    assert.equal(frames.size, 0, 'page teardown must cancel queued renders');
    assert.ok(streams.every(stream => !stream.body.locked), 'all SSE reader locks must be released');
  });
  vm.runInContext(source, context, { filename: 'app.mjs' });
  await settle();
  return {
    get state() { return evaluate('state'); }, root, timers, requests, ipc, streams, historyCalls, storageWrites, logs, confirmations, evaluate,
    setFetch(fn) { fetchImpl = fn; }, setInvoke(fn) { invokeImpl = fn; }, makeStream,
    async click(dataset) { rootListeners.get('click')({ target: { closest: () => ({ dataset, disabled: false }) } }); await settle(); },
    async submitSettings() { rootListeners.get('submit')({ target: { id: 'settings-form' }, preventDefault() {} }); await settle(); },
    hide() { windowListeners.get('pagehide')(); },
    async restore() { windowListeners.get('pageshow')({ persisted: true }); await settle(); },
    async nextTimer(delay) {
      const entry = [...timers].find(([, value]) => delay === undefined || value.delay === delay);
      assert.ok(entry, `expected a pending timer${delay === undefined ? '' : ` at ${delay}ms`}`);
      timers.delete(entry[0]); entry[1].fn(); await settle();
      return entry[1].delay;
    },
    assertPrivate(tokens) {
      const exposed = JSON.stringify({ urls: requests.map(item => item.url), html: root.innerHTML, historyCalls, storageWrites, logs, ipc });
      for (const token of tokens) assert.ok(!exposed.includes(token), 'tokens must not appear in URLs, rendered markup, storage, logs, or IPC arguments');
    },
  };
}

test('desktop initial startup failure is recoverable from Connection settings with a fresh port/token', async t => {
  let phase = 'failed';
  const app = await fixture(t, {
    desktop: true,
    invoke(command, args) {
      if (command === 'start_backend') {
        assert.equal(JSON.stringify(args), '{"config":null}', 'use the actual Option<BackendConfig> signature with fixed defaults');
        return phase === 'failed' ? { ...stopped, state: 'failed', last_error: 'Python unavailable' } : starting;
      }
      return phase === 'running' ? ready(49101, 'new-private-token') : { ...stopped, state: 'failed' };
    },
  });
  assert.equal(app.state.connected, false);
  assert.equal(app.state.loading, false);
  assert.equal(app.requests.length, 0, 'never fall back to a guessed desktop port');
  await app.click({ action: 'settings' });
  assert.match(app.root.innerHTML, /重新连接 \/ 启动后端/);
  assert.match(app.root.innerHTML, /data-action="restart-backend"/);
  phase = 'starting'; await app.submitSettings();
  assert.equal(app.state.loading, true);
  phase = 'running'; await app.nextTimer(200);
  assert.equal(app.state.connected, true);
  assert.equal(app.state.baseUrl, 'http://127.0.0.1:49101');
  assert.equal(app.state.token, 'new-private-token');
  assert.ok(app.requests.every(item => item.url.startsWith('http://127.0.0.1:49101/')));
  assert.ok(app.requests.every(item => item.options.headers.get('Authorization') === 'Bearer new-private-token'));
  assert.deepEqual(app.ipc.map(item => item.command), ['backend_status', 'start_backend', 'backend_status', 'start_backend', 'backend_status']);
  app.assertPrivate(['new-private-token']);
});

test('desktop refresh recovers the same run after a crash and discards the old stream/backoff', async t => {
  let phase = 'old';
  const app = await fixture(t, {
    desktop: true,
    invoke(command, args) {
      if (command === 'start_backend') { assert.equal(JSON.stringify(args), '{"config":null}'); return starting; }
      if (phase === 'old') return ready(49111, 'old-private-token');
      if (phase === 'crashed') return { ...stopped, state: 'failed' };
      return ready(49112, 'rotated-private-token');
    },
  });
  app.state.draft.request = 'keep my unsent request';
  await app.click({ run: 'r1' });
  assert.equal(app.state.connection, 'connected');
  const oldStream = app.streams[0];
  oldStream.fail(new TypeError('fetch failed')); await settle();
  assert.equal(app.state.connected, false);
  assert.equal(app.state.connection, 'reconnecting');
  phase = 'crashed'; await app.click({ action: 'refresh' });
  assert.equal(app.state.token, '', 'discard stale credentials before awaiting a replacement handle');
  phase = 'new'; await app.nextTimer(200);
  assert.equal(app.state.run.run_id, 'r1');
  assert.equal(app.state.connection, 'connected');
  assert.equal(app.state.connected, true);
  assert.equal(app.state.draft.request, 'keep my unsent request');
  assert.equal(oldStream.body.locked, false);
  assert.equal(app.streams.length, 2);
  const newest = app.requests.filter(item => item.url.startsWith('http://127.0.0.1:49112/'));
  assert.ok(newest.some(item => item.url.includes('/r1/events?')));
  assert.ok(newest.every(item => new Headers(item.options.headers).get('Authorization') === 'Bearer rotated-private-token'));
  assert.ok(![...app.timers.values()].some(timer => timer.delay === 1000), 'old SSE reconnect timer was cleared');
  app.assertPrivate(['old-private-token', 'rotated-private-token']);
});

test('desktop manual restart is discoverable, confirmed, and uses only whitelisted IPC', async t => {
  let phase = 'running';
  const app = await fixture(t, {
    desktop: true,
    invoke(command, args) {
      if (command === 'stop_backend') { phase = 'stopped'; return null; }
      if (command === 'start_backend') { assert.equal(JSON.stringify(args), '{"config":null}'); phase = 'restarted'; return ready(49122, 'restart-private-token'); }
      return phase === 'stopped' ? stopped : ready(49121, 'first-private-token');
    },
  });
  await app.click({ run: 'r1' });
  const old = app.streams[0];
  await app.click({ action: 'settings' });
  assert.match(app.root.innerHTML, /data-action="restart-backend"/);
  await app.click({ action: 'restart-backend' });
  assert.equal(app.confirmations.length, 1);
  assert.deepEqual(app.ipc.map(item => item.command), ['backend_status', 'stop_backend', 'backend_status', 'start_backend']);
  assert.equal(app.state.baseUrl, 'http://127.0.0.1:49122');
  assert.equal(app.state.run.run_id, 'r1');
  assert.equal(app.state.connection, 'connected');
  assert.equal(old.cancelled, true);
  app.assertPrivate(['first-private-token', 'restart-private-token']);
});

test('cursor expiry rebuilds run and paginated topology snapshots before resubscription', async t => {
  const app = await fixture(t);
  let events = 0, snapshots = 0, topologyLoads = 0, finishPage;
  app.setFetch((url, options) => {
    if (url.pathname.endsWith('/events')) {
      events++;
      if (events === 1) return json({ error: 'CURSOR_EXPIRED', oldest: 10, newest: 20 }, 409);
      assert.equal(url.searchParams.get('after'), '20');
      assert.equal(options.headers['Last-Event-ID'], '20');
      return app.makeStream('id: 21\ndata: {"summary":{"node_id":"n3","score":0.9}}\n\n').response;
    }
    if (url.pathname.endsWith('/topology')) {
      if (url.searchParams.has('after')) return new Promise(resolve => { finishPage = resolve; });
      topologyLoads++;
      return topologyLoads === 1 ? json({ items: [{ node_id: 'stale', score: 0.1 }] }) : json({ items: [{ node_id: 'n1', score: 0.7 }], next_cursor: 'n1' });
    }
    snapshots++; return json(run('r1', snapshots));
  });
  await app.click({ run: 'r1' });
  assert.equal(app.state.connection, 'resetting');
  assert.equal(snapshots, 2);
  assert.equal(events, 1);
  assert.equal(app.state.run.version, 1, 'do not partially commit a rebuild');
  app.state.stores.details.set('stale', { artifact: 'stale source' });
  app.state.stores.logs.append({ type: 'stale' });
  finishPage(json({ items: [{ node_id: 'n2', score: 0.8 }], next_cursor: null })); await settle();
  assert.equal(app.state.run.version, 2);
  assert.deepEqual([...app.state.stores.topology.nodes.keys()], ['n1', 'n2']);
  assert.equal(app.state.stores.details.size(), 0);
  assert.equal(app.state.stores.logs.snapshot()[0].type, 'stream.reset');
  assert.equal(events, 1, 'snapshots complete before the bounded retry');
  await app.nextTimer(1000);
  assert.equal(events, 2);
  assert.equal(app.state.connection, 'connected');
  app.state.batcher.flush();
  assert.equal(app.state.stores.topology.nodes.get('n3').score, 0.9);
  assert.equal(app.state.stores.topology.cursor, 21);
});

test('switching runs during a snapshot reset aborts old work and ignores its late response', async t => {
  const app = await fixture(t);
  let oldRunRequests = 0, oldTopologyRequests = 0, finishOldRun, finishOldTopology, oldSignal;
  app.setFetch((url, options) => {
    if (url.pathname === '/api/runs/r2' || url.pathname.includes('/r2/')) {
      if (url.pathname.endsWith('/events')) return app.makeStream().response;
      if (url.pathname.endsWith('/topology')) return json({ items: [{ node_id: 'r2-node' }] });
      return json(run('r2'));
    }
    if (url.pathname.endsWith('/events')) return json({ error: 'cursor_expired', newest: 10 }, 410);
    if (url.pathname.endsWith('/topology')) {
      if (++oldTopologyRequests === 1) return json({ items: [{ node_id: 'r1-node' }] });
      oldSignal = options.signal;
      return new Promise(resolve => { finishOldTopology = resolve; });
    }
    if (++oldRunRequests === 1) return json(run());
    return new Promise(resolve => { finishOldRun = resolve; });
  });
  await app.click({ run: 'r1' });
  assert.equal(app.state.connection, 'resetting');
  await app.click({ run: 'r2' });
  assert.equal(oldSignal.aborted, true);
  finishOldRun(json(run('r1', 99))); finishOldTopology(json({ items: [{ node_id: 'late-r1' }] })); await settle();
  assert.equal(app.state.run.run_id, 'r2');
  assert.equal(app.state.connection, 'connected');
  assert.deepEqual([...app.state.stores.topology.nodes.keys()], ['r2-node']);
  assert.equal(app.requests.filter(item => item.url.includes('/r1/events?')).length, 1);
  assert.ok(![...app.timers.values()].some(timer => timer.delay >= 1000));
});

test('refresh reopens a fatal connection even when the selected run ID is unchanged', async t => {
  const app = await fixture(t);
  let events = 0;
  app.setFetch(url => {
    if (url.pathname === '/api/harnesses' || url.pathname === '/api/tasks') return json({ items: [] });
    if (url.pathname === '/api/runs') return json({ items: [run()] });
    if (url.pathname.endsWith('/topology')) return json({ items: [] });
    if (url.pathname.endsWith('/events')) return ++events === 1 ? json({ error: 'unauthorized' }, 401) : app.makeStream().response;
    return json(run());
  });
  await app.click({ run: 'r1' });
  assert.equal(app.state.connection, 'error');
  assert.equal(app.state.stores.runId, 'r1');
  await app.evaluate('refresh()'); await settle();
  assert.equal(events, 2);
  assert.equal(app.state.connection, 'connected');
  assert.equal(app.state.run.run_id, 'r1');
});

test('leaving a run clears scheduled refresh/batch work and cancels in-flight selected requests', async t => {
  const app = await fixture(t);
  await app.click({ run: 'r1' });
  let selectedSignal, finish;
  app.setFetch((_url, options) => { selectedSignal = options.signal; return new Promise(resolve => { finish = resolve; }); });
  await app.nextTimer(160);
  assert.equal(selectedSignal.aborted, false);
  await app.click({ action: 'new-task' });
  assert.equal(selectedSignal.aborted, true);
  finish(json(run('r1', 99))); await settle();
  assert.equal(app.state.run, null);
  assert.equal(app.state.stores.runId, null);
  assert.equal(app.timers.size, 0);
  assert.ok(app.streams[0].cancelled);
});

test('a late node detail response cannot leak into a run opened after reconnect', async t => {
  const app = await fixture(t);
  await app.click({ run: 'r1' });
  let detailSignal, finish;
  app.setFetch((_url, options) => { detailSignal = options.signal; return new Promise(resolve => { finish = resolve; }); });
  const opening = app.evaluate("openDrawer('node', 'Node', 'old-node', paths.node('r1', 'old-node'))");
  await settle();
  await app.click({ action: 'new-task' });
  assert.equal(detailSignal.aborted, true);
  finish(json({ node_id: 'old-node', artifact: 'old source' })); await opening; await settle();
  assert.equal(app.state.detail, null);
  assert.equal(app.state.drawer, null);
  assert.equal(app.state.stores.details.size(), 0);
});

test('desktop startup polls with bounded backoff and a 30 second deadline, without real waits', async t => {
  const app = await fixture(t, { desktop: true, invoke: () => starting });
  let elapsed = 0, polls = 0;
  while (app.state.loading) { elapsed += await app.nextTimer(); assert.ok(++polls <= 40, 'polling must terminate'); }
  assert.ok(elapsed <= 30000);
  assert.ok(elapsed >= 29000);
  assert.equal(app.state.connected, false);
  assert.match(app.state.error, /超时/);
  assert.equal(app.timers.size, 0);
  assert.equal(app.requests.length, 0);
});

test('failed snapshot rebuild cancels sibling requests and waits for an explicit retry', async t => {
  const app = await fixture(t);
  let topologyRequests = 0, snapshotRequests = 0, siblingSignal;
  app.setFetch((url, options) => {
    if (url.pathname.endsWith('/events')) return json({ error: 'cursor_expired', newest: 20 }, 410);
    if (url.pathname.endsWith('/topology')) {
      if (++topologyRequests === 1) return json({ items: [] });
      siblingSignal = options.signal;
      return new Promise((_resolve, reject) => options.signal.addEventListener('abort', () => reject(new DOMException('cancelled', 'AbortError')), { once: true }));
    }
    return ++snapshotRequests === 1 ? json(run()) : json({ error: 'snapshot_failed' }, 500);
  });
  await app.click({ run: 'r1' });
  assert.equal(app.state.connection, 'error');
  assert.equal(siblingSignal.aborted, true, 'a failed run snapshot must cancel its topology request');
  assert.equal(app.timers.size, 0, 'failed rebuilds must not automatically repeat 409 requests');
  assert.equal(app.requests.filter(item => item.url.includes('/r1/events?')).length, 1);
});

test('pagehide cancels a pending desktop polling timer', async t => {
  const app = await fixture(t, { desktop: true, invoke: () => starting });
  assert.equal(app.timers.size, 1);
  app.hide(); await settle();
  assert.equal(app.timers.size, 0);
  assert.equal(app.requests.length, 0);
});

test('a page restored from back-forward cache reacquires its desktop handle and reconnects', async t => {
  let current = ready(49141, 'before-cache-private-token');
  const app = await fixture(t, { desktop: true, invoke: () => current });
  await app.click({ run: 'r1' });
  const previous = app.streams[0];
  app.hide(); await settle();
  current = ready(49142, 'after-cache-private-token');
  await app.restore();
  assert.equal(app.state.disposed, false);
  assert.equal(app.state.baseUrl, 'http://127.0.0.1:49142');
  assert.equal(app.state.connection, 'connected');
  assert.equal(previous.cancelled, true);
  app.assertPrivate(['before-cache-private-token', 'after-cache-private-token']);
});

test('pagehide cancels desktop polling and a late IPC handle cannot restart requests', async t => {
  let finish;
  const app = await fixture(t, { desktop: true, invoke: () => new Promise(resolve => { finish = resolve; }) });
  assert.equal(app.state.loading, true);
  app.hide(); finish(ready(49131, 'late-private-token')); await settle();
  assert.equal(app.state.token, '');
  assert.equal(app.requests.length, 0);
  assert.equal(app.timers.size, 0);
  app.assertPrivate(['late-private-token']);
});
