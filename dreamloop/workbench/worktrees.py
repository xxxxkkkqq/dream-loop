"""Scoped Git worktree leases for Workbench runs (Phase 2)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import time
import re
import uuid

from .persistence import WorkbenchStore, utc_now


class WorktreeError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorktreeLease:
    lease_id: str
    run_id: str
    cell_id: str
    base_commit: str
    path: str
    branch: str
    status: str
    created_at: str


class WorktreeManager:
    def __init__(self, repository: str | os.PathLike[str], runtime_root: str | os.PathLike[str], store: WorkbenchStore):
        self.repository = Path(repository).resolve()
        self.runtime_root = Path(runtime_root).resolve()
        self.store = store
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self._ensure_repo()
        with store.transaction() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS worktree_leases(
                lease_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, cell_id TEXT NOT NULL,
                base_commit TEXT NOT NULL, path TEXT NOT NULL UNIQUE, branch TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_cell ON worktree_leases(run_id,cell_id) WHERE status='active'")

    def _ensure_repo(self):
        result = self._git(["rev-parse", "--show-toplevel"], cwd=self.repository)
        actual = Path(result.strip()).resolve()
        if actual != self.repository:
            raise WorktreeError("repository path is not a Git worktree root")

    @staticmethod
    def _git(args: list[str], *, cwd: Path) -> str:
        p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
        if p.returncode:
            raise WorktreeError((p.stderr or p.stdout or "git failed").strip())
        return p.stdout.strip()

    @staticmethod
    def _safe_part(value: str) -> str:
        if not value or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise WorktreeError("unsafe worktree identifier")
        return value

    def create(self, run_id: str, cell_id: str, base_commit: str) -> WorktreeLease:
        self._safe_part(run_id)
        self._safe_part(cell_id)
        check = self._git(["rev-parse", "--verify", f"{base_commit}^{{commit}}"], cwd=self.repository)
        branch = f"drs/{run_id}/{cell_id}/{uuid.uuid4().hex[:8]}"
        path = self.runtime_root / "runs" / run_id / "worktrees" / cell_id
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise WorktreeError(f"worktree path already exists: {path}")
        lease_id = uuid.uuid4().hex
        try:
            self._git(["worktree", "add", "-b", branch, str(path), check], cwd=self.repository)
        except Exception:
            if path.exists():
                subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=self.repository,
                               capture_output=True, text=True)
            subprocess.run(["git", "branch", "-D", branch], cwd=self.repository,
                           capture_output=True, text=True)
            raise
        now = utc_now()
        try:
            with self.store.transaction() as conn:
                conn.execute("INSERT INTO worktree_leases(lease_id,run_id,cell_id,base_commit,path,branch,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                             (lease_id, run_id, cell_id, check, str(path), branch, "active", now, now))
        except Exception:
            subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=self.repository,
                           capture_output=True, text=True)
            subprocess.run(["git", "branch", "-D", branch], cwd=self.repository,
                           capture_output=True, text=True)
            raise
        return WorktreeLease(lease_id, run_id, cell_id, check, str(path), branch, "active", now)

    def _lease(self, lease_id: str):
        with self.store._connect() as conn:
            row = conn.execute("SELECT * FROM worktree_leases WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None:
            raise WorktreeError("unknown lease")
        return row

    def status(self, lease_id: str) -> WorktreeLease:
        row = self._lease(lease_id)
        return WorktreeLease(row["lease_id"], row["run_id"], row["cell_id"], row["base_commit"],
                             row["path"], row["branch"], row["status"], row["created_at"])

    def diff(self, lease_id: str) -> str:
        """Return binary diff plus status, including untracked paths for review."""
        row = self._lease(lease_id)
        root = Path(row["path"])
        diff = self._git(["diff", "--binary", row["base_commit"], "--"], cwd=root)
        status = self._git(["status", "--porcelain=v2"], cwd=root)
        return diff + ("\n# status\n" + status if status else "")

    def release(self, lease_id: str, *, keep: bool = False) -> None:
        row = self._lease(lease_id)
        if row["status"] != "active":
            return
        path = Path(row["path"]).resolve()
        expected = (self.runtime_root / "runs" / row["run_id"] / "worktrees" / row["cell_id"]).resolve()
        if path != expected or not str(path).startswith(str(self.runtime_root) + os.sep):
            raise WorktreeError("lease path escapes runtime root")
        if not keep:
            if path.exists():
                self._git(["worktree", "remove", "--force", str(path)], cwd=self.repository)
            else:
                subprocess.run(["git", "worktree", "prune"], cwd=self.repository, capture_output=True, text=True)
            branch_check = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{row['branch']}"],
                                          cwd=self.repository, capture_output=True, text=True)
            if branch_check.returncode == 0:
                self._git(["branch", "-D", row["branch"]], cwd=self.repository)
        with self.store.transaction() as conn:
            conn.execute("UPDATE worktree_leases SET status=?,updated_at=? WHERE lease_id=?",
                         ("kept" if keep else "released", utc_now(), lease_id))

    def reap_expired(self, older_than_seconds: int = 3600) -> list[str]:
        cutoff = time.time() - older_than_seconds
        # SQLite timestamps are ISO strings, so use filesystem mtime as the conservative orphan signal.
        removed = []
        with self.store._connect() as conn:
            rows = conn.execute("SELECT lease_id,path FROM worktree_leases WHERE status='active'").fetchall()
        for row in rows:
            path = Path(row["path"])
            if not path.exists() or path.stat().st_mtime < cutoff:
                self.release(row["lease_id"])
                removed.append(row["lease_id"])
        return removed
