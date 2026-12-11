// Off-main-thread layout metrics and unified diff parser (strictly terminated on run switch/unmount).

export function computeTopologyMetrics(nodes = []) {
  let count = 0;
  let evaluated = 0;
  let bestScore = -Infinity;
  let bestNodeId = null;
  let maxDepth = 0;
  const depthById = new Map();
  const childrenCount = new Map();

  for (const node of nodes) {
    if (!node?.node_id) continue;
    count++;
    if (node.status === 'evaluated') evaluated++;
    const score = Number(node.score);
    if (Number.isFinite(score) && score > bestScore && node.parent_id !== null) {
      bestScore = score;
      bestNodeId = node.node_id;
    }
    const parentDepth = node.parent_id && depthById.has(node.parent_id) ? depthById.get(node.parent_id) : 0;
    const depth = node.parent_id ? parentDepth + 1 : 0;
    depthById.set(node.node_id, depth);
    if (depth > maxDepth) maxDepth = depth;
    if (node.parent_id) childrenCount.set(node.parent_id, (childrenCount.get(node.parent_id) || 0) + 1);
  }
  return {
    count,
    evaluated,
    bestScore: bestScore === -Infinity ? 0 : bestScore,
    bestNodeId,
    maxDepth,
    branchCount: childrenCount.get('r') || 0,
  };
}

export function parseUnifiedDiff(diffText = '') {
  const lines = String(diffText || '').split('\n');
  let added = 0;
  let removed = 0;
  let hunks = 0;
  for (const line of lines) {
    if (line.startsWith('@@')) hunks++;
    else if (line.startsWith('+') && !line.startsWith('+++')) added++;
    else if (line.startsWith('-') && !line.startsWith('---')) removed++;
  }
  return { added, removed, hunks, totalLines: lines.length };
}

if (typeof self !== 'undefined' && typeof self.postMessage === 'function' && typeof window === 'undefined') {
  self.addEventListener('message', event => {
    const { id, op, payload } = event.data || {};
    try {
      if (op === 'topology_metrics') self.postMessage({ id, ok: true, result: computeTopologyMetrics(payload) });
      else if (op === 'parse_diff') self.postMessage({ id, ok: true, result: parseUnifiedDiff(payload) });
      else self.postMessage({ id, ok: false, error: 'unknown_worker_op' });
    } catch (error) {
      self.postMessage({ id, ok: false, error: String(error?.message || error) });
    }
  });
}
