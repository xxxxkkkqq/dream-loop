"""Shared process and workspace isolation primitives.

The core engine remains usable without a Workbench, but every untrusted code
path goes through this module.  ``dlbox`` is the strong backend: it creates
user, mount, PID, IPC, UTS and network namespaces and exposes only the chosen
working directory as writable.  The rlimit subprocess fallback is deliberately
opt-in for real runs; mock tests may use it explicitly.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import resource
import signal
import re
import shutil
import subprocess
import time
import sys
from typing import Iterable, Mapping

from .contracts import MountSpec as ContractMountSpec


_SECRET_NAMES = frozenset({
    "DREAMLOOP_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "DATABASE_URL", "WORKBENCH_ADMIN_TOKEN", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
})
_ENV_ALLOW = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TERM",
    "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES", "XDG_CACHE_HOME",
)


class IsolationError(RuntimeError):
    """The requested security boundary cannot be provided."""


@dataclass(frozen=True)
class SessionSpec:
    session_id: str
    role: str
    root: str
    mounts: tuple[MountSpec, ...]
    network: str = "off"
    evaluator_hidden: bool = True


@dataclass(frozen=True)
class SessionLayout:
    run_id: str
    runtime_root: str
    sessions: dict[str, SessionSpec]
    manifest_path: str


def minimal_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an allowlisted environment and reject accidental secret injection."""
    env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ}
    for key, value in (extra or {}).items():
        if key in _SECRET_NAMES or key.endswith("_API_KEY") or "TOKEN" in key:
            raise IsolationError(f"secret-like environment variable is not allowed: {key}")
        if "=" in key or "\x00" in key or "\x00" in str(value):
            raise IsolationError(f"invalid environment variable: {key}")
        env[str(key)] = str(value)
    return env


def _dlbox_path() -> str | None:
    if os.environ.get("DREAMLOOP_SANDBOX") == "process":
        return None
    explicit = os.environ.get("DREAMLOOP_DLBOX")
    if explicit:
        return explicit if os.path.exists(explicit) else None
    root = Path(__file__).resolve().parent.parent
    candidates = (
        root / "sandbox" / "dlbox" / "target" / "release" / "dlbox",
        root / "sandbox" / "dlbox" / "target" / "debug" / "dlbox",
        root / "sandbox" / "dlbox-bin",
    )
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("dlbox")


def strong_backend_available() -> bool:
    return _dlbox_path() is not None


def candidate_hidden_paths(cwd: str | os.PathLike[str]) -> tuple[str, ...]:
    """Hide repository evaluator fixtures and history from untrusted children."""
    root = Path(__file__).resolve().parents[1]
    working = Path(cwd).resolve()
    sensitive = (root / ".git", root / "tests", root / "data",
                 root / "dreamloop" / "verifiers", root / "dreamloop" / "tasks")
    hidden = []
    for path in sensitive:
        resolved = path.resolve()
        if not resolved.exists():
            continue
        if working == resolved or resolved in working.parents:
            continue
        hidden.append(str(resolved))
    return tuple(hidden)


def _python_readonly_mounts(cwd: Path) -> tuple[tuple[str, str], ...]:
    """Expose the active Python environment at a pre-created workspace path."""
    prefix = Path(sys.prefix).resolve()
    if prefix.exists() and (prefix / "bin" / "python3").exists():
        target = cwd / ".dreamloop-python"
        target.mkdir(mode=0o755, exist_ok=True)
        return ((str(prefix), str(target)),)
    return ()


def _toolchain_readonly_mounts(cwd: Path, commands: Iterable[str]) -> tuple[tuple[str, str], ...]:
    mounts = []
    seen = set()
    home = Path.home().resolve()
    elan_root = home / ".elan"
    for command in commands:
        path = Path(command).resolve()
        if path.exists() and str(path).startswith(str(elan_root) + os.sep):
            pair = (str(elan_root), str(cwd / ".dreamloop-toolchain"))
            if pair not in seen:
                (cwd / ".dreamloop-toolchain").mkdir(mode=0o755, exist_ok=True)
                mounts.append(pair)
                seen.add(pair)
        if path.name in {"coqc", "rocq", "coqtop"}:
            # Debian/Ubuntu Coq/Rocq packages load OCaml plugins via ocamlfind,
            # which reads /etc/ocamlfind.conf(.d) at startup.
            for conf in ("/etc/ocamlfind.conf", "/etc/ocamlfind.conf.d"):
                if os.path.exists(conf) and (conf, conf) not in seen:
                    mounts.append((conf, conf))
                    seen.add((conf, conf))
    return tuple(mounts)


def sandbox_prefix(cwd: str | os.PathLike[str], cpu: float | int,
                   mem_mb: int | None, nproc: int = 512,
                   *, mask_home: bool = True,
                   readonly_mounts: tuple[tuple[str, str], ...] = (),
                   hidden_paths: tuple[str, ...] = (),
                   allow_gpu: bool = False) -> list[str] | None:
    exe = _dlbox_path()
    if not exe:
        return None
    argv = [exe, "run", "--isolation-version", "2", "--cwd", os.fspath(cwd), "--cpu", str(max(1, int(cpu))),
            "--mem-mb", "none" if mem_mb is None else str(int(mem_mb)),
            "--nproc", str(int(nproc))]
    if mask_home:
        argv.append("--mask-home")
    if allow_gpu:
        if os.environ.get("DREAMLOOP_CPU_ONLY") == "1":
            raise IsolationError("GPU execution is disabled by DREAMLOOP_CPU_ONLY")
        argv.append("--allow-gpu")
    for source, target in readonly_mounts:
        argv.extend(["--ro-bind", f"{source}={target}"])
    for path in hidden_paths:
        resolved = str(Path(path).resolve())
        if not resolved.startswith("/") or resolved == "/":
            raise IsolationError("hidden path must be an absolute non-root path")
        argv.extend(["--hide", resolved])
    return argv


def sandbox_argv(prefix: list[str] | None, cmd: list[str], env: Mapping[str, str]) -> list[str]:
    if prefix is None:
        return list(cmd)
    return [*prefix, *[f"--env={k}={v}" for k, v in sorted(env.items())], "--", *cmd]


def _prepare(cmd: list[str], *, cwd: Path, timeout: float, mem_mb: int | None,
             nproc: int, env: Mapping[str, str] | None, mask_home: bool,
             require_strong: bool, readonly_commands: Iterable[str],
             extra_readonly_mounts: Iterable[tuple[str, str]] = (),
             hidden_paths: Iterable[str] = (),
             stdout=None, stderr=None, input_text: str | None = None,
             force_strong: bool = False, allow_gpu: bool = False):
    safe_env = minimal_env(env)
    mounts = (_python_readonly_mounts(cwd) if mask_home else ())
    toolchain_mounts = _toolchain_readonly_mounts(cwd, readonly_commands)
    mounts += toolchain_mounts
    mounts += tuple(extra_readonly_mounts)
    if mounts and mask_home:
        safe_env["PATH"] = f"{cwd / '.dreamloop-python' / 'bin'}:/usr/bin:/bin"
    if any(dst == str(cwd / ".dreamloop-toolchain") for _, dst in toolchain_mounts):
        safe_env["ELAN_HOME"] = str(cwd / ".dreamloop-toolchain")
    prefix = sandbox_prefix(cwd, timeout, mem_mb, nproc, mask_home=mask_home,
                            readonly_mounts=mounts, hidden_paths=tuple(hidden_paths),
                            allow_gpu=allow_gpu)
    command = list(cmd)
    host_elan = Path.home().resolve() / ".elan"
    guest_elan = cwd / ".dreamloop-toolchain"
    host_python = Path(sys.prefix).resolve()
    guest_python = cwd / ".dreamloop-python"
    remapped = []
    for arg in command:
        path = Path(arg) if os.path.isabs(arg) else None
        if path is not None and (path == host_elan or host_elan in path.parents):
            remapped.append(str(guest_elan / path.relative_to(host_elan)))
        elif path is not None and (path == host_python or host_python in path.parents):
            remapped.append(str(guest_python / path.relative_to(host_python)))
        else:
            remapped.append(arg)
    # The guest paths exist as mounts only when dlbox is actually used. A
    # deliberately enabled process fallback must use the original executables.
    if prefix is not None:
        command = remapped
    weak_allowed = (os.environ.get("DREAMLOOP_ALLOW_WEAK_SANDBOX") == "1"
                    or os.environ.get("DREAMLOOP_MOCK") == "1")
    if prefix is None and require_strong and (force_strong or not weak_allowed):
        raise IsolationError(
            "strong sandbox unavailable; build sandbox/dlbox or explicitly set "
            "DREAMLOOP_ALLOW_WEAK_SANDBOX=1 for a development-only fallback")
    final_cmd = sandbox_argv(prefix, command, safe_env)
    extra = {} if prefix else {"preexec_fn": lambda: _limit(timeout, mem_mb, nproc)}
    process = subprocess.Popen(
        final_cmd, stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=stderr if stderr is not None else subprocess.PIPE,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        text=True, cwd=os.fspath(cwd), env=safe_env, start_new_session=True, **extra)
    return process


def spawn_command(cmd: list[str], *, cwd: str | os.PathLike[str], timeout: float,
                  mem_mb: int | None = 1024, nproc: int = 512,
                  env: Mapping[str, str] | None = None, mask_home: bool = True,
                  require_strong: bool = True,
                  readonly_commands: Iterable[str] = (),
                  extra_readonly_mounts: Iterable[tuple[str, str]] = (),
                  hidden_paths: Iterable[str] = (), stdout=None,
                  stderr=None, interactive: bool = False,
                  force_strong: bool = False) -> subprocess.Popen:
    """Start a supervised process using the same policy as evaluator execution."""
    return _prepare(list(cmd), cwd=Path(cwd).resolve(), timeout=timeout, mem_mb=mem_mb,
                    nproc=nproc, env=env, mask_home=mask_home,
                    require_strong=require_strong, readonly_commands=readonly_commands,
                    extra_readonly_mounts=extra_readonly_mounts,
                    hidden_paths=hidden_paths, stdout=stdout, stderr=stderr,
                    input_text="" if interactive else None, force_strong=force_strong)


def _limit(cpu_seconds: float, mem_mb: int | None, nproc: int = 64) -> None:
    cpu = max(1, int(cpu_seconds))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    if mem_mb is not None:
        memory = max(1, int(mem_mb)) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_NPROC, (max(1, int(nproc)), max(1, int(nproc))))


def kill_process_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()


def run_command(cmd: list[str], *, cwd: str | os.PathLike[str],
                timeout: float, mem_mb: int | None = 1024, nproc: int = 512,
                env: Mapping[str, str] | None = None,
                mask_home: bool = True, require_strong: bool = True,
                readonly_commands: Iterable[str] = (),
                hidden_paths: Iterable[str] = (),
                input_text: str | None = None,
                allow_gpu: bool = False) -> tuple[str, str, int, bool]:
    """Run a command with a private process group and the strongest backend available."""
    process = _prepare(list(cmd), cwd=Path(cwd).resolve(), timeout=timeout, mem_mb=mem_mb,
                       nproc=nproc, env=env, mask_home=mask_home,
                       require_strong=require_strong, readonly_commands=readonly_commands,
                       hidden_paths=hidden_paths, input_text=input_text, allow_gpu=allow_gpu)
    try:
        out, err = process.communicate(input=input_text, timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        kill_process_group(process)
        out, err = process.communicate()
        timed_out = True
    return out or "", err or "", process.returncode, timed_out


def _safe_child(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"invalid session name: {name!r}")
    child = root / name
    child.mkdir(mode=0o700)
    return child


def create_session_layout(runtime_root: str | os.PathLike[str], run_id: str) -> SessionLayout:
    """Create an A/B/C layout with an auditable capability manifest.

    The evaluator directory is deliberately absent from B/C mount lists.  The
    manifest is metadata for the future Workbench supervisor; actual command
    execution still uses ``dlbox --cwd`` so a candidate only receives its own
    workspace as writable storage.
    """
    if not run_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("run_id contains unsafe characters")
    root = Path(runtime_root).resolve() / "runs" / run_id
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    a = _safe_child(root, "session_a")
    b = _safe_child(root, "session_b")
    c = _safe_child(root, "session_c")
    evaluator = _safe_child(root, "evaluator")
    blobs = _safe_child(root, "blobs")

    def mount(name: str, path: Path, guest: str, ro: bool, purpose: str) -> ContractMountSpec:
        return ContractMountSpec(name, str(path), guest, "ro" if ro else "rw", purpose)

    sessions = {
        "A": SessionSpec("A", "bootstrap", str(a), (
            mount("session-a", a, "/workspace", False, "task and evaluator generation"),
        )),
        "B": SessionSpec("B", "baseline", str(b), (
            mount("session-b", b, "/workspace", False, "baseline generation"),
        )),
        "C": SessionSpec("C", "exploration", str(c), (
            mount("session-c", c, "/workspace", False, "candidate artifact generation"),
        )),
    }
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "created_at": time.time(),
        "runtime_root": str(root),
        "private_paths": {"evaluator": str(evaluator), "blobs": str(blobs)},
        "sessions": {key: asdict(value) for key, value in sessions.items()},
        "denied": {
            "session_a": ["user_project", "database", "other_sessions"],
            "session_b": ["evaluator", "fixtures", "session_a_logs", "database"],
            "session_c": ["evaluator", "fixtures", "database", "other_worktrees", "policy.py"],
        },
    }
    manifest_path = root / "session-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return SessionLayout(run_id, str(root), sessions, str(manifest_path))
