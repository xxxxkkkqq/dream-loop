"""Autocorrelation inequality (first variant) verifier: run the candidate in the
sandbox, recompute Φ₁ in the main process.

Paper definition (arXiv 2609.14858): f ≥ 0, supported on [−1/4,1/4], ∫f = 1,
Φ₁(f) = max_{t∈[−1/2,1/2]} (f∗f)(t), minimize. The discrete protocol is in
tasks/paper/autocorr.py (N-point midpoint grid). The verifier recomputes Φ₁ and
checks the constraints itself; violations -> score 0 (fail).
Score contract: score = −Φ₁ (negated objective, preserving the discovery tree's
"higher is better" invariant).
"""
import ast, json, re

from ._sandbox import run_program

_HARNESS = '''\
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the script dir is not on sys.path under -I
import numpy as np
import solution

values = solution.{entry}()
print("__AUTOCORR__ " + json.dumps([float(v) for v in values]), flush=True)
'''


def _check_and_score(values, n_points, nonneg_tol, integ_tol):
    """Returns (score or None, log). score = −Φ₁."""
    import numpy as np
    if not isinstance(values, list) or len(values) != n_points:
        return None, (f"expected a list of length N={n_points}, got {type(values).__name__} "
                      f"(length {len(values) if hasattr(values, '__len__') else '?'})")
    try:
        f = np.asarray([float(v) for v in values], dtype=np.float64)
    except (TypeError, ValueError) as e:
        return None, f"numeric conversion failed: {e}"
    if not np.all(np.isfinite(f)):
        return None, "f contains non-finite values (NaN/Inf)"
    if f.min() < -nonneg_tol:
        return None, f"infeasible: non-negativity violated: min(f)={f.min():.3e} < −{nonneg_tol}"
    f = np.maximum(f, 0.0)
    dx = 0.5 / n_points
    integral = float(f.sum() * dx)
    if abs(integral - 1.0) > integ_tol:
        return None, f"infeasible: normalization violated: integral={integral:.9f} (tolerance {integ_tol})"
    conv = np.convolve(f, f, mode="full") * dx
    phi1 = float(conv.max())
    return -phi1, f"Phi1={phi1:.6f} (integral={integral:.9f}, grid N={n_points})"


def run(artifact, task, cfg=None):
    """Returns (score, verdict, log); score = −Φ₁."""
    artifact = artifact or ""
    entry = task.meta.get("entry_point", "solve_autocorr")
    n_points = int(task.meta["n_points"])
    nonneg_tol = float(task.meta.get("nonneg_tol", 1e-6))
    integ_tol = float(task.meta.get("integ_tol", 1e-6))

    if not re.search(rf"\bdef\s+{entry}\b", artifact):
        return 0.0, "fail", f"{entry} definition not found"
    try:
        ast.parse(artifact)
    except SyntaxError as e:
        return 0.0, "fail", f"compile: SyntaxError: {e}"

    try:
        import numpy  # noqa: F401
    except ImportError:
        return 0.0, "error", "the autocorr verifier needs numpy (pip install numpy)"

    timeout = float(((cfg or {}).get("paper") or {}).get("autocorr", {}).get("timeout", 30))
    harness = _HARNESS.format(entry=entry)
    out, err, rc, timed_out = run_program(
        {"solution.py": artifact, "harness.py": harness},
        "harness.py", timeout=timeout, mem_mb=1024)

    if timed_out:
        return 0.0, "fail", f"timeout after {timeout}s"
    marker = None
    for line in (out or "").splitlines():
        if line.startswith("__AUTOCORR__ "):
            marker = line[len("__AUTOCORR__ "):]
            break
    if marker is None:
        tail = "\n".join(((err or "").strip().splitlines() or ["(no stderr)"])[-6:])
        return 0.0, "fail", f"candidate produced no output (rc={rc})\n{tail}"
    try:
        values = json.loads(marker)
    except (json.JSONDecodeError, ValueError) as e:
        return 0.0, "fail", f"result is not valid JSON: {e}"

    score, log = _check_and_score(values, n_points, nonneg_tol, integ_tol)
    if score is None:
        return 0.0, "fail", log
    return float(score), "pass", log
