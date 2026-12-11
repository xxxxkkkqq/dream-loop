"""Single-theorem Lean evaluator with independent kernel declaration audits.

The manifest's hashes describe *source text/tokens*, not an AST attestation.
At evaluation time Lean elaborates a trusted reference header, and a separate
process imports the candidate's .olean to attest its actual declaration type
and ``#print axioms`` report. Failed compilations receive no progress credit.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

from ..isolation import IsolationError, kill_process_group, run_command, spawn_command
from ..toolchain import discover

FENCE = re.compile(r"```(?:lean|lean4)?[ \t]*\n(.*?)```", re.S)
DEFAULT_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
# Proof fragments may use ordinary tactics/terms, not introduce commands or run
# arbitrary elaborator/IO programs. Kernel audits remain mandatory: this is a
# conservative lexical boundary, not a replacement for Lean's parser/kernel.
FORBIDDEN = frozenset({
    "sorry", "admit", "sorryAx", "axiom", "axioms", "constant", "constants",
    "unsafe", "implemented_by", "extern", "native_decide", "ofReduceBool",
    "ofReduceNat", "trustCompiler", "unsafeCast", "run_tac", "run_elab",
    "evalExpr", "evalTactic", "evalTerm", "runTermElab", "IO",
    "theorem", "lemma", "example", "def", "abbrev", "opaque", "instance",
    "structure", "inductive", "class", "mutual", "namespace", "section",
    "end", "import", "prelude", "open", "export", "attribute", "set_option",
    "initialize", "builtin_initialize", "macro", "macro_rules", "elab",
    "elab_rules", "syntax", "declare_syntax_cat", "notation", "infix",
    "infixl", "infixr", "prefix", "postfix", "local", "scoped",
})
IDENT = re.compile(r"[^\W\d][\w']*", re.UNICODE)
NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", re.UNICODE)
RAW_STRING = re.compile(r'r(#+)?"')
CHAR_LIT = re.compile(r"'(?:\\(?:u\{[0-9a-fA-F]+\}|.)|[^'\\\n])'")


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    start: int
    end: int


def _lex(source: str) -> tuple[str, list[_Token]]:
    """Mask nested Lean comments and literals, retaining offsets and tokens.

    Strings (including raw strings) are kept verbatim in the token stream so
    signature comparison never equates e.g. ``\"a b\"`` with ``\"a  b\"``.
    Interpolated strings are rejected by the proof policy because their holes
    are executable syntax, not inert string contents.
    """
    masked = list(source)
    tokens = []
    i, n = 0, len(source)

    def hide(start, stop):
        for k in range(start, stop):
            if source[k] not in "\r\n":
                masked[k] = " "

    while i < n:
        start = i
        if source[i].isspace():
            i += 1
            continue
        if source.startswith("--", i):
            stop = source.find("\n", i)
            i = n if stop < 0 else stop
            hide(start, i)
            continue
        if source.startswith("/-", i):
            depth = 1
            i += 2
            while i < n and depth:
                if source.startswith("/-", i):
                    depth += 1
                    i += 2
                elif source.startswith("-/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth:
                raise ValueError("unterminated Lean block comment")
            hide(start, i)
            continue
        raw = RAW_STRING.match(source, i) if source[i] == "r" else None
        if raw:
            terminator = '"' + (raw.group(1) or "")
            stop = source.find(terminator, raw.end())
            if stop < 0:
                raise ValueError("unterminated Lean raw string")
            i = stop + len(terminator)
            tokens.append(_Token("string", source[start:i], start, i))
            hide(start, i)
            continue
        if source[i] == '"':
            i += 1
            while i < n and source[i] != '"':
                i += 2 if source[i] == "\\" else 1
            if i >= n:
                raise ValueError("unterminated Lean string")
            i += 1
            tokens.append(_Token("string", source[start:i], start, i))
            hide(start, i)
            continue
        char = CHAR_LIT.match(source, i) if source[i] == "'" else None
        if char:
            i = char.end()
            tokens.append(_Token("string", source[start:i], start, i))
            hide(start, i)
            continue
        if source[i] == "«":
            stop = source.find("»", i + 1)
            if stop < 0:
                raise ValueError("unterminated Lean quoted identifier")
            i = stop + 1
            tokens.append(_Token("ident", source[start:i], start, i))
            continue
        ident = IDENT.match(source, i)
        if ident:
            i = ident.end()
            tokens.append(_Token("ident", source[start:i], start, i))
            continue
        i += 1
        tokens.append(_Token("symbol", source[start:i], start, i))
    return "".join(masked), tokens


def _token_key(source: str) -> tuple[str, ...]:
    return tuple(token.text for token in _lex(source)[1])


@dataclass(frozen=True)
class _Canonical:
    statement: str
    name: str
    header: str
    closing: str


def _canonical(statement: str) -> _Canonical:
    if not isinstance(statement, str) or not statement.strip():
        raise ValueError("missing canonical Lean statement")
    masked, tokens = _lex(statement)
    declarations = [t for t in tokens if t.text in {"theorem", "lemma", "example"}]
    if len(declarations) != 1 or declarations[0].text == "example":
        raise ValueError("only one named canonical theorem/proof unit is supported")
    declaration = declarations[0]
    if tuple(t.text for t in tokens[-3:]) != (":", "=", "by"):
        raise ValueError("canonical statement must end with ':= by'")
    prefix = masked[:declaration.start]
    if re.search(r"\b(?:private|def|abbrev|opaque|axiom|constant|instance|inductive|structure|class|macro|elab)\b", prefix):
        raise ValueError("unsupported declaration in canonical preamble")
    match = NAME.match(masked, declaration.end + len(masked[declaration.end:])
                       - len(masked[declaration.end:].lstrip()))
    if not match:
        raise ValueError("canonical theorem needs an ordinary, named Lean identifier")
    name = match.group()
    stack: list[tuple[str, str]] = []
    for line in prefix.splitlines():
        command = re.fullmatch(r"\s*(namespace|section|end)(?:\s+(\S+))?\s*", line)
        if not command:
            if re.search(r"\b(?:namespace|section|end)\b", line):
                raise ValueError("namespace/section commands must occupy their own canonical line")
            continue
        kind, label = command.groups()
        if kind == "end":
            if not stack or (label and label != stack[-1][1]):
                raise ValueError("unbalanced canonical namespace/section")
            stack.pop()
        else:
            if kind == "namespace" and (not label or not NAME.fullmatch(label)):
                raise ValueError("unsupported canonical namespace")
            stack.append((kind, label or ""))
    namespaces = [label for kind, label in stack if kind == "namespace"]
    name = name.removeprefix("_root_.") if name.startswith("_root_.") else ".".join([*namespaces, name])
    closing = "".join("\nend" + (" " + label if label else "") for _, label in reversed(stack)) + "\n"
    return _Canonical(statement, name, statement[:tokens[-3].start], closing)


def statement_hash(statement: str) -> str:
    return "sha256:" + hashlib.sha256(statement.encode("utf-8")).hexdigest()


def signature_hash(statement: str) -> str:
    """Hash canonical header *tokens*, not an AST or elaborated type."""
    header = _canonical(statement).header
    data = json.dumps(_token_key(header), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def manifest_for(statement: str) -> dict:
    canonical = _canonical(statement)
    return {
        "schema_version": 2,
        "statement_hash": statement_hash(statement),
        "signature_hash_kind": "source_tokens",
        "required_signature_hashes": {canonical.name: signature_hash(statement)},
        "required_theorems": [canonical.name],
        "allowed_axioms": sorted(DEFAULT_AXIOMS),
        "proof_units": [{"name": canonical.name, "kind": "theorem", "required": True}],
    }


def _unfence(text: str) -> str:
    matches = FENCE.findall(text or "")
    return (max(matches, key=len) if matches else (text or "")).strip()


def _proof_body(text: str, canonical: _Canonical) -> str:
    body = _unfence(text)
    tokens = _lex(body)[1]
    if any(t.text in {"theorem", "lemma", "example"} for t in tokens):
        required = _token_key(canonical.statement)
        if tuple(t.text for t in tokens[:len(required)]) != required:
            raise ValueError("candidate theorem/imports/namespace/signature differ from canonical statement")
        body = body[tokens[len(required) - 1].end:].strip()
    return body


def _forbidden(proof: str) -> str | None:
    _, tokens = _lex(proof)
    for i, token in enumerate(tokens):
        if token.kind == "ident":
            name = token.text.removeprefix("«").removesuffix("»")
            # Quoted qualified names must not hide a forbidden component either.
            if any(part in FORBIDDEN for part in name.split(".")):
                return name
        if token.text == "#" and i + 1 < len(tokens) and tokens[i + 1].kind == "ident":
            return "Lean command directive"
        if token.kind == "string" and i and tokens[i - 1].text == "!":
            return "interpolated string (executable holes are unsupported)"
    return None


def _messages(output: str) -> list[tuple[str, str]]:
    messages = []
    for line in (output or "").splitlines():
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            messages.append(("text", line))
            continue
        if isinstance(value, dict) and isinstance(value.get("data"), str):
            messages.append((value.get("severity", "text"), value["data"]))
        else:
            messages.append(("text", line))
    return messages


def _error_count(output: str) -> int:
    return sum(1 for severity, message in _messages(output)
               if severity == "error" or (severity == "text" and re.search(r"\berror\s*:", message, re.I)))


def _axioms(output: str, name: str | None = None) -> set[str] | None:
    """Parse exactly one complete, name-bound, possibly multiline report."""
    text = "\n".join(message for _, message in _messages(output))
    identifier = re.escape(name) if name else r"[^'\s]+"
    pattern = (rf"^'{identifier}'\s+(?:depends on axioms:\s*\[([^\]]*)\]"
               rf"|does not depend on any axioms)\s*$")
    matches = list(re.finditer(pattern, text, re.M))
    if len(matches) != 1:
        return None
    entries = matches[0].group(1)
    if entries is None:
        return set()
    parts = [part.strip() for part in entries.split(",")] if entries.strip() else []
    if any(not NAME.fullmatch(part) for part in parts) or len(parts) != len(set(parts)):
        return None
    return set(parts)


def _type_report(output: str, marker: str) -> str | None:
    reports = [message[len(marker):] for severity, message in _messages(output)
               if severity == "information" and message.startswith(marker)]
    return reports[0] if len(reports) == 1 and reports[0] else None


def _audit(canonical: _Canonical, marker: str) -> str:
    # The ordinary identifier grammar checked above makes these Lean quotations
    # non-injectable. The audit runs outside any canonical namespace/section.
    return f'''\nopen Lean Elab Command in
run_cmd do
  let info ← getConstInfo `{canonical.name}
  match info with
  | .thmInfo _ => pure ()
  | _ => throwError "required declaration is not a theorem"
  logInfo m!"{marker}{{reprStr (info.levelParams, info.type)}}"
#print axioms {canonical.name}
'''


def _source(canonical: _Canonical, proof: str) -> str:
    return ("import Lean\n" + canonical.statement + "\n  "
            + "\n  ".join(proof.splitlines()) + canonical.closing)


def _toolchain_command(status, project_dir: str):
    if project_dir:
        return [status.lake, "env", status.lean, "--threads=1", "--json"]
    return [status.lean, "--threads=1", "--json"]


def run_detailed(proof_text: str, task, cfg: dict, timeout: int | None = None) -> dict:
    result = {"score": 0.0, "progress": 0.0, "closed_units": []}

    def finish(verdict, log, **fields):
        return {**result, "verdict": verdict, "log": log, **fields}

    try:
        statement = task.meta["statement"]
        canonical = _canonical(statement)
        expected = manifest_for(statement)
        supplied = task.meta.get("manifest", {})
        if not isinstance(supplied, dict):
            return finish("evaluator_error", "manifest must be an object")
        # Names, signature and proof units are derived exclusively from the
        # canonical statement. Metadata may validate them, never replace them.
        for key in ("statement_hash", "required_signature_hashes", "required_theorems", "proof_units"):
            if key in supplied and supplied[key] != expected[key]:
                return finish("statement_drift", f"canonical {key} mismatch")
        allowed = supplied.get("allowed_axioms", expected["allowed_axioms"])
        if not isinstance(allowed, (list, tuple, set, frozenset)) or any(not isinstance(a, str) for a in allowed):
            return finish("evaluator_error", "invalid axiom allowlist")
        allowed = set(allowed)
        if not allowed <= DEFAULT_AXIOMS:
            return finish("evaluator_error", "axiom allowlist cannot enable untrusted axioms")
        result.update(statement_hash=expected["statement_hash"], required_theorems=[canonical.name])
        try:
            proof = _proof_body(proof_text, canonical)
        except ValueError as exc:
            return finish("statement_drift", str(exc))
        if not proof:
            return finish("fail", "empty proof")
        forbidden = _forbidden(proof)
        if forbidden:
            return finish("banned", f"proof contains forbidden syntax: {forbidden}")
        options = cfg.get("lean", {})
        timeout = float(options.get("timeout", 120) if timeout is None else timeout)
        if timeout <= 0:
            return finish("evaluator_error", "timeout must be positive")
    except (KeyError, TypeError, ValueError) as exc:
        return finish("evaluator_error", str(exc))

    project_dir = options.get("project_dir") or ""
    status = discover(project_dir or None)
    if not status.ready:
        return finish("toolchain_missing", f"Lean toolchain unavailable: {', '.join(status.missing)}")
    command = _toolchain_command(status, project_dir)
    deadline = time.monotonic() + timeout
    marker = "DREAMLOOP_TYPE_" + uuid.uuid4().hex + ":"
    # Never make the real project writable or let Lake populate its .lake
    # directory in-place. Stage only the declarative workspace config, and mount
    # already-installed root/package oleans as read-only into a disposable Lake
    # workspace. Missing dependencies are an error; evaluator runs never build,
    # update, download or install a project/toolchain.
    with tempfile.TemporaryDirectory(prefix="dreamloop-lean-") as td:
        root = Path(td).resolve()
        candidate = root / "Candidate.lean"
        reference = root / "Reference.lean"
        audit = root / "Audit.lean"
        candidate.write_text(_source(canonical, proof), encoding="utf-8")
        reference.write_text(_source(canonical, "sorry") + _audit(canonical, marker), encoding="utf-8")
        # Candidate output is NEVER interpreted as an audit. Import its compiled
        # module in a fresh process, using only evaluator-owned audit commands.
        audit.write_text("import Lean\nimport Candidate\n" + _audit(canonical, marker), encoding="utf-8")

        project_mount = root / ".dreamloop-project"
        extra_mounts = []
        if project_dir:
            try:
                project_source = Path(project_dir).resolve(strict=True)
                if not project_source.is_dir():
                    return finish("evaluator_error", "Lean project_dir is not a directory")
                project_mount.mkdir()
                for filename in ("lakefile.lean", "lakefile.toml", "lake-manifest.json", "lean-toolchain"):
                    source = project_source / filename
                    if source.exists() or source.is_symlink():
                        resolved = source.resolve(strict=True)
                        resolved.relative_to(project_source)
                        if resolved.is_file():
                            shutil.copyfile(resolved, project_mount / filename)
                staged_toolchain = project_mount / "lean-toolchain"
                if not staged_toolchain.is_file():
                    staged_toolchain.write_text("\n", encoding="utf-8")
                for relative, guest in (
                        (Path(".lake/packages"), project_mount / ".lake" / "packages"),
                        (Path(".lake/build/lib/lean"), project_mount / ".lake" / "build" / "lib" / "lean")):
                    guest.mkdir(parents=True, exist_ok=True)
                    source = project_source / relative
                    if source.exists():
                        resolved = source.resolve(strict=True)
                        resolved.relative_to(project_source)
                        if resolved.is_dir():
                            extra_mounts.append((str(resolved), str(guest)))
                command = [status.lake, "-d", str(project_mount), "--no-cache", "env",
                           status.lean, "--threads=1", "--json"]
            except (OSError, RuntimeError, ValueError) as exc:
                return finish("evaluator_error", f"could not safely stage Lean project: {exc}")

        def execute(arguments):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "", "", -1, True
            argv = [*command, "--root", str(root), *arguments]
            kwargs = dict(cwd=root, timeout=remaining, mem_mb=None, nproc=4096,
                          env={"LEAN_PATH": str(root)}, mask_home=True,
                          require_strong=True, readonly_commands=tuple(command),
                          hidden_paths=tuple(cfg.get("workbench", {}).get("hidden_paths", ())))
            if not extra_mounts:
                return run_command(argv, **kwargs)
            # run_command and spawn_command share isolation._prepare. Expose only
            # existing project/package outputs, never the editable project root.
            import subprocess
            process = spawn_command(argv, **kwargs, extra_readonly_mounts=tuple(extra_mounts))
            try:
                out, err = process.communicate(timeout=remaining)
                return out or "", err or "", process.returncode, False
            except subprocess.TimeoutExpired:
                kill_process_group(process)
                out, err = process.communicate()
                return out or "", err or "", process.returncode, True

        try:
            out, err, rc, expired = execute([str(reference)])
            output = (out or "") + "\n" + (err or "")
            if expired:
                return finish("timeout", "Lean reference elaboration timed out")
            reference_type = _type_report(output, marker)
            if rc != 0 or _error_count(output) or reference_type is None:
                return finish("evaluator_error", "canonical Lean header did not elaborate/audit: " + output[-2000:])
            out, err, rc, expired = execute(["-o", str(root / "Candidate.olean"), str(candidate)])
            output = (out or "") + "\n" + (err or "")
            if expired:
                return finish("timeout", f"Lean timed out after {timeout:g}s")
            errors = _error_count(output)
            if rc != 0 or errors:
                return finish("fail", output[-2000:].strip() or f"Lean exited {rc}", errors=errors)
            out, err, rc, expired = execute(["--trust=0", str(audit)])
        except (IsolationError, OSError) as exc:
            return finish("evaluator_error", str(exc))

    output = (out or "") + "\n" + (err or "")
    if expired:
        return finish("timeout", "Lean kernel audit timed out")
    if rc != 0 or _error_count(output):
        return finish("evaluator_error", "Lean kernel audit failed: " + output[-2000:])
    actual_type = _type_report(output, marker)
    axioms = _axioms(output, canonical.name)
    if actual_type is None or axioms is None:
        return finish("evaluator_error", "Lean declaration type/axiom report was missing, ambiguous or unparseable")
    if actual_type != reference_type:
        return finish("statement_drift", "kernel elaborated declaration type differs from canonical reference")
    if not axioms <= allowed:
        return finish("banned", f"axiom allowlist violation: {sorted(axioms - allowed)}", axioms=sorted(axioms))
    return finish("pass", "Lean kernel accepted the required theorem, type and axiom audit",
                  score=1.0, progress=1.0, closed_units=[canonical.name], axioms=sorted(axioms),
                  elaborated_type_hash=statement_hash(actual_type),
                  attestation_kind="lean_kernel_declaration_type", errors=0)


def run(proof_text: str, task, cfg: dict, timeout: int | None = None):
    result = run_detailed(proof_text, task, cfg, timeout)
    return result["verdict"], result["log"]
