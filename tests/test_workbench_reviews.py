"""Review promotion requires a real, repeatable evaluator verdict."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.workbench.api import WorkbenchAPI
from dreamloop.workbench.persistence import WorkbenchStore


def call(app, method, path, payload=None):
    raw = json.dumps(payload or {}).encode()
    captured = {}
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "",
               "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw),
               "HTTP_ACCEPT": "application/json"}
    def start(status, headers): captured["status"] = status
    body = b"".join(app(environ, start))
    return captured["status"], json.loads(body or b"{}")


class ReviewVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.store = WorkbenchStore(os.path.join(self.root, "state.sqlite"), os.path.join(self.root, "blobs"))
        self.task_id = "task_review"
        self.run_id = "run_review"
        self.fixtures = [{"args": [[1, -3, 7]], "expected": 5}, {"args": [[]], "expected": 0}, {"args": [[10]], "expected": 10}]
        self.engine = {"id": self.task_id, "domain": "code", "prompt": "Return the sum.",
                       "meta": {"entry_point": "total", "fixtures": self.fixtures}}
        self.baseline = "def total(values):\n    result = 0\n    for value in values:\n        result += value\n    return result\n"
        self.candidate = "def total(values):\n    return sum(values)\n"
        self.problem_ref = self.store.blobs.put(self.engine["prompt"])
        self.baseline_ref = self.store.blobs.put(self.baseline)
        self.engine_ref = self.store.blobs.put(json.dumps(self.engine, sort_keys=True, ensure_ascii=False))
        self.descriptor_ref = self.store.blobs.put(json.dumps({"kind": "python", "hidden": True,
            "schema_version": 1, "task_id": self.task_id, "evaluator": "json-function-v1",
            "fixture_count": len(self.fixtures), "engine_task_blob": self.engine_ref}, sort_keys=True))
        self.manifest = {"task_id": self.task_id, "version": 1, "kind": "python",
                         "problem_blob": self.problem_ref, "baseline_blob": self.baseline_ref,
                         "evaluator_blob": self.descriptor_ref, "statement_hash": "sha256:test",
                         "sanity": {"status": "passed"}, "human_gate": True}
        self.manifest_ref = self.store.blobs.put(json.dumps(self.manifest, sort_keys=True, ensure_ascii=False))
        metadata = {"manifest": self.manifest, "manifest_ref": self.manifest_ref,
                    "engine_task_ref": self.engine_ref, "evaluator_summary": {"kind": "python", "hidden": True},
                    "source": "python", "harness_id": "mock", "model_id": "offline-demo-v1",
                    "reasoning_effort": "default", "offline_demo": True, "confirmed": True}
        self.store.create_task(self.task_id, request="review demo", status="review_ready",
                               human_gate=True, metadata=metadata)
        self.store.create_run(self.run_id, status="review_ready", task_id=self.task_id,
                              metadata={"task_manifest_ref": self.manifest_ref})
        self.store.upsert_node(self.run_id, {"node_id": "n1", "created_order": 1, "parent_id": "r",
            "score": 0.75, "evaluated": True, "artifact": self.candidate,
            "diagnostics": "candidate observation", "summary": "candidate result"})
        self.app = WorkbenchAPI(self.store)

    def tearDown(self):
        self.temp.cleanup()

    def test_probe_revalidates_candidate_and_hides_fixtures(self):
        status, review = call(self.app, "POST", f"/api/runs/{self.run_id}/reviews/probe", {"node_id": "n1"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(review["status"], "probe_gate")
        self.assertEqual(review["metadata"]["verdict"], "pass")
        self.assertEqual(review["metadata"]["formal_pass"], True)
        self.assertNotIn("fixtures", json.dumps(review))
        self.assertNotIn("expected", json.dumps(review))
        self.assertEqual(self.store.blobs.get(self.manifest["baseline_blob"]).decode(), self.baseline)

    def test_probe_rejects_positive_score_with_wrong_answer(self):
        wrong = "def total(values):\n    return 42\n"
        self.store.upsert_node(self.run_id, {"node_id": "n2", "created_order": 2, "parent_id": "r",
            "score": 0.99, "evaluated": True, "artifact": wrong, "diagnostics": ""})
        status, review = call(self.app, "POST", f"/api/runs/{self.run_id}/reviews/probe", {"node_id": "n2"})
        self.assertEqual(status, "200 OK")
        self.assertEqual(review["status"], "rejected")
        self.assertEqual(review["metadata"]["verdict"], "fail")
        self.assertFalse(review["metadata"]["formal_pass"])
        status, payload = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote",
                              {"expected_version": review["version"]})
        self.assertEqual(status, "409 Conflict")
        self.assertEqual(payload["error"], "review_not_promotable")

    def test_legacy_seeded_review_cannot_bypass_reverification_or_binding(self):
        wrong = "def total(values):\n    return 0\n"
        self.store.upsert_node(self.run_id, {"node_id": "n3", "created_order": 3, "parent_id": "r",
            "score": 0.7, "evaluated": True, "artifact": wrong, "diagnostics": "looks fine"})
        status, review = call(self.app, "POST", f"/api/runs/{self.run_id}/reviews/probe", {"node_id": "n3"})
        self.assertEqual(status, "200 OK")
        review = self.store.review_record(review["review_id"])
        with self.store.transaction() as conn:
            conn.execute("UPDATE reviews SET status='probe_gate',metadata_json=? WHERE review_id=?",
                         (json.dumps({"verdict": "pass", "formal_pass": True}), review["review_id"]))
        status, payload = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote",
                              {"expected_version": review["version"]})
        self.assertEqual(status, "409 Conflict")
        self.assertEqual(payload["error"], "formal_verdict_not_pass")

    def test_valid_result_emits_human_apply_only_patch(self):
        status, review = call(self.app, "POST", f"/api/runs/{self.run_id}/reviews/probe", {"node_id": "n1"})
        self.assertEqual(status, "200 OK")
        status, promoted = call(self.app, "POST", f"/api/reviews/{review['review_id']}/promote",
                                {"expected_version": review["version"]})
        self.assertEqual(status, "200 OK")
        self.assertEqual(promoted["status"], "promoted")
        self.assertEqual(self.store.run_record(self.run_id)["status"], "promoted")
        status, pending = call(self.app, "POST", f"/api/reviews/{review['review_id']}/merge",
                               {"expected_version": promoted["version"]})
        self.assertEqual(status, "200 OK")
        self.assertEqual(pending["status"], "merge_pending")
        self.assertEqual(pending["metadata"]["artifact_kind"], "unified-diff")
        self.assertTrue(pending["metadata"]["patch_blob"].startswith("sha256:"))
        patch = self.store.blobs.get(pending["metadata"]["patch_blob"]).decode()
        self.assertIn("--- a/solution.py\n+++ b/solution.py", patch)
        self.assertNotEqual(patch, self.candidate)
        self.assertEqual(self.store.run_record(self.run_id)["status"], "merge_pending")


class ReviewTransactionTests(unittest.TestCase):
    setUp = ReviewVerificationTests.setUp
    tearDown = ReviewVerificationTests.tearDown

    def verifier(self, barrier=None):
        def verify(run, node):
            if barrier:
                barrier.wait(timeout=10)
            return SimpleNamespace(score=1.0, verdict="pass", diagnostics="offline test"), self.manifest
        return patch.object(self.app.reviews, "_verify", side_effect=verify)

    def probe(self, **kwargs):
        with self.verifier():
            return self.app.reviews.probe(self.run_id, "n1", **kwargs)

    def promoted(self):
        review = self.probe()
        with self.verifier():
            return self.app.reviews.promote(review["review_id"], expected_version=review["version"])

    def database_state(self):
        with self.store._connect() as conn:
            return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("reviews", "runs", "tasks", "events", "task_events", "commands")}

    def fail_event(self, event):
        with self.store.transaction() as conn:
            conn.execute(f"""CREATE TRIGGER fail_review_event BEFORE INSERT ON events
                WHEN NEW.event_type='{event}' BEGIN SELECT RAISE(ABORT, 'injected_failure'); END""")

    def test_probe_idempotency_skips_evaluator_and_events(self):
        review = self.probe(command_id="probe-once")
        before = self.database_state()
        with patch.object(self.app.reviews, "_verify", side_effect=AssertionError("must not evaluate again")):
            duplicate = self.app.reviews.probe(self.run_id, "n1", command_id="probe-once")
        self.assertEqual(duplicate, review)
        self.assertEqual(before, self.database_state())

    def test_promote_and_merge_replay_survive_later_state(self):
        review = self.probe()
        with self.verifier():
            promoted = self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="promote-once")
        self.assertEqual(self.store.task_record(self.task_id)["status"], "promoted")
        pending = self.app.reviews.merge(review["review_id"], expected_version=promoted["version"], command_id="merge-once")
        self.assertEqual(self.store.task_record(self.task_id)["status"], "merge_pending")
        before = self.database_state()
        with patch.object(self.app.reviews, "_verify", side_effect=AssertionError("must not evaluate again")):
            self.assertEqual(self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="promote-once"), promoted)
            self.assertEqual(self.app.reviews.merge(review["review_id"], expected_version=promoted["version"], command_id="merge-once"), pending)
        self.assertEqual(before, self.database_state())

    def test_default_command_id_preserves_old_call_signature(self):
        review = self.probe()
        with self.verifier():
            promoted = self.app.reviews.promote(review["review_id"], expected_version=review["version"])
        before = self.database_state()
        with patch.object(self.app.reviews, "_verify", side_effect=AssertionError("must replay")):
            self.assertEqual(self.app.reviews.promote(review["review_id"], expected_version=review["version"]), promoted)
        self.assertEqual(before, self.database_state())

    def test_command_id_is_bound_to_action_target_and_version(self):
        review = self.probe(command_id="bound-id")
        with self.assertRaisesRegex(ValueError, "command_id_conflict"):
            self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="bound-id")
        with self.assertRaisesRegex(ValueError, "command_id_conflict"):
            self.app.reviews.probe(self.run_id, "n1", command_id="bound-id", expected_version=review["version"])
        with self.assertRaisesRegex(ValueError, "command_id_conflict"):
            self.app.reviews.probe(self.run_id, "different-node", command_id="bound-id")

    def test_invalid_command_ids_are_rejected_before_evaluation(self):
        with patch.object(self.app.reviews, "_verify", side_effect=AssertionError("must not evaluate")):
            for command in ("", [], "x" * 161):
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, "invalid_command_id"):
                    self.app.reviews.probe(self.run_id, "n1", command_id=command)

    def test_probe_promote_and_merge_roll_back_all_state_and_commands(self):
        for action, event in (("probe", "review.probed"), ("promote", "review.promoted"), ("merge", "review.patch_artifact_created")):
            with self.subTest(action=action):
                review = self.store.review_for_node(self.run_id, "n1")
                before = self.database_state()
                self.fail_event(event)
                def mutate():
                    if action == "probe":
                        return self.app.reviews.probe(self.run_id, "n1", command_id="rollback-probe")
                    return getattr(self.app.reviews, action)(review["review_id"], expected_version=review["version"], command_id="rollback-" + action)
                with self.verifier(), self.assertRaisesRegex(sqlite3.IntegrityError, "injected_failure"):
                    mutate()
                self.assertEqual(before, self.database_state())
                with self.store.transaction() as conn:
                    conn.execute("DROP TRIGGER fail_review_event")
                with self.verifier():
                    mutate()

    def test_task_event_failure_rolls_back_review_and_run(self):
        review = self.probe()
        before = self.database_state()
        with self.store.transaction() as conn:
            conn.execute("""CREATE TRIGGER fail_task_event BEFORE INSERT ON task_events
                BEGIN SELECT RAISE(ABORT, 'injected_task_failure'); END""")
        with self.verifier(), self.assertRaisesRegex(sqlite3.IntegrityError, "injected_task_failure"):
            self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="task-event-rollback")
        self.assertEqual(before, self.database_state())

    def test_concurrent_promote_uses_cas_and_one_atomic_winner(self):
        review = self.probe()
        barrier = threading.Barrier(2)
        def promote(index):
            try:
                return self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id=f"promote-{index}")
            except ValueError as exc:
                return str(exc)
        with self.verifier(barrier), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(promote, range(2)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("version_conflict", results)
        self.assertEqual(self.store.review_record(review["review_id"])["version"], review["version"] + 1)
        self.assertEqual(self.store.run_record(self.run_id)["status"], "promoted")
        self.assertEqual(self.store.task_record(self.task_id)["status"], "promoted")
        events = self.store.events_after(self.run_id)
        self.assertEqual(sum(event["event_type"] == "review.promoted" for event in events), 1)

    def test_concurrent_same_command_replays_instead_of_conflicting(self):
        review = self.probe()
        barrier = threading.Barrier(2)
        def promote(_):
            return self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="shared-command")
        with self.verifier(barrier), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(promote, range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(sum(e["event_type"] == "review.promoted" for e in self.store.events_after(self.run_id)), 1)

    def test_concurrent_merge_uses_cas_and_one_patch_event(self):
        review = self.promoted()
        original = self.app.reviews._patch_text
        barrier = threading.Barrier(2)
        def diff(node, task):
            barrier.wait(timeout=10)
            return original(node, task)
        def merge(index):
            try:
                return self.app.reviews.merge(review["review_id"], expected_version=review["version"], command_id=f"merge-{index}")
            except ValueError as exc:
                return str(exc)
        with patch.object(self.app.reviews, "_patch_text", side_effect=diff), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(merge, range(2)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("version_conflict", results)
        self.assertEqual(self.store.task_record(self.task_id)["status"], "merge_pending")
        self.assertEqual(sum(e["event_type"] == "review.patch_artifact_created" for e in self.store.events_after(self.run_id)), 1)

    def test_review_changed_during_verification_is_not_overwritten(self):
        review = self.probe()
        def verify(run, node):
            with self.store.transaction() as conn:
                self.store.update_review(review["review_id"], "rejected", review["version"], {"verdict": "fail"}, conn=conn)
            return SimpleNamespace(score=1, verdict="pass", diagnostics=""), self.manifest
        with patch.object(self.app.reviews, "_verify", side_effect=verify), self.assertRaisesRegex(ValueError, "version_conflict"):
            self.app.reviews.promote(review["review_id"], expected_version=review["version"], command_id="stale-promote")
        self.assertEqual(self.store.run_record(self.run_id)["status"], "review_ready")
        self.assertEqual(self.store.review_record(review["review_id"])["status"], "rejected")

    def test_candidate_changed_during_verification_is_not_promoted(self):
        review = self.probe()
        def verify(run, node):
            self.store.upsert_node(self.run_id, {"node_id": "n1", "artifact": "def total(values): return 99"})
            return SimpleNamespace(score=1, verdict="pass", diagnostics=""), self.manifest
        with patch.object(self.app.reviews, "_verify", side_effect=verify), self.assertRaisesRegex(ValueError, "candidate_changed"):
            self.app.reviews.promote(review["review_id"], expected_version=review["version"])
        self.assertEqual(self.store.run_record(self.run_id)["status"], "review_ready")

    def test_failed_reprobe_cannot_downgrade_a_promoted_review(self):
        review = self.promoted()
        before = self.database_state()
        with patch.object(self.app.reviews, "_verify", return_value=(SimpleNamespace(score=0, verdict="fail", diagnostics=""), self.manifest)):
            with self.assertRaisesRegex(ValueError, "review_not_probeable"):
                self.app.reviews.probe(self.run_id, "n1", command_id="failed-reprobe")
        self.assertEqual(before, self.database_state())


if __name__ == "__main__":
    unittest.main(verbosity=2)
