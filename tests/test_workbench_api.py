"""Offline API checks for explicit mock capability and artifact boundaries."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dreamloop.workbench.api import WorkbenchAPI
from dreamloop.workbench.persistence import WorkbenchStore


def call(app, method, path, payload=None, headers=None):
    raw = json.dumps(payload or {}).encode()
    captured = {}
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
               "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw),
               "HTTP_ACCEPT": "application/json", **(headers or {})}
    def start_response(status, response_headers):
        captured["status"], captured["headers"] = status, dict(response_headers)
    body = b"".join(app(environ, start_response))
    return captured["status"], json.loads(body or b"{}"), captured["headers"]


def main():
    with tempfile.TemporaryDirectory() as td:
        root = os.path.abspath(td)
        store = WorkbenchStore(os.path.join(root, "state.sqlite"), os.path.join(root, "blobs"))
        app = WorkbenchAPI(store, runtime_root=os.path.join(root, "runtime"))
        status, capabilities, _ = call(app, "GET", "/api/harnesses")
        assert status == "200 OK" and next(x for x in capabilities["items"] if x["id"] == "mock")["offline_demo"]

        # Without an explicit available adapter, no credential-less silent fallback is allowed.
        status, error, _ = call(app, "POST", "/api/tasks/bootstrap", {"request": "arbitrary task"})
        assert status == "400 Bad Request" and error["error"] == "unsupported_harness"
        status, task, _ = call(app, "POST", "/api/tasks/bootstrap", {
            "request": "demo:python-sum", "human_gate": True, "harness_id": "mock",
            "model_id": "offline-demo-v1", "reasoning_effort": "default"})
        assert status == "201 Created" and task["status"] == "awaiting_confirmation"
        assert task["metadata"]["offline_demo"] is True
        manifest = task["metadata"]["manifest"]
        assert all(manifest[k].startswith("sha256:") for k in ("problem_blob", "evaluator_blob", "baseline_blob"))
        assert task["metadata"]["sanity"]["status"] == "passed"

        for kind in ("problem", "baseline", "evaluator"):
            status, artifact, _ = call(app, "GET", f"/api/tasks/{task['task_id']}/artifacts/{kind}")
            assert status == "200 OK" and artifact["content"] and artifact["sha256"].startswith("sha256:")
            if kind == "evaluator":
                assert "fixtures" not in artifact["content"] and "expected" not in artifact["content"]
                assert artifact["kind"] == "evaluator-summary"

        status, bad, _ = call(app, "POST", f"/api/tasks/{task['task_id']}/confirm", {
            "expected_version": task["version"], "task_manifest_version": 1})
        assert status == "409 Conflict" and bad["error"] == "statement_hash_mismatch"
        status, confirmed, _ = call(app, "POST", f"/api/tasks/{task['task_id']}/confirm", {
            "expected_version": task["version"], "task_manifest_version": 1,
            "statement_hash": manifest["statement_hash"]})
        assert status == "200 OK" and confirmed["status"] == "preparing_worktrees"
        run_id = confirmed["metadata"]["run_id"]
        status, run, _ = call(app, "POST", "/api/runs", {"task_id": task["task_id"]})
        assert status == "200 OK" and run["run_id"] == run_id and run["status"] == "idle"
        status, duplicate, _ = call(app, "POST", "/api/runs", {"task_id": task["task_id"]})
        assert status == "200 OK" and duplicate["run_id"] == run_id
        assert os.path.isdir(os.path.dirname(run["metadata"]["isolated_workspace"]))
        status, tasks, _ = call(app, "GET", "/api/tasks")
        assert status == "200 OK" and "request" not in tasks["items"][0]

        status, _, _ = call(app, "POST", "/api/tasks/bootstrap", {"request": "x" * (1024 * 1024)})
        assert status == "413 Request Entity Too Large"
        status, events, _ = call(app, "GET", f"/api/runs/{run_id}/events")
        assert status == "200 OK" and events["items"][0]["event_type"] == "run.created"
        first = events["items"][0]["sequence"]
        captured = {}
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": f"/api/runs/{run_id}/events",
               "QUERY_STRING": "", "HTTP_ACCEPT": "text/event-stream",
               "HTTP_LAST_EVENT_ID": str(first), "wsgi.input": io.BytesIO(b"")}
        def start(status, headers): captured["status"], captured["headers"] = status, dict(headers)
        payload = b"".join(app(env, start))
        assert captured["status"] == "200 OK"
        assert f"id: {first}\n".encode() not in payload, payload
        status, health, _ = call(app, "GET", "/api/health")
        assert status == "200 OK" and health["status"] == "ok"
    print("workbench API self-test OK")


class WorkbenchCommandAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = WorkbenchStore(os.path.join(self.temp.name, "state.sqlite"), os.path.join(self.temp.name, "blobs"))
        baseline = self.store.blobs.put("def total(values):\n    return 0\n")
        self.manifest = {"baseline_blob": baseline, "evaluator_blob": self.store.blobs.put("{}"), "statement_hash": "sha256:test"}
        self.store.create_task("task", request="offline", status="review_ready",
            metadata={"run_id": "run", "manifest": self.manifest, "manifest_ref": "manifest", "source": "python"})
        self.store.create_run("run", status="review_ready", task_id="task", metadata={"task_manifest_ref": "manifest"})
        self.store.upsert_node("run", {"node_id": "n1", "artifact": "def total(values):\n    return sum(values)\n"})
        self.app = WorkbenchAPI(self.store)
        self.verify = patch.object(self.app.reviews, "_verify", return_value=(SimpleNamespace(score=1, verdict="pass", diagnostics="offline"), self.manifest))
        self.verify.start()

    def tearDown(self):
        self.verify.stop()
        self.temp.cleanup()

    def test_review_api_forwards_command_ids_and_replays_original_results(self):
        status, review, _ = call(self.app, "POST", "/api/runs/run/reviews/probe", {"node_id": "n1", "command_id": "probe"})
        self.assertEqual(status, "200 OK")
        status, duplicate, _ = call(self.app, "POST", "/api/runs/run/reviews/probe", {"node_id": "n1", "command_id": "probe"})
        self.assertEqual(duplicate, review)
        request = {"expected_version": review["version"], "command_id": "promote"}
        status, promoted, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote", request)
        self.assertEqual(status, "200 OK")
        status, duplicate, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote", request)
        self.assertEqual(duplicate, promoted)
        request = {"expected_version": promoted["version"], "command_id": "merge"}
        status, merged, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/merge", request)
        self.assertEqual(status, "200 OK")
        status, duplicate, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/merge", request)
        self.assertEqual(duplicate, merged)
        self.assertEqual(self.store.task_record("task")["status"], "merge_pending")

    def test_review_api_rejects_reused_command_with_different_action(self):
        status, review, _ = call(self.app, "POST", "/api/runs/run/reviews/probe", {"node_id": "n1", "command_id": "reuse"})
        self.assertEqual(status, "200 OK")
        status, error, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote",
                                 {"expected_version": review["version"], "command_id": "reuse"})
        self.assertEqual((status, error["error"]), ("409 Conflict", "command_id_conflict"))

    def test_review_probe_route_is_bound_to_path_review(self):
        _, review, _ = call(self.app, "POST", "/api/runs/run/reviews/probe", {"node_id": "n1"})
        status, error, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/probe", {"run_id": "other", "node_id": "n1"})
        self.assertEqual((status, error["error"]), ("409 Conflict", "review_binding_mismatch"))
        status, reprobed, _ = call(self.app, "POST", f"/api/reviews/{review['review_id']}/probe",
            {"expected_version": review["version"], "command_id": "reprobe"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(reprobed["version"], review["version"] + 1)

    def test_cancel_without_process_supervisor_synchronizes_and_replays(self):
        self.store.create_task("cancel-task", request="offline", status="running_explore", metadata={"run_id": "cancel-run"})
        self.store.create_run("cancel-run", status="running_explore", task_id="cancel-task")
        request = {"expected_version": 1, "command_id": "cancel"}
        status, cancelled, _ = call(self.app, "POST", "/api/runs/cancel-run/cancel", request)
        self.assertEqual(status, "200 OK")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.store.task_record("cancel-task")["status"], "cancelled")
        status, duplicate, _ = call(self.app, "POST", "/api/runs/cancel-run/cancel", request)
        self.assertEqual(duplicate, cancelled)
        self.assertEqual(len(self.store.events_after("cancel-run")), 2)

    def test_task_cancel_checks_version_without_process_supervisor(self):
        self.store.create_task("cancel-task", request="offline", status="running_explore", metadata={"run_id": "cancel-run"})
        self.store.create_run("cancel-run", status="running_explore", task_id="cancel-task")
        status, error, _ = call(self.app, "POST", "/api/tasks/cancel-task/cancel", {"expected_version": 999})
        self.assertEqual((status, error["error"]), ("409 Conflict", "version_conflict"))
        status, cancelled, _ = call(self.app, "POST", "/api/tasks/cancel-task/cancel", {"expected_version": 1, "command_id": "cancel-task"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(cancelled["status"], "cancelled")


if __name__ == "__main__":
    main()
    unittest.main(verbosity=2)
