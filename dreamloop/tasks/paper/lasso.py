"""Paper task domain: Lasso regularization-path solving (algorithm engineering,
Dream-RSI paper §experiments / arXiv 2609.14858).

Task contract (the paper's own semantics):
- solver signature solve_lasso_path(X, y, alphas) -> a (p, K) coefficient matrix
  whose k-th column approximately argmin_w F_k(w) = (1/(2n))·||y − Xw||₂² +
  λ_k·||w||₁ (no intercept, sklearn convention);
- the correctness gate runs on "fresh instances" (same dimensions as the timing
  instances, different seeds): for each k, F_k(w̃_k) ≤ F_k(w_k^{sklearn}) + 1e-6;
  any failure -> score 0;
- after passing, scoring uses the 17 synthetic timing instances:
  R = (∏_i t_i)^(−1/|I|), where t_i is the candidate's runtime ratio relative to
  sklearn (the inverse of t_cand_i / t_sklearn_i), i.e. the geometric-mean
  speedup; R ≥ 1 means faster than sklearn overall. The paper's 6 downstream
  held-out datasets (Gisette, RCV1, DNA, Leukemia, Colon, Duke Breast) need
  external downloads and are not bundled here; only the 17 synthetic training
  instances are (paper: follows the SimpleTES setup, with varying dimensions /
  sparsity / feature correlation / active-set structure; the paper gives no exact
  recipe, so this is the closest self-devised version).

mock_artifact is an ISTA path solver: correct (a convex problem, converges to the
optimum) but trivially slow, giving the DREAMLOOP_MOCK=1 pipeline self-check a
nonzero yet very low score.
"""
import inspect

from ..base import Task, save_cache, load_cache

TASK_ID = "paper/lasso"

# 17 timing-instance recipes: (n_samples, n_features, density, rho, noise)
# density = fraction of nonzero true weights; rho = equicorrelation coefficient of
# the features; noise = observation-noise magnitude.
TRAIN_SPECS = [
    (120, 20, 0.30, 0.0, 0.10),
    (150, 50, 0.10, 0.0, 0.10),
    (200, 40, 0.20, 0.5, 0.05),
    (200, 200, 0.05, 0.0, 0.10),
    (250, 80, 0.10, 0.3, 0.10),
    (300, 60, 0.15, 0.0, 0.01),
    (300, 150, 0.08, 0.5, 0.10),
    (400, 25, 0.40, 0.0, 0.10),
    (400, 100, 0.10, 0.2, 0.05),
    (400, 300, 0.04, 0.0, 0.10),
    (500, 50, 0.20, 0.6, 0.10),
    (500, 120, 0.05, 0.0, 0.01),
    (600, 90, 0.12, 0.3, 0.10),
    (600, 200, 0.06, 0.0, 0.05),
    (700, 40, 0.25, 0.2, 0.10),
    (800, 80, 0.10, 0.5, 0.10),
    (800, 150, 0.05, 0.0, 0.01),
]

N_ALPHAS = 10          # λ grid points per path (paper gives no value; self-devised)
SEED_BASE = 1000       # timing-instance seeds
FRESH_SEED_OFFSET = 10000  # fresh-instance (gate) seeds = SEED_BASE + i + offset

GATE_TOL = 1e-6        # paper gate: F_k(w̃_k) ≤ F_k(w_k^sk) + 1e-6

TASK_PROMPT = """\
Implement a Lasso regularization-path solver solve_lasso_path(X, y, alphas).

Input: X ∈ R^{n×p} (float64), y ∈ R^n (float64), alphas a decreasing λ sequence of length K.
Output: a (p, K) numpy coefficient matrix W whose k-th column w_k approximately minimizes
    F_k(w) = (1/(2n))·||y − Xw||₂² + alphas[k]·||w||₁
(no intercept term, sklearn convention).

Hard requirements: implement from scratch; only numpy may be imported; importing
ready-made solvers such as sklearn / glmnet / cvxpy is forbidden; no file or
network I/O.

Scoring protocol (Dream-RSI paper):
1. Correctness gate (fresh instances, same dimensions as the training instances,
   different seeds): for each k, F_k(w̃_k) ≤ F_k(w_k^{sklearn}) + 1e-6; any
   violation -> score 0;
2. After passing, scoring uses the 17 synthetic timing instances:
   R = (∏_i t_sklearn_i / t_cand_i)^(1/17), i.e. the geometric-mean speedup
   relative to sklearn; ≥ 1 means faster than sklearn overall;
   a per-instance solve timeout -> score 0.
"""


def make_instance(n_samples, n_features, density, rho, noise, seed, n_alphas):
    """Deterministic instance generation (the function body's source is embedded
    verbatim into the verifier harness; dependencies must be imported inside)."""
    import numpy as np
    rng = np.random.default_rng(seed)
    k0 = max(1, int(round(density * n_features)))       # active-set size
    idx = rng.choice(n_features, size=k0, replace=False)
    w = np.zeros(n_features)
    w[idx] = rng.normal(size=k0)
    g = rng.normal(size=(n_samples, 1))
    z = rng.normal(size=(n_samples, n_features))
    # equicorrelated features: the correlation of any two columns ≈ rho
    X = np.sqrt(1.0 - rho) * z + np.sqrt(rho) * g
    y = X @ w + noise * rng.normal(size=n_samples)
    alpha_max = np.abs(X.T @ y).max() / n_samples       # the zero solution is optimal above this λ
    alphas = np.logspace(np.log10(alpha_max), np.log10(alpha_max * 1e-3), n_alphas)
    return X, y, alphas


def recipe_source():
    """Extract make_instance's source for embedding into the verifier harness
    (the subprocess cannot import this repo)."""
    return inspect.getsource(make_instance)


def task():
    return Task(
        id=TASK_ID,
        domain="lasso",
        prompt=TASK_PROMPT,
        meta={
            "entry_point": "solve_lasso_path",
            "train_specs": [list(s) for s in TRAIN_SPECS],
            "n_alphas": N_ALPHAS,
            "seed_base": SEED_BASE,
            "fresh_seed_offset": FRESH_SEED_OFFSET,
            "gate_tol": GATE_TOL,
            "mock_artifact": MOCK_ARTIFACT,
        },
    )


def load(cache_dir):
    cached = load_cache(cache_dir, "lasso")
    if cached is not None:
        return cached
    tasks = [task()]
    save_cache(tasks, cache_dir, "lasso")
    return tasks


# Trivial solution for the pipeline self-check (DREAMLOOP_MOCK=1): ISTA soft-threshold
# iteration warm-started along the λ path. A convex problem converges to the optimum,
# so the gate usually passes (sklearn's default tol=1e-4 is looser), but it is far
# slower than sklearn, so the score sits near 0 — exactly the "feasible but weak"
# mock we want. sklearn is not installed locally, so this was never validated
# against real sklearn; best-effort.
MOCK_ARTIFACT = '''\
import numpy as np

def solve_lasso_path(X, y, alphas):
    n, p = X.shape
    K = len(alphas)
    W = np.zeros((p, K))
    w = np.zeros(p)
    step = 1.0 / max(float(np.linalg.norm(X, 2)) ** 2 / n, 1e-12)
    for k in range(K):
        lam = float(alphas[k])
        r = y - X @ w
        for _ in range(20000):
            z = w + step * (X.T @ r) / n   # gradient step: grad = -(1/n)·X^T(y - Xw)
            w_new = np.sign(z) * np.maximum(np.abs(z) - step * lam, 0.0)
            delta = np.abs(w_new - w).max()
            w = w_new
            r = y - X @ w
            if delta <= 1e-13 * max(1.0, float(np.abs(w).max(initial=0.0))):
                break
        W[:, k] = w
    return W
'''
