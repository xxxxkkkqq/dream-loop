"""Lock a faithful A task/evaluator and independently generated B baseline."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
import threading
import uuid

from ..contracts import TaskManifest, sha256_json
from .evaluation import WorkbenchEvaluator, require_runtime
from .harness import HarnessError, capabilities, draft, resolve
from .persistence import WorkbenchStore, utc_now
from .prompts import digest
from .sanity import SanityFailure, SanityGate


class BootstrapError(ValueError):
    pass


def harness_capabilities(cfg=None):
    return capabilities(cfg)


def _sanity_check(task, baseline, evaluator_descriptor, cfg=None):
    return SanityGate(WorkbenchEvaluator(cfg)).run(task, baseline)


class BootstrapService:
    def __init__(self, store: WorkbenchStore, cfg=None, on_ready=None):
        self.store = store
        self.cfg = deepcopy(cfg or {})
        self.on_ready = on_ready
        self._lock = threading.RLock()
        hidden = self.cfg.setdefault("workbench", {}).setdefault("hidden_paths", [])
        hidden.extend([str(store.db_path.parent), str(store.blobs.root)])

    def _prepare(self, task_id, request, version, human_gate, harness_id, model_id, effort, project_ref):
        if not isinstance(request, str) or not 1 <= len(request.strip()) <= 20000:
            raise BootstrapError("request must be between 1 and 20000 characters")
        if project_ref:
            raise BootstrapError("unsupported_task:repository_projects_not_supported")
        try:
            adapter = resolve(self.cfg, harness_id, model_id, effort)
            require_runtime()
            engine_task, baseline, provenance = draft(adapter, request.strip(), task_id)
            descriptor = {"kind": "python" if engine_task.domain == "code" else "lean", "hidden": True,
                          "schema_version": 1, "task_id": task_id,
                          "evaluator": "json-function-v1" if engine_task.domain == "code" else "lean-kernel-v1",
                          "fixture_count": len(engine_task.meta.get("fixtures", []))}
            sanity = _sanity_check(engine_task, baseline, descriptor, self.cfg)
        except (HarnessError, SanityFailure) as exc:
            raise BootstrapError(str(exc)) from exc
        problem_ref = self.store.blobs.put(engine_task.prompt)
        baseline_ref = self.store.blobs.put(baseline)
        # Contains the hidden fixtures. No public API serves this blob.
        engine_ref = self.store.blobs.put(json.dumps(asdict(engine_task), ensure_ascii=False, sort_keys=True, allow_nan=False))
        evaluator_ref = self.store.blobs.put(json.dumps({**descriptor, "engine_task_blob": engine_ref}, sort_keys=True))
        statement = engine_task.meta.get("statement", engine_task.prompt)
        manifest = asdict(TaskManifest(task_id, version, descriptor["kind"], problem_ref, evaluator_ref,
                                       baseline_ref, statement_hash=digest(statement), sanity=sanity, human_gate=human_gate))
        manifest_ref = self.store.blobs.put(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
        return {"request": request.strip(), "source": "lean" if engine_task.domain == "lean" else "python",
                "project_ref": None, "harness_id": adapter.id, "model_id": adapter.model,
                "reasoning_effort": effort, "offline_demo": adapter.id == "mock",
                "manifest": manifest, "manifest_ref": manifest_ref, "engine_task_ref": engine_ref,
                "engine_task_id": engine_task.id, "evaluator_summary": descriptor,
                "prompt_provenance": provenance, "sanity": sanity,
                "capability_snapshot_hash": sha256_json(next(c for c in capabilities(self.cfg) if c["id"] == adapter.id))}

    def _launch(self, task_id):
        if self.on_ready:
            self.on_ready(task_id)
        return self.store.task_record(task_id)

    def create(self, request, *, human_gate=True, harness_id=None, model_id=None,
               reasoning_effort="default", project_ref=None, auto_confirm_acknowledged=False):
        if type(human_gate) is not bool:
            raise BootstrapError("human_gate must be boolean")
        if not human_gate and auto_confirm_acknowledged is not True:
            raise BootstrapError("auto_confirm_acknowledgement_required")
        task_id = "task_" + uuid.uuid4().hex[:16]
        metadata = self._prepare(task_id, request, 1, human_gate, harness_id, model_id, reasoning_effort, project_ref)
        status = "awaiting_confirmation" if human_gate else "preparing_worktrees"
        if not human_gate:
            metadata.update(confirmed=True, confirmed_at=utc_now(), auto_confirm_acknowledged=True)
        self.store.create_task(task_id, request=request.strip(), status=status, human_gate=human_gate, metadata=metadata)
        self.store.append_task_event_auto(task_id, "task.bootstrapped", {"human_gate": human_gate, "offline_demo": metadata["offline_demo"]})
        self.store.append_task_event_auto(task_id, "task.sanity_checked", metadata["sanity"])
        if not human_gate:
            self.store.append_task_event_auto(task_id, "task.auto_confirmed", {
                "reason": "human_gate_disabled", "risk_acknowledged": True,
                "manifest_ref": metadata["manifest_ref"], "statement_hash": metadata["manifest"]["statement_hash"]})
            return self._launch(task_id)
        return self.store.task_record(task_id)

    def confirm(self, task_id, *, expected_version, manifest_version, statement_hash=None):
        with self._lock:
            task = self.store.task_record(task_id)
            if task is None:
                raise KeyError(task_id)
            if task["version"] != expected_version:
                raise BootstrapError("version_conflict")
            if task["status"] != "awaiting_confirmation":
                raise BootstrapError("task_not_awaiting_confirmation")
            manifest = task["metadata"]["manifest"]
            if manifest["version"] != manifest_version:
                raise BootstrapError("version_conflict")
            if not statement_hash or statement_hash != manifest["statement_hash"]:
                raise BootstrapError("statement_hash_mismatch")
            self.store.update_task(task_id, "preparing_worktrees", expected_version,
                                   metadata_patch={"confirmed_at": utc_now(), "confirmed": True})
            self.store.append_task_event_auto(task_id, "task.confirmed", {
                "manifest_ref": task["metadata"]["manifest_ref"], "statement_hash": statement_hash})
            return self._launch(task_id)

    def edit_request(self, task_id, request, *, expected_version):
        with self._lock:
            task = self.store.task_record(task_id)
            if task is None:
                raise KeyError(task_id)
            if task["version"] != expected_version:
                raise BootstrapError("version_conflict")
            if task["status"] != "awaiting_confirmation":
                raise BootstrapError("task_not_editable")
            old = task["metadata"]
            prepared = self._prepare(task_id, request, old["manifest"]["version"] + 1, task["human_gate"],
                                     old["harness_id"], old["model_id"], old["reasoning_effort"], None)
            prepared.update(edit_requested_at=utc_now(), confirmed=False)
            result = self.store.update_task(task_id, "awaiting_confirmation", expected_version,
                                            metadata_patch=prepared, request=request.strip())
            self.store.append_task_event_auto(task_id, "task.edit_requested", {"manifest_ref": prepared["manifest_ref"]})
            self.store.append_task_event_auto(task_id, "task.sanity_checked", prepared["sanity"])
            return result
