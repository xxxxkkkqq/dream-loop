"""SQLite metadata/event store and content-addressed blob storage (Phase 1)."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any

from ..contracts import EventEnvelope


_SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY, request TEXT NOT NULL, status TEXT NOT NULL,
  human_gate INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1, metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS task_events (
  task_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL, occurred_at TEXT NOT NULL, actor TEXT NOT NULL,
  summary_json TEXT NOT NULL, blob_refs_json TEXT NOT NULL, schema_version INTEGER NOT NULL,
  PRIMARY KEY(task_id,sequence), FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, status TEXT NOT NULL, source TEXT, task_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
  metadata_json TEXT NOT NULL DEFAULT '{}', FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);
CREATE TABLE IF NOT EXISTS nodes (
  run_id TEXT NOT NULL, node_id TEXT NOT NULL, created_order INTEGER NOT NULL,
  parent_id TEXT, branch INTEGER,
  attempt INTEGER, score REAL NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
  artifact_blob TEXT, diagnostics_blob TEXT,
  PRIMARY KEY(run_id,node_id), FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(run_id,parent_id);
CREATE INDEX IF NOT EXISTS nodes_order ON nodes(run_id,created_order);
CREATE INDEX IF NOT EXISTS runs_task_created ON runs(task_id,created_at);
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL, occurred_at TEXT NOT NULL, actor TEXT NOT NULL,
  summary_json TEXT NOT NULL, blob_refs_json TEXT NOT NULL, schema_version INTEGER NOT NULL,
  PRIMARY KEY(run_id,sequence), FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS imports (
  source_path TEXT PRIMARY KEY, imported_at TEXT NOT NULL, tree_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS commands (
  command_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, command TEXT NOT NULL,
  result_json TEXT NOT NULL, created_at TEXT NOT NULL,
  FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS reviews (
  review_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node_id TEXT NOT NULL,
  status TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
  metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(run_id, node_id),
  FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class BlobStore:
    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes | str) -> str:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        target = self.root / "sha256" / digest[:2] / digest[2:]
        if target.exists():
            return "sha256:" + digest
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, target)
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return "sha256:" + digest

    def get(self, ref: str) -> bytes:
        if not ref.startswith("sha256:"):
            raise ValueError("unsupported blob reference")
        digest = ref[7:]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("invalid sha256 blob reference")
        return (self.root / "sha256" / digest[:2] / digest[2:]).read_bytes()

    def path(self, ref: str) -> Path:
        if not ref.startswith("sha256:"):
            raise ValueError("unsupported blob reference")
        digest = ref[7:]
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("invalid sha256 blob reference")
        return self.root / "sha256" / digest[:2] / digest[2:]


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class WorkbenchStore:
    def __init__(self, db_path: str | os.PathLike[str], blob_root: str | os.PathLike[str]):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.blobs = BlobStore(blob_root)
        self._initialize()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None, factory=_ClosingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8192")
        return conn

    def _initialize(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
            if "version" not in columns:
                conn.execute("ALTER TABLE runs ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            duplicates = conn.execute("""SELECT task_id, COUNT(*) AS n FROM runs
                WHERE task_id IS NOT NULL AND status NOT IN ('archived', 'cancelled', 'failed', 'completed')
                GROUP BY task_id HAVING COUNT(*) > 1""").fetchall()
            if duplicates:
                task_ids = ", ".join(row["task_id"] for row in duplicates)
                raise RuntimeError(f"ambiguous active runs for task(s): {task_ids}")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active_run_per_task
                ON runs(task_id) WHERE task_id IS NOT NULL
                AND status NOT IN ('archived', 'cancelled', 'failed', 'completed')""")

    def backup(self, destination: str | os.PathLike[str]) -> Path:
        """Create a consistent SQLite backup while WAL is active."""
        target = Path(destination).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as source, sqlite3.connect(target) as backup:
            source.backup(backup)
            backup.execute("PRAGMA foreign_keys=ON")
        return target

    @contextmanager
    def transaction(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_task(self, task_id: str, *, request: str, status: str = "drafting",
                    human_gate: bool = True, metadata: dict[str, Any] | None = None):
        now = utc_now()
        with self.transaction() as conn:
            conn.execute("INSERT INTO tasks(task_id,request,status,human_gate,created_at,updated_at,metadata_json) VALUES(?,?,?,?,?,?,?)",
                         (task_id, request, status, int(human_gate), now, now,
                          json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)))

    @staticmethod
    def _summary_from_task(task: dict[str, Any]) -> dict[str, Any]:
        metadata = task["metadata"]
        return {key: task[key] for key in ("task_id", "status", "human_gate", "created_at", "updated_at", "version")} | {
            "request_summary": task["request"][:240], "metadata": {
                key: metadata[key] for key in ("source", "harness_id", "model_id", "reasoning_effort", "offline_demo", "run_id", "sanity") if key in metadata}}

    def list_task_summaries(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?",
                                (max(1, min(int(limit), 1000)),)).fetchall()
        items = []
        for row in rows:
            task = self._record(row)
            task["human_gate"] = bool(task["human_gate"])
            items.append(self._summary_from_task(task))
        return items

    @staticmethod
    def _record(row):
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        return result

    def task_record(self, task_id: str, *, conn=None) -> dict[str, Any] | None:
        with self._connect() if conn is None else nullcontext(conn) as conn:
            result = self._record(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())
        if result is not None:
            result["human_gate"] = bool(result["human_gate"])
        return result

    def update_task(self, task_id: str, status: str, expected_version: int,
                    *, metadata_patch: dict[str, Any] | None = None,
                    request: str | None = None, conn=None) -> dict[str, Any]:
        now = utc_now()
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if int(row["version"]) != int(expected_version):
                raise ValueError("version_conflict")
            metadata = json.loads(row["metadata_json"])
            metadata.update(metadata_patch or {})
            changed = conn.execute("""UPDATE tasks SET status=?,version=version+1,updated_at=?,metadata_json=?,request=?
                WHERE task_id=? AND version=?""",
                (status, now, json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                 row["request"] if request is None else request, task_id, int(expected_version)))
            if changed.rowcount != 1:
                raise ValueError("version_conflict")
            result = self._record(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())
            result["human_gate"] = bool(result["human_gate"])
            return result

    def append_task_event_auto(self, task_id: str, event_type: str, summary: dict[str, Any],
                               blob_refs: tuple[str, ...] = (), actor: str = "system", *, conn=None) -> EventEnvelope:
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            row = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 AS n FROM task_events WHERE task_id=?", (task_id,)).fetchone()
            sequence = int(row["n"])
            event = EventEnvelope(f"evt_{task_id}_{sequence}", sequence, task_id, event_type,
                                  utc_now(), summary, blob_refs, actor=actor)
            encoded = json.dumps(summary, ensure_ascii=False, sort_keys=True)
            if len(encoded) > 16000:
                encoded = json.dumps({"truncated": True, "sha256": hashlib.sha256(encoded.encode()).hexdigest()})
            conn.execute("INSERT INTO task_events(task_id,sequence,event_id,event_type,occurred_at,actor,summary_json,blob_refs_json,schema_version) VALUES(?,?,?,?,?,?,?,?,?)",
                         (task_id, sequence, event.event_id, event_type, event.occurred_at, actor,
                          encoded, json.dumps(list(blob_refs)), 1))
            conn.execute("DELETE FROM task_events WHERE task_id=? AND sequence<=?", (task_id, sequence - 5000))
        return event

    def create_run(self, run_id: str, *, status: str = "running", source: str | None = None,
                   task_id: str | None = None, metadata: dict[str, Any] | None = None):
        now = utc_now()
        with self.transaction() as conn:
            conn.execute("INSERT INTO runs(run_id,status,source,task_id,created_at,updated_at,metadata_json) VALUES(?,?,?,?,?,?,?)",
                         (run_id, status, source, task_id, now, now,
                          json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)))

    def append_event_auto(self, run_id: str, event_type: str, summary: dict[str, Any],
                          blob_refs: tuple[str, ...] = (), actor: str = "system", *, conn=None) -> EventEnvelope:
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            row = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 AS n FROM events WHERE run_id=?", (run_id,)).fetchone()
            sequence = int(row["n"])
            event = EventEnvelope(
                event_id=f"evt_{run_id}_{sequence}", sequence=sequence, run_id=run_id,
                event_type=event_type, occurred_at=utc_now(), summary=summary,
                blob_refs=blob_refs, actor=actor)
            encoded = json.dumps(summary, ensure_ascii=False, sort_keys=True)
            if len(encoded) > 16000:
                encoded = json.dumps({"truncated": True, "sha256": hashlib.sha256(encoded.encode()).hexdigest()})
            conn.execute("INSERT INTO events(run_id,sequence,event_id,event_type,occurred_at,actor,summary_json,blob_refs_json,schema_version) VALUES(?,?,?,?,?,?,?,?,?)",
                         (run_id, sequence, event.event_id, event_type, event.occurred_at,
                          actor, encoded, json.dumps(list(blob_refs)), event.schema_version))
            conn.execute("DELETE FROM events WHERE run_id=? AND sequence<=?", (run_id, sequence - 5000))
        return event

    def upsert_node(self, run_id: str, node: dict[str, Any], *, conn=None):
        artifact_ref = self.blobs.put(node.get("artifact", ""))
        diagnostics_ref = self.blobs.put(node.get("diagnostics", ""))
        summary = str(node.get("summary", ""))[:1000]
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            order = int(node.get("created_order", node.get("created_idx", 0)))
            conn.execute("""INSERT INTO nodes(run_id,node_id,created_order,parent_id,branch,attempt,score,status,summary,artifact_blob,diagnostics_blob)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,node_id) DO UPDATE SET
                         created_order=excluded.created_order,parent_id=excluded.parent_id,branch=excluded.branch,attempt=excluded.attempt,
                         score=excluded.score,status=excluded.status,summary=excluded.summary,
                         artifact_blob=excluded.artifact_blob,diagnostics_blob=excluded.diagnostics_blob""",
                         (run_id, node["node_id"], order, node.get("parent_id"), node.get("branch"),
                          node.get("attempt"), float(node.get("score", 0)),
                          "evaluated" if node.get("evaluated", True) else "pending", summary,
                          artifact_ref, diagnostics_ref))

    def event_bounds(self, run_id: str) -> tuple[int | None, int | None]:
        with self._connect() as conn:
            row = conn.execute("SELECT MIN(sequence),MAX(sequence) FROM events WHERE run_id=?", (run_id,)).fetchone()
        return row[0], row[1]

    def events_after(self, run_id: str, sequence: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                                (run_id, sequence, max(1, min(int(limit), 5000)))).fetchall()
        return [{**dict(row), "summary": json.loads(row["summary_json"]),
                 "blob_refs": json.loads(row["blob_refs_json"])} for row in rows]

    def topology(self, run_id: str, limit: int = 500, after: str | None = None) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 5000))
        with self._connect() as conn:
            if after:
                row = conn.execute("SELECT created_order FROM nodes WHERE run_id=? AND node_id=?", (run_id, after)).fetchone()
                if row is None:
                    return []
                rows = conn.execute(
                    "SELECT node_id,parent_id,branch,attempt,score,status,summary FROM nodes WHERE run_id=? AND created_order>? ORDER BY created_order LIMIT ?",
                    (run_id, int(row["created_order"]), capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT node_id,parent_id,branch,attempt,score,status,summary FROM nodes WHERE run_id=? ORDER BY created_order LIMIT ?",
                    (run_id, capped),
                ).fetchall()
        return [{"node_id": r["node_id"], "parent_id": r["parent_id"], "branch": r["branch"],
                 "attempt": r["attempt"], "score": r["score"], "status": r["status"],
                 "summary": r["summary"]} for r in rows]

    def node_detail(self, run_id: str, node_id: str, *, conn=None) -> dict[str, Any] | None:
        with self._connect() if conn is None else nullcontext(conn) as conn:
            row = conn.execute("SELECT * FROM nodes WHERE run_id=? AND node_id=?", (run_id, node_id)).fetchone()
        if row is None:
            return None
        return {**dict(row), "artifact": self.blobs.get(row["artifact_blob"]).decode("utf-8", "replace"),
                "diagnostics": self.blobs.get(row["diagnostics_blob"]).decode("utf-8", "replace")}

    def run_record(self, run_id: str, *, conn=None) -> dict[str, Any] | None:
        with self._connect() if conn is None else nullcontext(conn) as conn:
            return self._record(conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())

    @staticmethod
    def validate_command_id(command_id):
        if not isinstance(command_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", command_id):
            raise ValueError("invalid_command_id")

    def command_result(self, command_id, run_id, command, *, conn=None):
        self.validate_command_id(command_id)
        with self._connect() if conn is None else nullcontext(conn) as conn:
            prior = conn.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
        if prior is None:
            return None
        if prior["run_id"] != run_id or prior["command"] != command:
            raise ValueError("command_id_conflict")
        result = json.loads(prior["result_json"])
        if result.get("_pending"):
            raise ValueError("command_in_progress")
        return result

    def execute_command(self, command_id: str, run_id: str, command: str,
                        expected_version: int | None, operation, *, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            previous = self.command_result(command_id, run_id, command, conn=conn)
            if previous is not None:
                return previous
            row = conn.execute("SELECT version FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if expected_version is not None and int(row["version"]) != int(expected_version):
                raise ValueError("version_conflict")
            result = operation(conn)
            conn.execute("INSERT INTO commands(command_id,run_id,command,result_json,created_at) VALUES(?,?,?,?,?)",
                         (command_id, run_id, command, json.dumps(result, ensure_ascii=False), utc_now()))
            return result

    def patch_run_metadata(self, run_id: str, patch: dict[str, Any], *, conn=None) -> dict[str, Any]:
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            row = conn.execute("SELECT metadata_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            metadata = json.loads(row["metadata_json"])
            metadata.update(patch)
            conn.execute("UPDATE runs SET metadata_json=?,updated_at=? WHERE run_id=?",
                         (json.dumps(metadata, ensure_ascii=False, sort_keys=True), utc_now(), run_id))
            return self.run_record(run_id, conn=conn)

    def ingest_tree(self, run_id: str, tree, *, conn=None) -> int:
        """Materialize nodes and their events in the caller's atomic completion."""
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            if self.run_record(run_id, conn=conn) is None:
                raise KeyError(run_id)
            row = conn.execute("SELECT COALESCE(MAX(sequence),0) AS seq FROM events WHERE run_id=?", (run_id,)).fetchone()
            sequence = int(row["seq"])
            now = utc_now()
            node_rows = []
            event_rows = []
            for node_id in tree.creation_order:
                node = tree.nodes[node_id]
                artifact_ref = self.blobs.put(node.artifact or "")
                diagnostics_ref = self.blobs.put(node.diagnostics or "")
                status = "evaluated" if node.evaluated else "pending"
                summary_text = str(node.fail_class or "")[:1000]
                node_rows.append((
                    run_id, node.node_id, int(node.created_idx), node.parent_id, node.branch,
                    node.attempt, float(node.score), status, summary_text, artifact_ref, diagnostics_ref,
                ))
                sequence += 1
                summary = {
                    "node_id": node.node_id, "parent_id": node.parent_id,
                    "score": node.score, "status": status,
                    "summary": node.fail_class,
                    "diagnostic_count": len((node.diagnostics or "").splitlines()) if node.diagnostics else 0,
                }
                encoded = json.dumps(summary, ensure_ascii=False, sort_keys=True)
                if len(encoded) > 16000:
                    encoded = json.dumps({"truncated": True, "sha256": hashlib.sha256(encoded.encode()).hexdigest()})
                event_rows.append((
                    run_id, sequence, f"evt_{run_id}_{sequence}",
                    "node.evaluated" if node.evaluated else "node.created",
                    now, "system", encoded, "[]", 1,
                ))
            count = len(node_rows)
            sequence += 1
            tree_summary = json.dumps({
                "tree_id": tree.tree_id, "node_count": count, "best_score": tree.best_score(),
            }, ensure_ascii=False, sort_keys=True)
            event_rows.append((
                run_id, sequence, f"evt_{run_id}_{sequence}",
                "run.tree_materialized", now, "system", tree_summary, "[]", 1,
            ))
            if node_rows:
                conn.executemany("""INSERT INTO nodes(run_id,node_id,created_order,parent_id,branch,attempt,score,status,summary,artifact_blob,diagnostics_blob)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,node_id) DO UPDATE SET
                             created_order=excluded.created_order,parent_id=excluded.parent_id,branch=excluded.branch,attempt=excluded.attempt,
                             score=excluded.score,status=excluded.status,summary=excluded.summary,
                             artifact_blob=excluded.artifact_blob,diagnostics_blob=excluded.diagnostics_blob""", node_rows)
            conn.executemany(
                "INSERT INTO events(run_id,sequence,event_id,event_type,occurred_at,actor,summary_json,blob_refs_json,schema_version) VALUES(?,?,?,?,?,?,?,?,?)",
                event_rows,
            )
            conn.execute("DELETE FROM events WHERE run_id=? AND sequence<=?", (run_id, sequence - 5000))
            return count

    def review_record(self, review_id: str, *, conn=None) -> dict[str, Any] | None:
        with self._connect() if conn is None else nullcontext(conn) as conn:
            return self._record(conn.execute("SELECT * FROM reviews WHERE review_id=?", (review_id,)).fetchone())

    def review_for_node(self, run_id: str, node_id: str, *, conn=None) -> dict[str, Any] | None:
        with self._connect() if conn is None else nullcontext(conn) as conn:
            return self._record(conn.execute("SELECT * FROM reviews WHERE run_id=? AND node_id=?", (run_id, node_id)).fetchone())

    def update_review(self, review_id, status, expected_version, metadata, *, conn):
        changed = conn.execute("""UPDATE reviews SET status=?,version=version+1,updated_at=?,metadata_json=?
            WHERE review_id=? AND version=?""",
            (status, utc_now(), json.dumps(metadata, ensure_ascii=False, sort_keys=True), review_id, int(expected_version)))
        if changed.rowcount != 1:
            raise ValueError("version_conflict")
        return self.review_record(review_id, conn=conn)

    def list_reviews(self, run_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM reviews WHERE run_id=? ORDER BY updated_at DESC LIMIT ?",
                                (run_id, max(1, min(int(limit), 500)))).fetchall()
        return [self._record(row) for row in rows]

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?",
                                (max(1, min(int(limit), 1000)),)).fetchall()
        return [self._record(row) for row in rows]


def import_legacy_jsonl(path: str | os.PathLike[str], store: WorkbenchStore) -> int:
    """Import trees.jsonl idempotently, preserving topology, score and large blobs."""
    from ..discovery import load_history

    source = Path(path).resolve()
    trees = load_history(str(source))
    with store.transaction() as conn:
        if conn.execute("SELECT 1 FROM imports WHERE source_path=?", (str(source),)).fetchone():
            return 0
    for tree in trees:
        if store.run_record(tree.tree_id) is not None:
            continue
        if store.task_record(tree.task_id) is None:
            store.create_task(tree.task_id, request=tree.prompt, status="archived", human_gate=False,
                              metadata={"legacy_tree": True, "domain": tree.domain})
        store.create_run(tree.tree_id, status="completed", source=tree.domain, task_id=tree.task_id,
                         metadata={"legacy_tree": True, "agent_calls": tree.agent_calls,
                                   "baseline_score": tree.baseline_score, "prompt": tree.prompt})
        with store.transaction() as conn:
            for node_id in tree.creation_order:
                node = tree.nodes[node_id]
                store.upsert_node(tree.tree_id, {
                    "node_id": node.node_id, "created_order": node.created_idx, "parent_id": node.parent_id,
                    "branch": node.branch, "attempt": node.attempt, "score": node.score,
                    "evaluated": node.evaluated, "artifact": node.artifact,
                    "diagnostics": node.diagnostics, "summary": node.fail_class,
                }, conn=conn)
            store.append_event_auto(tree.tree_id, "run.imported", {
                "tree_id": tree.tree_id, "task_id": tree.task_id,
                "node_count": len(tree.nodes), "best_score": tree.best_score(),
            }, conn=conn)
    with store.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO imports(source_path,imported_at,tree_count) VALUES(?,?,?)",
                     (str(source), utc_now(), len(trees)))
    return len(trees)
