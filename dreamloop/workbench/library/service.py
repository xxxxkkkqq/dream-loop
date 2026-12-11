"""Metadata-first reusable code/lemma library (Phase 4)."""
from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
import uuid

from ..persistence import WorkbenchStore, utc_now

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_SEARCH_STRIP_RE = re.compile(r"[^a-zA-Z0-9_:.+-]+")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "return", "returns",
    "given", "input", "output", "write", "function", "implement", "list", "value",
})


@dataclass(frozen=True)
class LibraryItem:
    item_id: str
    kind: str
    name: str
    summary: str
    signature: str
    language: str
    status: str
    version: int
    utility: float
    body_blob: str
    manifest_blob: str
    created_task_id: str | None
    created_node_id: str | None


class LibraryService:
    def __init__(self, store: WorkbenchStore, *, active_cap: int = 200):
        self.store = store
        self.active_cap = max(1, int(active_cap))
        self._initialize()

    def _initialize(self):
        with self.store.transaction() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS library_items(
              item_id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
              summary TEXT NOT NULL, signature TEXT NOT NULL, language TEXT NOT NULL,
              body_blob TEXT NOT NULL, test_blob TEXT, manifest_blob TEXT NOT NULL,
              version INTEGER NOT NULL, status TEXT NOT NULL, utility REAL NOT NULL DEFAULT 0,
              created_task_id TEXT, created_node_id TEXT, parent_item_id TEXT,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
              search_text TEXT NOT NULL DEFAULT '', independence REAL NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS library_items_status ON library_items(status, utility DESC, updated_at DESC);
            CREATE VIRTUAL TABLE IF NOT EXISTS library_fts USING fts5(
              item_id UNINDEXED, name, summary, signature, search_text);
            CREATE TABLE IF NOT EXISTS library_usage(
              usage_id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL,
              task_id TEXT, run_id TEXT, node_id TEXT, event_type TEXT NOT NULL,
              score_delta REAL, error_class TEXT, created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS library_usage_item ON library_usage(item_id);
            CREATE TABLE IF NOT EXISTS library_dependents(
              item_id TEXT NOT NULL, dependent_id TEXT NOT NULL,
              PRIMARY KEY(item_id,dependent_id));
            CREATE TABLE IF NOT EXISTS library_audit(
              audit_id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
              item_id TEXT, related_item_id TEXT, summary_json TEXT NOT NULL,
              created_at TEXT NOT NULL);
            """)

    def _row_to_item(self, row) -> LibraryItem:
        return LibraryItem(row["item_id"], row["kind"], row["name"], row["summary"],
                           row["signature"], row["language"], row["status"], row["version"],
                           row["utility"], row["body_blob"], row["manifest_blob"],
                           row["created_task_id"], row["created_node_id"])

    @staticmethod
    def _summary_dict(row) -> dict:
        return {
            "item_id": row["item_id"], "kind": row["kind"], "name": row["name"],
            "summary": row["summary"], "signature": row["signature"],
            "language": row["language"], "status": row["status"],
            "utility": row["utility"], "version": row["version"],
        }

    def admit(self, *, kind: str, name: str, summary: str, signature: str,
              language: str, body: str, manifest: str, test: str | None = None,
              task_id: str | None = None, run_id: str | None = None,
              node_id: str | None = None, parent_item_id: str | None = None,
              independent_tests: int = 0, clean_compile: bool = True,
              repeat_compile: bool = True, success_rate: float | None = None,
              previous_success_rate: float | None = None) -> LibraryItem:
        """Admit only independently validated components; otherwise quarantine."""
        if kind not in {"code", "lean_lemma", "rocq_lemma"}:
            raise ValueError("unsupported library item kind")
        if not all((name.strip(), summary.strip(), signature.strip(), language.strip(), body, manifest)):
            raise ValueError("library items require identity, body, and manifest")
        improved = (success_rate is not None and previous_success_rate is not None
                    and success_rate > previous_success_rate + 1e-9)
        eligible = bool(independent_tests > 0 and clean_compile and repeat_compile and (improved or previous_success_rate is None))
        status = "active" if eligible else "quarantined"
        item_id = "L-" + uuid.uuid4().hex[:12]
        body_ref = self.store.blobs.put(body)
        test_ref = self.store.blobs.put(test) if test is not None else None
        manifest_ref = self.store.blobs.put(manifest)
        search = self._search_text(name, summary, signature, language)
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute("""INSERT INTO library_items(item_id,kind,name,summary,signature,language,body_blob,test_blob,manifest_blob,version,status,utility,created_task_id,created_node_id,parent_item_id,created_at,updated_at,search_text,independence)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                         (item_id, kind, name, summary, signature, language, body_ref,
                          test_ref, manifest_ref, 1, status, 0.0, task_id, node_id,
                          parent_item_id, now, now, search, min(1.0, independent_tests / 5)))
            conn.execute("INSERT INTO library_fts(item_id,name,summary,signature,search_text) VALUES(?,?,?,?,?)",
                         (item_id, name, summary, signature, search))
            if parent_item_id:
                conn.execute("INSERT OR IGNORE INTO library_dependents(item_id,dependent_id) VALUES(?,?)",
                             (parent_item_id, item_id))
            conn.execute(
                "INSERT INTO library_usage(item_id,task_id,run_id,node_id,event_type,score_delta,error_class,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (item_id, task_id, run_id, node_id, "accepted" if status == "active" else "failed",
                 None, None if status == "active" else "admission", now),
            )
        return self.get(item_id)

    def verify_and_admit(self, *, kind: str, name: str, summary: str, signature: str,
                         language: str, body: str, manifest: str = "{}",
                         test: str | None = None, fixtures: list[dict] | None = None,
                         entry_point: str | None = None, statement: str | None = None,
                         task_id: str | None = None, run_id: str | None = None,
                         node_id: str | None = None, parent_item_id: str | None = None,
                         cfg: dict | None = None) -> tuple[LibraryItem, dict]:
        """Independently run clean-room + repeat verification inside the sandbox before admitting."""
        from ...tasks.base import Task

        verification = {"kind": kind, "clean_compile": False, "repeat_compile": False,
                        "independent_tests": 0, "verdict": "fail", "detail": ""}
        if kind == "code":
            if fixtures and entry_point:
                from ..evaluation import WorkbenchEvaluator
                task = Task("lib-verify", "code", summary, {"entry_point": entry_point, "fixtures": fixtures})
                evaluator = WorkbenchEvaluator(cfg)
                first = evaluator.evaluate(body, task)
                second = evaluator.evaluate(body, task) if first.verdict == "pass" else None
                clean = first.verdict == "pass" and first.score >= 1.0
                repeat = bool(second and second.verdict == "pass" and second.score == first.score)
                verification.update(clean_compile=clean, repeat_compile=repeat,
                                    independent_tests=len(fixtures) if (clean and repeat) else 0,
                                    verdict="pass" if (clean and repeat) else first.verdict,
                                    detail=first.diagnostics[:240])
            elif test and entry_point:
                from ...verifiers._python_rpc import run_checks
                try:
                    assert_count = sum(1 for node in ast.walk(ast.parse(test)) if isinstance(node, ast.Assert))
                except SyntaxError as exc:
                    assert_count = 0
                    verification["detail"] = f"invalid_test:{exc}"
                if assert_count > 0:
                    task = Task("lib-verify", "code", summary, {"entry_point": entry_point, "test": test})
                    s1, v1, d1 = run_checks(body, task, timeout=10, graded=True)
                    s2, v2, d2 = run_checks(body, task, timeout=10, graded=True) if v1 == "pass" else (0.0, "fail", "")
                    clean = v1 == "pass" and s1 >= 1.0
                    repeat = v2 == "pass" and s2 == s1
                    verification.update(clean_compile=clean, repeat_compile=repeat,
                                        independent_tests=assert_count if (clean and repeat) else 0,
                                        verdict="pass" if (clean and repeat) else v1,
                                        detail=(d1 or d2)[:240])
            else:
                verification["detail"] = "independent_tests_required"
        elif kind == "lean_lemma":
            if statement:
                from ...verifiers import lean_check
                try:
                    lcfg = deepcopy(cfg or {})
                    lcfg.setdefault("lean", {})["project_dir"] = ""
                    lcfg["lean"].setdefault("timeout", 30)
                    task = Task("lib-verify", "lean", summary, {
                        "statement": statement.strip(),
                        "manifest": lean_check.manifest_for(statement.strip()),
                    })
                    r1 = lean_check.run_detailed(body, task, lcfg)
                    r2 = lean_check.run_detailed(body, task, lcfg) if r1["verdict"] == "pass" else None
                    clean = r1["verdict"] == "pass" and float(r1["score"]) >= 1.0
                    repeat = bool(r2 and r2["verdict"] == "pass" and float(r2["score"]) == float(r1["score"]))
                    verification.update(clean_compile=clean, repeat_compile=repeat,
                                        independent_tests=1 if (clean and repeat) else 0,
                                        verdict="pass" if (clean and repeat) else r1["verdict"],
                                        detail=str(r1.get("log", ""))[:240])
                except Exception as exc:
                    verification["detail"] = f"{type(exc).__name__}: {exc}"[:240]
            else:
                verification["detail"] = "canonical_statement_required"
        elif kind == "rocq_lemma":
            if statement:
                from ...verifiers import rocq_check
                try:
                    rcfg = deepcopy(cfg or {})
                    rcfg.setdefault("rocq", {})["project_dir"] = ""
                    rcfg["rocq"].setdefault("timeout", 30)
                    task = Task("lib-verify", "rocq", summary, {
                        "statement": statement.strip(),
                        "manifest": rocq_check.manifest_for(statement.strip()),
                    })
                    r1 = rocq_check.run_detailed(body, task, rcfg)
                    r2 = rocq_check.run_detailed(body, task, rcfg) if r1["verdict"] == "pass" else None
                    clean = r1["verdict"] == "pass" and float(r1["score"]) >= 1.0
                    repeat = bool(r2 and r2["verdict"] == "pass" and float(r2["score"]) == float(r1["score"]))
                    verification.update(clean_compile=clean, repeat_compile=repeat,
                                        independent_tests=1 if (clean and repeat) else 0,
                                        verdict="pass" if (clean and repeat) else r1["verdict"],
                                        detail=str(r1.get("log", ""))[:240])
                except Exception as exc:
                    verification["detail"] = f"{type(exc).__name__}: {exc}"[:240]
            else:
                verification["detail"] = "canonical_statement_required"
        else:
            verification["detail"] = "unsupported_or_unavailable_verifier"

        item = self.admit(
            kind=kind, name=name, summary=summary, signature=signature, language=language,
            body=body, manifest=manifest, test=test, task_id=task_id, run_id=run_id,
            node_id=node_id, parent_item_id=parent_item_id,
            independent_tests=verification["independent_tests"],
            clean_compile=verification["clean_compile"],
            repeat_compile=verification["repeat_compile"],
            success_rate=1.0 if verification["verdict"] == "pass" else 0.0,
        )
        self._audit("library_verified", item.item_id, None, verification)
        return item, verification

    @staticmethod
    def _search_text(name, summary, signature, language):
        return _SEARCH_STRIP_RE.sub(" ", f"{name} {summary} {signature} {language}").strip()

    def get(self, item_id: str) -> LibraryItem | None:
        with self.store._connect() as conn:
            row = conn.execute("SELECT * FROM library_items WHERE item_id=?", (item_id,)).fetchone()
        return self._row_to_item(row) if row else None

    def metadata(self, item_id: str) -> dict | None:
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT item_id,kind,name,summary,signature,language,status,utility,version,created_task_id,created_node_id,created_at,updated_at FROM library_items WHERE item_id=?",
                (item_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_items(self, *, status: str | None = "active", kind: str | None = None,
                   language: str | None = None, limit: int = 50) -> list[dict]:
        with self.store._connect() as conn:
            rows = conn.execute(
                """SELECT item_id,kind,name,summary,signature,language,status,utility,version
                   FROM library_items
                   WHERE (? IS NULL OR status=?) AND (? IS NULL OR kind=?) AND (? IS NULL OR language=?)
                   ORDER BY utility DESC, updated_at DESC LIMIT ?""",
                (status, status, kind, kind, language, language, max(1, min(int(limit), 200))),
            ).fetchall()
        return [self._summary_dict(row) for row in rows]

    def body(self, item_id: str) -> str:
        item = self.get(item_id)
        if item is None:
            raise KeyError(item_id)
        self._record_usage(item_id, None, None, None, "retrieved")
        return self.store.blobs.get(item.body_blob).decode("utf-8", "replace")

    def search(self, query: str, *, kind: str | None = None, language: str | None = None,
               limit: int = 5, match_any: bool = False) -> list[dict]:
        query = (query or "").strip()
        if not query:
            return []
        tokens = _TOKEN_RE.findall(query)
        if match_any:
            tokens = list(dict.fromkeys(tok.lower() for tok in tokens if len(tok) >= 3 and tok.lower() not in _STOPWORDS))[:12]
        if not tokens:
            return []
        joiner = " OR " if match_any else " AND "
        terms = joiner.join(f'"{tok}"' for tok in tokens)
        with self.store._connect() as conn:
            rows = conn.execute("""SELECT i.item_id,i.kind,i.name,i.summary,i.signature,i.language,i.status,i.utility,i.version
                         FROM library_fts f JOIN library_items i ON i.item_id=f.item_id
                         WHERE library_fts MATCH ? AND i.status='active'
                         AND (? IS NULL OR i.kind=?) AND (? IS NULL OR i.language=?)
                         ORDER BY i.utility DESC, i.updated_at DESC LIMIT ?""",
                         (terms, kind, kind, language, language, max(1, min(int(limit), 50)))).fetchall()
        return [{"item_id": row["item_id"], "name": row["name"], "summary": row["summary"],
                 "signature": row["signature"], "language": row["language"],
                 "utility": row["utility"], "version": row["version"]} for row in rows]

    def record_use(self, item_id: str, event_type: str, *, task_id=None, run_id=None,
                   node_id=None, score_delta=None, error_class=None):
        if self.get(item_id) is None:
            raise KeyError(item_id)
        self._record_usage(item_id, task_id, run_id, node_id, event_type, score_delta, error_class)

    def _record_usage(self, item_id, task_id, run_id, node_id, event_type,
                      score_delta=None, error_class=None):
        with self.store.transaction() as conn:
            conn.execute("INSERT INTO library_usage(item_id,task_id,run_id,node_id,event_type,score_delta,error_class,created_at) VALUES(?,?,?,?,?,?,?,?)",
                         (item_id, task_id, run_id, node_id, event_type, score_delta, error_class, utc_now()))

    def recompute_utility(self, *, lift_scale: float = 1.0, reference_use_cap: int = 20) -> dict[str, float]:
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        scale = max(lift_scale, 1e-9)
        log_cap = math.log1p(max(1, reference_use_cap))
        with self.store.transaction() as conn:
            rows = conn.execute("""
                SELECT i.item_id, i.updated_at, i.independence,
                       COALESCE(SUM(CASE WHEN u.event_type IN ('attached','compiled','accepted','failed') THEN 1 ELSE 0 END), 0) AS attached,
                       COALESCE(SUM(CASE WHEN u.event_type = 'accepted' THEN 1 ELSE 0 END), 0) AS accepted,
                       COALESCE(SUM(CASE WHEN u.event_type = 'failed' THEN 1 ELSE 0 END), 0) AS failed,
                       AVG(u.score_delta) AS avg_lift
                FROM library_items i
                LEFT JOIN library_usage u ON u.item_id = i.item_id
                GROUP BY i.item_id
            """).fetchall()
            utilities = {}
            updates = []
            for row in rows:
                attached = int(row["attached"])
                accepted = int(row["accepted"])
                failed = int(row["failed"])
                lift = float(row["avg_lift"]) if row["avg_lift"] is not None else 0.0
                last = row["updated_at"]
                try:
                    days = max(0.0, (now_dt - datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() / 86400)
                except ValueError:
                    days = 365.0
                recency = math.exp(-days / 30.0)
                denom = max(1, attached)
                utility = (0.35 * max(0.0, min(lift / scale, 1.0))
                           + 0.25 * accepted / denom
                           + 0.15 * math.log1p(accepted) / log_cap
                           + 0.10 * recency + 0.15 * float(row["independence"])
                           - 0.25 * failed / denom)
                item_id = row["item_id"]
                utilities[item_id] = utility
                updates.append((utility, now_iso, item_id))
            if updates:
                conn.executemany("UPDATE library_items SET utility=?,updated_at=? WHERE item_id=?", updates)
            return utilities

    def gc(self, *, cap: int | None = None, protected: set[str] | None = None) -> list[str]:
        cap = max(1, int(cap or self.active_cap))
        protected = set(protected or set())
        utilities = self.recompute_utility()
        now = utc_now()
        with self.store.transaction() as conn:
            active = conn.execute("SELECT item_id,utility FROM library_items WHERE status='active' ORDER BY utility DESC").fetchall()
            if len(active) <= cap:
                return []
            victims = [row["item_id"] for row in reversed(active)
                       if row["item_id"] not in protected][:len(active) - cap]
            if victims:
                conn.executemany("UPDATE library_items SET status='archived',updated_at=? WHERE item_id=?",
                                 [(now, item_id) for item_id in victims])
                conn.executemany(
                    "INSERT INTO library_audit(event_type,item_id,related_item_id,summary_json,created_at) VALUES(?,?,?,?,?)",
                    [("library_gc", item_id, None,
                      json.dumps({"utility": utilities.get(item_id, 0.0)}, ensure_ascii=False, sort_keys=True), now)
                     for item_id in victims],
                )
        return victims

    def consolidate(self, old_item_id: str, new_item_id: str, *, replay_passed: bool,
                    acceptance_not_lower: bool, strict_improvement: bool) -> bool:
        if not (replay_passed and acceptance_not_lower and strict_improvement):
            return False
        now = utc_now()
        with self.store.transaction() as conn:
            old = conn.execute("SELECT status FROM library_items WHERE item_id=?", (old_item_id,)).fetchone()
            new = conn.execute("SELECT status FROM library_items WHERE item_id=?", (new_item_id,)).fetchone()
            if not old or not new or new["status"] != "active":
                return False
            conn.execute("UPDATE library_items SET status='superseded',updated_at=? WHERE item_id=?", (now, old_item_id))
            conn.execute("UPDATE library_items SET parent_item_id=?,updated_at=? WHERE item_id=?", (old_item_id, now, new_item_id))
            conn.execute("INSERT INTO library_audit(event_type,item_id,related_item_id,summary_json,created_at) VALUES(?,?,?,?,?)",
                         ("library_consolidated", old_item_id, new_item_id, "{}", now))
        return True

    def _audit(self, event_type: str, item_id: str | None,
               related_item_id: str | None, summary: dict):
        with self.store.transaction() as conn:
            conn.execute("INSERT INTO library_audit(event_type,item_id,related_item_id,summary_json,created_at) VALUES(?,?,?,?,?)",
                         (event_type, item_id, related_item_id,
                          json.dumps(summary, ensure_ascii=False, sort_keys=True), utc_now()))
