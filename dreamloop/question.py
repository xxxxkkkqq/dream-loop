"""Question: the "task world" as seen by the exploration policy — a single facade
over online execution and replay simulation.

The paper's design runs the same policy code in two settings:
  online (Stage 1): probe_batch really invokes the discovery agent to generate and
                    evaluate, growing new nodes on the tree;
  replay (Stage 2): probe_batch only reveals stored results from the tree by a
                    deterministic rule, never executing any model.

Prefix visibility is the paper's hard constraint (Appendix B.2): the policy may
only see information about revealed nodes — the tree object is held under the
_private naming convention, and outside the observation API there is no channel
to see unrevealed scores;
legal_actions = {root} ∪ revealed nodes with no revealed children.
Replay reveal rule (the paper's own semantics):
  pick root     -> reveal the "earliest-created unrevealed child of the root",
                   i.e. open a new branch;
  pick non-root v -> reveal "v's only recorded child, if any"; if already revealed
                   or nonexistent, that slot of the round stays empty.
"""
from dataclasses import dataclass, asdict

ROOT = "r"


class LLMDesignedMethod:
    """Policy base class (the paper's Appendix B.2 OptimalPolicy(LLMDesignedMethod)).

    The policy file is loaded by policy_loader via exec, which injects this name
    into the namespace, so the policy file needs no imports and cannot reach any
    other module of the repo. The harness instantiates it as cls(config=dict):
    subclasses may omit __init__ (using this default) or override it and read
    their own config keys.
    """

    def __init__(self, config=None):
        self.config = config or {}


class _PolicyView:
    """The object handed to the policy: exposes only the observation/decision surface.

    _tree, revealed, trail, executor and other internal state are unreachable by
    construction — the paper's "every decision must be explainable by the current
    prefix" is thereby upgraded from a naming convention to a construction
    guarantee. Bypassing it via reflection remains theoretically possible and is
    treated as cheating (see README).
    """

    def __init__(self, q):
        self._q = q

    def observed(self):
        return self._q.observed()

    def legal_actions(self):
        return self._q.legal_actions()

    def legal_roots(self):
        return self._q.legal_roots()

    def opened_branches(self):
        return self._q.opened_branches()

    def max_parallelism(self):
        return self._q.max_parallelism()

    def baseline_score(self):
        return self._q.baseline_score()

    def meta(self, node_id):
        return self._q.meta(node_id)

    def round_limit(self):
        return self._q.round_limit()

    def rounds_used(self):
        return self._q.rounds_used()

    def probe_batch(self, cells, on_reveal=None):
        return self._q.probe_batch(cells, on_reveal)


@dataclass
class Observation:
    branch: str                  # node_id
    parent: str | None
    attempt: int                 # creation order within the tree
    depth: int
    score: float
    evaluated: bool              # in this repo "generated == evaluated", always True
    valid: bool
    fail_class: str
    error: str                   # truncated diagnostics
    delta_vs_baseline: float
    delta_vs_parent: float
    n_valid: int                 # as of this observation: valid / total revealed nodes
    n_total: int

    def to_dict(self):
        return asdict(self)


class Question:
    def __init__(self, tree, mode, executor=None, workers=4, round_limit=8, error_head=300):
        assert mode in ("online", "replay")
        self._tree = tree
        self.mode = mode
        self.executor = executor        # online only: fn(parent_node) -> DiscoveryNode fields
        self._W = max(1, int(workers))
        self._round_cap = max(1, int(round_limit))
        self._error_head = error_head
        self.revealed = {ROOT}
        self.rounds = 0
        self.trail = []                 # [{round, batch, revealed:[Observation dict]}], all prefix-visible info
        self._view = None

    @property
    def view(self):
        """The facade handed to the policy (see _PolicyView). The harness itself
        keeps using the full Question interface."""
        if self._view is None:
            self._view = _PolicyView(self)
        return self._view

    # ---------------- observation surface (depends only on the revealed prefix) ----------------
    def _make_obs(self, node):
        parent = self._tree.nodes[node.parent_id] if node.parent_id else None
        revealed = [self._tree.nodes[n] for n in self._tree.creation_order
                    if n in self.revealed and n != ROOT]
        return Observation(
            branch=node.node_id, parent=node.parent_id, attempt=node.created_idx,
            depth=node.depth, score=node.score, evaluated=True, valid=node.valid,
            fail_class=node.fail_class, error=(node.diagnostics or "")[: self._error_head],
            delta_vs_baseline=node.score - self._tree.baseline_score,
            delta_vs_parent=(node.score - parent.score) if parent else 0.0,
            n_valid=sum(1 for x in revealed if x.valid), n_total=len(revealed))

    def observed(self):
        return [self._make_obs(self._tree.nodes[n]) for n in self._tree.creation_order
                if n in self.revealed and n != ROOT]

    def legal_actions(self):
        has_revealed_child = {self._tree.nodes[n].parent_id for n in self.revealed if n != ROOT}
        return [ROOT] + [n for n in self._tree.creation_order
                         if n in self.revealed and n != ROOT and n not in has_revealed_child]

    def legal_roots(self):
        return [ROOT]

    def opened_branches(self):
        return [n for n in self._tree.creation_order
                if n in self.revealed and self._tree.nodes[n].parent_id == ROOT]

    def max_parallelism(self):
        return self._W

    def baseline_score(self):
        return self._tree.baseline_score

    def meta(self, node_id):
        if node_id in self.revealed and node_id != ROOT:
            return self._make_obs(self._tree.nodes[node_id])
        return None

    def round_limit(self):
        return self._round_cap

    def rounds_used(self):
        return self.rounds

    # ---------------- decision surface ----------------
    def probe_batch(self, cells, on_reveal=None):
        """One decision round: cells is a batch of legal nodes (set semantics, dedup
        keeping order, truncated to W). Returns the newly revealed observations for
        this round; an empty-haul batch means this world has nothing left to reveal."""
        cells = [c for c in dict.fromkeys(cells or []) if c in set(self.legal_actions())]
        if self.rounds >= self._round_cap:
            return []
        cells = cells[: self._W]
        self.rounds += 1
        out = []
        for c in cells:
            node = self._reveal_one(c)
            if node is None:
                continue
            obs = self._make_obs(node)
            out.append(obs)
            if on_reveal:
                on_reveal(obs)
        self.trail.append({"round": self.rounds, "batch": list(cells),
                           "revealed": [o.to_dict() for o in out]})
        return out

    def _reveal_one(self, cell):
        if self.mode == "online":
            parent = self._tree.nodes[cell]
            fields = self.executor(parent)
            child = self._tree.add_child(cell, **fields)
            self.revealed.add(child.node_id)   # nodes grown online join the revealed prefix immediately
            return child
        if cell == ROOT:
            for n in self._tree.creation_order:
                node = self._tree.nodes[n]
                if node.parent_id == ROOT and n not in self.revealed:
                    self.revealed.add(n)
                    return node
            return None
        child = next((self._tree.nodes[n] for n in self._tree.creation_order
                      if self._tree.nodes[n].parent_id == cell), None)
        if child is not None and child.node_id not in self.revealed:
            self.revealed.add(child.node_id)
            return child
        return None

    # ---------------- the paper's equation 1 ----------------
    def equation1(self, beta1, beta2):
        """V = max(revealed s_v) − β1·N + β2·N/max(1,k).
        N = number of revealed non-root nodes (execution cost), k = decision rounds
        used; the β2 term rewards average attempts per round (parallelism)."""
        obs = self.observed()
        n, k = len(obs), self.rounds
        best = max((o.score for o in obs), default=0.0)
        return best - beta1 * n + beta2 * (n / max(1, k)), {"N": n, "k": k, "best": best}
