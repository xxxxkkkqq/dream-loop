"""Standalone policy worker. Only action proposals leave this untrusted process.

No discovery tree, evaluator, expected answer, API credential or engine package
is present here. The trusted parent owns scoring and validates every action.
"""
import json
import os
import sys
from types import SimpleNamespace

# Keep the protocol separate from policy prints and arbitrary stderr output.
_output = os.fdopen(os.dup(1), "w", buffering=1)
_null = open(os.devnull, "w")
os.dup2(_null.fileno(), 1)
os.dup2(_null.fileno(), 2)


def send(value):
    _output.write(json.dumps(value, allow_nan=False) + "\n")
    _output.flush()


def receive():
    line = sys.stdin.readline(4 * 1024 * 1024 + 1)
    if not line or len(line) > 4 * 1024 * 1024:
        raise EOFError("policy input ended or exceeded limit")
    return json.loads(line)


class LLMDesignedMethod:
    def __init__(self, config=None):
        self.config = dict(config or {})


class Observation(SimpleNamespace):
    @property
    def cell_id(self):
        return self.branch

    def to_dict(self):
        return vars(self).copy()


class Prefix:
    def update(self, payload):
        self.data = payload
        self.rows = [Observation(**row) for row in payload["observed"]]
        self._rows_by_branch = {row.branch: row for row in self.rows}
        self._legal_set = frozenset(payload["legal"])

    def observed(self):
        return dict(self._rows_by_branch) if self.data["fixed_grid"] else list(self.rows)

    def legal_actions(self):
        return list(self.data["legal"])

    def legal_roots(self):
        return list(self.data["roots"])

    def opened_branches(self):
        return list(self.data["opened"])

    def meta(self, cell):
        row = self.data["meta"].get(cell)
        if row is None:
            obs = self._rows_by_branch.get(cell)
            row = vars(obs) if obs is not None else None
        return SimpleNamespace(**row) if row is not None else None

    def max_parallelism(self):
        return self.data["workers"]

    def baseline_score(self):
        return self.data["baseline"]

    def round_limit(self):
        return self.data["round_limit"]

    def rounds_used(self):
        return self.data["rounds_used"]

    def is_legal(self, cell):
        return cell in self._legal_set

    @property
    def done(self):
        return not self.data["legal"]

    @property
    def budget_spent(self):
        return self.data["budget_spent"]

    @property
    def best_so_far(self):
        return self.data["best_so_far"]

    @property
    def revealed_order(self):
        return [row.branch for row in self.rows]

    def reset(self):
        raise ValueError("reset is not permitted during a policy episode")

    def probe_batch(self, cells, on_reveal=None):
        cells = list(cells or [])
        if any(not isinstance(cell, str) for cell in cells):
            raise ValueError("action IDs must be strings")
        cells = list(dict.fromkeys(cells))[:self.max_parallelism()]
        old = set(self._rows_by_branch)
        send({"ok": True, "actions": cells})
        request = receive()
        if request.get("op") != "decide":
            raise ValueError("expected next observation prefix")
        self.update(request["question"])
        revealed = [row for row in self.rows if row.branch not in old]
        if on_reveal:
            for row in revealed:
                on_reveal(row)
        return revealed

    def probe(self, cell):
        rows = self.probe_batch([cell])
        if not rows:
            raise ValueError("illegal or exhausted probe")
        return rows[0]

    step = probe


def main():
    init = receive()
    if init.get("op") != "init":
        raise ValueError("expected policy initialization")
    namespace = {"__name__": "dreamloop_user_policy", "LLMDesignedMethod": LLMDesignedMethod}
    exec(compile(init["source"], "<isolated-policy>", "exec"), namespace)
    policy = namespace["OptimalPolicy"](config=init.get("config", {}))
    send({"ready": True})
    request = receive()
    if request.get("op") != "decide":
        raise ValueError("expected initial observation prefix")
    prefix = Prefix()
    prefix.update(request["question"])
    policy.solve(prefix)
    send({"ok": True, "actions": []})


if __name__ == "__main__":
    try:
        main()
    except EOFError:
        pass
    except BaseException as error:
        try:
            send({"ok": False, "ready": False, "error": type(error).__name__ + ": " + str(error)[:500]})
        except BaseException:
            pass
        raise SystemExit(1)
