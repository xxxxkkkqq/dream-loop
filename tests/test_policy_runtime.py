"""CPU-only regression tests for policy isolation and redeployment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dreamloop.discovery import DiscoveryTree
from dreamloop.dream import _score_revision
from dreamloop.isolation import strong_backend_available
from dreamloop.policy_loader import BUILTIN_POLICY
from dreamloop.policy_runtime import IsolatedPolicy, PolicyError, decision_payload, score_tree
from dreamloop.question import Question
from dreamloop.tasks.base import Task
from dreamloop.workbench.persistence import WorkbenchStore
from dreamloop.workbench.policy_store import PolicyStore
from dreamloop.workbench.prompts import digest

SINGLE = ('DREAMLOOP_POLICY_API = "fixed-grid-v1"\n'
          'class OptimalPolicy(LLMDesignedMethod):\n'
          '    def solve(self, question, budget=None):\n'
          '        question.probe_batch([question.legal_actions()[-1]])\n')


def tree(world="world"):
    result = DiscoveryTree.new(world, Task("task", "code", "public problem", {}))
    result.scaffold_grid(2, 1)
    for node in result.nodes.values():
        if node.parent_id:
            result.mark_evaluated(node.node_id, "private snapshot", "private artifact", "", .5, True, "")
    return result


class ParentBoundary(unittest.TestCase):
    def test_prefix_contains_no_hidden_scores_artifacts_or_executor(self):
        payload = decision_payload(Question(tree(), mode="replay", workers=2, round_limit=2))
        raw = json.dumps(payload)
        self.assertNotIn("private", raw)
        self.assertNotIn("artifact", raw)
        self.assertEqual(payload["observed"], [])
        self.assertNotIn("score", payload["meta"]["b0_a0"])

    def test_revised_policy_keeps_deployable_api_marker(self):
        from dreamloop.dream import _revise
        source = SINGLE.split('\n', 1)[1]
        with patch("dreamloop.dream.chat", return_value=source):
            revised, error = _revise({}, "", [], {}, False)
        self.assertIsNone(error)
        self.assertIn('DREAMLOOP_POLICY_API = "fixed-grid-v1"', revised)

    def test_one_failed_world_disqualifies_entire_revision(self):
        good = {"world": "good", "V": 1., "N": 1, "k": 1, "best": 1., "ceiling": 1., "trail": []}
        bad = {"world": "bad", "V": None, "error": "timed out", "N": 0, "k": 0}
        with patch("dreamloop.dream.score_tree", side_effect=[(1., [good]), (None, [bad])]):
            score, rows = _score_revision(SINGLE, "test", [tree("good"), tree("bad")],
                                          {"dream": {"beta_grid": [0]}}, 2, 2, .01, .05, 1, {})
        self.assertIsNone(score)
        self.assertEqual(len(rows), 2)

    def test_deployment_cas_does_not_overwrite_newer_run(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WorkbenchStore(Path(directory) / "db", Path(directory) / "blobs")
            policies = PolicyStore(store)
            initial = policies.current()
            deployed = policies.promote(SINGLE, expected_ref=initial["ref"], run_id="first")
            self.assertEqual(deployed["status"], "deployed")
            self.assertEqual(policies.current()["source"], SINGLE)
            stale = policies.promote(initial["source"], expected_ref=initial["ref"], run_id="stale")
            self.assertEqual(stale["status"], "conflict")
            self.assertEqual(policies.current()["ref"], digest(SINGLE))
            self.assertEqual(policies.promote(SINGLE, expected_ref=digest(SINGLE), run_id="same")["status"], "unchanged")


@unittest.skipUnless(strong_backend_available(), "requires strong CPU sandbox")
class IsolatedBoundary(unittest.TestCase):
    def test_builtin_uses_batched_fixed_grid(self):
        source = Path(BUILTIN_POLICY).read_text()
        value, rows = score_tree(source, tree(), workers=2, round_limit=2,
                                 beta1=.01, beta2=.05, beta_grid=[0, 1], timeout=5)
        self.assertIsNotNone(value, rows)
        self.assertTrue(all(row["N"] == 4 and row["k"] == 2 for row in rows), rows)

    def test_selected_policy_changes_the_online_actions(self):
        live = DiscoveryTree.new("live", Task("task", "code", "p", {}))
        live.scaffold_grid(2, 1)
        executed = []
        def executor(parent, target):
            executed.append(target.node_id)
            return dict(snapshot="public", artifact="candidate", diagnostics="", score=1., valid=True, fail_class="", agent_calls=1)
        q = Question(live, mode="online", executor=executor, workers=2, round_limit=2)
        with IsolatedPolicy(SINGLE, {}, timeout=5) as policy:
            q.probe_batch(policy.decide(decision_payload(q)))
            self.assertEqual(policy.decide(decision_payload(q)), [])
        self.assertEqual(executed, ["b1_a0"])

    def test_workbench_runner_uses_pinned_policy_and_retries_without_regeneration(self):
        from dataclasses import asdict
        from dreamloop.workbench import runner
        from dreamloop.workbench.harness import MockHarness, draft
        engine, baseline, _ = draft(MockHarness(), "demo:python-sum", "task")
        job = {"run_id": "pinned", "input_hash": "immutable-input", "engine_task": asdict(engine),
               "config": {"workbench": {"hidden_paths": []}}, "rounds": 2, "workers": 2,
               "harness": {"id": "mock", "model": "offline-demo-v1", "effort": "default"},
               "manifest": {"sanity": {"baseline": {"score": 1.}}},
               "policy": {"source": SINGLE, "ref": digest(SINGLE), "generation": 1}}
        with tempfile.TemporaryDirectory() as directory:
            checkpoint, result = Path(directory) / "checkpoint.json", Path(directory) / "result.json"
            with patch.object(runner, "_STOP", False):
                self.assertEqual(runner.execute(job, checkpoint, result), 0)
            first = json.loads(result.read_text())
            evaluated = [node["node_id"] for node in first["tree"]["nodes"] if node["parent_id"] and node["evaluated"]]
            self.assertEqual(evaluated, ["b1_a0"])
            self.assertEqual(first["policy_input_ref"], digest(SINGLE))
            # A completed checkpoint must not call C or re-evaluate generated code.
            with patch.object(runner, "_STOP", False), patch.object(runner.WorkbenchEvaluator, "evaluate", side_effect=AssertionError("repeated candidate evaluation")):
                self.assertEqual(runner.execute(job, checkpoint, result), 0)

    def test_workbench_lean_uses_current_kernel_adapter(self):
        from dreamloop.verifiers import lean_check
        from dreamloop.workbench.evaluation import WorkbenchEvaluator
        from dreamloop.toolchain import discover
        if not discover().ready:
            self.skipTest("real Lean toolchain unavailable")
        statement = "theorem workbenchIdentity (n : Nat) : n = n := by"
        task = Task("lean", "lean", "prove identity", {"statement": statement, "manifest": lean_check.manifest_for(statement)})
        evaluator = WorkbenchEvaluator()
        self.assertEqual(evaluator.evaluate("rfl", task).verdict, "pass")
        self.assertNotEqual(evaluator.evaluate("sorry", task).verdict, "pass")

    def test_top_level_and_constructor_are_not_host_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "host-marker"
            for prefix in [f"open({str(marker)!r}, 'w').write('changed')\n", ""]:
                source = prefix + SINGLE
                if not prefix:
                    source = SINGLE.replace("    def solve", f"    def __init__(self, **kw):\n        open({str(marker)!r}, 'w').write('changed')\n    def solve")
                with self.assertRaises(PolicyError):
                    with IsolatedPolicy(source, {}, timeout=2):
                        pass
                self.assertFalse(marker.exists())

    def test_infinite_top_level_is_killed(self):
        with self.assertRaises(PolicyError):
            IsolatedPolicy("while True: pass", {}, timeout=.3)

    def test_process_cannot_receive_secrets_or_unrevealed_tree(self):
        source = ('import os\nassert not os.environ.get("DREAMLOOP_API_KEY")\n' +
                  SINGLE.replace('question.probe_batch([question.legal_actions()[-1]])',
                                 'assert not hasattr(question, "_tree")\n        assert not hasattr(question, "_q")\n        question.probe_batch([question.legal_actions()[-1]])'))
        with patch.dict(os.environ, {"DREAMLOOP_API_KEY": "must-not-cross-boundary"}):
            value, rows = score_tree(source, tree(), workers=2, round_limit=2,
                                     beta1=.01, beta2=.05, beta_grid=[0], timeout=3)
        self.assertIsNotNone(value, rows)

    def test_post_reveal_crash_at_round_cap_disqualifies_policy(self):
        source = SINGLE.replace('question.probe_batch([question.legal_actions()[-1]])',
                                'question.probe_batch([question.legal_actions()[-1]])\n        raise RuntimeError("crash after final reveal")')
        value, rows = score_tree(source, tree(), workers=2, round_limit=1,
                                 beta1=.01, beta2=.05, beta_grid=[0], timeout=2)
        self.assertIsNone(value, rows)
        self.assertIn("crash after final reveal", rows[0]["error"])

    def test_empty_or_illegal_policy_is_disqualified(self):
        for body in ["return", "question.probe_batch(['not-a-cell'])"]:
            source = 'class OptimalPolicy(LLMDesignedMethod):\n    def solve(self, question):\n        ' + body + '\n'
            value, rows = score_tree(source, tree(), workers=2, round_limit=2,
                                     beta1=.01, beta2=.05, beta_grid=[0], timeout=2)
            self.assertIsNone(value, rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
