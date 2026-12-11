"""Phase 1 persistence and legacy import checks."""
import json
import os
import sys
import tempfile
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.discovery import DiscoveryTree
from dreamloop.tasks.base import Task
from dreamloop.workbench.persistence import WorkbenchStore, import_legacy_jsonl
from dreamloop.workbench.supervisor import InvalidTransition, RunSupervisor
from dreamloop.workbench.api import ReadOnlyWorkbenchAPI


def main():
    with tempfile.TemporaryDirectory() as td:
        store = WorkbenchStore(os.path.join(td, "state.sqlite"), os.path.join(td, "blobs"))
        blob = store.blobs.put("hello")
        assert store.blobs.get(blob) == b"hello"
        tree = DiscoveryTree.new("tree-a", Task("task-a", "code", "prompt"), 0.0)
        tree.add_child("r", "snapshot", "artifact", "diagnostic", .75, False, "assert")
        source = os.path.join(td, "trees.jsonl")
        with open(source, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(tree.to_dict()) + "\n")
        assert import_legacy_jsonl(source, store) == 1
        assert import_legacy_jsonl(source, store) == 0
        nodes = store.topology("tree-a")
        assert [(n["node_id"], n["parent_id"], n["score"]) for n in nodes] == [("r", None, 0.0), ("n1", "r", .75)]
        detail = store.node_detail("tree-a", "n1")
        assert detail["artifact"] == "artifact" and detail["diagnostics"] == "diagnostic"
        events = store.events_after("tree-a")
        assert len(events) == 1 and events[0]["summary"]["best_score"] == .75
        page = store.events_after("tree-a", sequence=0, limit=1)
        assert page[0]["sequence"] == 1
        assert store.events_after("tree-a", sequence=page[-1]["sequence"]) == []

        api = ReadOnlyWorkbenchAPI(store)
        captured = {}
        def start_response(status, headers):
            captured["status"] = status
        body = b"".join(api({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/runs/tree-a/topology",
                              "QUERY_STRING": "limit=1", "CONTENT_LENGTH": "0"}, start_response))
        page_json = json.loads(body)
        assert captured["status"] == "200 OK" and len(page_json["items"]) == 1
        assert page_json["next_cursor"] == "r"
        assert api({"REQUEST_METHOD": "POST", "PATH_INFO": "/api/runs", "CONTENT_LENGTH": "0"}, start_response)[0]
        assert captured["status"] == "405 Method Not Allowed"

        store.create_run("run-control", status="running_explore")
        supervisor = RunSupervisor(store)
        checkpoint = supervisor.checkpoint("run-control", {"round": 3, "tree": "tree-a"})
        assert supervisor.load_checkpoint(checkpoint) == {"round": 3, "tree": "tree-a"}
        assert supervisor.pause("run-control")["status"] == "paused"
        assert supervisor.resume("run-control")["status"] == "running_explore"
        assert supervisor.cancel("run-control")["status"] == "cancelled"
        try:
            supervisor.transition("run-control", "running_explore")
        except InvalidTransition:
            pass
        else:
            raise AssertionError("illegal transition accepted")
    print("workbench persistence self-test OK")


class PersistenceTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = WorkbenchStore(os.path.join(self.temp.name, "state.sqlite"), os.path.join(self.temp.name, "blobs"))
        self.store.create_task("task", request="offline", status="running_explore", metadata={"run_id": "run"})
        self.store.create_run("run", status="running_explore", task_id="task")
        self.supervisor = RunSupervisor(self.store)

    def tearDown(self):
        self.temp.cleanup()

    def state(self):
        with self.store._connect() as conn:
            return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("tasks", "runs", "events", "task_events", "commands", "nodes")}

    def test_cancel_command_is_atomic_and_replays_final_result(self):
        result = self.supervisor.cancel_command("cancel", "run", 1)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.store.task_record("task")["status"], "cancelled")
        before = self.state()
        self.assertEqual(self.supervisor.cancel_command("cancel", "run", 1), result)
        self.assertEqual(before, self.state())
        self.assertEqual([event["summary"]["to"] for event in self.store.events_after("run")], ["cancelling", "cancelled"])

    def test_task_event_failure_rolls_back_transition_and_command(self):
        with self.store.transaction() as conn:
            conn.execute("""CREATE TRIGGER fail_task_event BEFORE INSERT ON task_events
                BEGIN SELECT RAISE(ABORT, 'injected_failure'); END""")
        before = self.state()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected_failure"):
            self.supervisor.transition_command("pause", "run", "paused", 1)
        self.assertEqual(self.state(), before)

    def test_run_event_failure_rolls_back_transition_and_command(self):
        with self.store.transaction() as conn:
            conn.execute("""CREATE TRIGGER fail_run_event BEFORE INSERT ON events
                BEGIN SELECT RAISE(ABORT, 'injected_failure'); END""")
        before = self.state()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected_failure"):
            self.supervisor.transition_command("pause", "run", "paused", 1)
        self.assertEqual(self.state(), before)

    def test_concurrent_transition_commands_have_one_winner(self):
        barrier = threading.Barrier(2)
        def mutate(index):
            barrier.wait(timeout=10)
            try:
                return self.supervisor.transition_command(f"pause-{index}", "run", "paused", 1)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(mutate, range(2)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("version_conflict", results)
        self.assertEqual(self.store.task_record("task")["status"], "paused")
        self.assertEqual(len(self.store.events_after("run")), 1)

    def test_command_is_bound_to_run_and_action(self):
        self.supervisor.transition_command("pause", "run", "paused", 1)
        self.store.create_run("other", status="running_explore")
        with self.assertRaisesRegex(ValueError, "command_id_conflict"):
            self.supervisor.transition_command("pause", "other", "paused", 1)
        with self.assertRaisesRegex(ValueError, "command_id_conflict"):
            self.supervisor.transition_command("pause", "run", "running_explore", 2)

    def test_old_run_transition_does_not_overwrite_new_run_task(self):
        self.supervisor.transition("run", "failed")
        self.store.create_run("new-run", status="running_explore", task_id="task")
        task = self.store.task_record("task")
        self.store.update_task("task", "running_explore", task["version"], metadata_patch={"run_id": "new-run"})
        before = self.store.task_record("task")
        self.supervisor.transition("run", "archived")
        self.assertEqual(self.store.task_record("task"), before)

    def test_caller_transaction_rolls_back_tree_nodes_and_events(self):
        tree = DiscoveryTree.new("run", Task("task", "code", "offline"))
        tree.add_child("r", "snapshot", "artifact", "diagnostic", .75, False, "assert")
        before = self.state()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.store.transaction() as conn:
                self.store.ingest_tree("run", tree, conn=conn)
                self.store.patch_run_metadata("run", {"best_score": .75}, conn=conn)
                self.supervisor._transition_conn(conn, "run", "review_ready", "test", None)
                raise RuntimeError("abort")
        self.assertEqual(self.state(), before)


if __name__ == "__main__":
    main()
    unittest.main(verbosity=2)
