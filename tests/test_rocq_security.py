"""Offline Rocq adapter gates; real kernel tests run only if Rocq is installed.

Mocked compiler output below tests rejection/report plumbing, NOT a claimed
Rocq proof. This suite explicitly exercises a real missing-toolchain response.
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop import toolchain
from dreamloop.isolation import IsolationError
from dreamloop.tasks.base import Task
from dreamloop.verifiers import rocq_check as rocq

CFG = {"rocq": {"timeout": 30}}
MISSING = toolchain.RocqToolchainStatus(None, (), None, ("rocq",))
AVAILABLE = toolchain.RocqToolchainStatus("/rocq", ("/rocq", "compile"), "Rocq version 9.0.0", ())


def task_for(statement="Theorem identity : True.", **meta):
    return Task("test", "rocq", "", {"statement": statement, **meta})


class OfflineRocqGates(unittest.TestCase):
    def offline(self, proof, task=None):
        with mock.patch.object(rocq, "discover_rocq", return_value=MISSING):
            return rocq.run_detailed(proof, task or task_for(), CFG)

    def test_missing_toolchain_and_legacy_interface(self):
        result = self.offline("exact I.")
        self.assertEqual(result["verdict"], "toolchain_missing", result)
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["closed_units"], [])
        with mock.patch.object(rocq, "discover_rocq", return_value=MISSING):
            verdict, log = rocq.run("exact I.", task_for(), CFG)
        self.assertEqual(verdict, "toolchain_missing")
        self.assertIn("no installation", log)
        if not toolchain.discover_rocq().ready:
            actual = rocq.run_detailed("exact I.", task_for(), CFG)
            self.assertEqual(actual["verdict"], "toolchain_missing", actual)

    def test_comment_and_string_lexical_masking(self):
        for proof in (
            "(* Admitted (* Axiom *) Parameter *) exact I.",
            'idtac "Admitted Axiom Parameter". exact I.',
            'idtac "Admitted "" Axiom "" Parameter". exact I.',
            'idtac "(* no comment *)". exact I.',
        ):
            with self.subTest(proof=proof):
                self.assertEqual(self.offline(proof)["verdict"], "toolchain_missing")
        for proof in ("(* unfinished", 'idtac "unfinished'):
            self.assertEqual(self.offline(proof)["score"], 0.0)

    def test_escape_hatches_cannot_close_a_proof(self):
        for proof in (
            "Admitted.", "admit.", "Axiom fake : False.", "Parameter fake : False.",
            "exact I. Qed. Axiom fake : False.", "exact_no_check I.",
            "vm_cast_no_check I.", "native_cast_no_check I.", "native_compute.",
            "Require Import Evil.", "Load \"evil.v\".", "Declare ML Module \"evil\".",
            'Redirect "outside" Check I.', 'Cd "/tmp".', "Set Guard Checking.",
            "Unset Guard Checking.", "Abort.", "Fail Qed.", "Defined.",
            "Module Evil.", "Reset identity.", "external \"sh\" \"payload\".",
            "ltac:(admit).", "ltac:(fun _ => exact I).", "ltac2:(fun _ => exact I).",
            "Admitted (* masking attempt *) .",
        ):
            with self.subTest(proof=proof):
                result = self.offline(proof)
                self.assertEqual(result["verdict"], "banned", result)
                self.assertEqual(result["score"], 0.0)

    def test_canonical_header_and_manifest(self):
        for proof in (
            "Theorem identity : False. Proof. exact I. Qed.",
            "Theorem renamed : True. Proof. exact I. Qed.",
            "Require Import Evil. Theorem identity : True. Proof. exact I. Qed.",
            "Theorem identity (h : False) : True. Proof. exact I. Qed.",
        ):
            self.assertEqual(self.offline(proof)["verdict"], "statement_drift")
        for proof in (
            "Theorem identity : True. Proof. exact I. Qed.",
            "Theorem identity (* same header *) : True.\nProof.\nexact I.\nQed.",
            "Proof. exact I. Qed.", "```rocq\nexact I.\n```", "```coq\nexact I.\n```",
        ):
            self.assertEqual(self.offline(proof)["verdict"], "toolchain_missing")
        for key, value in (
            ("statement_hash", "sha256:bad"), ("required_theorems", []),
            ("required_signature_hashes", {"identity": "sha256:fake"}),
            ("proof_units", [{"name": "other", "required": False}]),
        ):
            result = self.offline("exact I.", task_for(manifest={key: value}))
            self.assertEqual(result["verdict"], "statement_drift", result)
        manifest = rocq.manifest_for("Theorem identity : True. Proof.")
        self.assertNotIn("statement_ast_hash", manifest)
        self.assertEqual(manifest["signature_hash_kind"], "source_tokens")

    def test_multiple_units_and_project_mappings_are_explicitly_unsupported(self):
        for statement in (
            "Theorem first : True. Proof. exact I. Qed. Theorem second : True.",
            "Module Demo. Theorem identity : True.",
            "Section Demo. Variable p : Prop. Theorem identity : p -> p.",
        ):
            result = self.offline("exact I.", task_for(statement))
            self.assertEqual(result["verdict"], "evaluator_error", result)
            self.assertEqual(result["progress"], 0.0)
        result = rocq.run_detailed("exact I.", task_for(), {"rocq": {"project_dir": "/tmp"}})
        self.assertEqual(result["verdict"], "evaluator_error", result)

    def test_assumption_reports_are_complete_and_unambiguous(self):
        self.assertEqual(rocq._assumptions("Closed under the global context\n"), set())
        self.assertEqual(rocq._assumptions("Axioms:\nClassical.choice : forall p : Prop, p\nOther.ax\n  : True\n"), {"Classical.choice", "Other.ax"})
        self.assertEqual(rocq._audit_report("BEGIN\nClosed under the global context\nEND\n", "BEGIN", "END"), set())
        for output in (
            "", "Closed under the global context\ntrailing payload", "Axioms:",
            "Axioms:\nbroken", "Axioms:\nax :", "Axioms:\nax : True\nax : True",
            "Axioms:\nax : True\nunexpected diagnostic",
        ):
            self.assertIsNone(rocq._assumptions(output), output)
        for output in (
            "Closed under the global context", "BEGIN\nClosed under the global context",
            "BEGIN\nClosed under the global context\nEND\nBEGIN\nEND",
            "END\nClosed under the global context\nBEGIN",
        ):
            self.assertIsNone(rocq._audit_report(output, "BEGIN", "END"), output)

    def simulation(self, mode, task=None):
        calls = []

        def compiler(argv, **kwargs):
            calls.append((argv, kwargs))
            self.assertTrue(kwargs["require_strong"])
            self.assertTrue(kwargs["mask_home"])
            self.assertEqual(Path(kwargs["cwd"]).parent, Path(tempfile.gettempdir()))
            path = Path(argv[-1])
            source = path.read_text()
            if path.name == "Candidate.v":
                self.assertIn("Theorem identity : True.", source)
                self.assertTrue(source.endswith("\nQed.\n"))
                self.assertNotIn("Print Assumptions", source)
                if mode == "compile_fail":
                    return "", "Error: unsolved goals", 1, False
                if mode == "timeout":
                    return "", "", -1, True
                if mode == "spoof":
                    return "Closed under the global context", "", 0, False
                return "", "", 0, False
            self.assertIn("Print Assumptions Candidate.identity.", source)
            markers = re.findall(r'idtac "([^"]+)"', source)
            self.assertEqual(len(markers), 2)
            if mode in {"missing", "spoof"}:
                return "", "", 0, False
            if mode == "audit_fail":
                return "", "Error: Candidate.identity not found", 1, False
            if mode == "clean":
                report = "Closed under the global context"
            else:
                report = "Axioms:\nunsafe_axiom : False"
            return markers[0] + "\n" + report + "\n" + markers[1] + "\n", "", 0, False

        with mock.patch.object(rocq, "discover_rocq", return_value=AVAILABLE), \
             mock.patch.object(rocq, "run_command", side_effect=compiler):
            result = rocq.run_detailed("exact I.", task or task_for(), CFG)
        return result, calls

    def test_compiler_audit_and_isolation_rejection_paths(self):
        for mode, verdict in (
            ("compile_fail", "fail"), ("timeout", "timeout"),
            ("missing", "evaluator_error"), ("spoof", "evaluator_error"),
            ("audit_fail", "evaluator_error"), ("axiom", "banned"),
        ):
            with self.subTest(mode=mode):
                result, calls = self.simulation(mode)
                self.assertEqual(result["verdict"], verdict, result)
                self.assertEqual(result["score"], 0.0)
                self.assertEqual(result["progress"], 0.0)
                self.assertEqual(result["closed_units"], [])
                self.assertGreaterEqual(len(calls), 1)
        # This exercises result assembly only; mocked output is NOT a Rocq
        # compilation or kernel verification claim.
        result, calls = self.simulation("clean")
        self.assertEqual(result["verdict"], "pass", result)
        self.assertEqual(result["score"], 1.0)
        self.assertEqual(result["progress"], 1.0)
        self.assertEqual(result["closed_units"], ["identity"])
        self.assertEqual(result["attestation_kind"], "rocq_kernel_assumptions")
        self.assertEqual(len(calls), 2)
        with mock.patch.object(rocq, "discover_rocq", return_value=AVAILABLE), \
             mock.patch.object(rocq, "run_command", side_effect=IsolationError("strong sandbox unavailable")):
            result = rocq.run_detailed("exact I.", task_for(), CFG)
        self.assertEqual(result["verdict"], "evaluator_error")

    def test_discovery_requires_a_working_compiler(self):
        with mock.patch.object(toolchain.shutil, "which", return_value=None):
            self.assertFalse(toolchain.discover_rocq().ready)
        with mock.patch.object(toolchain.shutil, "which", return_value="/not/a/compiler"):
            self.assertFalse(toolchain.discover_rocq().ready)
        for code, output in ((1, "The Rocq Prover, version 9.0.0"), (0, "not Rocq")):
            with mock.patch.object(toolchain.shutil, "which", return_value="/rocq"), \
                 mock.patch.object(toolchain.subprocess, "run", return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertFalse(toolchain.discover_rocq().ready)
        with mock.patch.object(toolchain.shutil, "which", side_effect=lambda n: "/coqc" if n == "coqc" else None), \
             mock.patch.object(toolchain.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "The Coq Proof Assistant, version 8.20.0", "")):
            status = toolchain.discover_rocq()
            self.assertTrue(status.ready)
            self.assertEqual(status.command, ("/coqc",))


@unittest.skipUnless(toolchain.discover_rocq().ready, "real Rocq/Coq compiler is unavailable")
class RealRocqKernel(unittest.TestCase):
    def test_real_compilation_assumptions_and_required_theorem(self):
        result = rocq.run_detailed("exact I.", task_for(), CFG)
        self.assertEqual(result["verdict"], "pass", result)
        self.assertEqual(result["score"], 1.0)
        self.assertEqual(result["axioms"], [])
        self.assertEqual(result["closed_units"], ["identity"])
        # A comment/string mentioning an escape is inert Rocq source.
        result = rocq.run_detailed('(* Admitted (* Axiom *) *) idtac "Parameter". exact I.', task_for(), CFG)
        self.assertEqual(result["verdict"], "pass", result)
        result = rocq.run_detailed("exact I.", task_for("Theorem impossible : False."), CFG)
        self.assertEqual(result["verdict"], "fail", result)
        self.assertEqual(result["progress"], 0.0)

    def test_real_imported_axiom_is_rejected(self):
        statement = "Require Import Coq.Logic.Classical_Prop.\nTheorem excluded (p : Prop) : p \\/ ~p."
        result = rocq.run_detailed("apply classic.", task_for(statement), CFG)
        self.assertEqual(result["verdict"], "banned", result)
        self.assertEqual(result["score"], 0.0)


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("rocq security self-test OK (mocked output is not kernel verification)")


if __name__ == "__main__":
    main()
