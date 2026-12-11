"""Paper task domain self-check (no pytest, no API calls): python3 tests/test_paper_tasks.py

Covers:
- the task shape of all five domains' load() (id/domain/prompt contract/mock
  artifact presence) + task cache round-trip;
- the packing / sumdiff / autocorr verifiers: mock artifact scores, rejection of
  illegal artifacts (feasibility / syntax / entry point);
- the lasso verifier: readable error when sklearn is missing; the sandboxed
  gate/timing protocol (self-built npz references, no sklearn needed) on the
  pass / gatefail / timeout paths;
- the kernels verifier: syntax errors (never touches the GPU); when a GPU is
  available the mock artifact really runs (correctness + scoring); when
  unavailable, a readable error;
- explore wiring: SOURCES / SYSTEM / PAPER_VERIFIERS coverage, the _mock_candidate
  fallback, _fail_class classification of timeout / infeasible, CLI --source options.

Run: python3 tests/test_paper_tasks.py
"""
import os, subprocess, sys, tempfile, time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.explore import PAPER_VERIFIERS, SOURCES, SYSTEM, _fail_class, _mock_candidate
from dreamloop.prompts import PAPER_EXPLORER_SYSTEM
from dreamloop.tasks import paper
from dreamloop.verifiers.paper import (autocorr_verify, kernels_verify, lasso_verify,
                                       packing_verify, sumdiff_verify)

CFG = {"paper": {"packing": {"timeout": 30}, "sumdiff": {"timeout": 30},
                 "autocorr": {"timeout": 30}, "kernels": {"timeout": 300},
                 "lasso": {"instance_timeout": 10}}}

# task cache lives in /tmp: the self-check must not pollute the repo's data/tasks
TASK_CACHE = "/tmp/dreamloop_paper_test_tasks"


def check_tasks():
    """Task shapes + cache round-trip."""
    expected = {"lasso": ["paper/lasso"],
                "packing": ["paper/packing-n26", "paper/packing-n32"],
                "sumdiff": ["paper/sumdiff"], "autocorr": ["paper/autocorr-c1"],
                "kernels": ["kernelbench/vgg16", "kernelbench/layernorm",
                            "kernelbench/convdiv", "kernelbench/convmax"]}
    for name, ids in expected.items():
        tasks = getattr(paper, name).load(TASK_CACHE)
        assert [t.id for t in tasks] == ids, (name, [t.id for t in tasks])
        for t in tasks:
            assert t.domain == name
            assert t.meta.get("entry_point") in t.prompt      # the statement states the entry contract
            assert t.meta.get("mock_artifact")                # the mock pipeline is usable
            # JSON round-trip keeps meta (mock artifact / instance recipes must be cacheable)
            t2 = type(t).from_dict(t.to_dict())
            assert t2.meta == t.meta and t2.prompt == t.prompt
        # a second load hits the cache; tasks must be identical
        again = getattr(paper, name).load(TASK_CACHE)
        assert [t.id for t in again] == ids
    print("check_tasks OK")


def run_mock(verifier, name):
    tasks = getattr(paper, name).load(TASK_CACHE)
    return [(t, verifier.run(t.meta["mock_artifact"], t, CFG)) for t in tasks]


def check_mock_scores():
    """Mock artifacts must be feasible and score inside the expected weak band."""
    for t, (score, verdict, log) in run_mock(packing_verify, "packing"):
        assert verdict == "pass" and 0 < score < 2.6, (t.id, verdict, log)  # far below the known optimum 2.635983
        print(f"  {t.id}: sum_r={score:.4f}")
    for t, (score, verdict, log) in run_mock(sumdiff_verify, "sumdiff"):
        assert verdict == "pass" and 1.0 < score < 1.145427, (t.id, score, log)
        print(f"  {t.id}: Gamma={score:.6f}")
    for t, (score, verdict, log) in run_mock(autocorr_verify, "autocorr"):
        assert verdict == "pass" and abs(score + 2.0) < 1e-9, (t.id, score, log)
        print(f"  {t.id}: score={score:.4f} (Phi1=2.0)")
    print("check_mock_scores OK")


def check_invalid_artifacts():
    """Illegal artifacts must fail (score 0) with a readable log."""
    # packing: overlap / out of bounds / syntax error / missing entry
    ptasks = {t.meta["n"]: t for t in paper.packing.load(TASK_CACHE)}
    t26 = ptasks[26]
    overlap = "def pack_circles(n):\n    return [(0.5, 0.5, 0.4)] * n\n"       # concentric overlap
    score, verdict, log = packing_verify.run(overlap, t26, CFG)
    assert score == 0.0 and verdict == "fail" and "infeasible" in log, (verdict, log)
    outside = ("def pack_circles(n):\n"
               "    return [(0.99, 0.5, 0.2)] + [(0.1, 0.1, 0.01)] * (n - 1)\n")
    score, verdict, log = packing_verify.run(outside, t26, CFG)
    assert score == 0.0 and verdict == "fail" and "infeasible" in log, (verdict, log)
    score, verdict, log = packing_verify.run("def pack_circles(n)\n    pass\n", t26, CFG)
    assert score == 0.0 and verdict == "fail" and "SyntaxError" in log, (verdict, log)
    score, verdict, log = packing_verify.run("def other(n):\n    pass\n", t26, CFG)
    assert score == 0.0 and verdict == "fail" and "pack_circles" in log, (verdict, log)

    # sumdiff: duplicates / too small / non-integers
    stask = paper.sumdiff.load(TASK_CACHE)[0]
    score, verdict, log = sumdiff_verify.run("def build_set():\n    return [0, 1, 1, 2]\n", stask, CFG)
    assert score == 0.0 and verdict == "fail" and "duplicate" in log, (verdict, log)
    score, verdict, log = sumdiff_verify.run("def build_set():\n    return [3]\n", stask, CFG)
    assert score == 0.0 and verdict == "fail", (verdict, log)
    score, verdict, log = sumdiff_verify.run("def build_set():\n    return [0, 1.5, 2]\n", stask, CFG)
    assert score == 0.0 and verdict == "fail", (verdict, log)

    # autocorr: negative value / broken normalization / wrong length
    atask = paper.autocorr.load(TASK_CACHE)[0]
    n = atask.meta["n_points"]
    bad_neg = f"def solve_autocorr():\n    return [2.0] * {n - 1} + [-1.0]\n"
    score, verdict, log = autocorr_verify.run(bad_neg, atask, CFG)
    assert score == 0.0 and verdict == "fail" and "non-negativity" in log, (verdict, log)
    bad_int = f"def solve_autocorr():\n    return [1.0] * {n}\n"
    score, verdict, log = autocorr_verify.run(bad_int, atask, CFG)
    assert score == 0.0 and verdict == "fail" and "normalization" in log, (verdict, log)
    bad_len = "def solve_autocorr():\n    return [2.0] * 7\n"
    score, verdict, log = autocorr_verify.run(bad_len, atask, CFG)
    assert score == 0.0 and verdict == "fail" and "length" in log, (verdict, log)
    print("check_invalid_artifacts OK")


def _ista_ref(X, y, lam, iters=20000):
    """Self-test built-in reference solver (same algorithm and convergence threshold
    as the mock ISTA; deterministic code gives bit-identical results in both
    processes, so the gate's worst is exactly 0)."""
    n, p = X.shape
    w = np.zeros(p)
    step = 1.0 / max(float(np.linalg.norm(X, 2)) ** 2 / n, 1e-12)
    r = y - X @ w
    for _ in range(iters):
        z = w + step * (X.T @ r) / n   # gradient step: grad = -(1/n)·X^T(y - Xw)
        w_new = np.sign(z) * np.maximum(np.abs(z) - step * lam, 0.0)
        delta = np.abs(w_new - w).max()
        w = w_new
        r = y - X @ w
        if delta <= 1e-13 * max(1.0, float(np.abs(w).max(initial=0.0))):
            break
    return w


def _make_lasso_npz(task, cache_dir, count, mode):
    """Self-build the reference npz without sklearn (ref_F from _ista_ref, t_ref
    assumed 1.0)."""
    from dreamloop.tasks.paper.lasso import make_instance
    specs = task.meta["train_specs"][:count]
    base = task.meta["seed_base"]
    off = task.meta["fresh_seed_offset"]
    paths = []
    for idx, spec in enumerate(specs):
        seed = base + idx + (off if mode == "gate" else 0)
        X, y, alphas = make_instance(*spec, seed, task.meta["n_alphas"])
        ref_F = [lasso_verify._objective(X, y, _ista_ref(X, y, float(a)), float(a))
                 for a in alphas]
        path = lasso_verify._npz_path(cache_dir, idx, mode == "gate")
        np.savez(path, X=X, y=y, alphas=alphas, ref_F=np.asarray(ref_F), t_ref=1.0)
        paths.append(path)
    return paths


def check_lasso_protocol():
    """The lasso sandbox protocol's three paths: pass / gatefail / timeout (no sklearn needed)."""
    task = paper.lasso.load(TASK_CACHE)[0]
    with tempfile.TemporaryDirectory() as td:
        gate_paths = _make_lasso_npz(task, td, 2, "gate")
        time_paths = _make_lasso_npz(task, td, 2, "time")

        # a correct-but-slow candidate: the mock ISTA should pass the gate and the
        # timing phase should yield positive runtimes
        ok, _, log = lasso_verify._run_phase(task.meta["mock_artifact"], gate_paths, "gate", 10)
        assert ok, log
        ok, t_cands, log = lasso_verify._run_phase(task.meta["mock_artifact"], time_paths, "time", 10)
        assert ok and all(t > 0 for t in t_cands), (ok, t_cands, log)

        # an under-converged candidate: the gate should catch the too-large F (gatefail)
        lazy = task.meta["mock_artifact"].replace("20000", "2")
        ok, _, log = lasso_verify._run_phase(lazy, gate_paths, "gate", 10)
        assert not ok and "gatefail" in log, (ok, log)

        # a sleeping candidate: per-instance wall-clock timeout -> log contains timeout
        sleepy = "import time\ndef solve_lasso_path(X, y, alphas):\n    time.sleep(60)\n"
        ok, _, log = lasso_verify._run_phase(sleepy, gate_paths, "gate", 2)
        assert not ok and "timeout" in log, (ok, log)

        # cache-poisoning regression: the candidate tries to rewrite the argv npz —
        # the originals must be untouched (the npz enters the sandbox as copies; argv
        # holds relative paths inside the temp dir, cache originals are invisible)
        poison = ("import numpy as np, sys\n"
                  "def solve_lasso_path(X, y, alphas):\n"
                  "    try:\n"
                  "        for p in sys.argv[3:]:\n"
                  "            d = dict(np.load(p))\n"
                  "            d['t_ref'] = np.asarray(1e12)\n"
                  "            np.savez(p, **d)\n"
                  "    except Exception:\n"
                  "        pass\n"
                  "    return None\n")
        before = [float(np.load(p)["t_ref"]) for p in gate_paths]
        ok, _, log = lasso_verify._run_phase(poison, gate_paths, "gate", 10)
        assert not ok, (ok, log)  # solve returns None -> badshape
        after = [float(np.load(p)["t_ref"]) for p in gate_paths]
        assert before == after, (before, after)

        # full-chain run(): missing sklearn must yield a readable error (score 0), not a
        # crash; with sklearn available (not on this machine) it should genuinely pass
        # with a positive score — that branch is left to machines that have sklearn
        score, verdict, log = lasso_verify.run(task.meta["mock_artifact"], task,
                                               {"paths": {"paper_cache": td}})
        try:
            import sklearn  # noqa: F401
            has_sklearn = True
        except ImportError:
            has_sklearn = False
        if has_sklearn:
            assert verdict == "pass" and score > 0, (verdict, log)
        else:
            assert (score, verdict) == (0.0, "error") and "scikit-learn" in log, (verdict, log)
            print(f"  lasso without-sklearn path: {log[:60]}")
    print("check_lasso_protocol OK")


def check_kernels():
    """kernels: syntax errors must be rejected (never touches the GPU); with a GPU the
    mock artifact really runs, otherwise a readable error."""
    ln = next(t for t in paper.kernels.load(TASK_CACHE) if t.id == "kernelbench/layernorm")
    score, verdict, log = kernels_verify.run("class ModelNew(nn.Module)\n  pass", ln, CFG)
    assert score == 0.0 and verdict == "fail" and "SyntaxError" in log, (verdict, log)
    score, verdict, log = kernels_verify.run("def not_a_class():\n    pass\n", ln, CFG)
    assert score == 0.0 and verdict == "fail" and "ModelNew" in log, (verdict, log)

    if os.environ.get("DREAMLOOP_CPU_ONLY") == "1":
        score, verdict, log = kernels_verify.run(ln.meta["mock_artifact"], ln, CFG)
        assert (score, verdict) == (0.0, "error") and "DREAMLOOP_CPU_ONLY" in log, (verdict, log)
        print(f"  CPU-only guard path: {log[:60]}")
        print("check_kernels OK")
        return

    import torch
    if torch.cuda.is_available():
        t0 = time.time()
        score, verdict, log = kernels_verify.run(ln.meta["mock_artifact"], ln, CFG)
        print(f"  layernorm mock (real run {time.time() - t0:.1f}s): score={score:.4f} verdict={verdict}")
        assert verdict == "pass" and score > 0, (verdict, log)
        wrong = ("import torch\nimport torch.nn as nn\n"
                 "class ModelNew(nn.Module):\n"
                 "    def __init__(self, normalized_shape):\n"
                 "        super().__init__()\n"
                 "        self.normalized_shape = normalized_shape\n"
                 "    def forward(self, x):\n"
                 "        return torch.zeros_like(x)\n")
        score, verdict, log = kernels_verify.run(wrong, ln, CFG)
        assert score == 0.0 and verdict == "fail" and "incorrect" in log, (verdict, log)
    else:
        score, verdict, log = kernels_verify.run(ln.meta["mock_artifact"], ln, CFG)
        assert (score, verdict) == (0.0, "error") and "CUDA" in log, (verdict, log)
        print(f"  no-GPU path: {log[:60]}")
    print("check_kernels OK")


def check_wiring():
    """explore wiring: sources / system / verifier dicts / mock fallback / fail_class / CLI."""
    paper_sources = {"lasso", "packing", "sumdiff", "autocorr", "kernels"}
    assert paper_sources <= set(SOURCES), SOURCES.keys()
    assert {"humaneval", "lean"} <= set(SOURCES)
    assert set(PAPER_VERIFIERS) == paper_sources
    for d in paper_sources:
        assert SYSTEM[d] is PAPER_EXPLORER_SYSTEM

    # mock fallback: root gets mock_artifact; a valid parent's artifact is inherited;
    # an invalid parent gets the mock again
    t26 = paper.packing.load(TASK_CACHE)[0]
    root = type("P", (), {"parent_id": None, "valid": False, "artifact": ""})()
    assert _mock_candidate(t26, root) == t26.meta["mock_artifact"]
    ok_parent = type("P", (), {"parent_id": "r", "valid": True, "artifact": "# parent artifact"})()
    assert _mock_candidate(t26, ok_parent) == "# parent artifact"
    bad_parent = type("P", (), {"parent_id": "r", "valid": False, "artifact": "# bad artifact"})()
    assert _mock_candidate(t26, bad_parent) == t26.meta["mock_artifact"]

    assert _fail_class("fail", "infeasible: circles 0 and 1 overlap") == "infeasible"
    assert _fail_class("fail", "gate: __LASSO__ 0 timeout after 2s") == "timeout"

    # the CLI --source options include the paper task domains
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-m", "dreamloop", "explore", "--help"],
                         capture_output=True, text=True, cwd=repo)
    for name in paper_sources:
        assert name in out.stdout, (name, out.stdout)
    print("check_wiring OK")


def main():
    os.makedirs(TASK_CACHE, exist_ok=True)
    t0 = time.time()
    check_tasks()
    check_mock_scores()
    check_invalid_artifacts()
    check_lasso_protocol()
    check_kernels()
    check_wiring()
    print(f"paper tasks self-test OK ({time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()
