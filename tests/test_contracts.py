"""Phase 0 contract and isolation-manifest checks."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dreamloop.contracts import (
    ErrorCode, EventEnvelope, EvaluatorResult, IsolationSpec, MountSpec,
    SessionManifest, sha256_json, to_dict,
)
from dreamloop.isolation import create_session_layout


def main():
    ro = MountSpec("problem", "/runtime/problem", "/workspace/problem", "ro", "task")
    rw = MountSpec("candidate", "/runtime/candidate", "/workspace", "rw", "artifact")
    spec = IsolationSpec("dlbox", read_mounts=(ro,), write_mounts=(rw,), env_allowlist=("PATH",))
    manifest = SessionManifest(1, "run-1", "C", "exploration", spec,
                               evaluator_paths=("/runtime/evaluator",),
                               database_paths=("/runtime/db.sqlite",),
                               other_session_paths=("/runtime/session_a",),
                               workspace_path="/runtime/candidate")
    manifest.validate()
    assert to_dict(manifest)["isolation"]["read_mounts"][0]["mode"] == "ro"
    assert sha256_json(manifest).startswith("sha256:")
    assert ErrorCode.STRONG_ISOLATION_UNAVAILABLE.value == "strong_isolation_unavailable"
    result = EvaluatorResult(0.5, "fail", metrics={"errors": 1.0})
    assert to_dict(result)["score"] == 0.5
    event = EventEnvelope("evt-1", 1, "run-1", "node.evaluated", "2026-01-01T00:00:00Z", {"score": 0.5})
    assert to_dict(event)["schema_version"] == 1

    with tempfile.TemporaryDirectory() as td:
        layout = create_session_layout(td, "run-1")
        assert os.path.exists(layout.manifest_path)
        assert set(layout.sessions) == {"A", "B", "C"}
        assert all(spec.evaluator_hidden for spec in layout.sessions.values())

    print("contract self-test OK")


if __name__ == "__main__":
    main()
