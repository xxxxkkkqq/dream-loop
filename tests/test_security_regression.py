"""Phase 7 security regression checks for the implemented boundaries."""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.contracts import IsolationSpec, MountSpec, SessionManifest
from dreamloop.isolation import IsolationError, create_session_layout, minimal_env, run_command, sandbox_prefix
from dreamloop.workbench.persistence import WorkbenchStore
from dreamloop.workbench.worktrees import WorktreeManager


def main():
    try:
        minimal_env({"DREAMLOOP_API_KEY": "secret"})
    except IsolationError:
        pass
    else:
        raise AssertionError("secret environment injection accepted")

    with tempfile.TemporaryDirectory() as td:
        layout = create_session_layout(td, "security-run")
        for key, session in layout.sessions.items():
            assert session.evaluator_hidden
            assert all("evaluator" not in mount.host_path for mount in session.mounts)
        prefix = sandbox_prefix(td, 1, 64, hidden_paths=(os.path.join(td, "hidden"),))
        if prefix is not None:
            assert "--hide" in prefix and os.path.join(td, "hidden") in prefix
        spec = IsolationSpec("dlbox", read_mounts=(MountSpec("x", "/x", "/workspace/x", "ro", "x"),))
        bad = SessionManifest(1, "r", "C", "exploration", spec,
                              evaluator_paths=("/x",), workspace_path="/workspace")
        try:
            bad.validate()
        except ValueError:
            pass
        else:
            raise AssertionError("forbidden mount accepted")

        old = os.environ.get("DREAMLOOP_DLBOX")
        old_mode = os.environ.get("DREAMLOOP_SANDBOX")
        old_weak = os.environ.get("DREAMLOOP_ALLOW_WEAK_SANDBOX")
        os.environ["DREAMLOOP_SANDBOX"] = "process"
        os.environ.pop("DREAMLOOP_ALLOW_WEAK_SANDBOX", None)
        try:
            try:
                run_command(["true"], cwd=td, timeout=1, require_strong=True)
            except IsolationError:
                pass
            else:
                raise AssertionError("weak sandbox silently accepted")
        finally:
            if old is None: os.environ.pop("DREAMLOOP_DLBOX", None)
            else: os.environ["DREAMLOOP_DLBOX"] = old
            if old_mode is None: os.environ.pop("DREAMLOOP_SANDBOX", None)
            else: os.environ["DREAMLOOP_SANDBOX"] = old_mode
            if old_weak is None: os.environ.pop("DREAMLOOP_ALLOW_WEAK_SANDBOX", None)
            else: os.environ["DREAMLOOP_ALLOW_WEAK_SANDBOX"] = old_weak

        repo = os.path.join(td, "repo")
        os.mkdir(repo)
        def git(*args): return subprocess.run(["git", *args], cwd=repo, check=True, text=True, capture_output=True)
        git("init", "-q"); git("config", "user.email", "security@example.invalid"); git("config", "user.name", "security")
        open(os.path.join(repo, "tracked"), "w").write("base")
        git("add", "tracked"); git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD").stdout.strip()
        store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
        manager = WorktreeManager(repo, os.path.join(td, "runtime"), store)
        lease = manager.create("run", "cell", base)
        open(os.path.join(lease.path, "candidate"), "w").write("changed")
        assert "candidate" in manager.diff(lease.lease_id)
        manager.release(lease.lease_id)
        assert git("status", "--porcelain").stdout == ""
    print("security regression self-test OK")


if __name__ == "__main__":
    main()
