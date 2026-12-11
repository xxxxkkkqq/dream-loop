"""Durable run state machine, idempotent commands, and checkpoints."""
from __future__ import annotations

import json
from typing import Any

from .persistence import WorkbenchStore, utc_now

_ALLOWED = {
    "idle": {"drafting", "running_explore", "failed", "archived", "cancelling"},
    "drafting": {"sanity_check", "failed", "cancelling"},
    "sanity_check": {"awaiting_confirmation", "preparing_worktrees", "failed", "cancelling"},
    "awaiting_confirmation": {"preparing_worktrees", "failed", "cancelling"},
    "preparing_worktrees": {"running_explore", "failed", "cancelling"},
    "running_explore": {"dreaming", "review_ready", "paused", "failed", "cancelling"},
    "dreaming": {"review_ready", "paused", "failed", "cancelling"},
    "review_ready": {"probe_gate", "promoted", "merge_pending", "archived"},
    "probe_gate": {"promoted", "failed", "archived"},
    "promoted": {"merge_pending", "merged", "archived"},
    "merge_pending": {"merged", "archived", "failed"},
    "paused": {"running_explore", "dreaming", "cancelling", "failed"},
    "cancelling": {"cancelled", "failed"}, "cancelled": {"preparing_worktrees", "archived"},
    "failed": {"preparing_worktrees", "running_explore", "dreaming", "archived", "cancelling"},
    "merged": {"archived"}, "archived": set(),
}


class InvalidTransition(ValueError):
    pass


class RunSupervisor:
    def __init__(self, store: WorkbenchStore):
        self.store = store

    def transition(self, run_id: str, new_status: str, *, actor: str = "system",
                   summary: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.store.transaction() as conn:
            self._transition_conn(conn, run_id, new_status, actor, summary)
            return self.store.run_record(run_id, conn=conn)

    def transition_command(self, command_id: str, run_id: str, new_status: str,
                           expected_version: int, *, actor: str = "user",
                           summary: dict[str, Any] | None = None) -> dict[str, Any]:
        def operation(conn):
            self._transition_conn(conn, run_id, new_status, actor, summary)
            return self.store.run_record(run_id, conn=conn)
        return self.store.execute_command(command_id, run_id, f"transition:{new_status}",
                                          expected_version, operation)

    def _transition_conn(self, conn, run_id, new_status, actor, summary):
        row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        old_status = row["status"]
        if new_status not in _ALLOWED.get(old_status, set()):
            raise InvalidTransition(f"invalid run transition: {old_status} -> {new_status}")
        metadata = json.loads(row["metadata_json"])
        if new_status == "paused":
            metadata["resume_status"] = old_status
        changed = conn.execute("""UPDATE runs SET status=?,version=version+1,updated_at=?,metadata_json=?
            WHERE run_id=? AND version=? AND status=?""",
            (new_status, utc_now(), json.dumps(metadata, ensure_ascii=False, sort_keys=True),
             run_id, row["version"], old_status))
        if changed.rowcount != 1:
            raise ValueError("version_conflict")
        self.store.append_event_auto(run_id, "run.status_changed",
            {**(summary or {}), "from": old_status, "to": new_status}, actor=actor, conn=conn)
        self._sync_task_conn(conn, run_id, new_status, actor)

    def _sync_task_conn(self, conn, run_id, status, actor):
        run = self.store.run_record(run_id, conn=conn)
        if not run["task_id"]:
            return
        task = self.store.task_record(run["task_id"], conn=conn)
        # A terminal old run must never overwrite a task already bound to a retry/new run.
        bound = task["metadata"].get("run_id")
        if bound and bound != run_id:
            return
        other = conn.execute("""SELECT 1 FROM runs WHERE task_id=? AND run_id<>?
            AND status NOT IN ('archived','cancelled','failed','completed')""",
            (run["task_id"], run_id)).fetchone()
        if other or task["status"] == status:
            return
        self.store.update_task(task["task_id"], status, task["version"], conn=conn)
        self.store.append_task_event_auto(task["task_id"], "task.status_changed",
            {"run_id": run_id, "from": task["status"], "to": status}, actor=actor, conn=conn)

    def checkpoint(self, run_id: str, checkpoint: dict[str, Any]) -> str:
        ref = self.store.blobs.put(json.dumps(checkpoint, ensure_ascii=False, sort_keys=True))
        self.store.append_event_auto(run_id, "run.checkpointed", {"checkpoint_ref": ref}, blob_refs=(ref,))
        return ref

    def load_checkpoint(self, ref: str) -> dict[str, Any]:
        return json.loads(self.store.blobs.get(ref).decode("utf-8"))

    def pause(self, run_id: str, *, actor: str = "user"):
        return self.transition(run_id, "paused", actor=actor)

    def resume(self, run_id: str, *, actor: str = "user"):
        with self.store.transaction() as conn:
            current = self.store.run_record(run_id, conn=conn)
            if current is None:
                raise KeyError(run_id)
            target = current["metadata"].get("resume_status", "running_explore")
            self._transition_conn(conn, run_id, target if target in {"running_explore", "dreaming"} else "running_explore", actor, None)
            return self.store.run_record(run_id, conn=conn)

    def _cancel_conn(self, conn, run_id, actor):
        current = self.store.run_record(run_id, conn=conn)
        if current is None:
            raise KeyError(run_id)
        if current["status"] == "cancelled":
            self._sync_task_conn(conn, run_id, "cancelled", actor)
            return current
        if current["status"] != "cancelling":
            self._transition_conn(conn, run_id, "cancelling", actor, None)
        self._transition_conn(conn, run_id, "cancelled", "supervisor", {"process_cleanup": "completed"})
        return self.store.run_record(run_id, conn=conn)

    def cancel(self, run_id: str, *, actor: str = "user"):
        with self.store.transaction() as conn:
            return self._cancel_conn(conn, run_id, actor)

    def cancel_command(self, command_id, run_id, expected_version, *, actor="user"):
        return self.store.execute_command(command_id, run_id, "cancel", expected_version,
            lambda conn: self._cancel_conn(conn, run_id, actor))
