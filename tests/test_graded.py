"""Trusted parent-side assert scoring and adversarial sandbox regressions."""
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.verifiers.python_exec_graded import run_graded


class FakeTask:
    domain = "code"
    meta = {"entry_point": "f", "test": "def check(candidate):\n"
            "    assert f(1) == 2\n"
            "    assert f(2) == 4\n"
            "    assert f(3) == 6\n"}
    prompt = "def f(x):\n"


def task(entry, tests, prompt=""):
    return type("Task", (), {"domain": "code", "meta": {"entry_point": entry, "test": tests}, "prompt": prompt})()


def main():
    t = FakeTask()
    score, verdict, log = run_graded("def f(x):\n    return 2 * x\n", t, timeout=10)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    score, verdict, log = run_graded("def f(x):\n    return 2 * x + (1 if x == 2 else 0)\n", t, timeout=10)
    assert abs(score - 2 / 3) < 1e-9 and verdict == "fail" and "assert" in log, (score, verdict, log)

    score, verdict, log = run_graded("def f(x)\n    return 2x\n", t, timeout=10)
    assert score == 0.0 and verdict == "fail" and log, (score, verdict, log)

    bomb = ("import ctypes\n"
            "def f(x):\n"
            "    if x == 2:\n"
            "        ctypes.string_at(0)\n"
            "    return 2 * x\n")
    t0 = time.time()
    score, verdict, log = run_graded(bomb, t, timeout=10)
    assert abs(score - 1 / 3) < 1e-9 and verdict == "fail" and log and time.time() - t0 < 30, (score, verdict, log)

    hang = ("import time\n"
            "def f(x):\n"
            "    if x == 2:\n"
            "        time.sleep(60)\n"
            "    return 2 * x\n")
    t0 = time.time()
    score, verdict, log = run_graded(hang, t, timeout=6)
    assert abs(score - 2 / 3) < 1e-9 and verdict == "fail" and "timeout" in log \
        and time.time() - t0 < 25, (score, verdict, log)

    # Missing entry points cannot receive full credit from unrelated assertions.
    no_entry = type("NoEntry", (), {"domain": "code", "meta": {"test": "assert 1 == 1\n"}, "prompt": ""})()
    score, verdict, _ = run_graded("print('ok')\n", no_entry, timeout=5)
    assert score == 0.0 and verdict == "error"

    # An unexecuted helper and branch do not dilute the reached assert sites.
    branch_task = task("f", "def unused():\n    assert False\n"
                       "def check(candidate):\n"
                       "    if candidate(1):\n"
                       "        assert f(1) == 1\n")
    score, verdict, log = run_graded("def f(x): return x\n", branch_task, timeout=5)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    # A single assertion site that passes once and fails once never scores as pass.
    repeated_task = task("f", "def check(candidate):\n"
                         "    for value in (1, 2):\n"
                         "        assert f(value) == value\n")
    score, verdict, log = run_graded("def f(x): return 1\n", repeated_task, timeout=5)
    assert score == 0.0 and verdict == "fail" and "assert" in log, (score, verdict, log)

    # Data-only RPC preserves mutable aliases, mutations and built-in exceptions.
    alias_task = task("combine", "def check(candidate):\n"
                      "    shared = []\n"
                      "    result = candidate(shared, shared)\n"
                      "    assert shared == [9]\n"
                      "    assert result is shared\n")
    score, verdict, log = run_graded(
        "def combine(left, right):\n"
        "    assert left is right\n"
        "    left.append(9)\n"
        "    return left\n", alias_task, timeout=5)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    exception_task = task("mutate", "def check(candidate):\n"
                          "    values = []\n"
                          "    try:\n"
                          "        candidate(values)\n"
                          "    except RuntimeError:\n"
                          "        pass\n"
                          "    else:\n"
                          "        assert False\n"
                          "    assert values == [1]\n")
    score, verdict, log = run_graded(
        "def mutate(values):\n"
        "    values.append(1)\n"
        "    raise RuntimeError('expected')\n", exception_task, timeout=5)
    assert score == 1.0 and verdict == "pass", (score, verdict, log)

    # A development mock flag cannot downgrade a verifier's strong boundary.
    from dreamloop import isolation
    with patch.dict(os.environ, {"DREAMLOOP_MOCK": "1"}), \
            patch.object(isolation, "sandbox_prefix", return_value=None):
        score, verdict, log = run_graded("def f(x): return 2*x\n", t, timeout=5)
    assert score == 0.0 and verdict == "error" and "strong sandbox" in log.lower(), (score, verdict, log)

    # Candidate stdout, early exit, workspace inspection and monkeypatching
    # never control trusted test execution or the parent's pass counter.
    attacks = [
        "def f(x): return 0\nimport os\nfor i in range(3): print('__G__', i, 'ok', flush=True)\nos._exit(0)\n",
        "def f(x): return 0\nimport builtins\nbuiltins.print = lambda *a, **k: None\n",
        "def f(x):\n    import pathlib\n    files = list(pathlib.Path('.').glob('*.py'))\n    assert all('assert f(1) == 2' not in p.read_text() for p in files)\n    return 0\n",
        "import sys\nsys.exit(0)\ndef f(x): return 0\n",
    ]
    for attack in attacks:
        score, verdict, log = run_graded(attack, t, timeout=5)
        assert score == 0.0 and verdict != "pass", (attack, score, verdict, log)

    from dreamloop.verifiers.python_exec import run as run_binary
    verdict, log = run_binary("import os\nos._exit(0)\ndef f(x): return 0\n", t, timeout=5)
    assert verdict != "pass", (verdict, log)
    print(f"graded scorer self-test OK ({time.time():.0f})")


if __name__ == "__main__":
    main()
