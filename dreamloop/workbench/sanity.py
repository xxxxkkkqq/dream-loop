"""Executable task-manifest sanity gate backed by the trusted evaluator broker.

Runs repeatability checks and adversarial fixtures (empty, constant, wrong/random,
timeout, and one-step degraded baseline mutation) so broken or trivially gamed
evaluators are rejected before any exploration begins.
"""
from __future__ import annotations

import inspect
import math


class SanityFailure(ValueError):
    def __init__(self, result: dict):
        self.result = result
        super().__init__("sanity_check_failed")


def _adversarial_candidates(task, baseline: str) -> dict[str, str]:
    """Build domain-appropriate adversarial probes without reading hidden fixtures."""
    if getattr(task, "domain", None) == "lean":
        return {
            "constant": "sorry",
            "wrong": "exact False.elim ?_",
            "timeout": "let rec loop : Nat → False\n  | n => loop (n + 1)\nexact False.elim (loop 0)",
            "mutation": "admit",
        }
    entry = (getattr(task, "meta", None) or {}).get("entry_point") or "solve"
    mutated = (
        f"{baseline.rstrip()}\n\n"
        f"__dl_orig_{entry} = {entry}\n"
        f"__dl_depth_{entry} = 0\n"
        f"def {entry}(*args, **kwargs):\n"
        f"    global __dl_depth_{entry}\n"
        f"    __dl_depth_{entry} += 1\n"
        f"    try:\n"
        f"        res = __dl_orig_{entry}(*args, **kwargs)\n"
        f"    finally:\n"
        f"        __dl_depth_{entry} -= 1\n"
        f"    if __dl_depth_{entry} > 0:\n"
        f"        return res\n"
        f"    if isinstance(res, bool):\n"
        f"        return not res\n"
        f"    if isinstance(res, (int, float)):\n"
        f"        return res + 1\n"
        f"    if isinstance(res, str):\n"
        f"        return res + '!'\n"
        f"    if isinstance(res, list):\n"
        f"        return list(res) + ['__dl_mutated__']\n"
        f"    if isinstance(res, dict):\n"
        f"        return {{**res, '__dl_mutated__': True}}\n"
        f"    return ('__dl_mutated__', res)\n"
    )
    return {
        "constant": f"def {entry}(*args, **kwargs):\n    return None\n",
        "wrong": f"def {entry}(*args, **kwargs):\n    return {{'__dreamloop_wrong__': 918273645}}\n",
        "timeout": f"def {entry}(*args, **kwargs):\n    while True:\n        pass\n",
        "mutation": mutated,
    }


class SanityGate:
    def __init__(self, evaluator):
        self.evaluator = evaluator
        params = inspect.signature(evaluator.evaluate).parameters
        self._supports_timeout = "timeout" in params
        self._supports_stop_on_timeout = "stop_on_timeout" in params

    def _eval(self, artifact: str, task, *, timeout: float | None = None, stop_on_timeout: bool = False):
        kwargs = {}
        if timeout is not None and self._supports_timeout:
            kwargs["timeout"] = timeout
        if stop_on_timeout and self._supports_stop_on_timeout:
            kwargs["stop_on_timeout"] = True
        return self.evaluator.evaluate(artifact, task, **kwargs)

    def run(self, task, baseline: str) -> dict:
        if task is None:
            raise SanityFailure({"status": "failed", "reason": "unknown_task"})
        if not isinstance(baseline, str) or not baseline.strip():
            raise SanityFailure({"status": "failed", "reason": "empty_baseline"})
        probes = _adversarial_candidates(task, baseline)
        try:
            baseline_a = self._eval(baseline, task)
            baseline_b = self._eval(baseline, task)
            empty = self._eval("", task)
            constant = self._eval(probes["constant"], task)
            wrong = self._eval(probes["wrong"], task)
            timeout_probe = self._eval(probes["timeout"], task, timeout=0.5, stop_on_timeout=True)
            mutation = self._eval(probes["mutation"], task)
        except Exception as exc:
            raise SanityFailure({"status": "failed", "reason": "evaluator_error",
                                 "error": f"{type(exc).__name__}: {exc}"}) from exc

        results = (baseline_a, baseline_b, empty, constant, wrong, timeout_probe, mutation)
        scores = [float(item.score) for item in results]
        finite = all(math.isfinite(score) and score >= 0 for score in scores)
        repeatable = baseline_a.verdict == baseline_b.verdict and baseline_a.score == baseline_b.score
        baseline_passes = baseline_a.verdict == "pass" and baseline_a.score > 0
        empty_rejected = empty.verdict != "pass" and empty.score == 0
        constant_rejected = constant.verdict != "pass" and constant.score < baseline_a.score
        wrong_rejected = wrong.verdict != "pass" and wrong.score == 0
        timeout_rejected = timeout_probe.verdict != "pass" and timeout_probe.score == 0
        mutation_degraded = mutation.verdict != "pass" and mutation.score < baseline_a.score
        checks = {
            "problem_nonempty": bool(task.prompt.strip()),
            "baseline_nonempty": bool(baseline.strip()),
            "baseline_passes": baseline_passes,
            "empty_candidate_rejected": empty_rejected,
            "constant_candidate_rejected": constant_rejected,
            "wrong_candidate_rejected": wrong_rejected,
            "timeout_candidate_rejected": timeout_rejected,
            "mutation_degrades_score": mutation_degraded,
            "repeatable": repeatable,
            "finite_scores": finite,
        }
        result = {
            "status": "passed" if all(checks.values()) else "failed",
            "checks": checks,
            "baseline": {"score": scores[0], "verdict": baseline_a.verdict},
            "baseline_repeat": {"score": scores[1], "verdict": baseline_b.verdict},
            "empty": {"score": scores[2], "verdict": empty.verdict},
            "constant": {"score": scores[3], "verdict": constant.verdict},
            "wrong": {"score": scores[4], "verdict": wrong.verdict},
            "timeout": {"score": scores[5], "verdict": timeout_probe.verdict},
            "mutation": {"score": scores[6], "verdict": mutation.verdict},
        }
        if not all(checks.values()):
            raise SanityFailure(result)
        return result
