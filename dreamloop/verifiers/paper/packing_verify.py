"""n-circle packing verifier: run the candidate in the sandbox, check feasibility
and score in the main process.

Paper definition (arXiv 2609.14858): n centers (x_i,y_i) ∈ [0,1]², radii r_i ≥ 0,
satisfying containment r_i ≤ x_i ≤ 1−r_i (same for y) and non-overlap
(x_i−x_j)²+(y_i−y_j)² ≥ (r_i+r_j)²; score = Σ r_i (when feasible), any violation
(tolerance 1e-7) -> score 0 (fail, log contains "infeasible", which explore
classifies as fail_class=infeasible).

The candidate code runs in the sandbox subprocess (_sandbox pattern); only the
returned (x,y,r) list comes out; the feasibility check and the sum both happen in
the trusted main process.
"""
import ast, json, math, re

from ._sandbox import run_program


def _cfg_value(cfg, key, default):
    return ((cfg or {}).get("paper") or {}).get("packing", {}).get(key, default)


_HARNESS = '''\
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the script dir is not on sys.path under -I
import solution

n = {n}
circles = solution.{entry}(n)
print("__PACK__ " + json.dumps(circles), flush=True)
'''


def _check_feasible(circles, n, tol):
    """Returns (feasible, reason). X is the check matrix itself; no candidate code runs here."""
    if not isinstance(circles, (list, tuple)) or len(circles) != n:
        return False, (f"returned {type(circles).__name__} of length "
                       f"{len(circles) if hasattr(circles, '__len__') else '?'}, expected n={n} triples")
    pts = []
    for i, c in enumerate(circles):
        if not isinstance(c, (list, tuple)) or len(c) != 3:
            return False, f"element {i} is not an (x, y, r) triple"
        x, y, r = (float(v) for v in c)
        if not all(math.isfinite(v) for v in (x, y, r)):
            return False, f"circle {i} contains a non-finite value"
        if r < -tol:
            return False, f"circle {i} has a negative radius: {r:.3e}"
        if x - r < -tol or x + r > 1 + tol or y - r < -tol or y + r > 1 + tol:
            return False, f"circle {i} out of bounds: center=({x:.9f},{y:.9f}) r={r:.9f}"
        pts.append((x, y, r))
    for i in range(n):
        x1, y1, r1 = pts[i]
        for j in range(i + 1, n):
            x2, y2, r2 = pts[j]
            sum_r = r1 + r2
            dx = abs(x1 - x2)
            if dx + tol >= sum_r:
                continue
            dy = abs(y1 - y2)
            if dy + tol >= sum_r:
                continue
            dist = math.hypot(dx, dy)
            # compare distances, not squared distances: the squared form squares the
            # negative slack of r_i+r_j<tol into a positive, miskilling degenerate
            # r=0 circles (the paper allows r_i ≥ 0)
            if dist + tol < sum_r:
                return False, (f"circles {i} and {j} overlap: dist={dist:.12f} < "
                               f"r_i+r_j−tol={sum_r - tol:.12f}")
    return True, ""


def run(artifact, task, cfg=None):
    """Returns (score, verdict, log); score = Σ r_i."""
    artifact = artifact or ""
    entry = task.meta.get("entry_point", "pack_circles")
    n = int(task.meta["n"])
    tol = float(task.meta.get("feas_tol", 1e-7))

    if not re.search(rf"\bdef\s+{entry}\b", artifact):
        return 0.0, "fail", f"{entry} definition not found"
    try:
        ast.parse(artifact)
    except SyntaxError as e:
        return 0.0, "fail", f"compile: SyntaxError: {e}"

    timeout = float(_cfg_value(cfg, "timeout", 30))
    harness = _HARNESS.format(entry=entry, n=n)
    out, err, rc, timed_out = run_program(
        {"solution.py": artifact, "harness.py": harness},
        "harness.py", timeout=timeout, mem_mb=1024)

    if timed_out:
        return 0.0, "fail", f"timeout after {timeout}s"
    marker = None
    for line in (out or "").splitlines():
        if line.startswith("__PACK__ "):
            marker = line[len("__PACK__ "):]
            break
    if marker is None:
        tail = "\n".join(((err or "").strip().splitlines() or ["(no stderr)"])[-6:])
        return 0.0, "fail", f"candidate produced no output (rc={rc})\n{tail}"
    try:
        circles = json.loads(marker)
    except (json.JSONDecodeError, ValueError) as e:
        return 0.0, "fail", f"result is not valid JSON: {e}"

    feasible, why = _check_feasible(circles, n, tol)
    if not feasible:
        return 0.0, "fail", f"infeasible: {why}"
    total = sum(float(c[2]) for c in circles)
    return float(total), "pass", f"sum_r={total:.6f} (n={n}, feasible)"
