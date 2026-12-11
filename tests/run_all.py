"""Deterministic runner for the repository's script-style self-tests.

This project intentionally uses executable self-tests instead of pytest test
collection. Run from the repository root with ``python tests/run_all.py``.
The runner invokes each child with the same interpreter as the parent, so a
Conda/venv environment is not accidentally replaced by a /usr/bin pytest shim.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    "test_contracts.py",
    "test_graded.py",
    "test_lean_security.py",
    "test_rocq_security.py",
    "test_library.py",
    "test_replay.py",
    "test_security_regression.py",
    "test_sandbox_hardening.py",
    "test_policy_runtime.py",
    "test_workbench_api.py",
    "test_workbench_edge_cases.py",
    "test_workbench_lifecycle.py",
    "test_workbench_persistence.py",
    "test_workbench_reviews.py",
    "test_desktop_packaging.py",
    "test_autocorr_sensitivity.py",
    "test_paper_tasks.py",
    "test_soak_and_upgrades.py",
    "test_browser_e2e.py",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpu-only", action="store_true", help="forbid GPU execution while still running all CPU-safe suites")
    args = parser.parse_args()
    cpu_only = args.cpu_only or os.environ.get("DREAMLOOP_CPU_ONLY") == "1"
    environment = dict(os.environ)
    if cpu_only:
        environment["DREAMLOOP_CPU_ONLY"] = "1"
        environment["CUDA_VISIBLE_DEVICES"] = ""
    selected = TESTS
    failures = []
    for name in selected:
        path = ROOT / "tests" / name
        print(f"\n=== {name} ===", flush=True)
        result = subprocess.run([sys.executable, "-B", str(path)], cwd=ROOT, env=environment)
        if result.returncode:
            failures.append((name, result.returncode))
    print("\n=== self-test summary ===")
    if failures:
        for name, code in failures:
            print(f"FAIL {name} (exit {code})")
        return 1
    print(f"PASS {len(selected)} self-tests using {sys.executable}" + (" (CPU-only; GPU kernels skipped via DREAMLOOP_CPU_ONLY)" if cpu_only else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
