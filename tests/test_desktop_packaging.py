"""Offline desktop acceptance: resource staging, CLI help, IPC policy and guardian.

No test binds an HTTP socket or starts the Workbench service. Rust lifecycle
fixtures likewise use inert Python helpers, not the real HTTP server.
Run: python3 -B tests/test_desktop_packaging.py
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
TAURI = ROOT / "src-tauri"
LAUNCHER = TAURI / "python/desktop_backend.py"
CONFIG = json.loads((TAURI / "tauri.conf.json").read_text())


def stage_resources(destination: Path) -> None:
    """Mirror Tauri's resource-map directory and glob semantics, offline."""
    import glob
    for source, target in CONFIG["bundle"]["resources"].items():
        matches = sorted(glob.glob(str(TAURI / source)))
        if not matches:
            raise AssertionError(f"missing bundle resource: {source}")
        for match in matches:
            path = Path(match)
            output = destination / target
            if path.is_dir():
                shutil.copytree(path, output, dirs_exist_ok=True)
            elif "*" in source:
                output.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, output / path.name)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, output)


class DesktopPackagingTests(unittest.TestCase):
    def test_every_python_module_is_packaged_without_caches_or_private_data(self):
        with tempfile.TemporaryDirectory() as temp:
            resources = Path(temp)
            stage_resources(resources)
            backend = resources / "backend"
            expected = {path.relative_to(ROOT) for path in (ROOT / "dreamloop").rglob("*.py")}
            actual = {path.relative_to(backend) for path in (backend / "dreamloop").rglob("*.py")}
            self.assertEqual(expected, actual)
            self.assertTrue((backend / "desktop_backend.py").is_file())
            self.assertTrue((backend / "config.yaml").is_file())
            for forbidden in ["data", ".git", "tests", ".env"]:
                self.assertFalse((backend / forbidden).exists())
            self.assertFalse(list(backend.rglob("*.pyc")))
            self.assertFalse(list(backend.rglob("__pycache__")))

    def test_real_bundled_cli_help_runs_from_unrelated_cwd_and_readonly_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            scratch = Path(temp)
            resources = scratch / "resources"
            stage_resources(resources)
            backend = resources / "backend"
            cwd = scratch / "writable-data"
            cwd.mkdir()
            # A planted cwd module must not shadow either stdlib or bundled code.
            (cwd / "dreamloop.py").write_text("raise RuntimeError('cwd shadow executed')\n")
            (cwd / "json.py").write_text("raise RuntimeError('cwd json shadow executed')\n")
            before = {path.relative_to(resources) for path in resources.rglob("*")}
            for path in resources.rglob("*"):
                path.chmod(0o555 if path.is_dir() else 0o444)
            try:
                code = "import sys; sys.path.insert(0, sys.argv[1]); from dreamloop.workbench.server import main; main(['--help'])"
                result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(backend)],
                                        cwd=cwd, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                for flag in ["--config", "--repo-root", "--runtime-root", "--host", "--port"]:
                    self.assertIn(flag, result.stdout)
                wrapper = subprocess.run([sys.executable, "-I", "-B", str(backend / "desktop_backend.py"), "--help"],
                                         cwd=cwd, capture_output=True, text=True, timeout=15)
                self.assertEqual(wrapper.returncode, 0, wrapper.stderr)
                self.assertEqual(before, {path.relative_to(resources) for path in resources.rglob("*")})
                self.assertFalse((backend / "data").exists())
                self.assertFalse((cwd / "data").exists())
            finally:
                for path in resources.rglob("*"):
                    path.chmod(0o755 if path.is_dir() else 0o644)

    def test_only_local_main_window_has_fixed_backend_commands(self):
        capability = json.loads((TAURI / "capabilities/desktop-backend.json").read_text())
        self.assertTrue(capability["local"])
        self.assertNotIn("remote", capability)
        self.assertEqual(capability["windows"], ["main"])
        self.assertEqual(set(capability["permissions"]), {
            "allow-start-backend", "allow-stop-backend", "allow-backend-status"})
        self.assertFalse(CONFIG["app"]["withGlobalTauri"])
        csp = CONFIG["app"]["security"]["csp"]
        directives = {item.strip().split()[0]: item.strip().split()[1:] for item in csp.split(";")}
        self.assertIn("'unsafe-inline'", directives["style-src"])
        self.assertNotIn("'unsafe-inline'", directives["script-src"])
        self.assertNotIn("'unsafe-eval'", directives["script-src"])
        self.assertIn("ipc:", directives["connect-src"])
        self.assertIn("http://127.0.0.1:*", directives["connect-src"])
        self.assertNotIn("*", directives["connect-src"])

    def test_guardian_rejects_missing_auth_without_importing_backend(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "dreamloop/workbench").mkdir(parents=True)
            (root / "dreamloop/workbench/server.py").write_text("raise RuntimeError('must not import')\n")
            (root / "config.yaml").touch()
            environment = dict(os.environ)
            environment.pop("WORKBENCH_ADMIN_TOKEN", None)
            result = subprocess.run([sys.executable, "-I", "-B", str(LAUNCHER), "--bundle-root", temp,
                                     "--config", str(root / "config.yaml"), "--runtime-root", temp],
                                    env=environment, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("in-memory WORKBENCH_ADMIN_TOKEN", result.stderr)
            self.assertNotIn("must not import", result.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux child-subreaper contract")
    def test_guardian_reaps_detached_thread_spawned_orphans_after_server_crash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "fixture.py"
            script.write_text('''import importlib.util, os, signal, sys, threading, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("desktop_guardian", sys.argv[1])
guardian = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guardian)
def inert_server(argv):
    def spawn():
        pid = os.fork()
        if pid == 0:
            os.setsid()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            Path(sys.argv[2]).write_text(str(os.getpid()))
            time.sleep(60)
            os._exit(0)
    thread = threading.Thread(target=spawn)
    thread.start(); thread.join()
    deadline = time.monotonic() + 3
    while not Path(sys.argv[2]).exists() and time.monotonic() < deadline: time.sleep(.01)
    raise RuntimeError("intentional server crash; no HTTP service")
raise SystemExit(guardian.guard(inert_server, []))
''')
            descendant = root / "orphan.pid"
            result = subprocess.run([sys.executable, "-I", "-B", "-u", str(script), str(LAUNCHER), str(descendant)],
                                    capture_output=True, text=True, start_new_session=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(descendant.exists(), result.stderr)
            self.assertIn("DREAMLOOP_BACKEND_EXITED", result.stdout)
            self.assertFalse(Path(f"/proc/{int(descendant.read_text())}").exists(), result.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux child-subreaper contract")
    def test_guardian_waits_for_server_checkpoint_after_parent_disappears(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fixture = root / "fixture.py"
            fixture.write_text('''import importlib.util, signal, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("desktop_guardian", sys.argv[1])
guardian = importlib.util.module_from_spec(spec); spec.loader.exec_module(guardian)
def inert_server(argv):
    done = False
    def stop(sig, frame):
        nonlocal done
        time.sleep(.7)
        Path(sys.argv[2]).write_text("checkpoint saved")
        done = True
    signal.signal(signal.SIGTERM, stop)
    Path(sys.argv[3]).touch()
    while not done: time.sleep(.02)
    return 0
raise SystemExit(guardian.guard(inert_server, []))
''')
            checkpoint, ready = root / "checkpoint", root / "ready"
            # The intermediate process stands in for a crashed Tauri parent.
            code = "import subprocess,sys,time; p=subprocess.Popen(sys.argv[1:], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid,flush=True); time.sleep(60)"
            parent = subprocess.Popen([sys.executable, "-I", "-B", "-u", "-c", code,
                                       sys.executable, "-I", "-B", "-u", str(fixture), str(LAUNCHER), str(checkpoint), str(ready)],
                                      stdout=subprocess.PIPE, text=True)
            guardian_pid = int(parent.stdout.readline())
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue(ready.exists())
                parent.kill(); parent.wait(timeout=5)
                deadline = time.monotonic() + 5
                while not checkpoint.exists() and time.monotonic() < deadline:
                    time.sleep(.025)
                self.assertTrue(checkpoint.exists(), "parent death skipped graceful checkpoint")
                self.assertEqual(checkpoint.read_text(), "checkpoint saved")
            finally:
                if parent.poll() is None:
                    parent.kill(); parent.wait(timeout=5)
                parent.stdout.close()
                # Reap the adopted guardian when the host init is slow, without
                # leaving any live process in a failed test.
                try:
                    os.kill(guardian_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass


def main():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DesktopPackagingTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    main()
