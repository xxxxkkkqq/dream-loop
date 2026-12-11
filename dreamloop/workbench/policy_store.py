"""Durable policy deployment with a compare-and-swap lineage.

A run pins its input hash. Finishing an older run cannot overwrite a policy
selected by another run. This module never imports or executes policy source.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
from pathlib import Path

from ..policy_loader import BUILTIN_POLICY
from .persistence import utc_now


def _digest(source):
    return "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()


class PolicyStore:
    def __init__(self, store):
        self.store = store
        initial_ref = store.blobs.put(Path(BUILTIN_POLICY).read_text(encoding="utf-8"))
        with store.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS policy_deployment (id INTEGER PRIMARY KEY CHECK(id=1), source_ref TEXT NOT NULL, generation INTEGER NOT NULL, run_id TEXT, updated_at TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO policy_deployment VALUES(1,?,0,NULL,?)", (initial_ref, utc_now()))

    def current(self):
        with self.store._connect() as conn:
            row = conn.execute("SELECT source_ref,generation FROM policy_deployment WHERE id=1").fetchone()
        source = self.store.blobs.get(row["source_ref"]).decode("utf-8")
        if _digest(source) != row["source_ref"]:
            raise ValueError("policy_blob_hash_mismatch")
        return {"source": source, "ref": row["source_ref"], "generation": row["generation"]}

    def promote(self, source, *, expected_ref, run_id, conn=None):
        if not isinstance(source, str) or not source.strip() or len(source.encode("utf-8")) > 256 * 1024:
            raise ValueError("invalid_policy_source")
        compile(source, "<selected-policy>", "exec")  # syntax check only
        source_ref = self.store.blobs.put(source)
        # Reuse the run-completion transaction so deployment, status and audit
        # references either all commit or all roll back.
        with (self.store.transaction() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute("SELECT source_ref,generation FROM policy_deployment WHERE id=1").fetchone()
            if row["source_ref"] != expected_ref:
                return {"status": "conflict", "ref": row["source_ref"], "generation": row["generation"]}
            if source_ref == expected_ref:
                return {"status": "unchanged", "ref": source_ref, "generation": row["generation"]}
            changed = conn.execute("UPDATE policy_deployment SET source_ref=?,generation=generation+1,run_id=?,updated_at=? WHERE id=1 AND source_ref=? AND generation=?",
                                   (source_ref, run_id, utc_now(), expected_ref, row["generation"])).rowcount
            if changed != 1:
                raise ValueError("policy_version_conflict")
            return {"status": "deployed", "ref": source_ref, "generation": row["generation"] + 1}
