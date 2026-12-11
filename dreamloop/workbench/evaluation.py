"""Workbench evaluator boundary: hidden fixtures never share a candidate process.

Python tasks are pure JSON functions, not arbitrary repositories or test programs.
Only one input (never its expected result or any other fixture) enters the child.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import tempfile

from ..evaluators.broker import Evaluation
from ..isolation import IsolationError, candidate_hidden_paths, run_command, strong_backend_available


_DRIVER = '''import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("candidate", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
request = json.loads(sys.stdin.read())
value = getattr(module, sys.argv[2])(*request["args"], **request.get("kwargs", {}))
print("__WORKBENCH_RESULT__" + json.dumps(value, allow_nan=False, sort_keys=True))
'''


def require_runtime():
    # Never honor the old weak-sandbox override for Workbench candidates.
    if not strong_backend_available():
        raise IsolationError("strong_isolation_unavailable")


class WorkbenchEvaluator:
    def __init__(self, cfg=None):
        self.cfg = cfg or {}

    def _hidden(self, cwd):
        roots = list(candidate_hidden_paths(cwd)) + list(self.cfg.get("workbench", {}).get("hidden_paths", []))
        return tuple(str(Path(p).resolve()) for p in roots if Path(p).exists())

    def evaluate(self, artifact, task, *, timeout: float | None = None, stop_on_timeout: bool = False):
        if not artifact.strip():
            return Evaluation(0.0, "fail", "empty candidate")
        try:
            require_runtime()
            if task.domain == "code":
                return self._python(artifact, task, timeout=5.0 if timeout is None else float(timeout),
                                    stop_on_timeout=stop_on_timeout)
            if task.domain == "lean":
                return self._lean(artifact, task, timeout=timeout)
            return Evaluation(0.0, "unsupported_task", "unsupported task domain")
        except (IsolationError, OSError, ValueError, SyntaxError) as exc:
            return Evaluation(0.0, "evaluator_error", type(exc).__name__ + ": " + str(exc)[:400])

    def _python(self, artifact, task, *, timeout: float = 5.0, stop_on_timeout: bool = False):
        tree = ast.parse(artifact)
        entry = task.meta["entry_point"]
        if not any(isinstance(n, ast.FunctionDef) and n.name == entry for n in tree.body):
            return Evaluation(0.0, "fail", "missing complete entry function")
        fixtures = task.meta.get("fixtures", [])
        if not fixtures:
            return Evaluation(0.0, "evaluator_error", "no locked JSON fixtures")
        passed = 0
        with tempfile.TemporaryDirectory(prefix="dreamloop-json-candidate-") as directory:
            root = Path(directory)
            candidate = root / "candidate.py"
            candidate.write_text(artifact, encoding="utf-8")
            driver = root / "driver.py"
            driver.write_text(_DRIVER, encoding="utf-8")
            hidden = self._hidden(root)
            cmd = [sys.executable, "-I", str(driver), str(candidate), entry]
            for fixture in fixtures:
                input_value = {"args": fixture["args"], "kwargs": fixture.get("kwargs", {})}
                out, _, rc, timed_out = run_command(
                    cmd, cwd=root, timeout=timeout, mem_mb=512, nproc=64, require_strong=True,
                    hidden_paths=hidden, input_text=json.dumps(input_value, allow_nan=False))
                if timed_out and stop_on_timeout:
                    return Evaluation(0.0, "fail", "candidate timed out")
                # No candidate stdout/stderr or assert values are returned to B/C.
                lines = [line[20:] for line in out.splitlines() if line.startswith("__WORKBENCH_RESULT__")]
                try:
                    actual = json.loads(lines[-1]) if len(lines) == 1 else object()
                    actual_json = json.dumps(actual, sort_keys=True, allow_nan=False)
                    expected_json = json.dumps(fixture["expected"], sort_keys=True, allow_nan=False)
                    ok = rc == 0 and not timed_out and actual_json == expected_json
                except (ValueError, TypeError):
                    ok = False
                passed += int(ok)
        score = passed / len(fixtures)
        return Evaluation(score, "pass" if passed == len(fixtures) else "fail",
                          "all hidden checks passed" if passed == len(fixtures) else "hidden checks failed (details withheld)")

    def _lean(self, artifact, task, *, timeout: float | None = None):
        from ..verifiers import lean_check as lean
        from copy import deepcopy
        config = deepcopy(self.cfg)
        config.setdefault("lean", {})["project_dir"] = ""
        config["lean"]["timeout"] = 30 if timeout is None else max(1, int(timeout))
        result = lean.run_detailed(artifact, task, config)
        accepted = result["verdict"] == "pass"
        return Evaluation(float(result["score"]), result["verdict"],
                          "Lean kernel accepted; canonical type and axiom audit passed" if accepted
                          else "Lean kernel rejected (details withheld)")
