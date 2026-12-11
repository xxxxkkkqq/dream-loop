"""Regression coverage for API idempotency and malformed commands."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import sqlite3
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.workbench.api import WorkbenchAPI
from dreamloop.workbench.persistence import WorkbenchStore


def call(app, method, path, payload=None, *, content_length=None):
    raw = json.dumps(payload).encode() if payload is not None else b""
    result = {}
    env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
           "CONTENT_LENGTH": str(len(raw) if content_length is None else content_length), "wsgi.input": io.BytesIO(raw),
           "HTTP_ACCEPT": "application/json"}
    def start(status, headers): result["status"] = status
    body = b"".join(app(env, start))
    return result["status"], json.loads(body or b"{}")


def main():
    with tempfile.TemporaryDirectory() as td:
        store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
        app = WorkbenchAPI(store, runtime_root=os.path.join(td, "runtime"))
        status, payload = call(app, "POST", "/api/tasks/bootstrap", {"request": "demo:python-sum",
            "harness_id": "mock", "model_id": "offline-demo-v1", "reasoning_effort": "default"})
        assert status == "201 Created"
        task_id = payload["task_id"]
        status, _ = call(app, "POST", "/api/runs", {"task_id": task_id})
        assert status == "409 Conflict"  # human confirmation is still required
        status, edited = call(app, "POST", f"/api/tasks/{task_id}/edit-request", {
            "expected_version": payload["version"], "request": "demo:python-reverse"})
        assert status == "200 OK" and edited["status"] == "awaiting_confirmation"
        assert edited["metadata"]["manifest"]["version"] == 2
        status, confirmed = call(app, "POST", f"/api/tasks/{task_id}/confirm", {
            "expected_version": edited["version"], "task_manifest_version": 2,
            "statement_hash": edited["metadata"]["manifest"]["statement_hash"]})
        assert status == "200 OK" and confirmed["status"] == "preparing_worktrees"
        status, _ = call(app, "POST", f"/api/tasks/{task_id}/confirm", {
            "expected_version": confirmed["version"], "task_manifest_version": 2,
            "statement_hash": edited["metadata"]["manifest"]["statement_hash"]})
        assert status == "409 Conflict"
        status, _ = call(app, "POST", "/api/tasks/bootstrap", [])
        assert status == "400 Bad Request"
        status, _ = call(app, "POST", "/api/tasks/bootstrap", {"request": ""})
        assert status == "400 Bad Request"
        print("workbench edge-case self-test OK")


class WorkbenchCancellationEdgeCases(unittest.TestCase):
    def test_before_run_cancellation_rolls_back_when_event_fails(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
            store.create_task("task", request="offline", status="awaiting_confirmation")
            app = WorkbenchAPI(store)
            before = store.task_record("task")
            with store.transaction() as conn:
                conn.execute("""CREATE TRIGGER fail_cancel_event BEFORE INSERT ON task_events
                    BEGIN SELECT RAISE(ABORT, 'injected_failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected_failure"):
                call(app, "POST", "/api/tasks/task/cancel", {"expected_version": before["version"]})
            self.assertEqual(store.task_record("task"), before)

    def test_stale_before_run_cancel_cannot_overwrite_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
            store.create_task("task", request="offline", status="awaiting_confirmation")
            app = WorkbenchAPI(store)
            store.update_task("task", "preparing_worktrees", 1)
            status, error = call(app, "POST", "/api/tasks/task/cancel", {"expected_version": 1})
            self.assertEqual((status, error["error"]), ("409 Conflict", "task_not_cancellable"))
            self.assertEqual(store.task_record("task")["status"], "preparing_worktrees")


if __name__ == "__main__":
    main()
    unittest.main(verbosity=2)
