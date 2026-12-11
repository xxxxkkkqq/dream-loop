"""CPU-only regression, soak, adversarial sanity, library closed-loop, and worktree tests.

Run: DREAMLOOP_CPU_ONLY=1 CUDA_VISIBLE_DEVICES="" python3 -B tests/test_soak_and_upgrades.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dreamloop.evaluators.broker import Evaluation
from dreamloop.tasks.base import Task
from dreamloop.verifiers import lean_check
from dreamloop.verifiers.paper import sumdiff_verify
from dreamloop.workbench.api import WorkbenchAPI
from dreamloop.workbench.evaluation import WorkbenchEvaluator
from dreamloop.workbench.harness import HarnessError, LocalCLIHarness, capabilities, resolve
from dreamloop.workbench.library import LibraryService
from dreamloop.workbench.persistence import WorkbenchStore
from dreamloop.workbench.processes import ProcessSupervisor, _descendants
from dreamloop.workbench.sanity import SanityFailure, SanityGate
from dreamloop.workbench.supervisor import RunSupervisor
from dreamloop.workbench.worktrees import WorktreeManager


def _api_call(app, method, path, payload=None, query="", token="tok"):
    raw = json.dumps(payload).encode() if payload is not None else b""
    captured = {}
    env = {
        "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw),
        "HTTP_ACCEPT": "application/json", "HTTP_AUTHORIZATION": f"Bearer {token}",
    }

    def start(status, headers):
        captured["status"] = status

    body = b"".join(app(env, start))
    return captured["status"], json.loads(body or b"{}")


class AdversarialSanityGateTests(unittest.TestCase):
    def test_python_task_passes_all_adversarial_sanity_probes(self):
        task = Task("t-sum", "code", "Sum integers.", {
            "entry_point": "total",
            "fixtures": [
                {"args": [[]], "expected": 0},
                {"args": [[1, -3, 7]], "expected": 5},
                {"args": [[10, 20]], "expected": 30},
            ],
        })
        baseline = "def total(values):\n    return sum(values)\n"
        result = SanityGate(WorkbenchEvaluator()).run(task, baseline)
        self.assertEqual(result["status"], "passed")
        for key in (
            "baseline_passes", "empty_candidate_rejected", "constant_candidate_rejected",
            "wrong_candidate_rejected", "timeout_candidate_rejected", "mutation_degrades_score",
            "repeatable", "finite_scores",
        ):
            self.assertTrue(result["checks"][key], (key, result))
        self.assertEqual(result["timeout"]["score"], 0.0)
        self.assertLess(result["mutation"]["score"], result["baseline"]["score"])

    def test_broken_rubber_stamp_evaluator_is_rejected(self):
        class RubberStampEvaluator:
            def evaluate(self, artifact, task):
                return Evaluation(1.0, "pass", "always passes")

        task = Task("t-bad", "code", "Prompt.", {"entry_point": "f"})
        with self.assertRaises(SanityFailure) as ctx:
            SanityGate(RubberStampEvaluator()).run(task, "def f(x): return x")
        checks = ctx.exception.result["checks"]
        self.assertFalse(checks["empty_candidate_rejected"])
        self.assertFalse(checks["constant_candidate_rejected"])
        self.assertFalse(checks["wrong_candidate_rejected"])
        self.assertFalse(checks["timeout_candidate_rejected"])
        self.assertFalse(checks["mutation_degrades_score"])

    def test_lean_task_passes_adversarial_sanity_probes(self):
        stmt = "theorem sanity_add_zero (n : Nat) : n + 0 = n := by"
        task = Task("t-lean", "lean", "Prove n + 0 = n.", {
            "statement": stmt,
            "manifest": lean_check.manifest_for(stmt),
        })
        result = SanityGate(WorkbenchEvaluator()).run(task, "simp")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["constant"]["score"], 0.0)
        self.assertEqual(result["mutation"]["score"], 0.0)


class LibraryClosedLoopTests(unittest.TestCase):
    def test_verify_and_admit_api_enforces_sandbox_and_lazy_body(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorkbenchStore(Path(td) / "state.sqlite", Path(td) / "blobs")
            lib = LibraryService(store, active_cap=10)
            app = WorkbenchAPI(store, lib, token="tok")

            # Valid Python helper passes independent clean-room + repeat verification.
            status, payload = _api_call(app, "POST", "/api/library/admit", {
                "kind": "code", "name": "sum_ints", "summary": "sum integer list helper",
                "signature": "sum_ints(xs)", "language": "python",
                "entry_point": "sum_ints",
                "body": "def sum_ints(xs):\n    return sum(xs)\n",
                "fixtures": [
                    {"args": [[]], "expected": 0},
                    {"args": [[2, 3]], "expected": 5},
                ],
            })
            self.assertEqual(status, "201 Created")
            self.assertEqual(payload["item"]["status"], "active")
            self.assertEqual(payload["verification"]["independent_tests"], 2)
            self.assertNotIn("body", payload["item"])
            item_id = payload["item"]["item_id"]

            # Buggy code is quarantined even if submitted through API.
            status, bad = _api_call(app, "POST", "/api/library/admit", {
                "kind": "code", "name": "bad_sum", "summary": "broken sum",
                "signature": "bad_sum(xs)", "language": "python",
                "entry_point": "bad_sum",
                "body": "def bad_sum(xs):\n    return 999\n",
                "fixtures": [{"args": [[1, 2]], "expected": 3}],
            })
            self.assertEqual(status, "201 Created")
            self.assertEqual(bad["item"]["status"], "quarantined")

            # Real Lean lemma verification through API.
            status, lean_ok = _api_call(app, "POST", "/api/library/admit", {
                "kind": "lean_lemma", "name": "one_plus_one", "summary": "basic nat equality",
                "signature": "theorem one_plus_one : 1 + 1 = 2", "language": "lean",
                "statement": "theorem one_plus_one : 1 + 1 = 2 := by",
                "body": "rfl",
            })
            self.assertEqual(status, "201 Created")
            self.assertEqual(lean_ok["item"]["status"], "active")

            # Real Rocq/Coq lemma verification through API (when coqc/rocq is installed).
            from dreamloop.toolchain import discover_rocq
            expected_active = 2
            if discover_rocq().ready:
                status, rocq_ok = _api_call(app, "POST", "/api/library/admit", {
                    "kind": "rocq_lemma", "name": "rocq_true", "summary": "prove True",
                    "signature": "Theorem rocq_true : True.", "language": "rocq",
                    "statement": "Theorem rocq_true : True.",
                    "body": "exact I.",
                })
                self.assertEqual(status, "201 Created")
                self.assertEqual(rocq_ok["item"]["status"], "active")
                expected_active += 1

            # List and metadata routes never return full body; body route is lazy.
            status, listing = _api_call(app, "GET", "/api/library/items")
            self.assertEqual(status, "200 OK")
            self.assertEqual(len(listing["items"]), expected_active)
            self.assertTrue(all("body" not in row for row in listing["items"]))

            status, meta = _api_call(app, "GET", f"/api/library/items/{item_id}")
            self.assertEqual(status, "200 OK")
            self.assertNotIn("body", meta)

            status, body_res = _api_call(app, "GET", f"/api/library/items/{item_id}/body")
            self.assertEqual(status, "200 OK")
            self.assertIn("return sum(xs)", body_res["body"])

            # FTS punctuation safety (colon/hyphen must not raise SQLite FTS error).
            status, search_res = _api_call(app, "GET", "/api/library/search", query="q=demo:sum-ints")
            self.assertEqual(status, "200 OK")
            self.assertIsInstance(search_res["items"], list)

            # GC endpoint enforces cap.
            status, gc_res = _api_call(app, "POST", "/api/library/gc", {"cap": 1, "protected": [item_id]})
            self.assertEqual(status, "200 OK")
            self.assertEqual(len(gc_res["archived"]), expected_active - 1)

    def test_utility_recomputation_scales_without_n_plus_1(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorkbenchStore(Path(td) / "state.sqlite", Path(td) / "blobs")
            lib = LibraryService(store, active_cap=200)
            for i in range(60):
                item = lib.admit(
                    kind="code", name=f"fn_{i}", summary=f"helper {i}",
                    signature=f"fn_{i}(x)", language="python",
                    body=f"def fn_{i}(x): return x + {i}", manifest="{}",
                    independent_tests=2,
                )
                for j in range(5):
                    lib.record_use(item.item_id, "accepted", score_delta=0.1 * (j + 1))
            t0 = time.monotonic()
            utilities = lib.recompute_utility()
            elapsed = time.monotonic() - t0
            self.assertEqual(len(utilities), 60)
            self.assertLess(elapsed, 0.5, f"recompute_utility took {elapsed:.3f}s")

    def test_process_supervisor_injects_topk_metadata_and_records_usage(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = WorkbenchStore(root / "state.sqlite", root / "blobs")
            lib = LibraryService(store)
            active = lib.admit(
                kind="code", name="sum_list_helper", summary="return the sum of a list of integers",
                signature="total(values)", language="python",
                body="def total(values):\n    return sum(values)\n",
                manifest="{}", independent_tests=2,
            )
            sup = ProcessSupervisor(store, ROOT, ROOT / "config.yaml", root / "runtime")
            try:
                app = WorkbenchAPI(store, lib, token="tok", process_supervisor=sup,
                                   runtime_root=str(root / "runtime"))
                st, task = _api_call(app, "POST", "/api/tasks/bootstrap", {
                    "request": "demo:python-sum", "harness_id": "mock", "model_id": "offline-demo-v1",
                })
                self.assertEqual(st, "201 Created")
                st, confirmed = _api_call(app, "POST", f"/api/tasks/{task['task_id']}/confirm", {
                    "expected_version": task["version"],
                    "task_manifest_version": task["metadata"]["manifest"]["version"],
                    "statement_hash": task["metadata"]["manifest"]["statement_hash"],
                })
                self.assertEqual(st, "200 OK")
                run_id = confirmed["metadata"]["run_id"]
                deadline = time.monotonic() + 30.0
                run = store.run_record(run_id)
                while run["status"] not in {"review_ready", "failed"} and time.monotonic() < deadline:
                    time.sleep(0.1)
                    run = store.run_record(run_id)
                self.assertEqual(run["status"], "review_ready", run)
                self.assertIn(active.item_id, run["metadata"].get("library_item_ids", []))
                job = json.loads(Path(run["metadata"]["job_path"]).read_text(encoding="utf-8"))
                matches = job["library_matches"]
                self.assertEqual(matches[0]["item_id"], active.item_id)
                self.assertNotIn("body", matches[0])
                with store._connect() as conn:
                    attached = conn.execute(
                        "SELECT COUNT(*) FROM library_usage WHERE item_id=? AND run_id=? AND event_type='attached'",
                        (active.item_id, run_id),
                    ).fetchone()[0]
                self.assertEqual(attached, 1)
            finally:
                sup.shutdown(timeout=10)


class AuditedCLIHarnessTests(unittest.TestCase):
    def test_cli_discovery_is_fail_closed_and_opt_in_adapter_works(self):
        caps = capabilities({})
        cli = next(c for c in caps if c["id"] == "local-process")
        self.assertFalse(cli["installed"])
        self.assertEqual(len(cli["discovered_clis"]), 3)
        with self.assertRaises(HarnessError):
            resolve({}, "local-process")

        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "fake_cli.py"
            script.write_text(
                "import json, sys\n"
                "req = json.loads(sys.stdin.read())\n"
                "print(f\"echo:{req['role']}:{req['model']}:{len(req['context'])}\")\n",
                encoding="utf-8",
            )
            cfg = {"workbench": {"cli_harnesses": {
                "claude": {"audited": True, "command": [sys.executable, str(script)], "models": ["test-model"]},
            }}}
            adapter = resolve(cfg, "local-process", "claude:test-model")
            self.assertIsInstance(adapter, LocalCLIHarness)
            out = adapter.complete("C", "hello")
            self.assertEqual(out, "echo:C:test-model:5")
            self.assertEqual(len(adapter.calls), 1)


class ConcurrentWorktreeTests(unittest.TestCase):
    def test_ten_concurrent_worktrees_leave_main_repo_clean_and_reap_orphans(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            store = WorkbenchStore(Path(td) / "state.sqlite", Path(td) / "blobs")
            mgr = WorktreeManager(repo, Path(td) / "runtime", store)

            def make_and_edit(idx):
                lease = mgr.create("run_parallel", f"cell_{idx}", head)
                (Path(lease.path) / "app.py").write_text(f"x = {idx + 10}\n", encoding="utf-8")
                return lease

            with ThreadPoolExecutor(max_workers=10) as pool:
                leases = list(pool.map(make_and_edit, range(10)))
            self.assertEqual(len(leases), 10)
            self.assertIn("x = 10", mgr.diff(leases[0].lease_id))

            # Main repository must remain completely untouched.
            main_status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
            self.assertEqual(main_status, "")
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 1\n")

            # Simulate an externally deleted orphan worktree directory; reap_expired must still succeed.
            shutil.rmtree(leases[0].path)
            reaped = mgr.reap_expired(older_than_seconds=-1)
            self.assertEqual(len(reaped), 10)
            branches = subprocess.check_output(["git", "branch", "--list", "drs/*"], cwd=repo, text=True).strip()
            self.assertEqual(branches, "")


class BackendSoakAndPerfTests(unittest.TestCase):
    def test_hundred_cycle_pause_resume_cancel_retry_soak_and_fd_stability(self):
        with tempfile.TemporaryDirectory() as td:
            store = WorkbenchStore(Path(td) / "state.sqlite", Path(td) / "blobs")
            sup = RunSupervisor(store)
            store.create_task("task_soak", request="soak", status="running_explore")
            store.create_run("run_soak", status="idle", source="python", task_id="task_soak")
            sup.transition("run_soak", "running_explore")

            fds_before = len(os.listdir("/proc/self/fd"))
            for i in range(100):
                run = store.run_record("run_soak")
                paused = sup.transition_command(f"soak-pause-{i}", "run_soak", "paused", run["version"])
                self.assertEqual(paused["status"], "paused")
                resumed = sup.transition_command(f"soak-resume-{i}", "run_soak", "running_explore", paused["version"])
                self.assertEqual(resumed["status"], "running_explore")
                cancelled = sup.cancel_command(f"soak-cancel-{i}", "run_soak", resumed["version"])
                self.assertEqual(cancelled["status"], "cancelled")
                retrying = sup.transition_command(f"soak-prep-{i}", "run_soak", "preparing_worktrees", cancelled["version"])
                restarted = sup.transition_command(f"soak-go-{i}", "run_soak", "running_explore", retrying["version"])
                self.assertEqual(restarted["status"], "running_explore")
            fds_after = len(os.listdir("/proc/self/fd"))
            self.assertLessEqual(fds_after - fds_before, 4, f"FD leak: {fds_before} -> {fds_after}")
            # Bounded event retention prevents unbounded SQLite growth.
            oldest, newest = store.event_bounds("run_soak")
            self.assertIsNotNone(oldest)
            self.assertLessEqual(newest - oldest + 1, 5000)

    def test_process_supervisor_descendants_and_clean_reap(self):
        before = _descendants(os.getpid())
        proc = subprocess.Popen(
            [sys.executable, "-c", "import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)"],
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 3.0
            kids = set()
            while time.monotonic() < deadline:
                kids = _descendants(proc.pid)
                if kids:
                    break
                time.sleep(0.05)
            self.assertTrue(kids, "expected fast /proc children traversal to find grandchild PID")
        finally:
            os.killpg(proc.pid, 9)
            proc.wait(timeout=5)
        self.assertEqual(_descendants(os.getpid()) - before, set())

    def test_verifier_hot_path_performance_guards(self):
        # Lean lexer must be O(N) on large sources with many raw strings / comments.
        large_lean = "theorem big : True := by\n" + ("  -- comment\n  let _ := r#\"abc\"#\n" * 1500) + "  trivial\n"
        t0 = time.monotonic()
        _, tokens = lean_check._lex(large_lean)
        lex_elapsed = time.monotonic() - t0
        self.assertGreater(len(tokens), 6000)
        self.assertLess(lex_elapsed, 0.5, f"_lex took {lex_elapsed:.3f}s")

        # Sumdiff single-pass symmetric stats matches brute-force on moderate set and is fast on 400 ints.
        sample = [0, 1, 3, 7, 8, 12, 19, 25]
        gamma, n_sum, n_diff = sumdiff_verify._stats(sample)
        self.assertEqual(n_sum, len({a + b for a in sample for b in sample}))
        self.assertEqual(n_diff, len({a - b for a in sample for b in sample}))
        self.assertGreater(gamma, 0.0)

        t1 = time.monotonic()
        sumdiff_verify._stats(list(range(0, 1200, 3)))
        self.assertLess(time.monotonic() - t1, 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
