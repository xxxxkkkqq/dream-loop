"""Lasso regularization-path verifier (paper gate + geometric-mean speedup score).

Protocol (Dream-RSI paper, arXiv 2609.14858):
1. The correctness gate runs on "fresh instances" (same dimensions as the timing
   instances, offset seeds): for each λ_k, F_k(w̃_k) ≤ F_k(w_k^{sklearn}) + 1e-6;
   any failure -> score 0 (fail).
2. After passing, timing runs on the 17 instances: score = exp(mean_i ln(t_ref_i /
   t_cand_i)) = (∏_i t_ref_i/t_cand_i)^(1/17), i.e. the geometric-mean speedup
   relative to sklearn (the paper writes R_search = (∏_i t_i)^(−1/|I|); the t_i
   must be relative runtime ratios for "score ≥ 1 ⇔ faster than sklearn" to hold,
   see module notes).
3. A per-instance wall-clock timeout -> score 0, log contains "timeout" (explore
   classifies it as fail_class=timeout).

The sklearn reference is precomputed on first use and cached per instance under
<paths.paper_cache>/lasso/*.npz (holding X/y/alphas/ref_F/t_ref/signature), so
repeated verification never reruns sklearn. numpy/sklearn are imported lazily;
when missing, a readable error is returned (score 0). Candidate code never
executes in the main process.

Cache safety (two hard rules):
- the npz enters the sandbox as a COPY (argv carries a relative path inside the
  temp dir); the cache originals are invisible to candidate code — otherwise a
  candidate could rewrite t_ref/ref_F and persistently poison every later
  candidate's score;
- each npz carries an instance signature (hash of recipe+seed+λ count+gate), so
  recipe changes or file corruption trigger a rebuild and stale caches can never
  silently take part in scoring.
"""
import ast, hashlib, json, math, os, re

from ._sandbox import run_program
from ...tasks.paper import lasso as lasso_task

ENTRY = "solve_lasso_path"
GATE_TOL = lasso_task.GATE_TOL


def _paper_cfg(cfg, key, default):
    return ((cfg or {}).get("paper") or {}).get("lasso", {}).get(key, default)


def _cache_dir(cfg):
    base = ((cfg or {}).get("paths") or {}).get("paper_cache")
    if not base:
        return None
    return os.path.join(base, "lasso")


def _npz_path(cache_dir, idx, fresh):
    return os.path.join(cache_dir, f"{'gate' if fresh else 'time'}_inst_{idx:02d}.npz")


def _instance_sig(spec, seed, n_alphas):
    """Instance identity fingerprint: any change to recipe/seed/λ count/gate
    invalidates the old cache and triggers a rebuild."""
    payload = json.dumps({"spec": list(spec), "seed": int(seed),
                          "n_alphas": int(n_alphas), "gate_tol": GATE_TOL,
                          "recipe": lasso_task.recipe_source()}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _objective(X, y, w, lam):
    """F_k(w) = (1/(2n))·||y − Xw||₂² + λ_k·||w||₁ (sklearn convention, no intercept)."""
    import numpy as np
    n = X.shape[0]
    r = y - X @ w
    return float((r @ r) / (2 * n) + lam * float(np.abs(w).sum()))


def _build_reference(spec, seed, n_alphas, npz_path):
    """Generate one instance and compute the sklearn reference solution's F_k,
    writing the npz (needs sklearn, main process only).
    Note: no timing here — t_ref must be measured under the same conditions as the
    candidate (see _measure_reference_time)."""
    import numpy as np
    from sklearn.linear_model import Lasso

    X, y, alphas = lasso_task.make_instance(*spec, seed, n_alphas)
    ref_F = []
    model = Lasso(alpha=float(alphas[0]), fit_intercept=False, warm_start=True)
    for k in range(len(alphas)):
        model.alpha = float(alphas[k])       # warm start along decreasing λ (the path-solver way)
        model.fit(X, y)
        ref_F.append(_objective(X, y, model.coef_.astype(float), float(alphas[k])))
    tmp = npz_path[:-4] + ".tmp.npz"   # np.savez appends .npz to a bare name; the temp name must carry it
    np.savez(tmp, X=X, y=y, alphas=alphas, ref_F=np.asarray(ref_F),
             sig=np.asarray(_instance_sig(spec, seed, n_alphas)))
    os.replace(tmp, npz_path)


_REF_TIMER = '''\
import sys, time
import numpy as np
from sklearn.linear_model import Lasso

d = np.load(sys.argv[1])
X, y, alphas = d["X"], d["y"], d["alphas"]
model = Lasso(alpha=float(alphas[0]), fit_intercept=False, warm_start=True)
t0 = time.perf_counter()
for k in range(len(alphas)):
    model.alpha = float(alphas[k])
    model.fit(X, y)
t_ref = time.perf_counter() - t0
print(f"__REF__ t={t_ref:.6f}", flush=True)
'''


def _measure_reference_time(npz_path, per_timeout):
    """Measure the sklearn solve time for the whole path inside the exact same
    sandbox conditions as the candidate (-I, single-threaded BLAS, same limits) and
    write t_ref back into the npz. t_ref is the denominator of the scoring formula
    and must be fair.
    (Note t_ref is a one-time frozen denominator: candidates measured under
    different machine load will see noise around it — an inherent trade-off of the
    cache design, see README.)"""
    import numpy as np
    with open(npz_path, "rb") as f:
        npz_bytes = f.read()
    out, err, rc, timed_out = run_program(
        {"ref_timer.py": _REF_TIMER, "ref_inst.npz": npz_bytes}, "ref_timer.py",
        timeout=per_timeout + 60, mem_mb=2048, argv=["ref_inst.npz"])
    t = None
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "__REF__" and parts[1].startswith("t="):
            t = float(parts[1][2:])
    if t is None:
        return (f"sklearn reference timing failed (rc={rc}{', timed out' if timed_out else ''})\n"
                f"{err.strip()[-400:]}")
    try:
        with np.load(npz_path) as d:
            data = {k: d[k] for k in d.files}
    except Exception as e:
        try:
            os.remove(npz_path)
        except OSError:
            pass
        return f"reference cache corrupted, deleted for rebuild: {e}"
    data["t_ref"] = t
    tmp = npz_path[:-4] + ".tmp.npz"
    np.savez(tmp, **data)
    os.replace(tmp, npz_path)
    return None


def _ensure_references(task, cache_dir, per_timeout):
    """Fill in whichever instance caches are missing: reference solutions are computed
    in the main process (sklearn, untimed), reference runtimes t_ref are measured in
    the sandbox (timing instances only). Returns None or an error description.
    An existing npz whose signature does not match (recipe/seed/λ count changed) or
    that cannot be read (corrupt) is deleted and rebuilt."""
    specs = task.meta["train_specs"]
    n_alphas = int(task.meta["n_alphas"])
    base = int(task.meta["seed_base"])
    off = int(task.meta["fresh_seed_offset"])
    os.makedirs(cache_dir, exist_ok=True)
    for idx, spec in enumerate(specs):
        for fresh, seed in ((False, base + idx), (True, base + idx + off)):
            path = _npz_path(cache_dir, idx, fresh)
            if _npz_sig(path) != _instance_sig(spec, seed, n_alphas):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass
                try:
                    _build_reference(spec, seed, n_alphas, path)
                except Exception as e:
                    return (f"sklearn reference precompute failed (instance {idx}): "
                            f"{type(e).__name__}: {e}")
        time_path = _npz_path(cache_dir, idx, False)
        if _npz_lacks(time_path, "t_ref"):
            err = _measure_reference_time(time_path, per_timeout)
            if err:
                return f"instance {idx}: {err}"
    return None


def _npz_sig(path):
    """Read the npz's instance signature; None when missing/corrupt (caller rebuilds)."""
    import numpy as np
    try:
        with np.load(path) as d:
            return str(d["sig"])
    except Exception:
        return None


def _npz_lacks(path, key):
    import numpy as np
    try:
        with np.load(path) as d:
            return key not in d
    except Exception:
        return True  # treat corrupt as missing so the caller's signature check rebuilds


_HARNESS = '''\
import os, signal, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the script dir is not on sys.path under -I
import numpy as np
import solution

def _lasso_obj(X, y, w, lam):
    n = X.shape[0]
    r = y - X @ w
    return float((r @ r) / (2 * n) + lam * float(np.abs(w).sum()))

def _main():
    mode, per_timeout = sys.argv[1], float(sys.argv[2])
    paths = sys.argv[3:]
    for i, path in enumerate(paths):
        with np.load(path) as d:
            X, y, alphas = d["X"], d["y"], d["alphas"]
            ref_F = d["ref_F"] if mode == "gate" else None

        def _h(signum, frame):
            raise TimeoutError("__instance_timeout__")

        old = signal.signal(signal.SIGALRM, _h)
        signal.setitimer(signal.ITIMER_REAL, per_timeout)
        try:
            t0 = time.perf_counter()
            W = np.asarray(solution.solve_lasso_path(X, y, alphas), dtype=np.float64)
            t1 = time.perf_counter()
        except TimeoutError:
            print(f"__LASSO__ {i} timeout after {per_timeout}s", flush=True)
            return
        except BaseException as e:
            print(f"__LASSO__ {i} crash {type(e).__name__}: {e}", flush=True)
            return
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
        if W.shape != (X.shape[1], len(alphas)):
            print(f"__LASSO__ {i} badshape {tuple(W.shape)}", flush=True)
            return
        if mode == "gate":
            worst = max(_lasso_obj(X, y, W[:, k], float(alphas[k])) - float(ref_F[k])
                        for k in range(len(alphas)))
            if worst > @GATE_TOL@:
                print(f"__LASSO__ {i} gatefail worst={worst:.6e}", flush=True)
                return
            print(f"__LASSO__ {i} ok t={t1 - t0:.6f}", flush=True)
        else:
            print(f"__LASSO__ {i} ok t={t1 - t0:.6f}", flush=True)
    print("__LASSO__ done", flush=True)

_main()
'''


def _run_phase(artifact, npz_paths, mode, per_timeout):
    """Run one phase (gate or time) in the sandbox subprocess. Returns
    (ok, t_cand list or None, log).

    The npz enters the sandbox as copies: file contents are read into the temp dir
    (argv carries relative paths), so the cache originals are invisible to
    candidate code, closing the "rewrite t_ref/ref_F to persistently poison
    scoring" channel."""
    harness = _HARNESS.replace("@GATE_TOL@", repr(GATE_TOL))
    files = {"solution.py": artifact, "harness.py": harness}
    staged = []
    for i, p in enumerate(npz_paths):
        with open(p, "rb") as f:
            files[f"inst_{i:02d}.npz"] = f.read()
        staged.append(f"inst_{i:02d}.npz")
    timeout = per_timeout * len(npz_paths) + 30       # wall-clock backstop for the whole subprocess
    out, err, rc, timed_out = run_program(
        files, "harness.py", timeout=timeout, mem_mb=2048,
        argv=[mode, str(per_timeout)] + staged)
    times = {}
    tail = []
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "__LASSO__" and parts[2] == "ok" \
                and parts[3].startswith("t="):
            times[int(parts[1])] = float(parts[3][2:])
            tail.append(line)
        elif parts[:1] == ["__LASSO__"] and parts[1:2] != ["done"]:   # done is the closing sentinel
            return False, None, " ".join(parts[1:]) + (f" | {err.strip()}" if err.strip() else "")
    missing = [i for i in range(len(npz_paths)) if i not in times]
    if missing:
        why = "subprocess killed by timeout" if timed_out else f"subprocess exited early rc={rc}"
        return False, None, (f"{why}; instances {missing[:3]}{'...' if len(missing) > 3 else ''} "
                             f"did not finish\n{err.strip()[-800:]}")
    return True, [times[i] for i in range(len(npz_paths))], \
        "; ".join(tail[:3]) + (f" ... ({len(tail)} total)" if len(tail) > 3 else "")


def run(artifact, task, cfg=None):
    """Returns (score, verdict, log); score = geometric-mean speedup (higher is better)."""
    artifact = artifact or ""
    # cheap pre-checks (obvious junk rejected without entering the sandbox)
    if not re.search(rf"\bdef\s+{ENTRY}\b", artifact):
        return 0.0, "fail", f"{ENTRY} definition not found"
    try:
        ast.parse(artifact)
    except SyntaxError as e:
        return 0.0, "fail", f"compile: SyntaxError: {e}"

    try:
        import numpy  # noqa: F401
    except ImportError:
        return 0.0, "error", "the lasso verifier needs numpy (pip install numpy)"
    try:
        import sklearn  # noqa: F401
    except ImportError:
        return 0.0, "error", ("the lasso verifier needs scikit-learn as the reference "
                              "implementation (pip install scikit-learn)")

    cache_dir = _cache_dir(cfg)
    if not cache_dir:
        return 0.0, "error", "config lacks paths.paper_cache; the lasso verifier has nowhere to store its reference cache"

    per_timeout = float(_paper_cfg(cfg, "instance_timeout", 20))
    err = _ensure_references(task, cache_dir, per_timeout)
    if err:
        return 0.0, "error", err

    n = len(task.meta["train_specs"])

    # Phase 1: correctness gate (fresh instances, seeds offset from the timing ones)
    gate_paths = [_npz_path(cache_dir, i, True) for i in range(n)]
    ok, _, log = _run_phase(artifact, gate_paths, "gate", per_timeout)
    if not ok:
        return 0.0, "fail", f"gate: {log}"

    # Phase 2: score on the timing instances
    time_paths = [_npz_path(cache_dir, i, False) for i in range(n)]
    ok, t_cands, log = _run_phase(artifact, time_paths, "time", per_timeout)
    if not ok:
        return 0.0, "fail", f"timing: {log}"

    import numpy as np
    try:
        t_refs = []
        for p in time_paths:
            with np.load(p) as d:
                t_refs.append(float(d["t_ref"]))
    except Exception as e:
        return 0.0, "error", f"failed to read the reference cache (delete {cache_dir} to rebuild): {e}"
    ratios = [max(t_ref, 1e-9) / max(t_cand, 1e-9) for t_ref, t_cand in zip(t_refs, t_cands)]
    score = math.exp(sum(math.log(r) for r in ratios) / len(ratios))
    faster = sum(1 for r in ratios if r >= 1.0)
    return (float(score), "pass",
            f"R={score:.4f} ({faster}/{len(ratios)} instances faster than sklearn); {log}")
