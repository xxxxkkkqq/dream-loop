// Only bounded summaries belong in stores. Source, diff and logs load on demand.
const nodeSummary = (node, previous = {}) => ({
  node_id: String(node.node_id),
  parent_id: node.parent_id ?? previous.parent_id ?? null,
  branch: node.branch ?? previous.branch ?? null,
  attempt: node.attempt ?? previous.attempt ?? null,
  score: Number.isFinite(Number(node.score)) ? Number(node.score) : (previous.score ?? 0),
  status: String(node.status ?? previous.status ?? 'unknown'),
  summary: String(node.summary ?? previous.summary ?? '').slice(0, 1000),
  eventCount: previous.eventCount || 0,
});

export class TopologyStore {
  constructor(limit = 10000) {
    this.limit = Math.max(1, limit);
    this.nodes = new Map();
    this.cursor = 0;
    this._snapshotCache = null;
    this._reversedCache = null;
  }
  _invalidate() { this._snapshotCache = null; this._reversedCache = null; }
  apply(events, cursor = this.cursor) {
    let changed = false;
    for (const event of events) {
      const summary = event.summary || {};
      if (!summary.node_id) continue;
      const previous = this.nodes.get(summary.node_id) || {};
      this.nodes.set(summary.node_id, { ...nodeSummary(summary, previous), eventCount: (previous.eventCount || 0) + (event.eventCount || 1) });
      changed = true;
    }
    if (changed) { this.trim(); this._invalidate(); }
    this.cursor = Math.max(this.cursor, Number(cursor) || 0);
  }
  trim() { while (this.nodes.size > this.limit) this.nodes.delete(this.nodes.keys().next().value); }
  snapshot() {
    if (this._snapshotCache === null) this._snapshotCache = [...this.nodes.values()];
    return this._snapshotCache.slice();
  }
  reversedView() {
    if (this._reversedCache === null) {
      if (this._snapshotCache === null) this._snapshotCache = [...this.nodes.values()];
      this._reversedCache = this._snapshotCache.slice().reverse();
    }
    return this._reversedCache;
  }
  load(nodes = []) {
    let changed = false;
    for (const node of nodes) {
      if (!node?.node_id) continue;
      const previous = this.nodes.get(node.node_id);
      this.nodes.set(node.node_id, nodeSummary({ ...node, ...(previous || {}) }, previous));
      changed = true;
    }
    if (changed) { this.trim(); this._invalidate(); }
  }
  clear() { this.nodes.clear(); this.cursor = 0; this._invalidate(); }
}

export class LogRingBuffer {
  constructor(limit = 1000) { this.limit = Math.max(1, limit); this.lines = []; }
  append(lines) {
    const next = Array.isArray(lines) ? lines : String(lines).split('\n');
    if (!next.length) return;
    if (next.length >= this.limit) {
      this.lines = next.slice(-this.limit);
      return;
    }
    this.lines.push(...next);
    const overflow = this.lines.length - this.limit;
    if (overflow > 0) this.lines.splice(0, overflow);
  }
  recent(count = 50) {
    const start = Math.max(0, this.lines.length - count);
    const out = [];
    for (let i = this.lines.length - 1; i >= start; i--) out.push(this.lines[i]);
    return out;
  }
  snapshot() { return this.lines.slice(); }
  clear() { this.lines.length = 0; }
}

export class DetailLRU {
  constructor(limit = 10) { this.limit = Math.max(1, limit); this.items = new Map(); }
  get(key) {
    const entry = this.items.get(key);
    if (entry !== undefined) { this.items.delete(key); this.items.set(key, entry); }
    return entry?.value;
  }
  set(key, value, abort = null) {
    const previous = this.items.get(key);
    if (previous?.abort && previous.abort !== abort) previous.abort();
    this.items.delete(key);
    this.items.set(key, { value, abort });
    while (this.items.size > this.limit) this.release(this.items.keys().next().value);
  }
  release(key) {
    const entry = this.items.get(key);
    if (entry?.abort) entry.abort();
    this.items.delete(key);
  }
  clear() { for (const key of this.items.keys()) this.release(key); }
  size() { return this.items.size; }
}

export class RunStores {
  constructor() { this.runId = null; this.topology = new TopologyStore(); this.logs = new LogRingBuffer(); this.details = new DetailLRU(); }
  switchRun(runId) {
    if (this.runId === runId) return;
    this.dispose(); this.runId = runId;
  }
  dispose() { this.runId = null; this.topology.clear(); this.logs.clear(); this.details.clear(); }
}

export class EventBatcher {
  constructor(commit, windowMs = 80, limit = 10000) {
    this.commit = commit; this.windowMs = windowMs; this.limit = limit;
    this.pending = new Map(); this.timer = null; this.cursor = 0;
  }
  push(event) {
    this.cursor = Math.max(this.cursor, Number(event.id || event.sequence) || 0);
    const key = event.summary?.node_id ? `node:${event.summary.node_id}` : `event:${event.id || event.sequence || event.event_id || crypto.randomUUID()}`;
    const previous = this.pending.get(key);
    this.pending.set(key, { ...event, summary: { ...previous?.summary, ...event.summary }, eventCount: (previous?.eventCount || 0) + 1 });
    if (this.pending.size >= this.limit) this.flush();
    else if (!this.timer) this.timer = setTimeout(() => this.flush(), this.windowMs);
  }
  flush() {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    const events = [...this.pending.values()]; this.pending.clear();
    if (events.length) this.commit(events, this.cursor);
  }
  dispose() { if (this.timer) clearTimeout(this.timer); this.timer = null; this.pending.clear(); }
}

// Fixed-height rows keep the DOM independent of the number of stored nodes.
export function visibleRange(total, scrollTop = 0, height = 360, rowHeight = 56, overscan = 4) {
  const start = Math.max(0, Math.floor(scrollTop / rowHeight) - overscan);
  const end = Math.min(total, Math.ceil((scrollTop + height) / rowHeight) + overscan);
  return { start: Math.min(start, total), end, offset: start * rowHeight, height: total * rowHeight };
}
