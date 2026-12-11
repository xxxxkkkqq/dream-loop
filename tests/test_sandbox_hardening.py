"""CPU-only actual sandbox denial tests; no GPU drivers or models are loaded."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dreamloop.isolation import run_command, strong_backend_available


@unittest.skipUnless(strong_backend_available(), "requires strong CPU sandbox")
class SandboxHardening(unittest.TestCase):
    def test_capabilities_mounts_host_paths_network_and_devices(self):
        with tempfile.TemporaryDirectory(prefix="dreamloop-host-secret-") as host:
            marker = Path(host) / "private"
            marker.write_text("not-for-candidate")
            with tempfile.TemporaryDirectory(prefix="dreamloop-sandbox-test-") as workspace:
                script = r'''
import ctypes, errno, json, os, socket, subprocess
libc = ctypes.CDLL(None, use_errno=True)
status = open('/proc/self/status').read()
assert 'CapEff:\t0000000000000000' in status
assert 'CapPrm:\t0000000000000000' in status
assert 'CapBnd:\t0000000000000000' in status
assert 'NoNewPrivs:\t1' in status
assert not os.path.exists(HOST_MARKER)
assert not os.path.exists('/home/' + HOST_USER)
assert not any(name.startswith('nvidia') or name == 'dri' for name in os.listdir('/dev'))
for call in (lambda: libc.umount2(b'/tmp', 2), lambda: libc.unshare(0x10000000), lambda: libc.mount(None, b'/tmp', None, 32, None)):
    assert call() == -1 and ctypes.get_errno() == errno.EPERM
try:
    socket.create_connection(('198.51.100.1', 443), timeout=.1)
except OSError:
    pass
else:
    raise AssertionError('network unexpectedly reachable')
open('allowed-write', 'w').write('workspace')
try:
    open('/usr/dreamloop-unexpected-write', 'w').write('bad')
except OSError:
    pass
else:
    raise AssertionError('read-only system mount writable')
result = subprocess.run(['/bin/sh', '-c', 'printf child-ok'], text=True, capture_output=True)
assert result.returncode == 0 and result.stdout == 'child-ok', result
print(json.dumps({'capabilities': 'zero', 'host': 'hidden', 'mounts': 'denied', 'network': 'off', 'devices': 'cpu-only', 'subprocess': 'ok'}))
'''
                script = script.replace("HOST_MARKER", repr(str(marker))).replace("HOST_USER", repr(Path.home().name))
                out, err, rc, timeout = run_command([sys.executable, "-I", "-c", script],
                                                   cwd=workspace, timeout=5, mem_mb=256, nproc=64)
                self.assertEqual(rc, 0, (out, err))
                self.assertFalse(timeout)
                self.assertEqual(json.loads(out)["devices"], "cpu-only")
                self.assertEqual((Path(workspace) / "allowed-write").read_text(), "workspace")
                self.assertEqual(marker.read_text(), "not-for-candidate")

    def test_dependency_bind_is_recursively_read_only(self):
        from dreamloop.isolation import spawn_command
        with tempfile.TemporaryDirectory() as host, tempfile.TemporaryDirectory() as workspace:
            source = Path(host) / "dependency"
            source.mkdir()
            (source / "readonly").write_text("original")
            target = Path(workspace) / "dependency"
            target.mkdir()
            code = 'import os; p=' + repr(str(target / "readonly")) + '; assert open(p).read()=="original"; open(p,"w").write("bad")'
            process = spawn_command([sys.executable, "-I", "-c", code], cwd=workspace, timeout=3,
                                    extra_readonly_mounts=((str(source), str(target)),), force_strong=True)
            out, err = process.communicate(timeout=5)
            self.assertNotEqual(process.returncode, 0, (out, err))
            self.assertIn("Read-only file system", err)
            self.assertEqual((source / "readonly").read_text(), "original")


if __name__ == "__main__":
    unittest.main(verbosity=2)
