"""Small executable harness protocol. API calls reuse dreamloop.llm unchanged."""
from __future__ import annotations

from copy import deepcopy
import json
import os
import re
import shutil
import subprocess
from typing import Protocol

from ..tasks.base import Task
from . import prompts

_CLI_DISCOVERY_TARGETS = (
    ("claude", "Claude Code CLI", "claude"),
    ("gemini", "Gemini CLI", "gemini"),
    ("codex", "Codex CLI", "codex"),
)
_ENTRY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}")
_LEAN_STMT_RE = re.compile(r"(?:theorem|lemma)\s+[A-Za-z][\w']*\s+.+:= by")
_LEAN_FORBIDDEN_RE = re.compile(r"\b(import|axiom|unsafe|sorry|admit|set_option|run_cmd)\b")


class HarnessError(ValueError):
    pass


class Harness(Protocol):
    id: str
    model: str
    def complete(self, role: str, context: str) -> str: ...


# These are deliberately named demos, not fallback answers to arbitrary requests.
DEMOS = {
    "demo:python-sum": ("Return the sum of a list of integers.", "total", [
        {"args": [[]], "expected": 0}, {"args": [[1, -3, 7]], "expected": 5},
        {"args": [[10, 20]], "expected": 30}], "def total(values):\n    return sum(values)\n"),
    "demo:python-reverse": ("Reverse a string, preserving all characters.", "reverse", [
        {"args": [""], "expected": ""}, {"args": ["abc"], "expected": "cba"},
        {"args": ["a b"], "expected": "b a"}], "def reverse(value):\n    return value[::-1]\n"),
}


def _discovered_clis(cfg: dict) -> list[dict]:
    configured = ((cfg or {}).get("workbench") or {}).get("cli_harnesses") or {}
    items = []
    for cli_id, display_name, binary in _CLI_DISCOVERY_TARGETS:
        spec = configured.get(cli_id) if isinstance(configured, dict) else None
        exe = (spec.get("command")[0] if isinstance(spec, dict) and isinstance(spec.get("command"), list) and spec["command"]
               else binary)
        resolved = shutil.which(exe) if isinstance(exe, str) else None
        enabled = bool(resolved and isinstance(spec, dict) and spec.get("audited") is True and spec.get("models"))
        items.append({
            "id": cli_id, "display_name": display_name, "binary": exe,
            "installed": bool(resolved), "audited": enabled,
            "status": "ready" if enabled else ("requires_explicit_opt_in" if resolved else "not_installed"),
            "models": list(spec.get("models", [])) if enabled else [],
        })
    return items


def capabilities(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or {}
    api = cfg.get("api", {})
    model = api.get("model")
    key_env = api.get("key_env", "DREAMLOOP_API_KEY")
    ready = bool(model and api.get("base_url") and os.environ.get(key_env))
    discovered = _discovered_clis(cfg)
    ready_cli_models = [f"{c['id']}:{m}" for c in discovered if c["audited"] for m in c["models"]]

    def item(id, name, available, models, reason=None):
        return {"id": id, "display_name": name, "installed": available,
                "status": "ready" if available else "disabled", "reason": reason,
                "models": [{"id": m, "reasoning_effort": ["default"], "supports_streaming": False} for m in models],
                "capabilities": {"shell": False, "file_edit": False, "streaming": False,
                                 "approval_mode": True, "workspace_policy": True},
                "task_types": ["python-pure-function", "lean-core-theorem"],
                "quota": {"remaining_tokens": None, "source": "not_queried"}}
    return [item("openai-compatible", "Configured API (dreamloop.llm)", ready, [model] if model else [],
                 None if ready else "configured endpoint, model and API credential required"),
            {**item("mock", "Offline demo only", True, ["offline-demo-v1"]),
             "offline_demo": True, "demo_requests": list(DEMOS), "task_types": ["named-python-demo"]},
            {**item("local-process", "External CLI (audited)" if ready_cli_models else "External CLI (disabled)",
                    bool(ready_cli_models), ready_cli_models,
                    None if ready_cli_models else "no authenticated, audited CLI adapter is configured"),
             "discovered_clis": discovered}]


class APIHarness:
    id = "openai-compatible"
    def __init__(self, cfg, model):
        self.cfg = deepcopy(cfg)
        self.model = model
        self.cfg["api"]["model"] = model
        self.calls = []

    def complete(self, role, context):
        from .. import llm
        self.calls.append(prompts.provenance(role, context))
        # llm.chat has no effort parameter: only 'default' is advertised/accepted.
        return llm.chat(self.cfg, prompts.system(role), context, temperature=0.2, max_tokens=4096)


class MockHarness:
    id = "mock"
    model = "offline-demo-v1"
    def __init__(self):
        self.calls = []

    def complete(self, role, context):
        self.calls.append(prompts.provenance(role, context))
        if role == "A":
            if context not in DEMOS:
                raise HarnessError("unsupported_task:mock_requires_named_demo")
            problem, entry, fixtures, _ = DEMOS[context]
            return json.dumps({"kind": "python", "problem": problem, "entry_point": entry, "fixtures": fixtures})
        if role in {"B", "C"}:
            public = json.loads(context)
            for problem, entry, _, code in DEMOS.values():
                if public.get("problem") == problem and public.get("entry_point") == entry:
                    if role == "B" and entry == "total":
                        return "def total(values):\n    result = 0\n    for value in values:\n        result += value\n    return result\n"
                    if role == "B" and entry == "reverse":
                        return "def reverse(value):\n    return ''.join(reversed(value))\n"
                    return code
            raise HarnessError("unsupported_task:unknown_demo")
        if role == "D":
            from ..policy_loader import BUILTIN_POLICY
            from pathlib import Path
            return Path(BUILTIN_POLICY).read_text(encoding="utf-8")
        raise HarnessError("unsupported_role")


class LocalCLIHarness:
    """Audited, no-shell headless CLI harness (opt-in only via config)."""
    id = "local-process"

    def __init__(self, cfg, model):
        if ":" not in model:
            raise HarnessError("unsupported_model")
        cli_id, cli_model = model.split(":", 1)
        spec = (((cfg or {}).get("workbench") or {}).get("cli_harnesses") or {}).get(cli_id)
        if not isinstance(spec, dict) or spec.get("audited") is not True or cli_model not in (spec.get("models") or []):
            raise HarnessError("unsupported_harness")
        cmd = spec.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(part, str) and part for part in cmd):
            raise HarnessError("invalid_cli_command")
        resolved = shutil.which(cmd[0])
        if not resolved:
            raise HarnessError("unsupported_harness")
        self.command = [resolved, *cmd[1:]]
        self.model = model
        self.cli_model = cli_model
        self.timeout = max(1, min(int(spec.get("timeout", 120)), 600))
        self.calls = []

    def complete(self, role, context):
        self.calls.append(prompts.provenance(role, context))
        payload = json.dumps({"role": role, "model": self.cli_model,
                              "system": prompts.system(role), "context": context}, ensure_ascii=False)
        env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG", "LC_ALL"}}
        proc = subprocess.run(self.command, input=payload, text=True, capture_output=True,
                              timeout=self.timeout, env=env, shell=False)
        if proc.returncode != 0:
            raise HarnessError(f"cli_harness_failed:rc={proc.returncode}")
        return proc.stdout.strip()


def resolve(cfg, harness_id=None, model_id=None, effort="default") -> Harness:
    harness_id = harness_id or ("mock" if os.environ.get("DREAMLOOP_MOCK") == "1" else "openai-compatible")
    cap = next((c for c in capabilities(cfg) if c["id"] == harness_id), None)
    if not cap or not cap["installed"]:
        raise HarnessError("unsupported_harness")
    models = [m["id"] for m in cap["models"]]
    model_id = model_id or (models[0] if models else None)
    if model_id not in models:
        raise HarnessError("unsupported_model")
    if effort != "default":
        raise HarnessError("unsupported_effort:only_default_is_used_by_this_adapter")
    if harness_id == "mock":
        return MockHarness()
    if harness_id == "local-process":
        return LocalCLIHarness(cfg, model_id)
    return APIHarness(cfg, model_id)


def draft(harness: Harness, request: str, task_id: str) -> tuple[Task, str, list[dict]]:
    from ..llm import extract_fence
    try:
        value = json.loads(harness.complete("A", request))
    except (json.JSONDecodeError, TypeError) as exc:
        raise HarnessError("invalid_task_contract") from exc
    if not isinstance(value, dict) or value.get("unsupported_task"):
        raise HarnessError("unsupported_task")
    kind, problem = value.get("kind"), value.get("problem")
    if not isinstance(problem, str) or not problem.strip() or len(problem) > 30000:
        raise HarnessError("invalid_problem")
    if kind == "python":
        entry, fixtures = value.get("entry_point"), value.get("fixtures")
        if not isinstance(entry, str) or not _ENTRY_RE.fullmatch(entry):
            raise HarnessError("invalid_entry_point")
        if not isinstance(fixtures, list) or not 3 <= len(fixtures) <= 100:
            raise HarnessError("invalid_fixtures")
        for fixture in fixtures:
            if (not isinstance(fixture, dict) or set(fixture) - {"args", "kwargs", "expected"}
                    or not isinstance(fixture.get("args"), list) or "expected" not in fixture
                    or not isinstance(fixture.get("kwargs", {}), dict)):
                raise HarnessError("invalid_fixtures")
        if len(json.dumps(fixtures, allow_nan=False)) > 100000:
            raise HarnessError("invalid_fixtures")
        task = Task(task_id, "code", problem, {"entry_point": entry, "fixtures": fixtures,
                                               "workbench_evaluator": "json-function-v1"})
    elif kind == "lean":
        from ..verifiers.lean_check import manifest_for
        statement = value.get("statement", "")
        # Core single-theorem tasks only; imports, declarations and commands are unsupported.
        if (not isinstance(statement, str) or len(statement) > 10000 or "\n" in statement.strip()
                or not _LEAN_STMT_RE.fullmatch(statement.strip())
                or _LEAN_FORBIDDEN_RE.search(statement)):
            raise HarnessError("unsupported_task:single_core_theorem_required")
        task = Task(task_id, "lean", problem, {"statement": statement.strip(), "manifest": manifest_for(statement.strip())})
    else:
        raise HarnessError("unsupported_task")
    # No A output other than the explicit public projection enters B.
    baseline = extract_fence(harness.complete("B", prompts.public_context(task)))
    if not baseline or len(baseline) > 100000:
        raise HarnessError("invalid_baseline")
    return task, baseline, list(harness.calls)
