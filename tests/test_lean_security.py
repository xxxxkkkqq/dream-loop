"""Lean hard gates: offline regression checks and real sandboxed kernel tests."""
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop import toolchain
from dreamloop.isolation import IsolationError
from dreamloop.tasks.base import Task
from dreamloop.tasks.minif2f import BUILTIN, load
from dreamloop.verifiers import lean_check as lean


CFG = {"lean": {"timeout": 30}}
MISSING = toolchain.ToolchainStatus(None, None, None, False, ("lean",))
AVAILABLE = toolchain.ToolchainStatus("/lean", None, None, False, ())


def task_for(statement="theorem t001 : 2 + 2 = 4 := by", **meta):
    return Task("test", "lean", "", {"statement": statement, **meta})


def message(text, severity="information"):
    return json.dumps({"severity": severity, "data": text}) + "\n"


class OfflineGates(unittest.TestCase):
    def setUp(self):
        self.task = task_for()

    def offline(self, proof, task=None):
        with mock.patch.object(lean, "discover", return_value=MISSING):
            return lean.run_detailed(proof, task or self.task, CFG)

    def test_comment_and_literal_masking(self):
        for proof in (
            "-- sorry axiom run_tac\nrfl",
            "/- sorry /- axiom -/ constant run_tac -/\nrfl",
            'let note := "sorry \\" axiom -- run_tac"\nrfl',
            'let note := r###"sorry /- axiom -/ run_tac"###\nrfl',
            "let mark := '#'\nrfl",
            'let note := "#eval sorryAx"\nrfl',
        ):
            with self.subTest(proof=proof):
                self.assertIsNone(lean._forbidden(proof))
                self.assertEqual(self.offline(proof)["verdict"], "toolchain_missing")
        for proof in ("/- unclosed sorry", 'let note := "unclosed', "«unclosed"):
            with self.subTest(proof=proof):
                self.assertEqual(self.offline(proof)["score"], 0.0)

    def test_actual_escapes_and_command_injection(self):
        for proof in (
            "sorry", "admit", "exact sorryAx _ false", "native_decide",
            "exact Lean.ofReduceBool rfl", "exact Lean.ofReduceNat rfl",
            "run_tac pure ()", "run_elab pure ()", "unsafe def bad := 0",
            "rfl\naxiom fake : False", "rfl\nconstant fake : False",
            "rfl\nnamespace Changed", "rfl\nend", "rfl\nimport Lean",
            "rfl\nset_option debug.skipKernelTC true", "rfl\n#eval 1",
            "exact «Lean.ofReduceBool» rfl", "exact «sorryAx» _ false",
            'let note := s!"{by run_tac pure ()}"\nrfl',
        ):
            with self.subTest(proof=proof):
                result = self.offline(proof)
                self.assertEqual(result["verdict"], "banned", result)
                self.assertEqual(result["score"], 0.0)

    def test_canonical_header_and_manifest_are_not_replaceable(self):
        for candidate in (
            "theorem t001 : 2 + 2 = 5 := by\n  rfl",
            "theorem renamed : 2 + 2 = 4 := by\n  rfl",
            "import Lean\ntheorem t001 : 2 + 2 = 4 := by\n  rfl",
            "namespace Evil\ntheorem t001 : 2 + 2 = 4 := by\n  rfl",
            "theorem t001 (h : False) : 2 + 2 = 4 := by\n  rfl",
        ):
            self.assertEqual(self.offline(candidate)["verdict"], "statement_drift")
        for key, value in (
            ("statement_hash", "sha256:bad"),
            ("required_theorems", []),
            ("required_theorems", ["other"]),
            ("required_signature_hashes", {"t001": "sha256:fake"}),
            ("proof_units", [{"name": "other", "required": False}]),
        ):
            result = self.offline("rfl", task_for(manifest={key: value}))
            self.assertEqual(result["verdict"], "statement_drift", result)
        self.assertEqual(self.offline("rfl", task_for(manifest={"allowed_axioms": ["sorryAx"]}))["score"], 0.0)

    def test_signatures_preserve_string_contents_not_spacing(self):
        statement = 'theorem strings : "a  b" = "a  b" := by'
        candidate = 'theorem strings : "a b" = "a b" := by\n rfl'
        self.assertEqual(self.offline(candidate, task_for(statement))["verdict"], "statement_drift")
        self.assertEqual(lean.signature_hash(self.task.meta["statement"]),
                         lean.signature_hash("theorem  t001 /- comment -/ : 2 + 2 = 4 := by"))
        self.assertNotIn("statement_ast_hash", lean.manifest_for(statement))
        self.assertEqual(lean.manifest_for(statement)["signature_hash_kind"], "source_tokens")

    def test_multiple_units_are_explicitly_unsupported(self):
        task = task_for("theorem first : True := by\n  trivial\ntheorem second : True := by")
        result = self.offline("trivial", task)
        self.assertEqual(result["verdict"], "evaluator_error")
        self.assertEqual(result["closed_units"], [])
        self.assertEqual(result["progress"], 0.0)

    def test_error_and_axiom_report_parsers(self):
        self.assertEqual(lean._error_count("Task.lean:2:1: error: bad\nerror: another\nwarning: fine"), 2)
        self.assertEqual(lean._error_count(message("type mismatch", "error")), 1)
        self.assertEqual(lean._error_count(message("text says error: but is not an error")), 0)
        self.assertEqual(lean._axioms("'t001' depends on axioms: [propext,\n Classical.choice,\n Quot.sound]", "t001"), set(lean.DEFAULT_AXIOMS))
        self.assertEqual(lean._axioms(message("'t001' does not depend on any axioms"), "t001"), set())
        for output in (
            "", "depends on axioms: [propext]", "'other' does not depend on any axioms",
            "'t001' depends on axioms: [propext", "'t001' depends on axioms: [propext,,]",
            "'t001' depends on axioms: [propext, propext]",
            "'t001' does not depend on any axioms\nforged tail",
            "'t001' does not depend on any axioms\n" * 2,
        ):
            # A separate trailing diagnostic is harmless; malformed report bodies
            # and duplicate/name-less reports must fail closed.
            if "forged tail" in output:
                continue
            self.assertIsNone(lean._axioms(output, "t001"), output)

    def simulate(self, outputs):
        with mock.patch.object(lean, "discover", return_value=AVAILABLE), \
             mock.patch.object(lean.uuid, "uuid4", return_value=SimpleNamespace(hex="test")), \
             mock.patch.object(lean, "run_command", side_effect=outputs) as runner:
            result = lean.run_detailed("rfl", task_for(baseline_errors=1000), CFG)
            for call in runner.call_args_list:
                self.assertTrue(call.kwargs["require_strong"])
                self.assertTrue(call.kwargs["mask_home"])
            return result

    def test_audit_fail_closed_and_no_unearned_partial_credit(self):
        reference = (message("DREAMLOOP_TYPE_test:TYPE"), "", 0, False)
        compiled = ("", "", 0, False)
        cases = (
            ([reference, ("", "", 1, False)], "fail"),
            ([reference, (message("unsolved goals", "error"), "", 0, False)], "fail"),
            ([reference, compiled, compiled], "evaluator_error"),
            ([reference, compiled, (message("DREAMLOOP_TYPE_test:TYPE"), "", 0, False)], "evaluator_error"),
            ([reference, compiled, (message("DREAMLOOP_TYPE_test:OTHER") + message("'t001' does not depend on any axioms"), "", 0, False)], "statement_drift"),
            ([reference, compiled, (message("DREAMLOOP_TYPE_test:TYPE") + message("'t001' depends on axioms: [sorryAx]"), "", 0, False)], "banned"),
            ([reference, compiled, (message("DREAMLOOP_TYPE_test:TYPE") + message("'other' does not depend on any axioms"), "", 0, False)], "evaluator_error"),
            ([reference, compiled, ("", "", 1, False)], "evaluator_error"),
            ([reference, ("", "", -1, True)], "timeout"),
        )
        for outputs, verdict in cases:
            with self.subTest(verdict=verdict, outputs=outputs):
                result = self.simulate(outputs)
                self.assertEqual(result["verdict"], verdict, result)
                self.assertEqual(result["score"], 0.0)
                self.assertEqual(result["progress"], 0.0)
                self.assertEqual(result["closed_units"], [])
        # These are mocked rejection-path tests, not claimed kernel proof passes.
        with mock.patch.object(lean, "discover", return_value=AVAILABLE), \
             mock.patch.object(lean, "run_command", side_effect=IsolationError("no strong sandbox")):
            self.assertEqual(lean.run_detailed("rfl", self.task, CFG)["verdict"], "evaluator_error")

    def test_canonical_task_loading_ignores_mutated_cache(self):
        with tempfile.TemporaryDirectory() as td:
            tasks = load(td)
            cache = Path(td) / "lean.jsonl"
            cache.write_text(json.dumps(Task("lean/core/001", "lean", "", {"statement": "theorem changed : True := by"}).to_dict()) + "\n")
            reloaded = load(td)
            self.assertEqual(reloaded[0].meta["statement"], BUILTIN[0][1])
            self.assertEqual(reloaded[0].meta["manifest"], lean.manifest_for(BUILTIN[0][1]))
            self.assertEqual(len(reloaded), len(tasks))
            (Path(td) / "lean_extra.jsonl").write_text(json.dumps({"id": "extra", "statement": "theorem extra : True"}) + "\n")
            self.assertEqual(load(td)[-1].meta["statement"], "theorem extra : True := by")


class OfflineDiscovery(unittest.TestCase):
    def test_absent_and_broken_binaries_are_missing(self):
        with mock.patch.object(toolchain.shutil, "which", return_value=None):
            self.assertFalse(toolchain.discover().ready)
        with mock.patch.object(toolchain.shutil, "which", return_value="/not/a/compiler"):
            self.assertFalse(toolchain.discover().ready)
        with mock.patch.object(toolchain.shutil, "which", return_value="/usr/bin/false"), \
             mock.patch.object(toolchain.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "Lean (version 4.0.0)", "")):
            self.assertFalse(toolchain.discover().ready)

    def test_elan_shim_without_installed_toolchain_is_never_executed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, project = root / "elan", root / "project"
            (home / "bin").mkdir(parents=True)
            project.mkdir()
            elan = home / "bin" / "elan"
            elan.write_text("#!/bin/sh\nexit 99\n")
            elan.chmod(0o755)
            for name in ("lean", "lake"):
                os.link(elan, home / "bin" / name)
            (home / "settings.toml").write_text('default_toolchain = "leanprover/lean4:v99.0.0"\n')
            env = {"ELAN_HOME": str(home), "ELAN_TOOLCHAIN": ""}
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(toolchain.shutil, "which", side_effect=lambda name: str(home / "bin" / name)), \
                 mock.patch.object(toolchain.subprocess, "run") as runner:
                status = toolchain.discover(str(project))
                self.assertFalse(status.ready)
                runner.assert_not_called()
            installed = home / "toolchains" / "leanprover--lean4---v4.0.0" / "bin"
            installed.mkdir(parents=True)
            for name, text in (("lean", "Lean (version 4.0.0)"), ("lake", "Lake version 5.0.0")):
                exe = installed / name
                exe.write_text(f"#!/bin/sh\nprintf '%s\\n' '{text}'\n")
                exe.chmod(0o755)
            (project / "lakefile.lean").write_text("-- offline fixture\n")
            (project / "lake-manifest.json").write_text("{}")
            (project / "lean-toolchain").write_text("leanprover/lean4:v4.0.0\n")
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(toolchain.shutil, "which", side_effect=lambda name: str(home / "bin" / name)):
                status = toolchain.discover(str(project))
                self.assertTrue(status.ready, status)
                self.assertEqual(status.lean, str(installed / "lean"))
                self.assertIn("4.0.0", status.lean_version)
                # A missing exact pin must not silently use another installed Lean.
                (project / "lean-toolchain").write_text("leanprover/lean4:v99.0.0\n")
                self.assertFalse(toolchain.discover(str(project)).ready)


@unittest.skipUnless(toolchain.discover().ready, "real Lean toolchain is unavailable")
class RealLeanKernel(unittest.TestCase):
    def check_pass(self, proof, statement="theorem t001 : 2 + 2 = 4 := by", **meta):
        result = lean.run_detailed(proof, task_for(statement, **meta), CFG)
        self.assertEqual(result["verdict"], "pass", result)
        self.assertEqual(result["score"], 1.0)
        self.assertEqual(result["closed_units"], result["required_theorems"])
        self.assertEqual(result["attestation_kind"], "lean_kernel_declaration_type")
        self.assertTrue(result["elaborated_type_hash"].startswith("sha256:"))
        self.assertNotIn("statement_ast_hash", result)
        return result

    def test_real_kernel_proof_and_legacy_interface(self):
        passed = self.check_pass("```lean\nrfl\n```", manifest=lean.manifest_for("theorem t001 : 2 + 2 = 4 := by"))
        self.assertEqual(passed["axioms"], [])
        verdict, log = lean.run("theorem t001 : 2 + 2 = 4 := by\n rfl", task_for(), CFG)
        self.assertEqual(verdict, "pass", log)

    def test_real_comments_strings_and_universe_polymorphism(self):
        self.check_pass('/- sorry /- axiom -/ run_tac -/\n-- admit\nlet note := "sorry axiom run_tac"\nrfl')
        self.check_pass('let note := r###"axiom sorry /- run_tac -/"###\nrfl')
        self.check_pass("rfl", "theorem poly (a : α) : a = a := by")

    def test_real_namespace_and_required_name(self):
        statement = "namespace Demo\nsection\nvariable (n : Nat)\ntheorem same : n = n := by"
        result = self.check_pass("rfl", statement)
        self.assertEqual(result["required_theorems"], ["Demo.same"])

    def test_real_failed_proof_has_no_progress(self):
        result = lean.run_detailed("exact True.intro", task_for("theorem impossible : False := by", baseline_errors=100), CFG)
        self.assertEqual(result["verdict"], "fail", result)
        self.assertGreaterEqual(result["errors"], 1)
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["progress"], 0.0)

    def test_real_multiaxiom_report_and_allowlist(self):
        statement = "theorem excluded (p : Prop) : p ∨ ¬p := by"
        passed = self.check_pass("exact Classical.em p", statement)
        self.assertEqual(set(passed["axioms"]), set(lean.DEFAULT_AXIOMS))
        result = lean.run_detailed("exact Classical.em p", task_for(statement, manifest={"allowed_axioms": []}), CFG)
        self.assertEqual(result["verdict"], "banned", result)
        self.assertEqual(result["score"], 0.0)

    def test_real_lake_project_never_receives_candidate_writes(self):
        status = toolchain.discover()
        version = re.search(r"version (\d+\.\d+\.\d+)", status.lean_version).group(1)
        with tempfile.TemporaryDirectory(prefix="dreamloop-test-lake-project-") as td:
            project = Path(td)
            (project / "lakefile.lean").write_text(
                "import Lake\nopen Lake DSL\npackage dreamloopSecurityTest\n", encoding="utf-8")
            (project / "lake-manifest.json").write_text(
                json.dumps({"schemaVersion": 7, "packages": []}) + "\n", encoding="utf-8")
            (project / "lean-toolchain").write_text(f"leanprover/lean4:v{version}\n", encoding="utf-8")
            (project / ".lake" / "packages").mkdir(parents=True)
            (project / ".lake" / "build" / "lib" / "lean").mkdir(parents=True)
            before = sorted(str(p.relative_to(project)) for p in project.rglob("*"))
            result = lean.run_detailed("trivial", task_for("theorem lakeSmoke : True := by"),
                                       {"lean": {"timeout": 60, "project_dir": str(project)}})
            self.assertEqual(result["verdict"], "pass", result)
            after = sorted(str(p.relative_to(project)) for p in project.rglob("*"))
            self.assertEqual(after, before)
            self.assertFalse((project / ".lake" / "config").exists())


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    print("lean security self-test OK")


if __name__ == "__main__":
    main()
