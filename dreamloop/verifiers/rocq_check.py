"""Independent, fail-closed Rocq/Coq single-theorem adapter.

Interface: ``run_detailed(proof_text, task, cfg, timeout=None)`` and the legacy
``run`` tuple. ``task.meta['statement']`` is a complete trusted theorem header
ending in ``.`` (optionally ``Proof.``); candidates supply only tactics. Config
uses ``rocq.timeout``. Imports may occur in the canonical preamble, never in a
candidate. No package installation, project build, or partial scoring is done.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
import uuid

from ..isolation import IsolationError, run_command
from ..toolchain import discover_rocq

FENCE = re.compile(r"```(?:rocq|coq)?[ \t]*\n(.*?)```", re.S)
NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", re.UNICODE)
IDENT = re.compile(r"[^\W\d][\w']*", re.UNICODE)
_AXIOM_HEADER = re.compile(r"^([^\s:]+)(?:[ \t]*:|[ \t]*\n[ \t]+:)", re.M)
THEOREMS = frozenset({"Theorem", "Lemma", "Corollary", "Proposition", "Fact", "Remark", "Example"})
FORBIDDEN = THEOREMS | frozenset({
    "Admitted", "admit", "Axiom", "Axioms", "Parameter", "Parameters",
    "Conjecture", "Hypothesis", "Hypotheses", "Variable", "Variables", "Context",
    "Definition", "Let", "Fixpoint", "CoFixpoint", "Inductive", "CoInductive",
    "Record", "Class", "Instance", "Module", "Section", "End", "Require", "Import",
    "Export", "Include", "Declare", "Redirect", "Load", "Cd", "Chdir", "Add",
    "Remove", "Extraction", "Recursive", "Separate", "Extract", "Set", "Unset",
    "Fail", "Succeed", "Abort", "Defined", "Save", "Transparent", "Opaque",
    "Ltac", "Ltac2", "ltac", "ltac2", "Tactic", "Notation", "Infix", "Reserved", "Hint", "Strategy",
    "Scheme", "Combined", "Derive", "Obligation", "Program", "Next", "Obligations",
    "Proof", "Qed", "Print", "Check", "Eval", "Compute", "Search", "About",
    "Reset", "Back", "BackTo", "Undo", "Restart", "Quit", "Drop", "Debug",
    "exact_no_check", "vm_cast_no_check", "native_cast_no_check", "native_compute",
    "external", "primitive", "abstract_no_check",
})


@dataclass(frozen=True)
class _Token:
    text: str
    start: int
    end: int
    literal: bool = False


def _tokens(source: str) -> list[_Token]:
    """Rocq nested comments and doubled-quote string escaping, with offsets."""
    tokens = []
    i, n = 0, len(source)
    while i < n:
        start = i
        if source[i].isspace():
            i += 1
            continue
        if source.startswith("(*", i):
            depth = 1
            i += 2
            while i < n and depth:
                if source.startswith("(*", i):
                    depth += 1
                    i += 2
                elif source.startswith("*)", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise ValueError("unterminated Rocq comment")
            continue
        if source[i] == '"':
            i += 1
            while i < n:
                if source.startswith('""', i):
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            else:
                raise ValueError("unterminated Rocq string")
            tokens.append(_Token(source[start:i], start, i, True))
            continue
        identifier = IDENT.match(source, i)
        i = identifier.end() if identifier else i + 1
        tokens.append(_Token(source[start:i], start, i))
    return tokens


def statement_hash(statement: str) -> str:
    return "sha256:" + hashlib.sha256(statement.encode("utf-8")).hexdigest()


def _canonical(statement: str) -> tuple[str, str]:
    if not isinstance(statement, str):
        raise ValueError("missing canonical Rocq statement")
    tokens = _tokens(statement)
    if len(tokens) >= 2 and [t.text for t in tokens[-2:]] == ["Proof", "."]:
        statement = statement[:tokens[-2].start].rstrip()
        tokens = _tokens(statement)
    declarations = [i for i, t in enumerate(tokens) if not t.literal and t.text in THEOREMS]
    if len(declarations) != 1 or not tokens or tokens[-1].text != ".":
        raise ValueError("only one named canonical Rocq theorem ending in '.' is supported")
    index = declarations[0]
    if index + 2 >= len(tokens) or not IDENT.fullmatch(tokens[index + 1].text):
        raise ValueError("canonical Rocq theorem must have a simple name")
    name = tokens[index + 1].text
    if tokens[index + 2].text not in {":", "(", "{"}:
        raise ValueError("canonical theorem must declare a type, not a proof term")
    # The trusted preamble may load libraries, but declarations/sections/modules
    # require a multi-unit/module contract that this adapter does not claim.
    preamble = tokens[:index]
    if any(not t.literal and t.text in FORBIDDEN - {"Require", "Import", "Export"} for t in preamble):
        raise ValueError("canonical Rocq preamble supports imports only, not declarations/modules")
    header = tokens[index:]
    if any(not t.literal and t.text in {"Proof", "Qed", "Admitted", "Abort"} for t in header):
        raise ValueError("canonical Rocq statement contains proof commands")
    # A command terminator after the theorem must be the final token. Qualified
    # constants use an adjacent dot; ordinary command dots have whitespace/EOF.
    for token in header[:-1]:
        if token.text == "." and (token.end == len(statement) or statement[token.end].isspace()):
            raise ValueError("canonical Rocq statement contains multiple commands")
    return statement, name


def manifest_for(statement: str) -> dict:
    header, name = _canonical(statement)
    digest = statement_hash(json.dumps([t.text for t in _tokens(header)], ensure_ascii=False))
    return {
        "schema_version": 2,
        "statement_hash": statement_hash(statement),
        "signature_hash_kind": "source_tokens",
        "required_signature_hashes": {name: digest},
        "required_theorems": [name],
        "allowed_axioms": [],
        "proof_units": [{"name": name, "kind": "theorem", "required": True}],
    }


def _proof_body(text: str, statement: str) -> str:
    matches = FENCE.findall(text or "")
    body = (max(matches, key=len) if matches else (text or "")).strip()
    tokens = _tokens(body)
    if any(not t.literal and t.text in THEOREMS for t in tokens):
        required = _tokens(statement)
        if [t.text for t in tokens[:len(required)]] != [t.text for t in required]:
            raise ValueError("candidate Rocq declaration/imports/signature differ from canonical statement")
        body = body[tokens[len(required) - 1].end:].strip()
        tokens = _tokens(body)
    if len(tokens) >= 2 and [t.text for t in tokens[:2]] == ["Proof", "."]:
        body = body[tokens[1].end:].strip()
        tokens = _tokens(body)
    if len(tokens) >= 2 and [t.text for t in tokens[-2:]] == ["Qed", "."]:
        body = body[:tokens[-2].start].strip()
    return body


def _assumptions(output: str) -> set[str] | None:
    """Accept a complete Print Assumptions body, never a success substring."""
    text = output.strip()
    if text == "Closed under the global context":
        return set()
    if not text.startswith("Axioms:\n"):
        return None
    body = text[len("Axioms:\n"):]
    # Names are printed at column zero; wrapped types are indented. Axiom types
    # may contain colons themselves, so do not split the whole body on ':'.
    headers = list(_AXIOM_HEADER.finditer(body))
    if not headers or body[:headers[0].start()].strip():
        return None
    names = []
    for i, match in enumerate(headers):
        name = match.group(1)
        stop = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        payload = body[match.end():stop]
        if not NAME.fullmatch(name) or not payload.strip():
            return None
        # Unexpected unindented diagnostics/trailing output are not an audit.
        if any(line and not line[0].isspace() for line in payload.splitlines()[1:]):
            return None
        names.append(name)
    return set(names) if len(names) == len(set(names)) else None


def _audit_report(output: str, begin: str, end: str) -> set[str] | None:
    lines = output.splitlines()
    if lines.count(begin) != 1 or lines.count(end) != 1:
        return None
    first, last = lines.index(begin), lines.index(end)
    return _assumptions("\n".join(lines[first + 1:last])) if first < last else None


def run_detailed(proof_text: str, task, cfg: dict, timeout: int | None = None) -> dict:
    result = {"score": 0.0, "progress": 0.0, "closed_units": []}

    def finish(verdict, log, **fields):
        return {**result, "verdict": verdict, "log": log, **fields}

    try:
        statement = task.meta["statement"]
        header, name = _canonical(statement)
        expected = manifest_for(statement)
        supplied = task.meta.get("manifest", {})
        if not isinstance(supplied, dict):
            return finish("evaluator_error", "manifest must be an object")
        for key in ("statement_hash", "required_signature_hashes", "required_theorems", "proof_units"):
            if key in supplied and supplied[key] != expected[key]:
                return finish("statement_drift", f"canonical {key} mismatch")
        allowed = supplied.get("allowed_axioms", [])
        if not isinstance(allowed, (list, tuple, set, frozenset)) or any(
                not isinstance(a, str) or not NAME.fullmatch(a) for a in allowed):
            return finish("evaluator_error", "invalid Rocq axiom allowlist")
        allowed = set(allowed)
        result.update(statement_hash=expected["statement_hash"], required_theorems=[name])
        try:
            proof = _proof_body(proof_text, header)
        except ValueError as exc:
            return finish("statement_drift", str(exc))
        tokens = _tokens(proof)
        if not tokens:
            return finish("fail", "empty proof")
        banned = [t.text for t in tokens if not t.literal and t.text in FORBIDDEN]
        if banned:
            return finish("banned", f"proof contains forbidden Rocq syntax: {banned[0]}")
        options = cfg.get("rocq", {})
        if options.get("project_dir"):
            return finish("evaluator_error", "Rocq project mappings are not supported by this single-theorem adapter")
        timeout = float(options.get("timeout", 120) if timeout is None else timeout)
        if timeout <= 0:
            return finish("evaluator_error", "timeout must be positive")
    except (KeyError, TypeError, ValueError) as exc:
        return finish("evaluator_error", str(exc))

    status = discover_rocq()
    if not status.ready:
        return finish("toolchain_missing", "Rocq/Coq compiler unavailable; no installation was attempted")
    deadline = time.monotonic() + timeout
    nonce = uuid.uuid4().hex
    begin, end = "DREAMLOOP_ASSUMPTIONS_BEGIN_" + nonce, "DREAMLOOP_ASSUMPTIONS_END_" + nonce
    with tempfile.TemporaryDirectory(prefix="dreamloop-rocq-") as td:
        root = Path(td)
        candidate, audit = root / "Candidate.v", root / "Audit.v"
        candidate.write_text(header + "\nProof.\n" + proof + "\nQed.\n", encoding="utf-8")
        # idtac markers and Print Assumptions execute ONLY in this trusted file.
        # Candidate diagnostics/idtac output can never masquerade as its report.
        audit.write_text(
            "Require Import Candidate.\n"
            f'Goal True.\n  idtac "{begin}".\n  exact I.\nQed.\n'
            f"Print Assumptions Candidate.{name}.\n"
            f'Goal True.\n  idtac "{end}".\n  exact I.\nQed.\n', encoding="utf-8")

        def execute(path):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "", "", -1, True
            return run_command([*status.command, "-q", "-Q", str(root), "", str(path)],
                               cwd=root, timeout=remaining, mem_mb=2048, nproc=512,
                               mask_home=True, require_strong=True,
                               readonly_commands=status.command)

        try:
            out, err, rc, expired = execute(candidate)
            output = (out or "") + "\n" + (err or "")
            if expired:
                return finish("timeout", f"Rocq timed out after {timeout:g}s")
            if rc != 0:
                return finish("fail", output[-2000:].strip() or f"Rocq exited {rc}")
            out, err, rc, expired = execute(audit)
        except (IsolationError, OSError) as exc:
            return finish("evaluator_error", str(exc))
    output = (out or "") + "\n" + (err or "")
    if expired:
        return finish("timeout", "Rocq assumptions audit timed out")
    if rc != 0:
        return finish("evaluator_error", "Rocq required-theorem audit failed: " + output[-2000:])
    axioms = _audit_report(output, begin, end)
    if axioms is None:
        return finish("evaluator_error", "Rocq assumptions report was missing, ambiguous or unparseable")
    if not axioms <= allowed:
        return finish("banned", f"axiom allowlist violation: {sorted(axioms - allowed)}", axioms=sorted(axioms))
    return finish("pass", "Rocq accepted the required theorem and Print Assumptions audit",
                  score=1.0, progress=1.0, closed_units=[name], axioms=sorted(axioms),
                  attestation_kind="rocq_kernel_assumptions", errors=0)


def run(proof_text: str, task, cfg: dict, timeout: int | None = None):
    result = run_detailed(proof_text, task, cfg, timeout)
    return result["verdict"], result["log"]
