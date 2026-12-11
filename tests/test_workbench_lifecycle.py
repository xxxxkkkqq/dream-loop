"""Process-backed Workbench acceptance: lifecycle, replay, privacy and cleanup."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml
from dreamloop.isolation import create_session_layout, strong_backend_available
from dreamloop.tasks.base import Task
from dreamloop.workbench.api import WorkbenchAPI
from dreamloop.workbench.bootstrap import BootstrapService
from dreamloop.workbench.persistence import WorkbenchStore, utc_now
from dreamloop.workbench.processes import ProcessSupervisor, _identity
from dreamloop.workbench.evaluation import WorkbenchEvaluator


def call(app, method, path, body=None, headers=None, origin="http://localhost:4173"):
    payload = json.dumps(body or {}).encode()
    response = {}
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
               "CONTENT_LENGTH": str(len(payload)), "wsgi.input": io.BytesIO(payload),
               "HTTP_ACCEPT": "application/json", "HTTP_ORIGIN": origin,
               **(headers or {})}
    def start(status, response_headers):
        response["status"] = status
        response["headers"] = dict(response_headers)
    data = b"".join(app(environ, start))
    return response["status"], json.loads(data or b"{}"), response["headers"]


def process_state(pid):
    try:
        value = Path(f"/proc/{pid}/stat").read_text()
        return value[value.rfind(")") + 2:].split()[0]
    except OSError:
        return None


@unittest.skipUnless(strong_backend_available(), "requires the project's rootless strong sandbox")
class WorkbenchProcessLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dreamloop-workbench-acceptance-")
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.store = WorkbenchStore(self.root / "state.sqlite", self.root / "blobs")
        self.config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        self.config.setdefault("workbench_run", {}).update(rounds=1, workers=1)
        self.config_path = self.root / "config.yaml"
        self.config_path.write_text(yaml.safe_dump(self.config), encoding="utf-8")
        self.supervisor = ProcessSupervisor(self.store, ROOT, self.config_path, self.runtime)
        self.app_token = "local-test-capability-" + "x" * 32
        self.app = WorkbenchAPI(self.store, token=self.app_token,
                                process_supervisor=self.supervisor,
                                runtime_root=str(self.runtime), config=self.config)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.app_token}"}
        self.previous_key = os.environ.get("DREAMLOOP_API_KEY")
        os.environ["DREAMLOOP_API_KEY"] = "PRIVATE_TEST_KEY_MUST_NOT_ENTER_MOCK_RUN_OR_LOG"

    def tearDown(self):
        self.supervisor.shutdown(timeout=8)
        if self.previous_key is None:
            os.environ.pop("DREAMLOOP_API_KEY", None)
        else:
            os.environ["DREAMLOOP_API_KEY"] = self.previous_key
        self.temp.cleanup()

    def bootstrap_demo(self):
        status, payload, _ = call(self.app, "POST", "/api/tasks/bootstrap", {
            "request": "demo:python-sum", "human_gate": True,
            "harness_id": "mock", "model_id": "offline-demo-v1",
            "reasoning_effort": "default"}, self.auth)
        self.assertEqual(status, "201 Created", payload)
        self.assertEqual(payload["status"], "awaiting_confirmation")
        return payload

    def wait_for_status(self, run_id, wanted, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = self.store.run_record(run_id)
            if record["status"] in wanted:
                return record
            time.sleep(.05)
        self.fail(f"run did not reach {wanted}: {self.store.run_record(run_id)}")

    def prepare_persisted_run(self):
        task = BootstrapService(self.store, self.config).create(
            "demo:python-sum", human_gate=False, auto_confirm_acknowledged=True,
            harness_id="mock", model_id="offline-demo-v1", reasoning_effort="default")
        run_id = "run_control_test"
        layout = create_session_layout(self.runtime, run_id)
        self.store.create_run(run_id, status="running_explore", source="python", task_id=task["task_id"],
            metadata={"isolated_workspace": layout.sessions["C"].root,
                      "session_manifest": layout.manifest_path,
                      "runtime_root": layout.runtime_root,
                      "task_manifest_ref": task["metadata"]["manifest_ref"],
                      "engine_task_ref": task["metadata"]["engine_task_ref"],
                      "offline_demo": True})
        current = self.store.task_record(task["task_id"])
        task = self.store.update_task(task["task_id"], "running_explore", current["version"],
                                      metadata_patch={"run_id": run_id})
        run_root = Path(layout.runtime_root)
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
            cwd=layout.sessions["C"].root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.supervisor._children[run_id] = {"process": fake, "identity": _identity(fake.pid),
            "log_path": run_root / "worker.log", "groups": {},
            "result": Path(layout.runtime_root) / "evaluator" / "result.json",
            "checkpoint": Path(layout.runtime_root) / "evaluator" / "checkpoint.json"}
        with self.store.transaction() as conn:
            conn.execute("INSERT INTO run_processes(run_id,pid,started_at,log_path,status,identity) VALUES(?,?,?,?,?,?)",
                         (run_id, fake.pid, utc_now(), str(run_root / "worker.log"), "running", _identity(fake.pid)))
        watcher = threading.Thread(target=self.supervisor._watch,
            args=(run_id, self.supervisor._children[run_id]), daemon=True)
        watcher.start()
        return task, run_id, layout, fake, watcher

    def test_authenticated_preflight_and_browser_cors(self):
        status, error, _ = call(self.app, "GET", "/api/tasks", origin="http://localhost:4173")
        self.assertEqual(status, "401 Unauthorized")
        status, _, headers = call(self.app, "GET", "/api/health", headers=self.auth, origin="http://localhost:4173")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://localhost:4173")
        status, _, headers = call(self.app, "OPTIONS", "/api/tasks/bootstrap",
                                  headers={**self.auth, "HTTP_ACCESS_CONTROL_REQUEST_METHOD": "POST",
                                           "HTTP_ACCESS_CONTROL_REQUEST_HEADERS": "authorization,content-type"},
                                  origin="tauri://localhost")
        self.assertEqual(status, "204 No Content")
        self.assertIn("Authorization", headers.get("Access-Control-Allow-Headers", ""))
        status, _, _ = call(self.app, "GET", "/api/health", headers=self.auth, origin="https://untrusted.example")
        self.assertEqual(status, "403 Forbidden")

    def test_bootstrap_review_run_dream_and_redacted_private_data(self):
        task = self.bootstrap_demo()
        task_id = task["task_id"]
        manifest = task["metadata"]["manifest"]
        status, payload, _ = call(self.app, "GET", f"/api/tasks/{task_id}/artifacts/evaluator", headers=self.auth)
        self.assertEqual(status, "200 OK")
        self.assertNotIn("fixtures", payload["content"])
        self.assertNotIn("expected", payload["content"])
        self.assertNotIn("PRIVATE_TEST_KEY", json.dumps(task))
        status, confirmed, _ = call(self.app, "POST", f"/api/tasks/{task_id}/confirm", {
            "expected_version": task["version"], "task_manifest_version": manifest["version"],
            "statement_hash": manifest["statement_hash"]}, self.auth)
        self.assertEqual(status, "200 OK", confirmed)
        run_id = confirmed["metadata"]["run_id"]
        finished = self.wait_for_status(run_id, {"review_ready", "failed"})
        self.assertEqual(finished["status"], "review_ready", finished["metadata"])
        self.assertEqual(finished["metadata"]["artifact_scope"], "standalone-task")
        self.assertEqual(finished["metadata"]["online_scheduler"], "isolated-policy-v1")
        self.assertEqual(finished["metadata"]["dream"]["selected"], "incumbent")
        details = self.store.topology(run_id, limit=50)
        self.assertTrue(details)
        candidates = [self.store.node_detail(run_id, item["node_id"]) for item in details]
        self.assertTrue(any(item and item["score"] == 1.0 for item in candidates))
        data_root = self.store.blobs.root.parent
        run_root = self.runtime / "runs" / run_id
        self.assertTrue((run_root / "evaluator/job.json").is_file())
        job = json.loads((run_root / "evaluator/job.json").read_text())
        self.assertEqual(job["manifest_ref"], task["metadata"]["manifest_ref"])
        serialized = json.dumps(job, sort_keys=True)
        self.assertNotIn("PRIVATE_TEST_KEY_MUST_NOT_ENTER_MOCK_RUN_OR_LOG", serialized)
        self.assertTrue(any(item in serialized for item in ("expected", "fixture_count")))
        log_path = Path(finished["metadata"]["log_path"])
        self.assertNotIn("PRIVATE_TEST_KEY_MUST_NOT_ENTER_MOCK_RUN_OR_LOG", log_path.read_text(errors="replace"))
        for candidate_path in (self.runtime, data_root):
            self.assertTrue(candidate_path.exists())
        self.assertFalse((run_root / "session_c" / "evaluator" / "job.json").exists())
        status, detail, _ = call(self.app, "GET", f"/api/runs/{run_id}/reviews", headers=self.auth)
        self.assertEqual(status, "200 OK")
        self.assertNotIn("fixtures", json.dumps(detail))

    def test_idempotent_pause_resume_cancel_and_real_retry(self):
        task, run_id, layout, fake, watcher = self.prepare_persisted_run()
        run = self.store.run_record(run_id)
        paused = self.supervisor.control_command("pause-once", run_id, "pause", run["version"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(self.store.task_record(task["task_id"])["status"], "paused")
        self.assertEqual(process_state(fake.pid), "T")
        resumed = self.supervisor.control_command("resume-once", run_id, "resume", paused["version"])
        self.assertEqual(resumed["status"], "running_explore")
        self.assertNotEqual(process_state(fake.pid), "T")
        repeated_pause = self.supervisor.control_command("pause-once", run_id, "pause", run["version"])
        self.assertEqual(repeated_pause["status"], "paused")
        self.assertEqual(self.store.run_record(run_id)["status"], "running_explore")
        self.assertNotEqual(process_state(fake.pid), "T", "idempotent replay must not send SIGSTOP again")
        current = self.store.run_record(run_id)
        cancelled = self.supervisor.control_command("cancel-once", run_id, "cancel", current["version"])
        self.assertEqual(cancelled["status"], "cancelled")
        repeated_cancel = self.supervisor.control_command("cancel-once", run_id, "cancel", current["version"])
        self.assertEqual(repeated_cancel["status"], "cancelled")
        self.assertIsNotNone(fake.poll())
        watcher.join(timeout=5)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.store.task_record(task["task_id"])["status"], "cancelled")
        self.assertEqual(self.store.run_record(run_id)["status"], "cancelled")
        self.assertNotIn(run_id, self.supervisor._children)

        # A fresh command retries from the pinned manifest through the real
        # strong-sandbox runner; repeating that command never starts a second job.
        before_version = self.store.run_record(run_id)["version"]
        retried = self.supervisor.start_command("retry-once", run_id, None, None, None, None,
                                                before_version, retry=True)
        self.assertIn(retried["status"], {"running_explore", "dreaming", "review_ready"})
        final = self.wait_for_status(run_id, {"review_ready", "failed"})
        self.assertEqual(final["status"], "review_ready", final["metadata"])
        stable_version = final["version"]
        duplicate = self.supervisor.start_command("retry-once", run_id, None, None, None, None,
                                                  before_version, retry=True)
        self.assertEqual(duplicate["run_id"], run_id)
        self.assertEqual(self.store.run_record(run_id)["version"], stable_version)
        self.assertNotIn(run_id, self.supervisor._children)

    def test_cleanup_manifest_path_is_checked_and_hundred_runs_reap_cleanly(self):
        for index in range(100):
            run_id = f"cleanup-{index:03d}"
            layout = create_session_layout(self.runtime, run_id)
            root = Path(layout.runtime_root)
            self.store.create_run(run_id, status="completed", task_id=None,
                                  metadata={"isolated_workspace": layout.sessions["C"].root,
                                            "runtime_root": str(root)})
            result = self.supervisor.cleanup_run(run_id)
            self.assertFalse(root.exists())
            self.assertFalse(result["metadata"].get("cleanup_pending", True))
        with self.assertRaises(Exception):
            self.supervisor.cleanup_run("../escape")
        self.assertFalse(self.supervisor._children)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs WHERE run_id LIKE 'cleanup-%'").fetchone()[0], 100)


@unittest.skipUnless(strong_backend_available(), "requires the project's rootless strong sandbox")
class EvaluatorPrivacyTests(unittest.TestCase):
    def test_host_path_and_hidden_expected_value_are_not_readable_by_candidate(self):
        from dreamloop.tasks.base import Task
        with tempfile.TemporaryDirectory(prefix="dreamloop-private-marker-") as td:
            marker = Path(td) / "private-fixtures.json"
            marker.write_text("CONFIDENTIAL_EXPECTED_VALUE_93d4", encoding="utf-8")
            cfg = {"workbench": {"hidden_paths": [td]}}
            task = Task("private-test", "code", "read marker", {
                "entry_point": "read_marker", "fixtures": [{"args": [], "expected": "CONFIDENTIAL_EXPECTED_VALUE_93d4"}]})
            candidate = f"def read_marker():\n    return open({str(marker)!r}, encoding='utf-8').read()\n"
            result = WorkbenchEvaluator(cfg).evaluate(candidate, task)
            self.assertEqual(result.verdict, "fail")
            self.assertEqual(result.score, 0.0)
            self.assertNotIn("CONFIDENTIAL_EXPECTED_VALUE_93d4", result.diagnostics)


class _FakeProcess:
    def __init__(self, pid, returncode=-15):
        self.pid = pid
        self.returncode = returncode
        self.stdout = None

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode


class WorkbenchLifecycleRegressionTests(unittest.TestCase):
    """No sandbox/worker/API calls: deterministic persistence and ownership races."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = WorkbenchStore(self.root / "state.sqlite", self.root / "blobs")
        config = self.root / "config.yaml"
        config.write_text("{}", encoding="utf-8")
        self.supervisor = ProcessSupervisor(self.store, ROOT, config, self.root / "runtime")
        self.store.create_task("task", request="offline lifecycle", status="running_explore", metadata={"run_id": "run"})
        self.store.create_run("run", status="running_explore", task_id="task", metadata={"input_hash": "pinned"})

    def tearDown(self):
        with patch.object(self.supervisor, "_terminate"), patch("dreamloop.workbench.processes._descendants", return_value=set()), patch("dreamloop.workbench.processes._signal_groups"):
            self.supervisor.shutdown(timeout=0)
        self.temp.cleanup()

    def entry(self, pid=99999991, returncode=-15):
        entry = {"process": _FakeProcess(pid, returncode), "identity": "fake-identity",
                 "groups": {}, "log_path": self.root / "worker.log", "result": self.root / "result.json",
                 "checkpoint": self.root / "checkpoint.json"}
        self.supervisor._children["run"] = entry
        with self.store.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO run_processes VALUES(?,?,?,?,?,?)",
                ("run", pid, utc_now(), str(entry["log_path"]), "running", entry["identity"]))
        return entry

    def state(self):
        with self.store._connect() as conn:
            return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("tasks", "runs", "events", "task_events", "commands", "run_processes", "nodes")}

    def assert_aligned(self, status):
        self.assertEqual(self.store.task_record("task")["status"], status)
        self.assertEqual(self.store.run_record("run")["status"], status)

    def test_cancelled_watcher_does_not_fail_task_for_any_returncode(self):
        for rc in (-15, 0):
            with self.subTest(rc=rc):
                entry = self.entry(returncode=rc)
                if self.store.run_record("run")["status"] != "cancelled":
                    self.supervisor.state.cancel("run")
                before = self.store.task_record("task")
                self.supervisor._watch("run", entry)
                self.assert_aligned("cancelled")
                self.assertEqual(self.store.task_record("task"), before)
                self.assertNotIn("run", self.supervisor._children)
                self.assertFalse(any(event["event_type"] == "run.worker_failed" for event in self.store.events_after("run")))

    def test_old_watcher_cannot_remove_retry_or_update_its_process_row(self):
        old = self.entry()
        self.supervisor.state.cancel("run")
        self.supervisor.state.transition("run", "preparing_worktrees")
        self.supervisor.state.transition("run", "running_explore")
        new = self.entry(pid=99999992, returncode=None)
        before = self.state()
        self.supervisor._watch("run", old)
        self.assertIs(self.supervisor._children["run"], new)
        self.assertEqual(self.state(), before)
        self.assert_aligned("running_explore")

    def test_cancel_detaches_old_child_before_retry_while_watcher_waits(self):
        old = self.entry()
        reached_wait = threading.Event()
        original_wait = old["process"].wait
        def wait(timeout=None):
            reached_wait.set()
            return original_wait(timeout)
        old["process"].wait = wait
        with self.supervisor._lock:
            watcher = threading.Thread(target=self.supervisor._watch, args=("run", old))
            watcher.start()
            self.assertTrue(reached_wait.wait(timeout=5))
            with patch.object(self.supervisor, "_terminate"):
                cancelled = self.supervisor.control_command("cancel", "run", "cancel", 1)
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertNotIn("run", self.supervisor._children)
            self.supervisor.state.transition("run", "preparing_worktrees")
            self.supervisor.state.transition("run", "running_explore")
            new = self.entry(pid=99999992)
        watcher.join(timeout=5)
        self.assertFalse(watcher.is_alive())
        self.assertIs(self.supervisor._children["run"], new)
        self.assert_aligned("running_explore")

    def test_recover_updates_orphan_task_process_and_command(self):
        self.entry()
        self.supervisor._children.clear()
        with self.store.transaction() as conn:
            conn.execute("INSERT INTO commands VALUES(?,?,?,?,?)", ("unfinished", "run", "start:x", '{"_pending":true}', utc_now()))
        self.supervisor.recover()
        self.assert_aligned("failed")
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM run_processes").fetchone()[0], "interrupted")
            self.assertEqual(json.loads(conn.execute("SELECT result_json FROM commands").fetchone()[0])["error"], "command_interrupted")
        before = self.state()
        self.supervisor.recover()
        self.assertEqual(self.state(), before)

    def test_recover_active_run_without_process_row(self):
        self.supervisor.recover()
        self.assert_aligned("failed")

    def test_recover_distinguishes_user_cancel_from_shutdown(self):
        self.supervisor.state.transition("run", "cancelling")
        self.supervisor.recover()
        self.assert_aligned("cancelled")
        self.supervisor.state.transition("run", "preparing_worktrees")
        self.supervisor.state.transition("run", "running_explore")
        self.store.patch_run_metadata("run", {"stop_reason": "server_shutdown"})
        self.supervisor.state.transition("run", "cancelling")
        self.supervisor.recover()
        self.assert_aligned("failed")

    def test_shutdown_updates_task_and_process_without_watcher(self):
        self.entry()
        with patch.object(self.supervisor, "_terminate"), patch("dreamloop.workbench.processes._descendants", return_value=set()), patch("dreamloop.workbench.processes._signal_groups"):
            self.supervisor.shutdown(timeout=0)
        self.assert_aligned("failed")
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM run_processes").fetchone()[0], "interrupted")
        before = self.state()
        self.supervisor.shutdown(timeout=0)
        self.assertEqual(self.state(), before)

    def test_worker_failure_is_atomic_and_marks_process_failed(self):
        entry = self.entry(returncode=1)
        self.supervisor._watch("run", entry)
        self.assert_aligned("failed")
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM run_processes").fetchone()[0], "failed")

    def test_recovery_event_failure_rolls_back_task_run_process(self):
        self.entry()
        self.supervisor._children.clear()
        with self.store.transaction() as conn:
            conn.execute("""CREATE TRIGGER fail_recovery BEFORE INSERT ON task_events
                BEGIN SELECT RAISE(ABORT, 'injected_failure'); END""")
        before = self.state()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected_failure"):
            self.supervisor.recover()
        self.assertEqual(self.state(), before)

    def test_worker_cpu_only_environment_is_forced_and_credentials_are_filtered(self):
        with patch.dict(os.environ, {"DREAMLOOP_CPU_ONLY": "1", "CUDA_VISIBLE_DEVICES": "0,1",
                                     "DREAMLOOP_API_KEY": "offline-do-not-forward"}):
            env = self.supervisor._worker_env({"harness": {"id": "mock"}})
        self.assertEqual(env["DREAMLOOP_CPU_ONLY"], "1")
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "")
        self.assertNotIn("DREAMLOOP_API_KEY", env)

    def test_new_job_pins_newly_deployed_policy_and_changes_input_hash(self):
        from dreamloop.workbench.policy_store import PolicyStore
        from dreamloop.workbench.prompts import digest
        manifest = {"baseline_blob": self.store.blobs.put("def total(values): return 0"),
                    "evaluator_blob": self.store.blobs.put("{}")}
        manifest_ref = self.store.blobs.put(json.dumps(manifest))
        engine_ref = self.store.blobs.put(json.dumps({"id": "task", "domain": "code", "prompt": "offline", "meta": {}}))
        task = self.store.task_record("task")
        self.store.update_task("task", task["status"], task["version"], metadata_patch={
            "confirmed": True, "manifest_ref": manifest_ref, "engine_task_ref": engine_ref,
            "harness_id": "mock", "model_id": "offline-demo-v1", "reasoning_effort": "default"})
        run = self.store.patch_run_metadata("run", {"task_manifest_ref": manifest_ref})
        policy_store = PolicyStore(self.store)
        original = self.supervisor._job(run, 1, 1)
        replacement = original["policy"]["source"] + "\n# selected replacement generation\n"
        deployed = policy_store.promote(replacement, expected_ref=original["policy"]["ref"], run_id="run")
        self.assertEqual(deployed["status"], "deployed")
        updated = self.supervisor._job(run, 1, 1)
        self.assertEqual(updated["policy"]["source"], replacement)
        self.assertEqual(updated["policy"]["ref"], deployed["ref"])
        self.assertEqual(updated["policy"]["generation"], deployed["generation"])
        self.assertNotEqual(updated["input_hash"], original["input_hash"])
        expected = dict(updated)
        recorded_hash = expected.pop("input_hash")
        self.assertEqual(recorded_hash, digest(json.dumps(expected, ensure_ascii=False, sort_keys=True)))

    def test_policy_deployment_rolls_back_with_run_completion(self):
        from dreamloop.discovery import DiscoveryTree
        from dreamloop.workbench.policy_store import PolicyStore
        policies = PolicyStore(self.store)
        original = policies.current()
        replacement = original["source"] + "\n# must not publish on rollback\n"
        self.store.patch_run_metadata("run", {"policy_input_ref": original["ref"]})
        entry = self.entry(returncode=0)
        payload = {"input_hash": "pinned", "policy_input_ref": original["ref"],
                   "tree": DiscoveryTree.new("run", Task("task", "code", "offline")).to_dict(),
                   "dream": {"selected": "revision"}, "prompt_provenance": [], "policy": replacement}
        entry["result"].write_text(json.dumps(payload))
        with self.store.transaction() as conn:
            conn.execute("CREATE TRIGGER fail_deployment BEFORE INSERT ON events WHEN NEW.event_type='run.policy_deployment' BEGIN SELECT RAISE(ABORT, 'deployment_failed'); END")
        self.supervisor._watch("run", entry)
        self.assert_aligned("failed")
        self.assertEqual(policies.current()["ref"], original["ref"])
        self.assertNotIn("policy_blob", self.store.run_record("run")["metadata"])
        self.assertFalse(self.store.topology("run"))

    def test_successful_watcher_tolerates_policy_cas_conflict(self):
        from dreamloop.discovery import DiscoveryTree
        from dreamloop.workbench.policy_store import PolicyStore
        current = PolicyStore(self.store).current()
        self.store.patch_run_metadata("run", {"policy_input_ref": current["ref"]})
        entry = self.entry(returncode=0)
        tree = DiscoveryTree.new("run", Task("task", "code", "offline"))
        payload = {"input_hash": "pinned", "policy_input_ref": current["ref"], "tree": tree.to_dict(),
            "dream": {"selected": "revision"}, "prompt_provenance": [], "policy": current["source"]}
        entry["result"].write_text(json.dumps(payload), encoding="utf-8")
        conflict = {"status": "conflict", "ref": current["ref"], "generation": 1}
        with patch.object(PolicyStore, "promote", return_value=conflict) as promote:
            self.supervisor._watch("run", entry)
        self.assertEqual(promote.call_count, 1)
        self.assertEqual(promote.call_args.args, (payload["policy"],))
        self.assertEqual(promote.call_args.kwargs["expected_ref"], current["ref"])
        self.assertEqual(promote.call_args.kwargs["run_id"], "run")
        self.assertIn("conn", promote.call_args.kwargs)
        self.assert_aligned("review_ready")
        self.assertEqual(self.store.run_record("run")["metadata"]["policy_deployment"], conflict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
