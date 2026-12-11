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
from concurrent.futures import ThreadPoolExecutor

ROOT = "r"


@dataclass(frozen=True)
class ActionMeta:
    id: str
    branch: int | None
    seq: int
    attempt: int
    parent_id: str | None
    tags: list[str]


class LLMDesignedMethod:
    """Policy base class (the paper's Appendix B.2 OptimalPolicy(LLMDesignedMethod)).

    The isolated policy worker injects a compatible base class. This definition
    remains for trusted legacy self-tests; Python imports are not restricted by
    injecting a name. The harness instantiates the class as cls(config=dict):
    subclasses may omit __init__ (using this default) or override it and read
    their own config keys.
    """

    def __init__(self, config=None):
        self.config = config or {}


class _PolicyView:
    """The object handed to the policy: exposes only the observation/decision surface.

    Legacy convenience facade for trusted in-process self-tests, not a security
    boundary. Production uses policy_runtime's serialized prefix in an isolated
    process; it never hands this Python object to generated code.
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

    def reset(self):
        return self._q.reset()

    def probe(self, cell):
        return self._q.probe(cell)

    def step(self, cell):
        return self._q.step(cell)

    def is_legal(self, cell):
        return self._q.is_legal(cell)

    @property
    def budget_spent(self):
        return self._q.budget_spent

    @property
    def best_so_far(self):
        return self._q.best_so_far

    @property
    def done(self):
        return self._q.done

    @property
    def revealed_order(self):
        return self._q.revealed_order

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

    @property
    def cell_id(self):
        return self.branch

    def to_dict(self):
        return asdict(self)


class Question:
    def __init__(self, tree, mode, executor=None, workers=4, round_limit=8, error_head=300):
        assert mode in ("online", "replay")
        self._tree = tree
        self.mode = mode
        self.executor = executor        # online: fn(parent_node[, target_node]) -> fields
        self._W = max(1, int(workers))
        self._round_cap = max(1, int(round_limit))
        self._error_head = error_head
        self._fixed_grid = any(getattr(n, "branch", None) is not None for n in tree.nodes.values())
        self.revealed = {ROOT}
        self.rounds = 0
        self.effective_sequential_rounds = 0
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
    def _make_obs(self, node, *, n_valid=None, n_total=None):
        parent = self._tree.nodes[node.parent_id] if node.parent_id else None
        if n_valid is None or n_total is None:
            n_total = len(self.revealed) - (1 if ROOT in self.revealed else 0)
            n_valid = sum(1 for n in self.revealed if n != ROOT and self._tree.nodes[n].valid)
        return Observation(
            branch=node.node_id, parent=node.parent_id, attempt=(node.attempt if node.attempt is not None else node.created_idx),
            depth=node.depth, score=node.score, evaluated=bool(node.evaluated), valid=node.valid,
            fail_class=node.fail_class, error=(node.diagnostics or "")[: self._error_head],
            delta_vs_baseline=node.score - self._tree.baseline_score,
            delta_vs_parent=(node.score - parent.score) if parent else 0.0,
            n_valid=n_valid, n_total=n_total)

    def observed(self):
        n_total = len(self.revealed) - (1 if ROOT in self.revealed else 0)
        n_valid = sum(1 for n in self.revealed if n != ROOT and self._tree.nodes[n].valid)
        observations = [self._make_obs(self._tree.nodes[n], n_valid=n_valid, n_total=n_total)
                        for n in self._tree.creation_order
                        if n in self.revealed and n != ROOT]
        if self._fixed_grid:
            return {obs.branch: obs for obs in observations}
        return observations

    @property
    def budget_spent(self):
        return len(self.revealed) - (1 if ROOT in self.revealed else 0)

    @property
    def best_so_far(self):
        return max((self._tree.nodes[n].score for n in self.revealed if n != ROOT), default=0.0)

    @property
    def done(self):
        return not self.legal_actions()

    @property
    def revealed_order(self):
        return [n for n in self._tree.creation_order if n in self.revealed and n != ROOT]

    def reset(self):
        self.revealed = {ROOT}
        self.rounds = 0
        self.effective_sequential_rounds = 0
        self.trail = []
        self._view = None

    def is_legal(self, node_id):
        return node_id in self.legal_actions()

    def legal_actions(self):
        if self._fixed_grid:
            # Official semantics: only pending cells whose parent is in the
            # revealed prefix are selectable; replay never exposes scaffolding.
            return [n for n in self._tree.creation_order
                    if n not in self.revealed
                    and self._tree.nodes[n].parent_id in self.revealed
                    and (self.mode == "online" or self._tree.nodes[n].evaluated)]
        has_revealed_child = {self._tree.nodes[n].parent_id for n in self.revealed if n != ROOT}
        return [ROOT] + [n for n in self._tree.creation_order
                         if n in self.revealed and n != ROOT and n not in has_revealed_child]

    def probe(self, node_id):
        out = self.probe_batch([node_id])
        if not out:
            raise ValueError(f"illegal or exhausted probe: {node_id}")
        return out[0]

    def step(self, node_id):
        return self.probe(node_id)

    def legal_roots(self):
        if self._fixed_grid:
            return [n for n in self.legal_actions()
                    if self._tree.nodes[n].parent_id == ROOT]
        return [ROOT]

    def opened_branches(self):
        if self._fixed_grid:
            return [self._tree.nodes[n].branch for n in self._tree.creation_order
                    if n in self.revealed and self._tree.nodes[n].parent_id == ROOT]
        return [n for n in self._tree.creation_order
                if n in self.revealed and self._tree.nodes[n].parent_id == ROOT]

    def max_parallelism(self):
        return self._W

    def baseline_score(self):
        return self._tree.baseline_score

    def meta(self, node_id):
        if self._fixed_grid and node_id in self._tree.nodes and node_id != ROOT:
            node = self._tree.nodes[node_id]
            return ActionMeta(node.node_id, node.branch, node.created_idx,
                              node.attempt if node.attempt is not None else node.created_idx,
                              node.parent_id, [])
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
        legal = set(self.legal_actions())
        cells = [c for c in dict.fromkeys(cells or []) if c in legal]
        if self.rounds >= self._round_cap:
            return []
        if not cells and self._fixed_grid:
            return []
        if self._fixed_grid:
            cells.sort(key=lambda c: (self._tree.nodes[c].branch, self._tree.nodes[c].attempt))
            cells = cells[: self._W]
        else:
            cells = cells[: self._W]
        self.rounds += 1
        self.effective_sequential_rounds += (len(cells) + self._W - 1) // self._W
        out = []
        if self._fixed_grid and self.mode == "online":
            # One dependency wave is a real concurrent worker wave. Evaluation
            # results are committed in stable cell order so replay remains
            # deterministic even when workers finish in a different order.
            def run_cell(cell):
                node = self._tree.nodes[cell]
                parent = self._tree.nodes[node.parent_id]
                return cell, self.executor(parent, node)

            with ThreadPoolExecutor(max_workers=self._W) as pool:
                futures = [pool.submit(run_cell, cell) for cell in cells]
                fields_by_cell = {}
                for future in futures:
                    cell, fields = future.result()
                    fields_by_cell[cell] = fields
            for cell in cells:
                self._tree.mark_evaluated(cell, **fields_by_cell[cell])
                node = self._tree.nodes[cell]
                self.revealed.add(cell)
                obs = self._make_obs(node)
                out.append(obs)
                if on_reveal:
                    on_reveal(obs)
        else:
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
        if self._fixed_grid:
            node = self._tree.nodes[cell]
            if self.mode == "online":
                parent = self._tree.nodes[node.parent_id]
                try:
                    fields = self.executor(parent, node)
                except TypeError:
                    fields = self.executor(parent)
                self._tree.mark_evaluated(cell, **fields)
                node = self._tree.nodes[cell]
            self.revealed.add(cell)
            return node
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
        nodes = self._tree.nodes
        n = 0
        best = 0.0
        for node_id in self.revealed:
            if node_id == ROOT:
                continue
            n += 1
            score = nodes[node_id].score
            if n == 1 or score > best:
                best = score
        k = self.rounds
        return best - beta1 * n + beta2 * (n / max(1, k)), {
            "N": n, "k": k, "effective_k": self.effective_sequential_rounds, "best": best}
