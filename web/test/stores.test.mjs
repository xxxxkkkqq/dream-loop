import assert from "node:assert/strict";
import { DetailLRU, EventBatcher, LogRingBuffer, RunStores, TopologyStore } from "../src/stores.mjs";

const topology = new TopologyStore();
topology.apply([{ summary: { node_id: "n1", parent_id: "r", score: .2, status: "running" } }], 1);
topology.load([{ node_id: "n1", parent_id: "r", score: .1, status: "pending" }]);
assert.equal(topology.snapshot().find(n => n.node_id === "n1").status, "running");
topology.apply([{ summary: { node_id: "n1", score: .8, status: "evaluated" } }, { summary: { node_id: "n2", score: .1 } }], 2);
assert.equal(topology.snapshot().length, 2);
assert.equal(topology.snapshot().find(n => n.node_id === "n1").score, .8);
assert.equal(topology.cursor, 2);
assert.equal(topology.snapshot().find(n => n.node_id === "n1").eventCount, 2);

const logs = new LogRingBuffer(1000);
logs.append(Array.from({ length: 1100 }, (_, i) => `line-${i}`));
assert.equal(logs.snapshot().length, 1000);
assert.equal(logs.snapshot()[0], "line-100");

const aborted = [];
const cache = new DetailLRU(10);
for (let i = 0; i < 11; i++) cache.set(`n${i}`, { source: `source-${i}` }, () => aborted.push(i));
assert.equal(cache.size(), 10);
assert.deepEqual(aborted, [0]);
cache.release("n1");
assert.equal(cache.size(), 9);

let commits = [];
const batch = new EventBatcher((events, cursor) => commits.push({ events, cursor }), 5);
batch.push({ id: "1", summary: { node_id: "n1", score: .2 } });
batch.push({ id: "2", summary: { node_id: "n1", score: .9 } });
batch.push({ id: "3", summary: { node_id: "n2", score: .1 } });
await new Promise(resolve => setTimeout(resolve, 15));
assert.equal(commits.length, 1);
assert.equal(commits[0].events.length, 2);
assert.equal(commits[0].events.find(e => e.summary.node_id === "n1").summary.score, .9);
assert.equal(commits[0].cursor, 3);
const uniqueEvents = new EventBatcher((events) => commits.push({ events }), 10000);
uniqueEvents.push({ event_id: 'evt-a', type: 'task.confirmed' });
uniqueEvents.push({ event_id: 'evt-b', type: 'task.auto_confirmed' });
uniqueEvents.flush();
assert.equal(commits.at(-1).events.length, 2, 'events without node ids are not collapsed');
uniqueEvents.dispose();

const stores = new RunStores();
stores.switchRun("r1");
stores.topology.apply([{ summary: { node_id: "n1" } }], 1);
stores.logs.append("old");
stores.details.set("n1", {});
stores.switchRun("r2");
assert.equal(stores.topology.snapshot().length, 0);
assert.equal(stores.logs.snapshot().length, 0);
assert.equal(stores.details.size(), 0);
// Oversized snapshots must not smuggle heavy details into global stores.
const bounded = new TopologyStore(2);
bounded.load([{ node_id: 'a', artifact: 'private source' }, { node_id: 'b' }, { node_id: 'c' }]);
assert.equal(bounded.nodes.size, 2);
assert.ok(!('artifact' in bounded.snapshot()[0]));
const replaceAborts = [];
cache.set('replacement', null, () => replaceAborts.push(true));
cache.set('replacement', { artifact: 'finished' });
assert.equal(replaceAborts.length, 1);
cache.clear();
batch.dispose();
assert.equal(batch.pending.size, 0);
console.log("web stores self-test OK");
