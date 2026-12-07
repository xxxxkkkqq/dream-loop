"""Initial hand-written exploration policy from the official DREAM-RSI layout.

The official runner creates a fixed ``BRANCHES x (REFINE + 1)`` grid. The
baseline explores one dependency wave at a time, batching all legal cells at
the same attempt depth so online execution and replay have identical actions.
All decisions use only the revealed prefix.

This file is loaded by policy_loader via exec: LLMDesignedMethod is injected by
the harness, so import nothing here. The dream stage's policy-developer agent
rewrites this file — keep the class name OptimalPolicy and the
solve(self, question, budget=None) signature unchanged; self.config's keys may
be added or removed freely (the harness passes them from config.yaml's
dream.policy_config).
"""


DREAMLOOP_POLICY_API = "fixed-grid-v1"


class OptimalPolicy(LLMDesignedMethod):
    """Wave-parallel baseline matching the official fixed-grid controller."""

    def solve(self, question, budget=None):
        W = max(1, int(question.max_parallelism()))
        limit = int(budget if budget is not None else question.round_limit() or 8)

        # Read-only compatibility path for histories created by the original
        # variable-width tree format. New official-format traces expose cell IDs
        # directly and never expose the synthetic root action.
        if "r" in question.legal_actions():
            dead = set()
            root_dry = False
            max_chains = int(self.config.get("branches", W))
            for _ in range(limit):
                heads = [n for n in question.legal_actions() if n != "r" and n not in dead]
                batch = []
                if not root_dry and len(question.opened_branches()) < max_chains:
                    batch.append("r")
                batch.extend(heads[: max(0, W - len(batch))])
                if not batch:
                    break
                previous = set(heads)
                revealed = question.probe_batch(batch)
                if "r" in batch and not any(o.parent == "r" for o in revealed):
                    root_dry = True
                for head in previous:
                    if head in question.legal_actions():
                        dead.add(head)
                if not revealed:
                    break
            return question.observed()

        max_refine = int(self.config.get("refine", max(0, limit - 1)))
        for attempt in range(max_refine + 1):
            if question.rounds_used() >= limit:
                break
            cells = []
            for cell in question.legal_actions():
                meta = question.meta(cell)
                if meta is not None and meta.attempt == attempt:
                    cells.append(cell)
            if not cells:
                continue
            revealed = question.probe_batch(cells[:W])
            if not revealed and not question.legal_actions():
                break
        return question.observed()
