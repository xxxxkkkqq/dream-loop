"""Self-check for the graded scorer (no pytest): python3 tests/test_graded.py
Covers: all-pass / partial / syntax error / crash suffix / infinite-loop quota /
no-entry fallback.
"""
import os, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.verifiers.python_exec_graded import run_graded


class FakeTask:
    domain = "code"
    meta = {"entry_point": "f",
            "test": "def check(candidate):\n"
                    "    assert f(1) == 2\n"
                    "    assert f(2) == 4\n"
                    "    assert f(3) == 6\n"}
    prompt = "def f(x):\n"


def main():
    t = FakeTask()

    # all pass
    score, verdict, log = run_graded("def f(x):\n    return 2 * x\n", t, timeout=10)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    # only 2/3 pass
    score, verdict, log = run_graded("def f(x):\n    return 2 * x + (1 if x == 2 else 0)\n", t, timeout=10)
    assert abs(score - 2 / 3) < 1e-9 and verdict == "fail" and "assert" in log, (score, verdict, log)

    # syntax error: all fail
    score, verdict, log = run_graded("def f(x)\n    return 2x\n", t, timeout=10)
    assert score == 0.0 and verdict == "fail" and log, (score, verdict, log)

    # crash (segfault): asserts after the crash point count as failed, no hang
    bomb = ("import ctypes\n"
            "def f(x):\n"
            "    if x == 2:\n"
            "        ctypes.string_at(0)\n"  # null dereference -> SIGSEGV
            "    return 2 * x\n")
    t0 = time.time()
    score, verdict, log = run_graded(bomb, t, timeout=10)
    # f(1) would pass anyway; f(2) segfaults the process; f(3) never ran -> failed
    assert abs(score - 1 / 3) < 1e-9 and verdict == "fail" and log \
        and time.time() - t0 < 30, (score, verdict, log, time.time() - t0)

    # infinite loop: the in-process per-assert alarm is the backstop, total time bounded
    hang = ("import time\n"
            "def f(x):\n"
            "    if x == 2:\n"
            "        time.sleep(60)\n"
            "    return 2 * x\n")
    t0 = time.time()
    score, verdict, log = run_graded(hang, t, timeout=6)
    dt = time.time() - t0
    # f(1) passes, f(2) hits the alarm and logs the timeout, f(3) still passes
    assert abs(score - 2 / 3) < 1e-9 and verdict == "fail" and "timeout" in log \
        and dt < 25, (score, verdict, log, dt)

    # no entry_point -> binary fallback
    t2 = type("T2", (), {"domain": "code", "meta": {"test": "assert 1 == 1\n"}, "prompt": ""})()
    score, verdict, log = run_graded("print('ok')\n", t2, timeout=10)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    print(f"graded self-test OK ({time.time():.0f})")


if __name__ == "__main__":
    main()
