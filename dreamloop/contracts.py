"""Versioned Workbench contracts frozen before backend implementation."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import hashlib
import json
from typing import Any


class ErrorCode(str, Enum):
    STRONG_ISOLATION_UNAVAILABLE = "strong_isolation_unavailable"
    INVALID_CAPABILITY = "invalid_capability"
    MOUNT_ESCAPE = "mount_escape"
    EVALUATOR_HIDDEN = "evaluator_hidden"
    SESSION_CONFLICT = "session_conflict"
    COMMAND_DUPLICATE = "command_duplicate"
    VERSION_CONFLICT = "version_conflict"
    RESOURCE_TIMEOUT = "resource_timeout"
    PROCESS_CLEANUP_FAILED = "process_cleanup_failed"
    EVALUATOR_ERROR = "evaluator_error"
    TOOLCHAIN_MISSING = "toolchain_missing"
    STATEMENT_DRIFT = "statement_drift"
    INVALID_REQUEST = "invalid_request"
    TASK_NOT_READY = "task_not_ready"
    CURSOR_EXPIRED = "cursor_expired"


@dataclass(frozen=True)
class TaskManifest:
    task_id: str
    version: int
    kind: str
    problem_blob: str
    evaluator_blob: str | None
    baseline_blob: str | None
    statement_hash: str | None = None
    toolchain: dict[str, str] = field(default_factory=dict)
    sanity: dict[str, Any] = field(default_factory=dict)
    human_gate: bool = True

    def __post_init__(self):
        if not self.task_id or self.version < 1 or not self.kind:
            raise ValueError("task manifest identity is required")
        if not self.problem_blob:
            raise ValueError("task manifest requires a problem blob")


@dataclass(frozen=True)
class MountSpec:
    name: str
    host_path: str
    guest_path: str
    mode: str  # ro | rw
    purpose: str

    def __post_init__(self):
        if self.mode not in {"ro", "rw"}:
            raise ValueError("mount mode must be ro or rw")
        if not self.name or not self.guest_path.startswith("/") or not self.host_path.startswith("/"):
            raise ValueError("mount name and absolute host/guest paths are required")
        if any(".." in path.split("/") or "\x00" in path for path in (self.host_path, self.guest_path)):
            raise ValueError("mount path may not escape its root")


@dataclass(frozen=True)
class IsolationSpec:
    backend: str  # dlbox | container | fake | process
    network: str = "off"  # off | allowlist
    read_mounts: tuple[MountSpec, ...] = ()
    write_mounts: tuple[MountSpec, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    timeout_seconds: int = 60
    memory_mb: int | None = 1024
    process_limit: int = 512
    shell_allowed: bool = False
    require_strong: bool = True

    def __post_init__(self):
        if self.network not in {"off", "allowlist"}:
            raise ValueError("network must be off or allowlist")
        if self.timeout_seconds <= 0 or self.process_limit <= 0:
            raise ValueError("resource limits must be positive")
        if self.require_strong and self.backend in {"process", "fake"}:
            raise ValueError("weak backend cannot satisfy require_strong")
        names = [m.name for m in (*self.read_mounts, *self.write_mounts)]
        if len(names) != len(set(names)):
            raise ValueError("mount names must be unique")
        if any(name == "DATABASE_URL" or name.endswith("_API_KEY") or "TOKEN" in name
               or name.startswith("AWS_") for name in self.env_allowlist):
            raise ValueError("secret environment variable in allowlist")


@dataclass(frozen=True)
class SessionManifest:
    schema_version: int
    run_id: str
    session_id: str
    role: str
    isolation: IsolationSpec
    evaluator_paths: tuple[str, ...] = ()
    database_paths: tuple[str, ...] = ()
    other_session_paths: tuple[str, ...] = ()
    workspace_path: str = ""

    def validate(self) -> None:
        if self.session_id not in {"A", "B", "C"}:
            raise ValueError("session_id must be A, B, or C")
        from pathlib import Path

        def canonical(value):
            if not value or not Path(value).is_absolute() or "\x00" in value:
                raise ValueError("session paths must be absolute")
            return Path(value).resolve()

        visible = [canonical(m.host_path) for m in (*self.isolation.read_mounts, *self.isolation.write_mounts)]
        forbidden = [canonical(path) for path in (*self.evaluator_paths, *self.database_paths, *self.other_session_paths)]
        # A parent mount exposes every forbidden descendant, including through
        # symlinks. A child of a forbidden directory is forbidden as well.
        if any(a == b or a in b.parents or b in a.parents for a in visible for b in forbidden):
            raise ValueError("forbidden path overlaps session mounts")
        if self.session_id in {"B", "C"} and self.evaluator_paths:
            workspace = canonical(self.workspace_path)
            if any(path == workspace or workspace in path.parents for path in map(canonical, self.evaluator_paths)):
                raise ValueError("evaluator must not be inside B/C workspace")


@dataclass(frozen=True)
class EvaluatorResult:
    score: float
    verdict: str
    diagnostics: str = ""
    metrics: dict[str, float] = field(default_factory=dict)
    artifact_hash: str = ""
    evaluator_version: str = ""

    def __post_init__(self):
        if self.score != self.score or self.score in (float("inf"), float("-inf")):
            raise ValueError("score must be finite")
        if not self.verdict:
            raise ValueError("verdict is required")


@dataclass(frozen=True)
class EventEnvelope:
    event_id: str
    sequence: int
    run_id: str
    event_type: str
    occurred_at: str
    summary: dict[str, Any]
    blob_refs: tuple[str, ...] = ()
    schema_version: int = 1
    actor: str = "system"

    def __post_init__(self):
        if self.sequence < 1 or self.schema_version < 1:
            raise ValueError("sequence and schema_version must be positive")


def _jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if hasattr(value, "__dataclass_fields__"):
        return {k: _jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


def to_dict(value: Any) -> dict[str, Any]:
    return _jsonable(value)


def canonical_json(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()
