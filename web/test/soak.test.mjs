import assert from 'node:assert/strict';
import { RunStores, EventBatcher, visibleRange } from '../src/stores.mjs';

const stores = new RunStores();
let aborted = 0;
for (let cycle = 0; cycle < 100; cycle++) {
  stores.switchRun(`run-${cycle}`);
  const batch = new EventBatcher((events, cursor) => stores.topology.apply(events, cursor));
  for (let node = 0; node < 10000; node++) {
    for (let update = 0; update < 3; update++) batch.push({ sequence: node * 3 + update + 1, summary: { node_id: `n${node}`, score: update / 2, summary: 'bounded summary' } });
  }
  batch.flush();
  assert.equal(stores.topology.nodes.size, 10000);
  assert.equal(stores.topology.nodes.get('n9').eventCount, 3);
  assert.equal(stores.topology.cursor, 30000);
  for (let request = 0; request < 30; request++) stores.details.set(`n${request}`, { artifact: 'source'.repeat(1000) }, () => aborted++);
  stores.logs.append(Array.from({ length: 10000 }, (_, i) => `event ${i}`));
  assert.equal(stores.details.size(), 10);
  assert.equal(stores.logs.lines.length, 1000);
  const visible = visibleRange(stores.topology.nodes.size, 1000, 360);
  assert.ok(visible.end - visible.start <= 16, 'DOM row budget is independent of event count');
  batch.dispose(); stores.dispose();
  assert.equal(stores.topology.nodes.size, 0);
  assert.equal(stores.details.size(), 0);
  assert.equal(stores.logs.lines.length, 0);
  assert.equal(batch.timer, null);
}
assert.equal(aborted, 3000);
console.log('100-cycle store soak OK: 3,000,000 updates; topology <=10,000; details <=10; logs <=1,000; visible rows <=16');
