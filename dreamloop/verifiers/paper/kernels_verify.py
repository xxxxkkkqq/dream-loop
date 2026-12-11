"""KernelBench kernel verifier: run the candidate in the sandbox (GPU), check
correctness against the reference implementation, score as 1/ms.

Protocol (paper: metric = inverse runtime (1/ms), correctness against the
reference):
1. Cheap pre-check (main process): syntax + presence of the ModelNew definition;
2. lazy torch / CUDA checks: unavailable -> ("error", readable message, score 0);
3. sandbox subprocess: the reference source and the candidate source are
   concatenated into one solution.py (the candidate may reuse reference
   definitions); Model and ModelNew are instantiated with the same seed and
   weights aligned via load_state_dict where possible; on cuda it first compares
   allclose(atol=1e-2, rtol=1e-2) (KernelBench default) and only times after
   passing (average ms over cuda events after warmup), score = 1 / t_cand_ms.

No RLIMIT_AS is set for memory (CUDA init needs tens of GB of virtual address
space and would be falsely killed); the wall-clock timeout + killing the process
group are the backstop (see _sandbox).
"""
import ast, re

from ._sandbox import run_program


def _cfg_value(cfg, key, default):
    return ((cfg or {}).get("paper") or {}).get("kernels", {}).get(key, default)


_HARNESS = '''\
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # the script dir is not on sys.path under -I
import torch
import solution

def _main():
    atol, rtol = {atol}, {rtol}
    warmup, iters = {warmup}, {iters}
    dev = torch.device("cuda")
    init = solution.get_init_inputs()
    torch.manual_seed(0)
    ref = solution.Model(*init).to(dev)
    torch.manual_seed(0)
    cand = solution.ModelNew(*init).to(dev)
    try:
        cand.load_state_dict(ref.state_dict())   # align weights when the structures match (random params like bias)
    except Exception:
        pass                                     # different structures rely on same-seed init
    inputs = [x.to(dev) for x in solution.get_inputs()]
    try:
        with torch.no_grad():
            ref_out = ref(*inputs)
            cand_out = cand(*inputs)
            ok = bool(torch.isfinite(cand_out).all()) and \
                bool(torch.allclose(cand_out, ref_out, atol=atol, rtol=rtol))
    except Exception as e:
        print(f"__KERNEL__ crash {{type(e).__name__}}: {{e}}", flush=True)
        return
    if not ok:
        try:
            maxdiff = float((cand_out - ref_out).abs().max())
        except Exception:
            maxdiff = float("nan")
        print(f"__KERNEL__ incorrect maxdiff={{maxdiff:.6e}}", flush=True)
        return

    def _time(model):
        with torch.no_grad():
            for _ in range(warmup):
                model(*inputs)
            torch.cuda.synchronize()
            start = torch.cuda.Event(enable_timing=True)
            end = torch.cuda.Event(enable_timing=True)
            start.record()
            for _ in range(iters):
                model(*inputs)
            end.record()
            torch.cuda.synchronize()
        return start.elapsed_time(end) / iters      # average milliseconds

    t_ref = _time(ref)
    t_cand = _time(cand)
    print(f"__KERNEL__ ok t_cand_ms={{t_cand:.6f}} t_ref_ms={{t_ref:.6f}}", flush=True)

_main()
'''


def run(artifact, task, cfg=None):
    """Returns (score, verdict, log); score = 1 / t_cand_ms (higher is better)."""
    artifact = (artifact or "").strip()
    entry = task.meta.get("entry_point", "ModelNew")

    if not re.search(rf"\bclass\s+{entry}\b", artifact):
        return 0.0, "fail", (f"{entry} class definition not found (KernelBench contract: "
                             f"implement class {entry}(nn.Module))")
    try:
        ast.parse(artifact)
    except SyntaxError as e:
        return 0.0, "fail", f"compile: SyntaxError: {e}"

    import os
    if os.environ.get("DREAMLOOP_CPU_ONLY") == "1":
        return 0.0, "error", "GPU verification is disabled by DREAMLOOP_CPU_ONLY"
    try:
        import torch
    except ImportError:
        return 0.0, "error", "the kernel tasks need torch (GPU machine: pip install torch)"
    try:
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA unavailable")
    except Exception as e:
        return 0.0, "error", (f"torch/CUDA unavailable, kernel tasks cannot be verified ({e}); "
                              "run this task domain on a GPU machine")

    atol = float(task.meta.get("atol", 1e-2))
    rtol = float(task.meta.get("rtol", 1e-2))
    warmup = int(task.meta.get("warmup_iters", 10))
    iters = int(task.meta.get("timed_iters", 30))
    timeout = float(_cfg_value(cfg, "timeout", 300))

    harness = _HARNESS.format(atol=atol, rtol=rtol, warmup=warmup, iters=iters)
    files = {"solution.py": task.meta["ref_source"] + "\n\n" + artifact,
             "harness.py": harness}
    # nproc must be generous: CUDA init fails outright with Error 304 under a low RLIMIT_NPROC
    out, err, rc, timed_out = run_program(files, "harness.py", timeout=timeout,
                                          mem_mb=None, nproc=4096, allow_gpu=True)

    if timed_out:
        return 0.0, "fail", f"timeout after {timeout}s"
    result = None
    for line in (out or "").splitlines():
        if line.startswith("__KERNEL__ "):
            result = line[len("__KERNEL__ "):]
            break
    if result is None:
        tail = "\n".join(((err or "").strip().splitlines() or ["(no stderr)"])[-8:])
        return 0.0, "fail", f"candidate produced no result (rc={rc})\n{tail}"

    parts = result.split()
    if parts[0] == "ok" and len(parts) >= 3:
        t_cand = float(parts[1].split("=")[1])
        t_ref = float(parts[2].split("=")[1])
        speedup = t_ref / t_cand if t_cand > 0 else float("inf")
        return (1.0 / t_cand, "pass",
                f"t_cand={t_cand:.3f}ms  t_ref={t_ref:.3f}ms  speedup={speedup:.2f}x  score=1/t={1.0 / t_cand:.3f}")
    return 0.0, "fail", " ".join(parts)
