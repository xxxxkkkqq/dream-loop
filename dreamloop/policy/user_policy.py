"""Initial hand-written exploration policy (paper: manually designed parallel
refining strategy).

Behavior: first open max_chains independent chains (each round asks the root for
one new branch = one brand-new initial attempt), then advance each chain's head
once per round; a chain that cannot reveal a successor in replay (the world has
no recorded child) is marked dead, and the freed slot opens new chains. All
decisions use only information from the revealed prefix.

This file is loaded by policy_loader via exec: LLMDesignedMethod is injected by
the harness, so import nothing here. The dream stage's policy-developer agent
rewrites this file — keep the class name OptimalPolicy and the
solve(self, question, budget=None) signature unchanged; self.config's keys may
be added or removed freely (the harness passes them from config.yaml's
dream.policy_config).
"""


class OptimalPolicy(LLMDesignedMethod):
    def __init__(self, config=None):
        self.config = config or {}
        self._dead = set()

    def solve(self, question, budget=None):
        self._dead = set()      # one solve = one episode: draft state does not carry across worlds (only config does)
        W = question.max_parallelism()
        limit = int(budget or question.round_limit() or 8)
        max_chains = int(self.config.get("max_chains", W))
        root_dry = False        # once the root's branches are exhausted, stop wasting batch slots on it

        for _ in range(limit):
            heads = [n for n in question.legal_actions() if n != "r" and n not in self._dead]
            batch = []
            if not root_dry and len(question.opened_branches()) < max_chains:
                batch.append("r")                       # chains not yet maxed -> plant a new one first
            for h in heads:
                if len(batch) >= W:
                    break
                batch.append(h)                         # advance each live chain once per round
            if not batch:
                break
            prev_heads = set(heads)
            revealed = question.probe_batch(batch)
            if "r" in batch and not any(o.parent == "r" for o in revealed):
                root_dry = True                         # picked the root but no new branch: this world's root is dry
            for h in prev_heads:
                if h in question.legal_actions():       # still a leaf after advancing: this world has no successor for it
                    self._dead.add(h)
            if not revealed:                            # empty haul -> nothing left to reveal, stop
                break
        return question.observed()
