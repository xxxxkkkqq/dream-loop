"""Sandboxed execution helper for the paper-domain verifiers (reuses the
verifiers/python_exec.py sandbox pattern).

Same skeleton as verifiers/python_exec.py: python3 -I isolated interpreter +
rlimits + private temp dir + private process group (timeout kills grandchildren
too). Differences:
- supports passing argv to the subprocess (lasso's harness uses it to receive
  instance npz paths);
- the memory cap can be disabled (mem_mb=None): torch/CUDA reserves tens of GB
  of virtual address space and RLIMIT_AS false-positives on CUDA init; the
  kernels domain relies only on wall-clock timeout + killing the process group;
- by default pins BLAS/OpenMP threads to 1: numpy spawns threads by core count,
  which collides with RLIMIT_NPROC (can't even start), and multi-threaded BLAS
  timing noise would pollute lasso's timing comparison (reference and candidate
  must be timed under identical conditions);
- NPROC cap raised to 512 (headroom for candidate code that builds thread pools);
- environment variables use the minimal set (isolation.minimal_env): secrets
  (API keys etc.) and unrelated variables never reach the candidate process.

Executes inside ``dlbox`` strong isolation by default (``require_strong=True``).
"""
import os
import tempfile

from ...isolation import IsolationError, candidate_hidden_paths, minimal_env, run_command

# Single-threaded BLAS: fair timing + no collision with the process limit
# (-I only ignores PYTHON*, these variables still apply)
PINNED_ENV = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
              "MKL_NUM_THREADS": "1", "NUMEXPR_NUM_THREADS": "1"}


def run_program(files, entry, timeout, mem_mb=1024, argv=None, pin_threads=True,
                nproc=512, allow_gpu=False):
    """Run the entry script inside a restricted subprocess.

    files: {relative filename: source}, all written into one temp dir (also the cwd);
    entry: the file to run as __main__;
    pin_threads: pin BLAS/OpenMP thread counts to 1 (see PINNED_ENV; lasso timing
    depends on it);
    nproc: process-count limit (CUDA init needs a high limit; the kernels domain
    passes 4096);
    returns (out, err, returncode, timed_out).
    """
    argv = argv or []
    env = minimal_env()   # default inheritance would hand DREAMLOOP_API_KEY and other secrets to candidate code
    if pin_threads:
        env.update(PINNED_ENV)
    cmd = ["python3", "-I", entry, *argv]
    with tempfile.TemporaryDirectory() as td:
        for name, src in files.items():
            path = os.path.join(td, name)
            os.makedirs(os.path.dirname(path) or td, exist_ok=True)
            if isinstance(src, (bytes, bytearray)):   # binary files (e.g. staged npz)
                with open(path, "wb") as f:
                    f.write(src)
            else:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(src)
        try:
            out, err, rc, timed_out = run_command(
                cmd, cwd=td, timeout=timeout, mem_mb=mem_mb, nproc=nproc,
                env=env, mask_home=True, require_strong=True,
                hidden_paths=candidate_hidden_paths(td), allow_gpu=allow_gpu)
        except IsolationError as exc:
            return "", str(exc), 125, False
    return out or "", err or "", rc, timed_out
