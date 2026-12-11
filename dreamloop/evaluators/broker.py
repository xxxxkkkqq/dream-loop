"""Parent-process evaluator broker.

Candidate code never receives the task object or evaluator source through this
API.  The broker is the only core-engine component that dispatches a task to a
verifier and returns the normalized result to the supervisor.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from ..verifiers.paper import (autocorr_verify, kernels_verify, lasso_verify,
                               packing_verify, sumdiff_verify)


PAPER_VERIFIERS = {"lasso": lasso_verify.run, "packing": packing_verify.run,
                   "sumdiff": sumdiff_verify.run, "autocorr": autocorr_verify.run,
                   "kernels": kernels_verify.run}


@dataclass(frozen=True)
class Evaluation:
    score: float
    verdict: str
    diagnostics: str


class EvaluatorBroker:
    PAPER_DOMAINS = frozenset(PAPER_VERIFIERS)

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def evaluate(self, artifact: str, task) -> Evaluation:
        from ..verifiers import lean_check
        from ..verifiers.python_exec_graded import run_graded

        try:
            if task.domain == "code":
                score, verdict, log = run_graded(artifact, task)
            elif task.domain in PAPER_VERIFIERS:
                score, verdict, log = PAPER_VERIFIERS[task.domain](artifact, task, self.cfg)
            elif task.domain == "lean":
                detailed = lean_check.run_detailed(artifact, task, self.cfg)
                score, verdict, log = (detailed["score"], detailed["verdict"], detailed["log"])
            elif task.domain == "rocq":
                from ..verifiers import rocq_check
                detailed = rocq_check.run_detailed(artifact, task, self.cfg)
                score, verdict, log = (detailed["score"], detailed["verdict"], detailed["log"])
            else:
                return Evaluation(0.0, "evaluator_error", f"unsupported task domain: {task.domain}")
        except Exception as exc:  # broker failures are evaluator errors, never candidate success
            return Evaluation(0.0, "evaluator_error", f"{type(exc).__name__}: {exc}")
        try:
            score = float(score)
        except (TypeError, ValueError, OverflowError):
            return Evaluation(0.0, "evaluator_error", "evaluator returned a non-numeric score")
        # Autocorrelation maximizes -Phi1, so valid results are intentionally
        # negative. Do not silently discard the domain's learning signal.
        if not math.isfinite(score) or (score < 0 and task.domain != "autocorr"):
            return Evaluation(0.0, "evaluator_error", "evaluator returned an invalid score")
        return Evaluation(score, str(verdict), (log or "")[:2000])
