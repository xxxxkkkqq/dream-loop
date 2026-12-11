"""Re-run authoritative evaluation before promotion; merge only emits a patch blob."""
from __future__ import annotations

import difflib
import hashlib
import json
import uuid

from ..tasks.base import Task
from .evaluation import WorkbenchEvaluator
from .persistence import WorkbenchStore, utc_now
from .supervisor import RunSupervisor


class ReviewError(ValueError):
    pass


def _review_id():
    return "review_" + uuid.uuid4().hex[:16]


class ReviewService:
    def __init__(self, store: WorkbenchStore, config=None):
        self.store = store
        self.config = config or {}
        self.supervisor = RunSupervisor(store)

    def _node(self, run_id, node_id, *, conn=None):
        node = self.store.node_detail(run_id, node_id, conn=conn)
        if node is None:
            raise ReviewError("node_not_found")
        return node

    def _verify(self, run, node):
        if not run.get("task_id"):
            raise ReviewError("task_manifest_missing")
        task_record = self.store.task_record(run["task_id"])
        if task_record is None:
            raise ReviewError("task_manifest_missing")
        metadata = task_record["metadata"]
        manifest = metadata.get("manifest", {})
        if run["metadata"].get("task_manifest_ref") != metadata.get("manifest_ref"):
            raise ReviewError("manifest_binding_mismatch")
        try:
            raw = self.store.blobs.get(metadata["engine_task_ref"])
            engine = json.loads(raw)
            if "sha256:" + hashlib.sha256(raw).hexdigest() != metadata["engine_task_ref"]:
                raise ValueError("engine_task_hash_mismatch")
            hidden = [str(self.store.db_path.parent), str(self.store.blobs.root)]
            config = {"workbench": {"hidden_paths": hidden}}
            task = Task(**engine)
            result = WorkbenchEvaluator(config).evaluate(node["artifact"], task)
        except Exception as exc:
            raise ReviewError("evaluator_unavailable:" + type(exc).__name__) from exc
        return result, manifest

    def _command(self, action, run_id, target, expected, actor, command_id, *, conn):
        signature = "review:" + hashlib.sha256(json.dumps(
            {"action": action, "run_id": run_id, "target": target, "expected_version": expected, "actor": actor},
            sort_keys=True).encode()).hexdigest()
        # Old clients need no new argument. Versioned mutations replay deterministically;
        # an unversioned probe remains an explicit request to re-evaluate.
        if command_id is None:
            command_id = "review-" + (uuid.uuid4().hex if action == "probe" and expected is None else signature[7:])
        previous = self.store.command_result(command_id, run_id, signature, conn=conn)
        return command_id, signature, previous

    def _snapshot(self, conn, run_id, node_id):
        run = self.store.run_record(run_id, conn=conn)
        if run is None:
            raise ReviewError("run_not_reviewable")
        node = self._node(run_id, node_id, conn=conn)
        task = self.store.task_record(run["task_id"], conn=conn) if run["task_id"] else None
        review = self.store.review_for_node(run_id, node_id, conn=conn)
        return run, node, task, review

    def _check_snapshot(self, conn, run, node, task):
        current = self.store.run_record(run["run_id"], conn=conn)
        if current != run:
            raise ReviewError("version_conflict")
        if task is not None and self.store.task_record(task["task_id"], conn=conn) != task:
            raise ReviewError("version_conflict")
        current_node = conn.execute("SELECT artifact_blob FROM nodes WHERE run_id=? AND node_id=?",
                                    (run["run_id"], node["node_id"])).fetchone()
        if current_node is None or current_node["artifact_blob"] != node["artifact_blob"]:
            raise ReviewError("candidate_changed")

    def _checked_review(self, conn, review_id, expected_version, statuses, error):
        review = self.store.review_record(review_id, conn=conn)
        if review is None:
            raise ReviewError("review_not_found")
        if int(review["version"]) != int(expected_version):
            raise ReviewError("version_conflict")
        if review["status"] not in statuses:
            raise ReviewError(error)
        return review

    def probe(self, run_id, node_id, *, actor="user", command_id=None, expected_version=None):
        expected = None if expected_version is None else int(expected_version)
        with self.store.transaction() as conn:
            command_id, signature, previous = self._command("probe", run_id, node_id, expected, actor, command_id, conn=conn)
            if previous is not None:
                return previous
            run, node, task, review = self._snapshot(conn, run_id, node_id)
        if run["status"] not in {"review_ready", "probe_gate", "promoted", "merge_pending"}:
            raise ReviewError("run_not_reviewable")
        version = review["version"] if review else 0
        if expected is not None and expected != version:
            raise ReviewError("version_conflict")
        result, manifest = self._verify(run, node)
        metadata = {"score": result.score, "verdict": result.verdict,
                    "formal_pass": result.verdict == "pass", "evaluator_diagnostics": result.diagnostics[:500],
                    "artifact_sha256": "sha256:" + hashlib.sha256(node["artifact"].encode()).hexdigest(),
                    "baseline_blob": manifest["baseline_blob"],
                    "baseline_sha256": "sha256:" + hashlib.sha256(self.store.blobs.get(manifest["baseline_blob"])).hexdigest(),
                    "evaluator_blob": manifest["evaluator_blob"], "statement_hash": manifest["statement_hash"],
                    "probed_at": utc_now(), "actor": actor}

        def operation(conn):
            self._check_snapshot(conn, run, node, task)
            current = self.store.review_for_node(run_id, node_id, conn=conn)
            if (current["version"] if current else 0) != version:
                raise ReviewError("version_conflict")
            status = "probe_gate" if result.verdict == "pass" else "rejected"
            if current:
                if current["status"] in {"promoted", "merge_pending", "merged", "archived"}:
                    if result.verdict != "pass" or current["metadata"].get("artifact_sha256") != metadata["artifact_sha256"]:
                        raise ReviewError("review_not_probeable")
                    status = current["status"]
                updated = self.store.update_review(current["review_id"], status, version,
                                                   {**current["metadata"], **metadata}, conn=conn)
            else:
                now = utc_now()
                review_id = _review_id()
                conn.execute("""INSERT INTO reviews(review_id,run_id,node_id,status,metadata_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""", (review_id, run_id, node_id, status, json.dumps(metadata, sort_keys=True), now, now))
                updated = self.store.review_record(review_id, conn=conn)
            self.store.append_event_auto(run_id, "review.probed", {"review_id": updated["review_id"], "node_id": node_id,
                "verdict": result.verdict, "formal_pass": result.verdict == "pass"}, actor=actor, conn=conn)
            return updated

        return self.store.execute_command(command_id, run_id, signature, None, operation)

    def promote(self, review_id, *, expected_version, actor="user", command_id=None):
        expected = int(expected_version)
        with self.store.transaction() as conn:
            review = self.store.review_record(review_id, conn=conn)
            if review is None:
                raise ReviewError("review_not_found")
            command_id, signature, previous = self._command("promote", review["run_id"], review_id, expected, actor, command_id, conn=conn)
            if previous is not None:
                return previous
            run, node, task, review = self._snapshot(conn, review["run_id"], review["node_id"])
        if review["version"] != expected:
            raise ReviewError("version_conflict")
        if review["status"] not in {"probe_gate", "reviewed"}:
            raise ReviewError("review_not_promotable")
        if run["status"] not in {"review_ready", "probe_gate"}:
            raise ReviewError("run_not_promotable")
        result, _ = self._verify(run, node)
        if result.verdict != "pass":
            raise ReviewError("formal_verdict_not_pass")
        if review["metadata"].get("verdict") != "pass":
            raise ReviewError("formal_probe_required")
        if review["metadata"].get("artifact_sha256") != "sha256:" + hashlib.sha256(node["artifact"].encode()).hexdigest():
            raise ReviewError("candidate_changed")

        def operation(conn):
            self._check_snapshot(conn, run, node, task)
            current = self._checked_review(conn, review_id, expected, {"probe_gate", "reviewed"}, "review_not_promotable")
            updated = self.store.update_review(review_id, "promoted", expected, current["metadata"], conn=conn)
            if run["status"] == "review_ready":
                self.supervisor._transition_conn(conn, run["run_id"], "probe_gate", actor, None)
            self.supervisor._transition_conn(conn, run["run_id"], "promoted", actor,
                {"review_id": review_id, "node_id": review["node_id"], "verdict": "pass"})
            self.store.append_event_auto(run["run_id"], "review.promoted", {"review_id": review_id,
                "node_id": review["node_id"]}, actor=actor, conn=conn)
            return updated

        return self.store.execute_command(command_id, run["run_id"], signature, None, operation)

    def patch_text(self, review):
        run = self.store.run_record(review["run_id"])
        node = self._node(review["run_id"], review["node_id"])
        task = self.store.task_record(run["task_id"])
        return self._patch_text(node, task)

    def _patch_text(self, node, task):
        manifest = task["metadata"]["manifest"]
        baseline = self.store.blobs.get(manifest["baseline_blob"]).decode("utf-8", "replace")
        suffix = ".lean" if task["metadata"]["source"] == "lean" else ".py"
        return "\n".join(difflib.unified_diff(baseline.splitlines(), node["artifact"].splitlines(),
                                              fromfile="a/solution" + suffix,
                                              tofile="b/solution" + suffix, lineterm="")) + "\n"

    def merge(self, review_id, *, expected_version, actor="user", command_id=None):
        expected = int(expected_version)
        with self.store.transaction() as conn:
            review = self.store.review_record(review_id, conn=conn)
            if review is None:
                raise ReviewError("review_not_found")
            command_id, signature, previous = self._command("merge", review["run_id"], review_id, expected, actor, command_id, conn=conn)
            if previous is not None:
                return previous
            run, node, task, review = self._snapshot(conn, review["run_id"], review["node_id"])
        if review["version"] != expected:
            raise ReviewError("version_conflict")
        if review["status"] != "promoted":
            raise ReviewError("review_not_promoted")
        if run["status"] != "promoted":
            raise ReviewError("run_not_promoted")
        if (task is None or run["metadata"].get("task_manifest_ref") != task["metadata"].get("manifest_ref")):
            raise ReviewError("manifest_binding_mismatch")
        if review["metadata"].get("artifact_sha256") != "sha256:" + hashlib.sha256(node["artifact"].encode()).hexdigest():
            raise ReviewError("candidate_changed")
        # Immutable, content-addressed blobs may be left unreferenced on rollback;
        # only this transaction publishes the patch reference and audit events.
        patch_ref = self.store.blobs.put(self._patch_text(node, task))

        def operation(conn):
            self._check_snapshot(conn, run, node, task)
            current = self._checked_review(conn, review_id, expected, {"promoted"}, "review_not_promoted")
            metadata = {**current["metadata"], "patch_blob": patch_ref,
                        "artifact_kind": "unified-diff", "merge_mode": "human_apply_only", "actor": actor}
            updated = self.store.update_review(review_id, "merge_pending", expected, metadata, conn=conn)
            self.supervisor._transition_conn(conn, run["run_id"], "merge_pending", actor,
                {"review_id": review_id, "patch_blob": patch_ref, "artifact_kind": "unified-diff"})
            self.store.append_event_auto(run["run_id"], "review.patch_artifact_created", {"review_id": review_id,
                "patch_blob": patch_ref, "kind": "unified-diff", "repository_modified": False},
                blob_refs=(patch_ref,), actor=actor, conn=conn)
            return updated

        return self.store.execute_command(command_id, run["run_id"], signature, None, operation)
