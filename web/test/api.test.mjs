import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createSSEParser, requestJson, subscribeEvents } from '../src/api.mjs';

const settle = () => new Promise(resolve => setImmediate(resolve));
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });

function mockRuntime(t) {
  const original = { fetch: globalThis.fetch, setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  const timers = new Map(), delays = [], subscriptions = [];
  let id = 0;
  globalThis.fetch = () => { throw new Error('Unexpected fetch: these tests never use the network'); };
  globalThis.setTimeout = (fn, delay) => { delays.push(delay); timers.set(++id, fn); return id; };
  globalThis.clearTimeout = timer => timers.delete(timer);
  t.after(async () => {
    subscriptions.forEach(close => close());
    await settle();
    Object.assign(globalThis, original);
  });
  return {
    timers, delays,
    subscribe(...args) { const close = subscribeEvents(...args); subscriptions.push(close); return close; },
    async next() {
      const [timer, fn] = timers.entries().next().value || [];
      assert.ok(fn, 'a reconnect timer must be pending');
      timers.delete(timer); fn(); await settle();
    },
  };
}

function stream(text = '') {
  let cancelled = 0;
  const body = new ReadableStream({
    start(controller) { if (text) controller.enqueue(new TextEncoder().encode(text)); },
    cancel() { cancelled++; },
  });
  return { response: new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }), body, get cancelled() { return cancelled; } };
}

test('SSE parser handles split CRLF, multiline UTF-8 data, and replay deduplication', () => {
  const events = [];
  const parser = createSSEParser((event, id) => events.push({ event, id }));
  parser.push(': heartbeat\r\nid: 1\r');
  parser.push('\ndata: {"summary":{"node_id":"节点"},\r\ndata: "score":0.5}\r\n\r\n');
  assert.equal(events.length, 1);
  assert.equal(events[0].event.summary.node_id, '节点');
  assert.equal(events[0].id, '1');
  parser.push('id: 1\ndata: {"duplicate":true}\n\nid: 2\nevent: node.evaluated\ndata: {}\n\n');
  assert.equal(events.length, 2, 'replayed sequence is delivered once');
  assert.equal(events[1].event.type, 'node.evaluated');
  assert.equal(parser.cursor, 2);
});

test('JSON errors retain their code and tokens stay in Authorization headers', async t => {
  mockRuntime(t);
  const requests = [];
  globalThis.fetch = async (url, options) => { requests.push({ url, options }); return json({ error: 'version_conflict' }, 409); };
  await assert.rejects(requestJson('http://localhost/', '/api/tasks', { token: 'private' }), error => error.status === 409 && error.code === 'version_conflict');
  assert.equal(requests[0].options.headers.get('Authorization'), 'Bearer private');
  assert.equal(requests[0].url, 'http://localhost/api/tasks');
});

test('closing an active SSE cancels the reader and releases its lock without source abort support', async t => {
  const runtime = mockRuntime(t), requests = [], received = [];
  const source = stream('id: 4\ndata: {"summary":{"node_id":"n4"}}\n\n');
  globalThis.fetch = async (url, options) => { requests.push({ url, options }); return source.response; };
  const close = runtime.subscribe('http://localhost/', 'r1', 3, event => received.push(event), assert.fail, 'private');
  await settle();
  assert.equal(received.length, 1);
  assert.equal(requests[0].options.headers.Authorization, 'Bearer private');
  assert.equal(requests[0].options.headers['Last-Event-ID'], '3');
  assert.ok(!requests[0].url.includes('private'), 'secrets never enter SSE URLs');
  close(); close(); await settle();
  assert.equal(requests[0].options.signal.aborted, true);
  assert.equal(source.cancelled, 1);
  assert.equal(source.body.locked, false);
  assert.equal(runtime.timers.size, 0);
});

for (const [status, code] of [[409, 'CURSOR_EXPIRED'], [410, 'cursor_expired']]) {
  test(`${status} ${code} awaits snapshot reset before resubscribing at a fresh cursor`, async t => {
    const runtime = mockRuntime(t), requests = [], received = [], errors = [], connections = [];
    const source = stream('id: 20\ndata: {"old":true}\n\nid: 21\ndata: {"summary":{"node_id":"fresh"}}\n\n');
    let rebuilt = false, finishReset;
    const resetGate = new Promise(resolve => { finishReset = resolve; });
    globalThis.fetch = async (url, options) => {
      requests.push({ url, options });
      if (requests.length === 1) return json({ error: code, oldest: 10, newest: 20 }, status);
      assert.equal(rebuilt, true, 'snapshot reset must finish before retry');
      return source.response;
    };
    const close = runtime.subscribe('http://localhost', 'r1', 3, event => received.push(event), error => errors.push(error), 'private', value => connections.push(value), async (error, { signal }) => {
      assert.equal(error.status, status);
      assert.equal(error.oldest, 10);
      assert.equal(signal.aborted, false);
      await resetGate; rebuilt = true;
      return error.newest;
    });
    await settle();
    assert.deepEqual(connections, ['connecting', 'resetting']);
    assert.equal(requests.length, 1);
    assert.equal(runtime.timers.size, 0);
    finishReset(); await settle();
    assert.equal(received.length, 0);
    await runtime.next();
    assert.equal(requests[1].options.headers['Last-Event-ID'], '20');
    assert.equal(new URL(requests[1].url).searchParams.get('after'), '20');
    assert.equal(requests[1].options.headers.Authorization, 'Bearer private');
    assert.equal(received.length, 1);
    assert.equal(received[0].sequence, 21, 'events at the snapshot boundary are not replayed');
    assert.deepEqual(errors, []);
    close(); await settle();
    assert.equal(runtime.timers.size, 0);
  });
}

test('repeated cursor expiry is bounded even if each response advances its boundary', async t => {
  const runtime = mockRuntime(t), errors = [], connections = [];
  let requests = 0, resets = 0;
  globalThis.fetch = async () => json({ error: 'cursor_expired', newest: ++requests * 10 }, 409);
  runtime.subscribe('http://localhost', 'r1', 0, assert.fail, error => errors.push(error), '', value => connections.push(value), async error => { resets++; return error.newest; });
  await settle(); await runtime.next(); await runtime.next();
  assert.equal(requests, 3);
  assert.equal(resets, 2);
  assert.deepEqual(runtime.delays, [1000, 2000]);
  assert.equal(errors.length, 1);
  assert.equal(connections.at(-1), 'error');
  assert.equal(runtime.timers.size, 0, 'no endless 409 loop');
});

for (const reset of [undefined, async () => 0, async () => { throw new Error('snapshot failed'); }]) {
  test(`invalid or failed reset stops instead of silently dropping history (${String(reset)})`, async t => {
    const runtime = mockRuntime(t), errors = [], connections = [];
    let requests = 0;
    globalThis.fetch = async () => { requests++; return json({ error: 'CURSOR_EXPIRED', newest: 10 }, 409); };
    runtime.subscribe('http://localhost', 'r1', 2, assert.fail, error => errors.push(error), '', value => connections.push(value), reset);
    await settle();
    assert.equal(requests, 1);
    assert.equal(errors.length, 1);
    assert.equal(connections.at(-1), 'error');
    assert.equal(runtime.timers.size, 0);
  });
}

test('unrelated 409 remains fatal and never triggers a snapshot reset', async t => {
  const runtime = mockRuntime(t), errors = [];
  globalThis.fetch = async () => json({ error: 'version_conflict' }, 409);
  runtime.subscribe('http://localhost', 'r1', 0, assert.fail, error => errors.push(error), '', () => {}, assert.fail);
  await settle();
  assert.equal(errors[0].code, 'version_conflict');
  assert.equal(runtime.timers.size, 0);
});

test('network failures and empty EOF use exponential backoff capped at 15 seconds; close clears retry', async t => {
  const runtime = mockRuntime(t);
  let requests = 0;
  globalThis.fetch = async () => {
    requests++;
    if (requests % 2) throw new TypeError('fetch failed');
    return new Response(new ReadableStream({ start(controller) { controller.close(); } }));
  };
  const close = runtime.subscribe('http://localhost', 'r1', 0, assert.fail, () => {});
  await settle();
  for (let i = 0; i < 6; i++) await runtime.next();
  assert.deepEqual(runtime.delays, [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
  assert.equal(requests, 7);
  close(); await settle();
  assert.equal(runtime.timers.size, 0);
  assert.equal(requests, 7);
});

test('closing during snapshot reset aborts its signal and schedules no new work', async t => {
  const runtime = mockRuntime(t), errors = [];
  let requests = 0, resetSignal;
  globalThis.fetch = async () => { requests++; return json({ error: 'CURSOR_EXPIRED', newest: 10 }, 409); };
  const close = runtime.subscribe('http://localhost', 'r1', 0, assert.fail, error => errors.push(error), '', () => {}, (_error, { signal }) => {
    resetSignal = signal;
    return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new DOMException('cancelled', 'AbortError')), { once: true }));
  });
  await settle(); close(); await settle();
  assert.equal(resetSignal.aborted, true);
  assert.deepEqual(errors, []);
  assert.equal(requests, 1);
  assert.equal(runtime.timers.size, 0);
});

test('a late fetch response after close is discarded and cancelled', async t => {
  const runtime = mockRuntime(t), connections = [];
  const source = stream('id: 1\ndata: {}\n\n');
  let finish;
  globalThis.fetch = () => new Promise(resolve => { finish = resolve; });
  const close = runtime.subscribe('http://localhost', 'r1', 0, assert.fail, assert.fail, '', value => connections.push(value));
  close(); finish(source.response); await settle();
  assert.deepEqual(connections, ['connecting', 'closed']);
  assert.equal(source.cancelled, 1);
  assert.equal(source.body.locked, false);
  assert.equal(runtime.timers.size, 0);
});
