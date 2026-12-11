"""Linux lifetime guardian for the *existing* Workbench server.

No API or store is assembled here. A subreaper is needed because sandboxed run
processes deliberately call setsid(), escaping the desktop's process group.
Run with python3 -I -B -u so a writable workspace cannot shadow Python modules.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import signal
import sys
import time

SERVER_GRACE = 25.0  # server's shared checkpoint/termination deadline is 20s
ORPHAN_GRACE = 2.0


def descendant_pids(root: int) -> set[int]:
    """Include children forked by request threads, not just the main thread."""
    found: set[int] = set()
    pending = [root]
    while pending:
        parent = pending.pop()
        try:
            tasks = list(Path(f"/proc/{parent}/task").iterdir())
        except (FileNotFoundError, PermissionError):
            continue
        for task in tasks:
            try:
                children = (task / "children").read_text().split()
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            for value in children:
                pid = int(value)
                if pid != root and pid not in found:
                    found.add(pid)
                    pending.append(pid)
    return found


def signal_descendants(root: int, sig: int) -> None:
    # These PIDs are descendants of this dedicated subreaper, never a saved
    # PID/PGID from a previous app invocation or another workspace.
    for pid in descendant_pids(root):
        try:
            os.kill(pid, signal.SIGCONT)
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def reap_children(worker: int) -> int | None:
    result = None
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return result
        if pid == 0:
            return result
        if pid == worker:
            result = os.waitstatus_to_exitcode(status)


def guard(server_main, arguments: list[str]) -> int:
    """Invoke server_main unchanged, then reap even detached/crashed workers."""
    if not sys.platform.startswith("linux"):
        raise RuntimeError("the desktop backend guardian currently requires Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "enable desktop child subreaper")
    parent = os.getppid()
    stopping_at = None

    def stop(_sig, _frame):
        nonlocal stopping_at
        if stopping_at is None:
            stopping_at = time.monotonic()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Also cover a parent that died before the Python handlers were installed.
    if parent == 1:
        return 1
    worker = os.fork()
    if worker == 0:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        # PDEATHSIG is not inherited across fork.
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != os.getpgrp():
            os._exit(1)
        result = 1
        try:
            result = server_main(arguments) or 0
        except SystemExit as exc:
            result = exc.code if isinstance(exc.code, int) else 1
        except BaseException:
            import traceback
            traceback.print_exc()
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(result)

    result = None
    forwarded = False
    while result is None:
        result = reap_children(worker)
        if result is not None:
            break
        if os.getppid() != parent:
            stop(signal.SIGTERM, None)
        if stopping_at is not None:
            if not forwarded:
                try:
                    os.kill(worker, signal.SIGTERM)
                    os.kill(worker, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                forwarded = True
            if time.monotonic() - stopping_at >= SERVER_GRACE:
                break
        time.sleep(0.05)

    # Tell the bridge immediately: a living guardian is not a ready HTTP server.
    print("DREAMLOOP_BACKEND_EXITED " + json.dumps({"code": result}), flush=True)
    signal_descendants(os.getpid(), signal.SIGTERM)
    deadline = time.monotonic() + ORPHAN_GRACE
    while descendant_pids(os.getpid()) and time.monotonic() < deadline:
        status = reap_children(worker)
        if status is not None:
            result = status
        time.sleep(0.025)
    # Sandbox runners may have independent sessions/PID namespaces. Killing only
    # the original process group would leave them behind after a server crash.
    for _ in range(20):
        signal_descendants(os.getpid(), signal.SIGKILL)
        status = reap_children(worker)
        if status is not None:
            result = status
        if not descendant_pids(os.getpid()):
            break
        time.sleep(0.025)
    return result if result is not None and result >= 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    bundle = args.bundle_root.resolve(strict=True)
    if not (bundle / "dreamloop/workbench/server.py").is_file():
        parser.error("bundled dreamloop.workbench.server is missing")
    if args.port != 0 and not 1024 <= args.port <= 65535:
        parser.error("port must be 0 (automatic) or 1024..65535")
    if len(os.environ.get("WORKBENCH_ADMIN_TOKEN", "")) < 32:
        parser.error("desktop backend requires an in-memory WORKBENCH_ADMIN_TOKEN")
    # -I ignores PYTHONPATH and cwd; insert only the host-selected bundled code.
    sys.path.insert(0, str(bundle))
    from dreamloop.workbench.server import main as server_main
    return guard(server_main, [
        "--config", str(args.config.resolve(strict=True)),
        "--repo-root", str(bundle),
        "--runtime-root", str(args.runtime_root.resolve(strict=True)),
        "--host", "127.0.0.1", "--port", str(args.port),
    ])


if __name__ == "__main__":
    raise SystemExit(main())
