"""Paper task domain: n-circle packing in the unit square (mathematical
optimization, Dream-RSI paper / arXiv 2609.14858).

Paper definition: take n centers (x_i, y_i) ∈ [0,1]² and radii r_i ≥ 0 satisfying
  containment: r_i ≤ x_i ≤ 1−r_i and r_i ≤ y_i ≤ 1−r_i;
  non-overlap: (x_i−x_j)² + (y_i−y_j)² ≥ (r_i+r_j)² (for 1 ≤ i < j ≤ n).
Objective: maximize Σ r_i. The paper's optimum is 2.635983 (n=26), quoted only as
a sanity reference and never hardcoded.

mock_artifact is a grid of equal-radius circles: feasible but far from optimal
(Σr ≈ 1.95 vs 2.636 at n=26).
"""
import math

from ..base import Task, save_cache, load_cache

FEAS_TOL = 1e-7   # verification tolerance: a violation ≤ 1e-7 counts as feasible (the paper's inequalities are real-valued; floats need slack)

TASK_PROMPT_TEMPLATE = """\
Place n={n} circles inside the unit square [0,1]², maximizing the sum of radii Σ r_i.

Implement pack_circles(n), returning a list of n triples (x, y, r) such that:
  containment: r_i ≤ x_i ≤ 1−r_i and r_i ≤ y_i ≤ 1−r_i;
  non-overlap: (x_i−x_j)² + (y_i−y_j)² ≥ (r_i+r_j)² for all i < j.
Only numpy / math and other standard libraries may be imported; no file or network I/O.

Scoring (Dream-RSI paper): the verifier checks feasibility with tolerance 1e-7;
any violation -> score 0; when feasible the score is Σ r_i (higher is better).
The known optimum at n=26 is about 2.635983, for reference only.
A known feasible weak baseline: equal-radius grid placement (Σr ≈ 1.95).
"""

# Pipeline self-check (DREAMLOOP_MOCK=1): equal-radius grid, feasible but weak.
MOCK_ARTIFACT = '''\
import math

def pack_circles(n):
    side = math.ceil(math.sqrt(n))
    r = 0.45 / side
    out = []
    for k in range(n):
        i, j = divmod(k, side)
        out.append(((i + 0.5) / side, (j + 0.5) / side, r))
    return out
'''


def _task(n):
    return Task(
        id=f"paper/packing-n{n}",
        domain="packing",
        prompt=TASK_PROMPT_TEMPLATE.format(n=n),
        meta={
            "entry_point": "pack_circles",
            "n": n,
            "feas_tol": FEAS_TOL,
            # paper's known optimum (sanity reference, not part of scoring)
            "paper_best": {26: 2.635983, 32: None}.get(n),
            "mock_artifact": MOCK_ARTIFACT,
        },
    )


def load(cache_dir):
    cached = load_cache(cache_dir, "packing")
    if cached is not None:
        return cached
    tasks = [_task(26), _task(32)]
    save_cache(tasks, cache_dir, "packing")
    return tasks
