"""Continuous-scoring code verifier: HumanEval-style tests scored assert by assert.

Equation 1 of Dream-RSI needs a continuous score s_v (higher is better); binary
pass/fail would collapse max-score and all deltas. This splits the top-level
asserts of check(candidate) apart, scores each assert independently, and
score = passed / total.

Execution strategy (single subprocess, batch-driven): all asserts run in order
inside ONE subprocess, each with an in-process SIGALRM quota (default timeout//n,
total bounded), printing one result line each; if the process is killed by the
CPU/memory limits or crashes, the remaining asserts count as failed (same-process
state is no longer trustworthy). Compared with spawning a subprocess per assert,
the common path is an order of magnitude faster with bounded total time.
Falls back to python_exec.run's binary verdict when it can't split (no check /
no top-level asserts / no entry_point).

Execution setup matches python_exec.py: python3 -I + rlimits + private temp dir +
private process group; also not strong isolation.
"""
import ast, os, re, subprocess, tempfile

from .python_exec import _kill_group, _limit, dlbox_prefix, minimal_env, sandbox_argv, run as run_binary


def _split_check(test_src):
    """Returns (setup_lines, assert_lines); ([], []) when check is missing or parsing fails."""
    try:
        tree = ast.parse(test_src)
    except SyntaxError:
        return [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "check":
            setup, asserts = [], []
            for stmt in node.body:
                seg = ast.get_source_segment(test_src, stmt)
                if seg is None:
                    return [], []
                (asserts if isinstance(stmt, ast.Assert) else setup).append(seg)
            return setup, asserts
    return [], []


def _driver_src(program, setup, asserts, per_assert_timeout, entry):
    """Generate the batch driver: independent alarm per assert, one result line each,
    first failure written to disk."""
    L = [program, "",
         "import os as _os, signal as _sg, traceback as _tb",
         f"_PER = {int(per_assert_timeout)}",
         "_first_fail = []",
         "def _run_one(_fn):",
         "    def _h(*_a): raise TimeoutError('__assert_timeout__')",
         "    _old = _sg.signal(_sg.SIGALRM, _h)",
         "    _sg.alarm(_PER)",
         "    try:",
         "        _fn()",
         "        return None",
         "    except BaseException as _e:",
         "        if isinstance(_e, TimeoutError) and '__assert_timeout__' in str(_e):",
         "            return f'assert timeout (>{_PER}s)'",
         "        return _tb.format_exc(limit=3)",
         "    finally:",
         "        _sg.alarm(0)",
         "        _sg.signal(_sg.SIGALRM, _old)",
         "def check(candidate):"]
    for s in setup:
        L += ["    " + ln for ln in s.splitlines()]
    for i, a in enumerate(asserts):
        L.append(f"    def _a{i}():")
        L += ["        " + ln for ln in a.splitlines()]
        L += [f"    _e = _run_one(_a{i})",
              f"    print('__G__ {i}', 'ok' if _e is None else 'fail', flush=True)",
              "    if _e is not None and not _first_fail:",
              "        _first_fail.append(_e)",
              "        with open('_first_fail.txt', 'w') as _f:",
              "            _f.write(_e)"]
    L.append(f"check({entry})")                       # module-level call: actually runs the tests
    L.append("print('__G__ done', flush=True)")
    return "\n".join(L) + "\n"


def _parse_results(out):
    results = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "__G__" and parts[2] in ("ok", "fail") \
                and parts[1].isdigit():
            results[int(parts[1])] = parts[2]
    return results


def run_graded(code, task, timeout: int = 15):
    """Returns (score, verdict, log). score ∈ [0,1], verdict ∈ {pass, fail, error}."""
    entry = task.meta.get("entry_point")
    test_src = task.meta.get("test", "")
    if not test_src or not entry:
        verdict, log = run_binary(code, task, timeout=timeout)
        return (1.0 if verdict == "pass" else 0.0), verdict, log

    program = code
    if re.search(rf"\bdef\s+{re.escape(entry)}\b", code) is None:
        program = task.prompt.rstrip() + "\n" + code

    setup, asserts = _split_check(test_src)
    if not asserts:
        verdict, log = run_binary(code, task, timeout=timeout)
        return (1.0 if verdict == "pass" else 0.0), verdict, log

    n = len(asserts)
    per = max(1, timeout // n)  # in-process per-assert quota keeps total time bounded
    src = _driver_src(program, setup, asserts, per, entry)

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "graded.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
        prefix = dlbox_prefix(td, timeout, 1024)
        env = minimal_env()
        cmd = sandbox_argv(prefix, ["python3", "-I", path], env)
        extra = {} if prefix else {"preexec_fn": lambda: _limit(timeout, 1024)}
        p = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=td, env=env, start_new_session=True, **extra)
        try:
            out, err = p.communicate(timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            out, err = p.communicate()
        first_fail = ""
        ff_path = os.path.join(td, "_first_fail.txt")
        if os.path.exists(ff_path):
            with open(ff_path, encoding="utf-8") as f:
                first_fail = f.read().strip()

    seen = _parse_results(out)
    for i in range(n):
        if i not in seen:
            # process died before this assert (rc<0 or timeout): same-process state is
            # no longer trustworthy, count as failed
            seen[i] = "fail"
    ok_count = sum(1 for v in seen.values() if v == "ok")
    score = ok_count / n
    if ok_count == n and p.returncode == 0:
        return score, "pass", "all asserts passed"
    log = first_fail or "\n".join((err or "").strip().splitlines()[-6:]) \
        or f"process died rc={p.returncode} before completing asserts"
    return score, "fail", log
