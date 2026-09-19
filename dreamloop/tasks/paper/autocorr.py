"""Paper task domain: the autocorrelation inequality (first variant, mathematical
optimization, Dream-RSI paper / arXiv 2609.14858).

Paper definition (appendix experiments section): for f: ℝ→ℝ the autocorrelation
convolution (f∗f)(t) := ∫ f(t−x)f(x)dx. First variant: f non-negative, integrable,
supported on [−1/4, 1/4], with ∫_{−1/4}^{1/4} f(x)dx = 1; minimize
Φ₁(f) := max_{t∈[−1/2,1/2]} (f∗f)(t) (lower is better).
Dream-RSI reports 1.456375; the SimpleTES SOTA is 1.453675.

This repo's score contract: s_v = −Φ₁ (negated objective, preserving the discovery
tree's "higher is better" invariant).

Discretization protocol (the paper gives no numeric details; self-devised and
disclosed in the task statement):
- f is represented by N=1024 midpoint grid values {f_j}, x_j = −1/4 + (j+1/2)·dx,
  dx = 0.5/N;
- ∫f ≈ Σ f_j·dx, requiring |Σ f_j·dx − 1| ≤ 1e-6;
- non-negativity requires f_j ≥ −1e-6 (float slack), clipped to ≥ 0 at verification;
- Φ₁ ≈ max(np.convolve(f, f, "full"))·dx (the convolution support exactly covers
  t ∈ [−1/2, 1/2]).
The same problem family as implemented in AlphaEvolve / OpenEvolve:
https://github.com/algorithmicsuperintelligence/openevolve
examples/alphaevolve_math_problems/first_autocorr_ineq/ (their score uses the
ratio max(f∗f)/(∫f)², equivalent to this ∫f=1 normalized form — the ratio is
invariant to an overall scaling of f).

DEFINITION: Φ₁ and the constraints follow the paper verbatim (checked); the
discrete grid N=1024 is self-devised, UNVERIFIED against the paper
(source: https://arxiv.org/html/2609.14858v1).

mock_artifact: f ≡ 2 (uniform), ∫f = 1, Φ₁ = 2.0 — feasible but far from 1.456.
"""
from ..base import Task, save_cache, load_cache

TASK_ID = "paper/autocorr-c1"

N_POINTS = 1024
NONNEG_TOL = 1e-6    # float slack for non-negativity (clipped at verification)
INTEG_TOL = 1e-6     # absolute tolerance for ∫f = 1

TASK_PROMPT = """\
Minimize the autocorrelation functional Φ₁(f) = max_{t∈[−1/2,1/2]} (f∗f)(t), where
(f∗f)(t) = ∫ f(t−x)f(x)dx, subject to: f ≥ 0, supported on [−1/4, 1/4], ∫_{−1/4}^{1/4} f = 1.

Discrete representation (fixed, not changeable): f is given by N = {N} values on
the midpoint grid x_j = −1/4 + (j+1/2)·dx (j = 0..N−1, dx = 0.5/N).
Implement solve_autocorr(), returning a list or numpy array of length N with:
  Σ f_j·dx = 1 (tolerance 1e-6); f_j ≥ 0 (tolerance −1e-6).
Only numpy / math and other standard libraries may be imported; no file or network I/O.

Scoring (Dream-RSI paper, score = −Φ₁, higher is better): the verifier recomputes
Φ₁ ≈ max(np.convolve(f, f, "full"))·dx itself. Constraint violations -> score 0.
The uniform solution f ≡ 2 gives Φ₁ = 2.0; the known optimum is about 1.4537–1.4564,
for reference only.
"""

# Pipeline self-check (DREAMLOOP_MOCK=1): the uniform solution, Φ₁=2.0, feasible but weak
MOCK_ARTIFACT = '''\
def solve_autocorr():
    return [2.0] * 1024
'''


def task():
    # the statement contains math braces (max_{...} etc.); str.format would break,
    # so placeholders are filled with replace
    return Task(
        id=TASK_ID,
        domain="autocorr",
        prompt=TASK_PROMPT.replace("{N}", str(N_POINTS)),
        meta={
            "entry_point": "solve_autocorr",
            "n_points": N_POINTS,
            "nonneg_tol": NONNEG_TOL,
            "integ_tol": INTEG_TOL,
            "mock_artifact": MOCK_ARTIFACT,
        },
    )


def load(cache_dir):
    cached = load_cache(cache_dir, "autocorr")
    if cached is not None:
        return cached
    tasks = [task()]
    save_cache(tasks, cache_dir, "autocorr")
    return tasks
