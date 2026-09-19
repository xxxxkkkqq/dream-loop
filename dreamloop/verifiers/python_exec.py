"""Execute model-generated Python code in a restricted subprocess and run unit tests.

Sandbox limits (Linux): isolated interpreter (-I), CPU-time cap, address-space cap,
private temp dir, private process group (timeout kills grandchildren too). Note
this is not strong isolation; run untrusted third-party code inside a container.
"""
import os, re, signal, subprocess, tempfile

_ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM",
              "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES", "XDG_CACHE_HOME")


def minimal_env():
    """Minimal environment set: inheriting by default would pass secrets like
    DREAMLOOP_API_KEY to candidate code. CUDA-related variables
    (LD_LIBRARY_PATH / CUDA_VISIBLE_DEVICES) are kept — the kernels domain needs them."""
    return {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}


def dlbox_prefix(cwd, cpu, mem_mb, nproc=512):
    """Returns the dlbox sandbox prefix argv (the hand-rolled rootless namespace
    sandbox under sandbox/) when available, else None (falling back to a bare
    subprocess). paper.sandbox=process in the config force-disables it."""
    import shutil
    if os.environ.get("DREAMLOOP_SANDBOX") == "process":
        return None
    exe = os.environ.get("DREAMLOOP_DLBOX")
    if not exe:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        exe = os.path.join(root, "sandbox", "dlbox-bin")
        if not os.path.exists(exe):
            exe = shutil.which("dlbox")
            if not exe:
                return None
    return [exe, "run", "--cwd", cwd, "--cpu", str(max(1, int(cpu))),
            "--mem-mb", "none" if mem_mb is None else str(int(mem_mb)),
            "--nproc", str(int(nproc))]


def sandbox_argv(prefix, cmd, env):
    """Assemble the final command line: under dlbox, env goes in via the --env
    whitelist (the in-process environ shrinks to the whitelist)."""
    if prefix is None:
        return cmd
    return [*prefix, *[f"--env={k}={v}" for k, v in env.items()], "--", *cmd]


def _limit(cpu_seconds, mem_mb):
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_AS, (mem_mb * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))


def _kill_group(p):
    """Kill the whole process group: grandchildren from setpgrp would otherwise
    escape and keep burning quota."""
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        p.kill()


def run(code: str, task, timeout: int = 15):
    """Returns (verdict, log). verdict ∈ {pass, fail, error}"""
    entry = task.meta.get("entry_point")
    test_src = task.meta.get("test", "")

    program = code
    if entry and re.search(rf"\bdef\s+{re.escape(entry)}\b", code) is None:
        # the model only gave a function body -> prepend the task's signature
        program = task.prompt.rstrip() + "\n" + code
    if test_src:
        program += "\n\n" + test_src
        if entry:
            program += f"\n\ncheck({entry})\n"

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "solution.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(program)
        prefix = dlbox_prefix(td, timeout, 1024)
        env = minimal_env()
        cmd = sandbox_argv(prefix, ["python3", "-I", path], env)
        extra = {} if prefix else {"preexec_fn": lambda: _limit(timeout, 1024)}
        p = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=td, env=env, start_new_session=True, **extra)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            out, err = p.communicate()
            return "fail", f"timeout after {timeout}s"

    if p.returncode == 0:
        return "pass", "all tests passed"
    out_all = (err or "") + (out or "")
    tail = "\n".join(out_all.strip().splitlines()[-8:])
    if p.returncode < 0:
        # negative return code = killed by a signal: SIGXCPU/SIGKILL usually mean the
        # CPU/memory limits tripped — classify as fail, not error
        return "fail", f"killed by signal {-p.returncode} (CPU/memory limit or crash)\n{tail}".strip()
    if any(k in tail for k in ("AssertionError", "assert")):
        return "fail", tail
    return "error", tail
