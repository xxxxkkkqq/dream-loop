"""Discovery tree: the product of Dream-RSI Stage 1 and the "world" of the
Stage 2 replay simulator.

The paper records per node {filesystem snapshot, generated artifact, evaluation
diagnostics, score s_v}. This repo's tasks are pure text synthesis (code /
proofs), so the workspace is text: the snapshot stores the full context shown to
the model at expansion time (inherited history + task statement), semantically
equivalent to the paper's workspace snapshot.

Structural conventions (matching the paper):
- every non-root node has exactly one parent; online, only {root} ∪ leaves can be
  expanded, so a non-root node has at most one child, while the root accumulates
  children (one new chain opened per round);
- score is a continuous score, higher is better (the paper's s_v).
"""
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
import fcntl, json, os

ROOT = "r"


@contextmanager
def history_lock(path, exclusive=True):
    """Cross-process mutual exclusion: explore takes it exclusive (read-modify-write
    of the whole history), dream takes it shared (read-only).
    Without it, two concurrent explores overwrite each other in save_history and lose trees."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


@dataclass
class DiscoveryNode:
    node_id: str
    parent_id: str | None   # None for the root node only; fixed grids use ROOT as the parent of roots
    created_idx: int        # creation order in the tree
    depth: int
    snapshot: str           # full context shown to the model at expansion (inherited history + task statement)
    artifact: str           # the model-generated candidate (code/proof)
    diagnostics: str        # verifier output
    score: float            # continuous score, higher is better
    valid: bool             # passed the domain correctness gate
    fail_class: str         # "" | assert | timeout | banned | compile | runtime | wrong | api
    agent_calls: int = 1    # discovery-agent calls spent on this node (the paper's cost accounting)
    evaluated: bool = True  # fixed-grid scaffold nodes are pending until selected online
    branch: int | None = None
    attempt: int | None = None


@dataclass
class DiscoveryTree:
    tree_id: str
    task_id: str
    domain: str
    prompt: str
    baseline_score: float   # best historical score on this task before the tree was built (the observation API's baseline_score)
    agent_calls: int = 0
    nodes: dict = field(default_factory=dict)       # node_id -> DiscoveryNode
    creation_order: list = field(default_factory=list)

    @classmethod
    def new(cls, tree_id, task, baseline_score=0.0):
        t = cls(tree_id=tree_id, task_id=task.id, domain=task.domain,
                prompt=task.prompt, baseline_score=float(baseline_score))
        t.nodes[ROOT] = DiscoveryNode(node_id=ROOT, parent_id=None, created_idx=0, depth=0,
                                      snapshot=task.prompt, artifact="", diagnostics="",
                                      score=0.0, valid=False, fail_class="", agent_calls=0,
                                      evaluated=True)
        t.creation_order.append(ROOT)
        return t

    def add_child(self, parent_id, snapshot, artifact, diagnostics, score, valid, fail_class,
                  agent_calls=1, node_id=None, branch=None, attempt=None, evaluated=True):
        idx = len(self.creation_order)
        nid = node_id or f"n{idx}"
        parent = self.nodes[parent_id]
        self.nodes[nid] = DiscoveryNode(
            node_id=nid, parent_id=parent_id, created_idx=idx, depth=parent.depth + 1,
            snapshot=snapshot, artifact=artifact, diagnostics=diagnostics,
            score=float(score), valid=bool(valid), fail_class=fail_class,
            agent_calls=int(agent_calls), evaluated=bool(evaluated), branch=branch,
            attempt=attempt)
        self.creation_order.append(nid)
        self.agent_calls += int(agent_calls)
        return self.nodes[nid]

    def scaffold_grid(self, branches, refine):
        """Create the official fixed branch × refinement grid before online rollout."""
        for branch in range(max(1, int(branches))):
            parent = ROOT
            for attempt in range(max(0, int(refine)) + 1):
                nid = f"b{branch}_a{attempt}"
                if nid in self.nodes:
                    parent = nid
                    continue
                node = self.add_child(
                    parent, self.prompt, "", "", 0.0, False, "pending",
                    agent_calls=0, node_id=nid, branch=branch, attempt=attempt,
                    evaluated=False)
                parent = node.node_id

    def mark_evaluated(self, node_id, snapshot, artifact, diagnostics, score, valid, fail_class,
                       agent_calls=1):
        node = self.nodes[node_id]
        node.snapshot = snapshot
        node.artifact = artifact
        node.diagnostics = diagnostics
        node.score = float(score)
        node.valid = bool(valid)
        node.fail_class = fail_class
        node.agent_calls = int(agent_calls)
        node.evaluated = True
        self.agent_calls += int(agent_calls)
        return node

    def children_of(self, node_id):
        return [self.nodes[n] for n in self.creation_order if self.nodes[n].parent_id == node_id]

    def best_score(self):
        scores = [n.score for n in self.nodes.values() if n.parent_id is not None]
        return max(scores) if scores else 0.0

    # ---------- serialization: one tree per line ----------
    def to_dict(self):
        return {"tree_id": self.tree_id, "task_id": self.task_id, "domain": self.domain,
                "prompt": self.prompt, "baseline_score": self.baseline_score,
                "agent_calls": self.agent_calls,
                "nodes": [asdict(self.nodes[n]) for n in self.creation_order]}

    @classmethod
    def from_dict(cls, d):
        t = cls(tree_id=d["tree_id"], task_id=d["task_id"], domain=d["domain"],
                prompt=d["prompt"], baseline_score=float(d.get("baseline_score", 0.0)),
                agent_calls=int(d.get("agent_calls", 0)))
        for nd in d["nodes"]:
            row = dict(nd)
            # Keep histories written before the fixed-grid schema readable.
            row.setdefault("evaluated", True)
            row.setdefault("branch", None)
            row.setdefault("attempt", None)
            t.nodes[row["node_id"]] = DiscoveryNode(**row)
            t.creation_order.append(row["node_id"])
        return t


def load_history(path):
    if not os.path.exists(path):
        return []
    trees = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                trees.append(DiscoveryTree.from_dict(json.loads(line)))
            except (json.JSONDecodeError, KeyError, TypeError) as e:
                # skip and warn on a corrupt line; one bad line must not kill the whole history
                print(f"warning: skip corrupt history line: {e}")
    return trees


def save_history(trees, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for t in trees:
            f.write(json.dumps(t.to_dict(), ensure_ascii=False) + "\n")
    return path
