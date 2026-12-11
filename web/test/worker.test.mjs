import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';
import { computeTopologyMetrics, parseUnifiedDiff } from '../src/worker.mjs';
import { TopologyStore, LogRingBuffer, RunStores, EventBatcher, visibleRange } from '../src/stores.mjs';
import { requestJson, subscribeEvents, paths } from '../src/api.mjs';

// 1. Pure metrics computation
const empty = computeTopologyMetrics([]);
assert.deepEqual(empty, { count: 0, evaluated: 0, bestScore: 0, bestNodeId: null, maxDepth: 0, branchCount: 0 });

const metrics = computeTopologyMetrics([
  { node_id: 'r', parent_id: null, score: 0, status: 'evaluated' },
  { node_id: 'b0_a0', parent_id: 'r', score: 0.4, status: 'evaluated' },
  { node_id: 'b0_a1', parent_id: 'b0_a0', score: 0.92, status: 'evaluated' },
  { node_id: 'b1_a0', parent_id: 'r', score: 0.5, status: 'pending' },
]);
assert.equal(metrics.count, 4);
assert.equal(metrics.evaluated, 3);
assert.equal(metrics.bestScore, 0.92);
assert.equal(metrics.bestNodeId, 'b0_a1');
assert.equal(metrics.maxDepth, 2);
assert.equal(metrics.branchCount, 2);

// 2. Unified diff parser
const diff = parseUnifiedDiff([
  '--- a/solution.py',
  '+++ b/solution.py',
  '@@ -1,2 +1,3 @@',
  '-def f(x): return x',
  '+def f(x):',
  '+    return x + 1',
  ' # end',
].join('\n'));
assert.deepEqual(diff, { added: 2, removed: 1, hunks: 1, totalLines: 7 });

// 3. Cached TopologyStore reversedView & LogRingBuffer.recent consistency
const topo = new TopologyStore();
topo.load([{ node_id: 'n1', score: 0.1 }, { node_id: 'n2', score: 0.5 }]);
assert.deepEqual(topo.reversedView().map(n => n.node_id), ['n2', 'n1']);
topo.apply([{ summary: { node_id: 'n3', score: 0.9 } }], 1);
assert.deepEqual(topo.reversedView().map(n => n.node_id), ['n3', 'n2', 'n1']);
topo.clear();
assert.equal(topo.reversedView().length, 0);

const ring = new LogRingBuffer(5);
ring.append(['a', 'b', 'c', 'd', 'e', 'f', 'g']);
assert.deepEqual(ring.snapshot(), ['c', 'd', 'e', 'f', 'g']);
assert.deepEqual(ring.recent(3), ['g', 'f', 'e']);

// 4. Worker lifecycle: 20 run switches + pagehide must terminate every spawned Worker
const source = (await readFile(new URL('../src/app.mjs', import.meta.url), 'utf8'))
  .replace(/^import .* from '\.\/(api|stores)\.mjs';\n/gm, '');
const workers = [];
class FakeWorker {
  constructor(url, opts) {
    this.url = url; this.opts = opts; this.terminated = false;
    this.listeners = []; this.messages = [];
    workers.push(this);
  }
  addEventListener(type, fn) { if (type === 'message') this.listeners.push(fn); }
  postMessage(msg) {
    this.messages.push(msg);
    if (msg.op === 'topology_metrics') {
      const result = computeTopologyMetrics(msg.payload);
      for (const fn of this.listeners) fn({ data: { id: msg.id, ok: true, result } });
    }
  }
  terminate() { this.terminated = true; }
}
const windowListeners = new Map();
const root = { innerHTML: '', addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; } };
const content = { scrollTop: 0 };
const document = {
  activeElement: null, documentElement: {}, addEventListener() {}, getElementById() { return null; },
  querySelector(sel) {
    if (sel === '#app') return root;
    if (sel === '.content' || sel === '.drawer-body') return content;
    return null;
  },
};
const ctx = vm.createContext({
  requestJson, subscribeEvents, paths, RunStores, EventBatcher, visibleRange,
  Worker: FakeWorker,
  document,
  window: { addEventListener(t, fn) { windowListeners.set(t, fn); }, confirm: () => true },
  location: new URL('http://127.0.0.1:4173/'),
  history: { replaceState() {} },
  localStorage: { getItem: () => null, setItem() {} },
  console, URL, URLSearchParams, AbortController, DOMException, TypeError,
  crypto: globalThis.crypto, setTimeout, clearTimeout,
  requestAnimationFrame: () => 1, cancelAnimationFrame: () => {},
});
const origFetch = globalThis.fetch;
globalThis.fetch = async url => {
  const path = new URL(url).pathname;
  if (path === '/api/harnesses' || path === '/api/tasks') return new Response(JSON.stringify({ items: [] }));
  if (path === '/api/runs') return new Response(JSON.stringify({ items: [] }));
  if (path.endsWith('/topology')) return new Response(JSON.stringify({ items: [{ node_id: 'n1', parent_id: 'r', score: 0.7, status: 'evaluated' }], next_cursor: null }));
  if (path.endsWith('/events')) return new Response(new ReadableStream({ start() {} }), { headers: { 'Content-Type': 'text/event-stream' } });
  return new Response(JSON.stringify({ run_id: 'r', status: 'running_explore', version: 1 }));
};
try {
  vm.runInContext(source, ctx, { filename: 'app.mjs' });
  for (let i = 0; i < 20; i++) {
    vm.runInContext(`connectRun({ run_id: 'r-${i}', task_id: 't-${i}', status: 'running_explore', version: 1 })`, ctx);
  }
  assert.equal(workers.length, 20);
  assert.equal(workers.slice(0, 19).every(w => w.terminated), true, 'every prior worker must be terminated on switch');
  assert.equal(workers[19].terminated, false);
  windowListeners.get('pagehide')();
  assert.equal(workers.every(w => w.terminated), true, 'pagehide must terminate the active worker');
} finally {
  globalThis.fetch = origFetch;
}

console.log('web worker self-test OK');
