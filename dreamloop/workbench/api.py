"""Authenticated local Workbench API with JSON, command control, and SSE replay."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..isolation import IsolationError, create_session_layout

from .bootstrap import BootstrapError, BootstrapService, harness_capabilities
from .library import LibraryService
from .persistence import WorkbenchStore
from .processes import ProcessSupervisor
from .reviews import ReviewError, ReviewService
from .supervisor import InvalidTransition, RunSupervisor

_RUN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_NODE = _RUN
_MAX_REQUEST_BODY = 1 * 1024 * 1024


class WorkbenchAPI:
    def __init__(self, store: WorkbenchStore, library: LibraryService | None = None,
                 token: str | None = None, process_supervisor: ProcessSupervisor | None = None,
                 runtime_root: str | None = None, config: dict | None = None):
        self.store = store
        self.library = library or LibraryService(store)
        self.supervisor = RunSupervisor(store)
        self.reviews = ReviewService(store, config)
        self.process_supervisor = process_supervisor
        self.runtime_root = Path(runtime_root).resolve() if runtime_root else None
        self.config = config or {}
        self.bootstrap = BootstrapService(store, self.config, on_ready=self._ensure_task_run)
        self.token = token
        self._shutdown = threading.Event()

    def begin_shutdown(self):
        self._shutdown.set()

    def _ensure_task_run(self, task_id):
        if self.process_supervisor:
            self.process_supervisor.ensure_task_run(task_id)
            return self.store.task_record(task_id)
        if not self.runtime_root:
            raise BootstrapError("runtime_unavailable")
        task = self.store.task_record(task_id)
        with self.store.transaction() as conn:
            existing = conn.execute("SELECT run_id FROM runs WHERE task_id=? ORDER BY created_at LIMIT 1", (task_id,)).fetchone()
        if existing:
            run_id = existing["run_id"]
        else:
            run_id = "run_" + uuid.uuid4().hex[:16]
            layout = create_session_layout(self.runtime_root, run_id)
            self.store.create_run(run_id, status="idle", source=task["metadata"]["source"], task_id=task_id,
                metadata={"isolated_workspace": layout.sessions["C"].root, "session_manifest": layout.manifest_path,
                          "runtime_root": layout.runtime_root, "task_manifest_ref": task["metadata"]["manifest_ref"],
                          "engine_task_ref": task["metadata"]["engine_task_ref"]})
            self.store.append_event_auto(run_id, "run.created", {"task_id": task_id})
        current = self.store.task_record(task_id)
        if current["metadata"].get("run_id") != run_id:
            return self.store.update_task(task_id, current["status"], current["version"], metadata_patch={"run_id": run_id})
        return current

    def _authorized(self, environ):
        if not self.token:
            return True
        authorization = environ.get("HTTP_AUTHORIZATION", "")
        # Credentials are accepted only in the Authorization header; never in URLs/logs.
        return authorization == f"Bearer {self.token}"

    @staticmethod
    def _response(start_response, status: str, payload, extra=()):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        start_response(status, [("Content-Type", "application/json; charset=utf-8"),
                                ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                                ("X-Content-Type-Options", "nosniff"), *extra])
        return [body]

    def __call__(self, environ, start_response):
        origin = environ.get("HTTP_ORIGIN", "")
        origin_parts = urlparse(origin) if origin else None
        allowed_loopback = bool(origin_parts and origin_parts.scheme == "http"
                                and origin_parts.hostname in {"127.0.0.1", "localhost"}
                                and origin_parts.port == 4173 and not origin_parts.username
                                and not origin_parts.password)
        allowed_tauri_web = origin in {"http://tauri.localhost", "https://tauri.localhost"}
        allowed_tauri = origin == "tauri://localhost"
        allowed_origin = origin if allowed_loopback or allowed_tauri_web or allowed_tauri else ""
        if origin and not allowed_origin:
            return self._response(start_response, "403 Forbidden", {"error": "origin_forbidden"})
        def cors_start(status, headers):
            headers = list(headers)
            if allowed_origin:
                headers.extend([
                    ("Access-Control-Allow-Origin", allowed_origin),
                    ("Vary", "Origin"),
                    ("Access-Control-Allow-Headers", "Authorization, Content-Type, Last-Event-ID"),
                    ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                ])
            start_response(status, headers)
        method = environ.get("REQUEST_METHOD", "GET").upper()
        if method == "OPTIONS":
            cors_start("204 No Content", [("Content-Length", "0"), ("Cache-Control", "no-store")])
            return [b""]
        if method == "POST":
            length_header = environ.get("CONTENT_LENGTH")
            if length_header not in (None, ""):
                try:
                    content_length = int(length_header)
                except (TypeError, ValueError):
                    return self._response(cors_start, "400 Bad Request", {"error": "invalid_content_length"})
                if content_length < 0:
                    return self._response(cors_start, "400 Bad Request", {"error": "invalid_content_length"})
                if content_length > _MAX_REQUEST_BODY:
                    return self._response(cors_start, "413 Request Entity Too Large", {"error": "request_body_too_large"})
        if not self._authorized(environ):
            return self._response(cors_start, "401 Unauthorized", {"error": "unauthorized"}, (("WWW-Authenticate", "Bearer"),))
        method, path = method, environ.get("PATH_INFO", "")
        if self._shutdown.is_set() and path not in {"/healthz", "/api/health"}:
            return self._response(cors_start, "503 Service Unavailable", {"error": "server_stopping"})
        query = parse_qs(environ.get("QUERY_STRING", ""))
        if path in {"/healthz", "/api/health"}:
            return self._response(cors_start, "200 OK", {"status": "ok"})
        if method == "GET":
            return self._get(path, query, cors_start, environ.get("HTTP_ACCEPT", ""), environ)
        if method == "POST":
            return self._post(path, environ, cors_start)
        return self._response(cors_start, "405 Method Not Allowed", {"error": "method_not_allowed"})

    def _get(self, path, query, start_response, accept="", environ=None):
        if path == "/api/harnesses":
            return self._response(start_response, "200 OK", {"items": harness_capabilities(self.config)})
        if path == "/api/tasks":
            return self._response(start_response, "200 OK", {"items": self.store.list_task_summaries(_int(query, "limit", 100, 1, 1000))})
        if path == "/api/runs":
            return self._response(start_response, "200 OK", self.store.list_runs(_int(query, "limit", 100, 1, 1000)))
        parts = path.strip("/").split("/")
        if len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "artifacts":
            task = self.store.task_record(parts[2])
            if task is None:
                return self._response(start_response, "404 Not Found", {"error": "task_not_found"})
            kind = parts[4]
            if kind not in {"problem", "baseline", "evaluator"}:
                return self._response(start_response, "404 Not Found", {"error": "artifact_not_found"})
            manifest = task["metadata"].get("manifest", {})
            field = {"problem": "problem_blob", "baseline": "baseline_blob", "evaluator": "evaluator_blob"}[kind]
            ref = manifest.get(field)
            try:
                raw = self.store.blobs.get(ref) if ref else b""
                if kind == "evaluator":
                    descriptor = json.loads(raw)
                    content = json.dumps(task["metadata"].get("evaluator_summary", {
                        key: value for key, value in descriptor.items() if key != "engine_task_blob"}), ensure_ascii=False, sort_keys=True)
                    summary = "Hidden evaluator; fixtures and expected outputs are not exposed."
                    artifact_kind = "evaluator-summary"
                else:
                    content = raw.decode("utf-8")
                    summary = (content[:240] + ("…" if len(content) > 240 else ""))
                    artifact_kind = "task-problem" if kind == "problem" else "baseline-reference"
                return self._response(start_response, "200 OK", {"content": content, "summary": summary,
                    "kind": artifact_kind, "sha256": "sha256:" + hashlib.sha256(content.encode()).hexdigest()})
            except (OSError, ValueError, TypeError):
                return self._response(start_response, "404 Not Found", {"error": "artifact_not_found"})
        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            task = self.store.task_record(parts[2])
            return self._response(start_response, "200 OK", task) if task else self._response(start_response, "404 Not Found", {"error": "task_not_found"})
        if parts[:3] == ["api", "library", "search"]:
            return self._response(start_response, "200 OK", {"items": self.library.search(query.get("q", [""])[0], kind=query.get("kind", [None])[0], language=query.get("language", [None])[0], limit=_int(query, "limit", 5, 1, 50))})
        if parts == ["api", "library", "items"]:
            return self._response(start_response, "200 OK", {"items": self.library.list_items(
                status=query.get("status", ["active"])[0] or None,
                kind=query.get("kind", [None])[0],
                language=query.get("language", [None])[0],
                limit=_int(query, "limit", 50, 1, 200),
            )})
        if len(parts) == 4 and parts[:3] == ["api", "library", "items"]:
            meta = self.library.metadata(parts[3])
            return self._response(start_response, "200 OK", meta) if meta else self._response(start_response, "404 Not Found", {"error": "library_item_not_found"})
        if len(parts) == 5 and parts[:3] == ["api", "library", "items"] and parts[4] == "body":
            try: body = self.library.body(parts[3])
            except KeyError: return self._response(start_response, "404 Not Found", {"error": "library_item_not_found"})
            return self._response(start_response, "200 OK", {"item_id": parts[3], "body": body})
        if len(parts) >= 3 and parts[:2] == ["api", "runs"]:
            run_id = parts[2]
            if not _RUN.fullmatch(run_id): return self._response(start_response, "400 Bad Request", {"error": "invalid_run_id"})
            run = self.store.run_record(run_id)
            if run is None: return self._response(start_response, "404 Not Found", {"error": "run_not_found"})
            if len(parts) == 3: return self._response(start_response, "200 OK", run)
            if len(parts) == 4 and parts[3] == "topology":
                rows = self.store.topology(run_id, _int(query, "limit", 500, 1, 5000), query.get("after", [None])[0])
                return self._response(start_response, "200 OK", {"items": rows, "next_cursor": rows[-1]["node_id"] if len(rows) == _int(query, "limit", 500, 1, 5000) else None})
            if len(parts) == 4 and parts[3] == "events":
                header_cursor = environ.get("HTTP_LAST_EVENT_ID") if environ else None
                after = header_cursor if header_cursor and header_cursor.isdigit() else query.get("after", ["0"])[0]
                cursor_value = _int({"after": [after]}, "after", 0, 0, 2**63-1)
                oldest, newest = self.store.event_bounds(run_id)
                if oldest is not None and cursor_value < oldest - 1:
                    return self._response(start_response, "410 Gone", {"error": "cursor_expired", "oldest": oldest, "newest": newest})
                rows = self.store.events_after(run_id, cursor_value, _int(query, "limit", 500, 1, 5000))
                if "text/event-stream" in accept:
                    cursor = _int({"after": [after]}, "after", 0, 0, 2**63-1)
                    start_response("200 OK", [("Content-Type", "text/event-stream; charset=utf-8"),
                                               ("Cache-Control", "no-cache, no-store"),
                                               ("X-Accel-Buffering", "no")])
                    if query.get("stream", ["0"])[0] != "1":
                        payload = b"".join(
                            f"id: {row['sequence']}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n".encode()
                            for row in rows
                        )
                        return [payload]
                    def stream():
                        event_cursor = cursor
                        deadline = time.monotonic() + 25
                        while time.monotonic() < deadline and not self._shutdown.is_set():
                            batch = self.store.events_after(run_id, event_cursor, 500)
                            if batch:
                                for event in batch:
                                    event_cursor = int(event["sequence"])
                                    yield f"id: {event_cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
                                continue
                            yield b": keep-alive\n\n"
                            self._shutdown.wait(1)
                    return stream()
                return self._response(start_response, "200 OK", {"items": rows, "next_cursor": rows[-1]["sequence"] if rows else None})
        if len(parts) == 4 and parts[:2] == ["api", "nodes"]:
            detail = self.store.node_detail(parts[2], parts[3])
            return self._response(start_response, "200 OK", detail) if detail else self._response(start_response, "404 Not Found", {"error": "node_not_found"})
        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "reviews":
            return self._response(start_response, "200 OK", {"items": self.store.list_reviews(parts[2], _int(query, "limit", 100, 1, 500))})
        if len(parts) in {3, 4} and parts[:2] == ["api", "reviews"]:
            review = self.store.review_record(parts[2])
            if review is None:
                return self._response(start_response, "404 Not Found", {"error": "review_not_found"})
            if len(parts) == 3:
                return self._response(start_response, "200 OK", review)
            if parts[3] == "diff":
                diff = self.reviews.patch_text(review)
                return self._response(start_response, "200 OK", {"review_id": parts[2], "diff": diff,
                                                                    "content": diff, "kind": "unified-diff"})
            if parts[3] == "artifact":
                diff = self.reviews.patch_text(review)
                return self._response(start_response, "200 OK", {"content": diff,
                    "filename": "dreamloop-" + review["review_id"] + ".patch", "kind": "unified-diff",
                    "sha256": "sha256:" + hashlib.sha256(diff.encode()).hexdigest(),
                    "summary": "Patch artifact only; not applied to any repository."})
            return self._response(start_response, "404 Not Found", {"error": "artifact_not_found"})
        return self._response(start_response, "404 Not Found", {"error": "not_found"})

    def _post(self, path, environ, start_response):
        if "wsgi.input" not in environ:
            return self._response(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"})
        length_header = environ.get("CONTENT_LENGTH")
        try:
            if length_header in (None, ""):
                raw = environ["wsgi.input"].read(_MAX_REQUEST_BODY + 1)
            else:
                raw = environ["wsgi.input"].read(int(length_header))
        except (ValueError, TypeError):
            return self._response(start_response, "400 Bad Request", {"error": "invalid_content_length"})
        if len(raw) > _MAX_REQUEST_BODY:
            return self._response(start_response, "413 Request Entity Too Large", {"error": "request_body_too_large"})
        try: body = json.loads(raw or b"{}")
        except (ValueError, TypeError): return self._response(start_response, "400 Bad Request", {"error": "invalid_json"})
        if not isinstance(body, dict):
            return self._response(start_response, "400 Bad Request", {"error": "json_object_required"})
        parts = path.strip("/").split("/")
        if len(parts) == 5 and parts[:2] == ["api", "runs"] and parts[3:] == ["reviews", "probe"]:
            try:
                result = self.reviews.probe(parts[2], body.get("node_id"), command_id=body.get("command_id"),
                                            expected_version=body.get("expected_version"))
                return self._response(start_response, "200 OK", result)
            except (ReviewError, KeyError, TypeError, ValueError) as exc:
                return self._response(start_response, "409 Conflict", {"error": str(exc)})
        if path == "/api/runs":
            task_id = body.get("task_id")
            task = self.store.task_record(task_id) if task_id else None
            if task is None:
                return self._response(start_response, "404 Not Found", {"error": "task_not_found"})
            if not task["metadata"].get("confirmed"):
                return self._response(start_response, "409 Conflict", {"error": "task_not_ready"})
            try:
                existing = task["metadata"].get("run_id")
                if existing:
                    run = self.store.run_record(existing)
                    if run and self.process_supervisor and run["status"] == "idle":
                        result = self.process_supervisor.start_command("api-start-" + existing, existing,
                            None, None, body.get("rounds"), body.get("workers"), run["version"])
                        if result.get("error"):
                            return self._response(start_response, "409 Conflict", result)
                        return self._response(start_response, "202 Accepted", result)
                    return self._response(start_response, "200 OK", run)
                result = self._ensure_task_run(task_id)
                if not result:
                    return self._response(start_response, "503 Service Unavailable", {"error": "runtime_unavailable"})
                run_id = result["metadata"]["run_id"]
                return self._response(start_response, "202 Accepted" if self.process_supervisor else "201 Created",
                                       self.store.run_record(run_id))
            except (ValueError, OSError, KeyError) as exc:
                return self._response(start_response, "409 Conflict", {"error": str(exc)})
        if path == "/api/tasks/bootstrap":
            try:
                result = self.bootstrap.create(body.get("request", ""), human_gate=body.get("human_gate", True),
                                              auto_confirm_acknowledged=body.get("auto_confirm_acknowledged", False),
                                              harness_id=body.get("harness_id"), model_id=body.get("model_id"),
                                              reasoning_effort=body.get("reasoning_effort", "default"),
                                              project_ref=body.get("project_ref"))
                return self._response(start_response, "201 Created", result)
            except BootstrapError as exc:
                return self._response(start_response, "400 Bad Request", {"error": str(exc)})
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "cancel":
            task = self.store.task_record(parts[2])
            if task is None:
                return self._response(start_response, "404 Not Found", {"error": "task_not_found"})
            run_id = task["metadata"].get("run_id")
            if not run_id:
                try:
                    expected = int(body.get("expected_version"))
                    if task["status"] != "awaiting_confirmation":
                        raise ValueError("task_not_cancellable")
                    with self.store.transaction() as conn:
                        current = self.store.task_record(task["task_id"], conn=conn)
                        if current["status"] != "awaiting_confirmation" or current["metadata"].get("run_id"):
                            raise ValueError("task_not_cancellable")
                        result = self.store.update_task(task["task_id"], "cancelled", expected, conn=conn)
                        self.store.append_task_event_auto(task["task_id"], "task.cancelled", {"before_run": True}, actor="user", conn=conn)
                    return self._response(start_response, "200 OK", result)
                except (ValueError, TypeError) as exc:
                    return self._response(start_response, "409 Conflict", {"error": str(exc)})
            try:
                run = self.store.run_record(run_id)
                expected = int(body.get("expected_version"))
                if expected == task["version"]:
                    expected = run["version"]
                command_id = body.get("command_id") or f"task-cancel-{task['task_id']}-{body.get('expected_version')}"
                result = self.process_supervisor.control_command(command_id, run_id, "cancel",
                    expected) if self.process_supervisor else self.supervisor.cancel_command(command_id, run_id, expected)
                if isinstance(result, dict) and result.get("error"):
                    return self._response(start_response, "409 Conflict", result)
                return self._response(start_response, "200 OK", self.store.task_record(task["task_id"]))
            except (KeyError, TypeError, ValueError, InvalidTransition) as exc:
                return self._response(start_response, "409 Conflict", {"error": str(exc)})
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] in {"confirm", "edit-request"}:
            task_id, action = parts[2], parts[3]
            try:
                if action == "confirm":
                    result = self.bootstrap.confirm(task_id, expected_version=int(body.get("expected_version")),
                                                   manifest_version=int(body.get("task_manifest_version", 1)),
                                                   statement_hash=body.get("statement_hash"))
                else:
                    result = self.bootstrap.edit_request(task_id, body.get("request", ""),
                                                         expected_version=int(body.get("expected_version")))
                return self._response(start_response, "200 OK", result)
            except (KeyError, TypeError, ValueError, BootstrapError) as exc:
                return self._response(start_response, "409 Conflict", {"error": str(exc)})
        if len(parts) == 4 and parts[:2] == ["api", "reviews"] and parts[3] in {"probe", "promote", "merge"}:
            review_id = parts[2]
            try:
                if parts[3] == "probe":
                    review = self.store.review_record(review_id)
                    if review is None:
                        raise ReviewError("review_not_found")
                    if (body.get("run_id", review["run_id"]) != review["run_id"]
                            or body.get("node_id", review["node_id"]) != review["node_id"]):
                        raise ReviewError("review_binding_mismatch")
                    result = self.reviews.probe(review["run_id"], review["node_id"], command_id=body.get("command_id"),
                                                expected_version=body.get("expected_version"))
                elif parts[3] == "promote":
                    result = self.reviews.promote(review_id, expected_version=int(body.get("expected_version")),
                                                  command_id=body.get("command_id"))
                else:
                    result = self.reviews.merge(review_id, expected_version=int(body.get("expected_version")),
                                                command_id=body.get("command_id"))
                return self._response(start_response, "200 OK", result)
            except (ReviewError, KeyError, TypeError, ValueError, InvalidTransition) as exc:
                return self._response(start_response, "409 Conflict", {"error": str(exc)})
        if parts == ["api", "library", "admit"]:
            try:
                item, verification = self.library.verify_and_admit(
                    kind=str(body.get("kind", "")),
                    name=str(body.get("name", "")),
                    summary=str(body.get("summary", "")),
                    signature=str(body.get("signature", "")),
                    language=str(body.get("language", "")),
                    body=str(body.get("body", "")),
                    manifest=json.dumps(body.get("manifest", {}), ensure_ascii=False, sort_keys=True)
                    if isinstance(body.get("manifest"), dict) else str(body.get("manifest", "{}")),
                    test=body.get("test"),
                    fixtures=body.get("fixtures"),
                    entry_point=body.get("entry_point"),
                    statement=body.get("statement"),
                    task_id=body.get("task_id"),
                    run_id=body.get("run_id"),
                    node_id=body.get("node_id"),
                    parent_item_id=body.get("parent_item_id"),
                    cfg=self.config,
                )
                return self._response(start_response, "201 Created", {
                    "item": self.library.metadata(item.item_id),
                    "verification": verification,
                })
            except (ValueError, TypeError) as exc:
                return self._response(start_response, "400 Bad Request", {"error": str(exc)})
        if parts == ["api", "library", "gc"]:
            try:
                cap = int(body["cap"]) if body.get("cap") is not None else None
                protected = set(body.get("protected") or [])
                archived = self.library.gc(cap=cap, protected=protected)
                return self._response(start_response, "200 OK", {"archived": archived})
            except (ValueError, TypeError) as exc:
                return self._response(start_response, "400 Bad Request", {"error": str(exc)})
        if parts == ["api", "library", "consolidate"]:
            try:
                ok = self.library.consolidate(
                    str(body.get("old_item_id", "")),
                    str(body.get("new_item_id", "")),
                    replay_passed=bool(body.get("replay_passed")),
                    acceptance_not_lower=bool(body.get("acceptance_not_lower")),
                    strict_improvement=bool(body.get("strict_improvement")),
                )
                return self._response(start_response, "200 OK" if ok else "409 Conflict", {"consolidated": ok})
            except (ValueError, TypeError) as exc:
                return self._response(start_response, "400 Bad Request", {"error": str(exc)})
        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] in {"start", "pause", "resume", "cancel"}:
            run_id, action = parts[2], parts[3]
            if action == "start":
                if not self.process_supervisor:
                    return self._response(start_response, "503 Service Unavailable", {"error": "process_supervisor_unavailable"})
                command_id, expected = body.get("command_id"), body.get("expected_version")
                if not command_id or expected is None:
                    return self._response(start_response, "400 Bad Request", {"error": "command_id_and_expected_version_required"})
                try:
                    result = self.process_supervisor.start_command(command_id, run_id, body.get("source"), body.get("task_id"), body.get("rounds"), body.get("workers"), int(expected), retry=body.get("retry", False))
                    if result.get("error"):
                        return self._response(start_response, "409 Conflict", result)
                    return self._response(start_response, "202 Accepted", result)
                except (KeyError, TypeError, ValueError) as exc:
                    return self._response(start_response, "409 Conflict", {"error": str(exc)})
                except IsolationError as exc:
                    return self._response(start_response, "503 Service Unavailable", {"error": "strong_isolation_unavailable", "detail": str(exc)})
            command_id, expected = body.get("command_id"), body.get("expected_version")
            if not command_id or expected is None: return self._response(start_response, "400 Bad Request", {"error": "command_id_and_expected_version_required"})
            target = {"pause": "paused", "resume": "running_explore", "cancel": "cancelling"}[action]
            try:
                if self.process_supervisor and action in {"pause", "resume", "cancel"}:
                    result = self.process_supervisor.control_command(command_id, run_id, action, int(expected))
                    if result.get("error"):
                        return self._response(start_response, "409 Conflict", result)
                    return self._response(start_response, "200 OK", result)
                result = (self.supervisor.cancel_command(command_id, run_id, int(expected)) if action == "cancel"
                          else self.supervisor.transition_command(command_id, run_id, target, int(expected)))
                return self._response(start_response, "200 OK", result)
            except (KeyError, InvalidTransition): return self._response(start_response, "409 Conflict", {"error": "invalid_transition"})
            except (TypeError, ValueError) as exc: return self._response(start_response, "409 Conflict", {"error": str(exc)})
        return self._response(start_response, "404 Not Found", {"error": "not_found"})


def _int(query, key, default, low, high):
    try: return max(low, min(int(query.get(key, [default])[0]), high))
    except (TypeError, ValueError): return default


ReadOnlyWorkbenchAPI = WorkbenchAPI
