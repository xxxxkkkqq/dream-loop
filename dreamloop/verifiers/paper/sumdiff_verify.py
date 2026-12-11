"""Sum–Difference Problem verifier: run the candidate in the sandbox, recompute
Γ(A) in the main process.

Paper definition (arXiv 2609.14858): Γ(A) = log(|A+A|/|A|) / log(|A−A|/|A|),
maximize. The verifier only trusts values it recomputes itself (any candidate-
reported bound is ignored, matching the OpenEvolve evaluator's anti-hallucination
posture). Constraints: ≥ 2 distinct integers; span / size guardrails in
tasks/paper/sumdiff.py (anti-resource-abuse, not mathematical constraints).
Violations -> score 0 (fail).
"""
import ast, json, math, re

from ._sandbox import run_program

_HARNESS = '''\
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the script dir is not on sys.path under -I
import solution

values = solution.{entry}()
print("__SUMDIFF__ " + json.dumps(values), flush=True)
'''


def _stats(values):
    """Return (Γ(A), |A+A|, |A−A|) in a single symmetric pass over sorted distinct ints."""
    vals = sorted(values)
    n = len(vals)
    sums = set()
    pos_diffs = set()
    for i, a in enumerate(vals):
        sums.add(a + a)
        for j in range(i + 1, n):
            b = vals[j]
            sums.add(a + b)
            pos_diffs.add(b - a)
    n_sum = len(sums)
    n_diff = 1 + 2 * len(pos_diffs)  # 0 plus symmetric ±(b - a)
    gamma = math.log(n_sum / n) / math.log(n_diff / n)
    return gamma, n_sum, n_diff


def _objective(values):
    """Γ(A) = log(|A+A|/|A|) / log(|A−A|/|A|); input is a validated list of ints."""
    return _stats(values)[0]


def run(artifact, task, cfg=None):
    """Returns (score, verdict, log); score = Γ(A) (higher is better)."""
    artifact = artifact or ""
    entry = task.meta.get("entry_point", "build_set")
    max_size = int(task.meta.get("max_set_size", 2000))
    max_spread = int(task.meta.get("max_spread", 10 ** 6))

    if not re.search(rf"\bdef\s+{entry}\b", artifact):
        return 0.0, "fail", f"{entry} definition not found"
    try:
        ast.parse(artifact)
    except SyntaxError as e:
        return 0.0, "fail", f"compile: SyntaxError: {e}"

    timeout = float(((cfg or {}).get("paper") or {}).get("sumdiff", {}).get("timeout", 30))
    harness = _HARNESS.format(entry=entry)
    out, err, rc, timed_out = run_program(
        {"solution.py": artifact, "harness.py": harness},
        "harness.py", timeout=timeout, mem_mb=1024)

    if timed_out:
        return 0.0, "fail", f"timeout after {timeout}s"
    marker = None
    for line in (out or "").splitlines():
        if line.startswith("__SUMDIFF__ "):
            marker = line[len("__SUMDIFF__ "):]
            break
    if marker is None:
        tail = "\n".join(((err or "").strip().splitlines() or ["(no stderr)"])[-6:])
        return 0.0, "fail", f"candidate produced no output (rc={rc})\n{tail}"
    try:
        values = json.loads(marker)
    except (json.JSONDecodeError, ValueError) as e:
        return 0.0, "fail", f"result is not valid JSON: {e}"

    if not isinstance(values, list) or len(values) < 2:
        return 0.0, "fail", (f"infeasible: A must be a list of ≥2 integers, got "
                             f"{type(values).__name__}")
    cleaned = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, int):
            try:
                fv = float(v)
            except (TypeError, ValueError):
                return 0.0, "fail", f"A contains a non-integer element: {v!r}"
            if not fv.is_integer():
                return 0.0, "fail", f"A contains a non-integer element: {v!r}"
            v = int(fv)
        cleaned.append(v)
    if len(set(cleaned)) != len(cleaned):
        return 0.0, "fail", "infeasible: A contains duplicate elements (set semantics)"
    if len(cleaned) > max_size:
        return 0.0, "fail", f"infeasible: |A|={len(cleaned)} exceeds the guardrail {max_size}"
    if max(cleaned) - min(cleaned) > max_spread:
        return 0.0, "fail", (f"infeasible: element span {max(cleaned) - min(cleaned)} "
                             f"exceeds the guardrail {max_spread}")

    gamma, n_sum, n_diff = _stats(cleaned)
    return (float(gamma), "pass",
            f"Gamma={gamma:.6f} (|A|={len(cleaned)}, |A+A|={n_sum}, |A−A|={n_diff})")
