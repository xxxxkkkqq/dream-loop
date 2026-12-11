"""Trusted single-owner worker supervisor; only candidates enter the sandbox."""
from __future__ import annotations

from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

import yaml

from ..isolation import IsolationError, create_session_layout
from .evaluation import require_runtime
from .persistence import utc_now
from .prompts import digest
from .runner import atomic_json
from .supervisor import RunSupervisor


_ACTIVE = {"running_explore", "dreaming", "paused", "cancelling"}


def _identity(pid):
    try:
        # starttime prevents killing a recycled PID after a server restart.
        text = Path(f"/proc/{pid}/stat").read_text()
        return text[text.rfind(")") + 2:].split()[19]
    except (OSError, IndexError):
        return None


def _descendants(pid):
    """Fast O(descendants) /proc/{pid}/task/*/children traversal with fallback."""
    pending, found = [pid], set()
    used_children = False
    while pending:
        parent = pending.pop()
        children_files = list(Path(f"/proc/{parent}/task").glob("*/children"))
        if children_files:
            used_children = True
            for file in children_files:
                try:
                    for token in file.read_text().split():
                        child = int(token)
                        if child not in found:
                            found.add(child)
                            pending.append(child)
                except (OSError, ValueError):
                    pass
    if used_children:
        return found
    # Fallback if /proc/<pid>/task/*/children is unavailable in this kernel config.
    parent_map: dict[int, list[int]] = {}
    for file in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = file.read_text()
            ppid = int(text[text.rfind(")") + 2:].split()[1])
            parent_map.setdefault(ppid, []).append(int(file.parent.name))
        except (OSError, ValueError, IndexError):
            pass
    pending = [pid]
    while pending:
        for child in parent_map.get(pending.pop(), ()):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


def _signal_groups(identities, sig):
    for pid, identity in identities.items():
        if identity is None or _identity(pid) != identity:
            continue
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, sig)
        except ProcessLookupError:
            pass


class ProcessSupervisor:
    def __init__(self, store, repo_root, config_path, runtime_root):
        self.store = store
        self.repo_root = Path(repo_root).resolve()
        self.config_path = Path(config_path).resolve()
        self.runtime_root = Path(runtime_root).resolve()
        self.runtime_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.runtime_root, 0o700)
        self._owner = (self.runtime_root / ".supervisor.lock").open("a+")
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._owner.close()
            raise ValueError("runtime_supervisor_already_owned")
        self.state = RunSupervisor(store)
        self._lock = threading.RLock()
        self._children = {}
        self._threads = []
        self._closing = False
        with self.config_path.open(encoding="utf-8") as stream:
            self.config = yaml.safe_load(stream) or {}
        with store.transaction() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS run_processes(
                run_id TEXT PRIMARY KEY, pid INTEGER NOT NULL, started_at TEXT NOT NULL,
                log_path TEXT NOT NULL, status TEXT NOT NULL, identity TEXT,
                FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE)""")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(run_processes)")}
            if "identity" not in columns:
                conn.execute("ALTER TABLE run_processes ADD COLUMN identity TEXT")
        self.recover()

    def _root(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("invalid_run_id")
        root = self.runtime_root / "runs" / run_id
        if root.is_symlink() or root.resolve() != root:
            raise IsolationError("run_path_escape")
        return root

    def ensure_task_run(self, task_id):
        with self._lock:
            if self._closing:
                raise ValueError("supervisor_stopping")
            task = self.store.task_record(task_id)
            if not task or not task["metadata"].get("confirmed"):
                raise ValueError("task_not_ready")
            with self.store._connect() as conn:
                existing = conn.execute("SELECT run_id FROM runs WHERE task_id=? ORDER BY created_at LIMIT 1", (task_id,)).fetchone()
            if existing:
                run_id = existing["run_id"]
            else:
                run_id = "run_" + uuid.uuid4().hex[:16]
                layout = create_session_layout(self.runtime_root, run_id)
                metadata = task["metadata"]
                self.store.create_run(run_id, status="idle", source=metadata["source"], task_id=task_id, metadata={
                    "isolated_workspace": layout.sessions["C"].root, "session_manifest": layout.manifest_path,
                    "runtime_root": layout.runtime_root, "task_manifest_ref": metadata["manifest_ref"],
                    "engine_task_ref": metadata["engine_task_ref"], "offline_demo": metadata["offline_demo"],
                    "online_scheduler": "isolated-policy-v1", "artifact_scope": "standalone-task"})
                self.store.append_event_auto(run_id, "run.created", {"task_id": task_id, "artifact_scope": "standalone-task"})
            task = self.store.task_record(task_id)
            if task["metadata"].get("run_id") != run_id:
                self.store.update_task(task_id, task["status"], task["version"], metadata_patch={"run_id": run_id})
            current = self.store.run_record(run_id)
            if current["status"] == "idle":
                self.start_command("auto-start-" + run_id, run_id, None, None, None, None, current["version"])
            return self.store.run_record(run_id)

    def _claim(self, command_id, run_id, action, expected, options):
        if not isinstance(command_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", command_id):
            raise ValueError("invalid_command_id")
        signature = digest(json.dumps({"action": action, "options": options}, sort_keys=True))
        with self.store.transaction() as conn:
            prior = conn.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if prior:
                if prior["run_id"] != run_id or prior["command"] != action + ":" + signature:
                    raise ValueError("command_id_conflict")
                result = json.loads(prior["result_json"])
                if result.get("_pending"):
                    raise ValueError("command_in_progress")
                return result
            run = conn.execute("SELECT status,version FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not run:
                raise KeyError(run_id)
            if int(run["version"]) != int(expected):
                raise ValueError("version_conflict")
            allowed = {"start": {"idle", "failed", "cancelled"}, "retry": {"failed", "cancelled"},
                       "pause": {"running_explore", "dreaming"}, "resume": {"paused"},
                       "cancel": {"idle", "failed", "running_explore", "dreaming", "paused"}}
            if run["status"] not in allowed[action]:
                raise ValueError("invalid_transition")
            conn.execute("INSERT INTO commands VALUES(?,?,?,?,?)",
                         (command_id, run_id, action + ":" + signature, json.dumps({"_pending": True}), utc_now()))
        return None

    def _command(self, command_id, run_id, action, expected, options, operation):
        with self._lock:
            if self._closing:
                raise ValueError("supervisor_stopping")
            previous = self._claim(command_id, run_id, action, expected, options)
            if previous is not None:
                return previous
            try:
                result = operation()
            except Exception as exc:
                # Reservation remains durable even if the side effect fails: replay never signals/spawns again.
                result = {"error": str(exc), "run_id": run_id, "error_type": type(exc).__name__}
                self.store.append_event_auto(run_id, "command.failed", {"action": action, "error": str(exc)[:500]})
            with self.store.transaction() as conn:
                conn.execute("UPDATE commands SET result_json=? WHERE command_id=?", (json.dumps(result), command_id))
            return result

    def start_command(self, command_id, run_id, source, task_id, rounds, workers, expected_version, *, retry=False):
        options = {"source": source, "task_id": task_id, "rounds": rounds, "workers": workers}
        return self._command(command_id, run_id, "retry" if retry else "start", expected_version, options,
                             lambda: self.start_explore(run_id, source, task_id, rounds, workers))

    def _job(self, run, rounds, workers):
        root = self._root(run["run_id"])
        task = self.store.task_record(run["task_id"])
        metadata = task["metadata"]
        if not metadata.get("confirmed") or run["metadata"]["task_manifest_ref"] != metadata["manifest_ref"]:
            raise ValueError("unconfirmed_or_changed_manifest")
        manifest = json.loads(self.store.blobs.get(metadata["manifest_ref"]))
        engine = json.loads(self.store.blobs.get(metadata["engine_task_ref"]))
        baseline = self.store.blobs.get(manifest["baseline_blob"]).decode()
        cfg = deepcopy(self.config)
        # Config values are references to env keys, never credentials. Each writable path is run-local.
        cfg["paths"] = {name: str(root / "session_c" / "data" / name) for name in cfg.get("paths", {})}
        cfg.setdefault("lean", {})["project_dir"] = ""
        cfg["workbench"] = {"hidden_paths": [str(self.runtime_root), str(self.store.db_path.parent),
                                              str(self.store.blobs.root), str(self.repo_root)]}
        for p in cfg["paths"].values():
            Path(p).parent.mkdir(parents=True, exist_ok=True)
        job = {"run_id": run["run_id"], "manifest": manifest, "manifest_ref": metadata["manifest_ref"],
               "engine_task_ref": metadata["engine_task_ref"], "engine_task": engine, "baseline": baseline,
               "evaluator_content": self.store.blobs.get(manifest["evaluator_blob"]).decode(), "config": cfg,
               "harness": {"id": metadata["harness_id"], "model": metadata["model_id"], "effort": metadata["reasoning_effort"]},
               "rounds": int(rounds or cfg.get("workbench_run", {}).get("rounds", 2)),
               "workers": int(workers or cfg.get("workbench_run", {}).get("workers", 2))}
        from .policy_store import PolicyStore
        job["policy"] = PolicyStore(self.store).current()
        from .library import LibraryService
        language = "lean" if engine.get("domain") == "lean" else "python"
        job["library_matches"] = LibraryService(self.store).search(
            engine.get("prompt", ""), language=language, limit=5, match_any=True,
        )
        job["input_hash"] = digest(json.dumps(job, ensure_ascii=False, sort_keys=True))
        return job

    def start_explore(self, run_id, source=None, task_id=None, rounds=None, workers=None):
        with self._lock:
            if self._closing:
                raise ValueError("supervisor_stopping")
            require_runtime()
            if run_id in self._children:
                raise ValueError("run_already_has_process")
            run = self.store.run_record(run_id)
            if not run:
                raise KeyError(run_id)
            if run["status"] not in {"idle", "failed", "cancelled"}:
                raise ValueError("invalid_transition")
            if (source is not None and source != run["source"]) or (task_id is not None and task_id != run["task_id"]):
                raise ValueError("runner_task_override_forbidden")
            if rounds is not None and not 1 <= int(rounds) <= 50:
                raise ValueError("rounds_out_of_range")
            if workers is not None and not 1 <= int(workers) <= 8:
                raise ValueError("workers_out_of_range")
            root = self._root(run_id)
            if not root.is_dir() or Path(run["metadata"]["isolated_workspace"]).resolve() != root / "session_c":
                raise IsolationError("run_workspace_missing_or_invalid")
            job_path = root / "evaluator" / "job.json"
            if job_path.exists():
                job = json.loads(job_path.read_text())
                if ((rounds is not None and int(rounds) != job["rounds"]) or
                        (workers is not None and int(workers) != job["workers"])):
                    raise ValueError("retry_configuration_is_pinned")
            else:
                job = self._job(run, rounds, workers)
                atomic_json(job_path, job)
                os.chmod(job_path, 0o600)
            checkpoint = root / "evaluator" / "checkpoint.json"
            result = root / "evaluator" / "result.json"
            result.unlink(missing_ok=True)
            env = self._worker_env(job)
            launcher = "import sys;sys.path.insert(0,sys.argv.pop(1));from dreamloop.workbench.runner import main;raise SystemExit(main())"
            command = [sys.executable, "-I", "-B", "-u", "-c", launcher, str(self.repo_root),
                       "--job", str(job_path), "--job-hash", digest(job_path.read_text()),
                       "--checkpoint", str(checkpoint), "--result", str(result)]
            process = subprocess.Popen(command, cwd=root / "session_c", env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            log_path = root / "worker.log"
            entry = {"process": process, "identity": _identity(process.pid), "log_path": log_path,
                     "groups": {}, "result": result, "checkpoint": checkpoint}
            self._children[run_id] = entry
            self._record_start(run, job, job_path, entry)
            reader = threading.Thread(target=self._drain, args=(entry,), daemon=True)
            watcher = threading.Thread(target=self._watch, args=(run_id, entry), daemon=True)
            self._threads.extend((reader, watcher))
            reader.start()
            watcher.start()
            return self.store.run_record(run_id)

    def _worker_env(self, job):
        env = {key: value for key, value in os.environ.items() if key in {
            "PATH", "LANG", "LC_ALL", "HOME", "LD_LIBRARY_PATH", "DREAMLOOP_DLBOX",
            "DREAMLOOP_CPU_ONLY", "CUDA_VISIBLE_DEVICES"}}
        # Only the pinned API adapter's credential reaches this trusted worker.
        key = self.config.get("api", {}).get("key_env", "DREAMLOOP_API_KEY")
        if job["harness"]["id"] == "openai-compatible" and key in os.environ:
            env[key] = os.environ[key]
        if env.get("DREAMLOOP_CPU_ONLY") == "1":
            env["CUDA_VISIBLE_DEVICES"] = ""
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _record_start(self, run, job, job_path, entry):
        run_id = run["run_id"]
        process, log_path, checkpoint = entry["process"], entry["log_path"], entry["checkpoint"]
        try:
            with self.store.transaction() as conn:
                if self.store.run_record(run_id, conn=conn)["version"] != run["version"]:
                    raise ValueError("version_conflict")
                self.store.patch_run_metadata(run_id, {"job_path": str(job_path), "checkpoint_path": str(checkpoint),
                                                  "log_path": str(log_path), "input_hash": job["input_hash"],
                    "policy_input_ref": job["policy"]["ref"], "stop_reason": None,
                    "library_item_ids": [m["item_id"] for m in job.get("library_matches", ())],
                    "retry_count": int(run["metadata"].get("retry_count", -1)) + 1}, conn=conn)
                conn.execute("INSERT OR REPLACE INTO run_processes(run_id,pid,started_at,log_path,status,identity) VALUES(?,?,?,?,?,?)",
                             (run_id, process.pid, utc_now(), str(log_path), "running", entry["identity"]))
                if run["status"] == "cancelled":
                    self.state._transition_conn(conn, run_id, "preparing_worktrees", "supervisor", None)
                self.state._transition_conn(conn, run_id, "running_explore", "supervisor",
                                            {"pid": process.pid, "input_hash": job["input_hash"]})
        except Exception:
            self._terminate(entry, time.monotonic() + 10)
            self._children.pop(run_id, None)
            if process.stdout:
                process.stdout.close()
            raise

    def _drain(self, entry):
        path = entry["log_path"]
        process = entry["process"]
        with path.open("ab", buffering=0) as log:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                if log.tell() + len(chunk) > 262144:
                    log.truncate(0)
                    log.seek(0)
                    log.write(b"[older worker output truncated]\n")
                # Credentials and hidden fixture outputs never deliberately logged; redact configured key defensively.
                key = os.environ.get(self.config.get("api", {}).get("key_env", "DREAMLOOP_API_KEY"), "")
                log.write(chunk.replace(key.encode(), b"[REDACTED]") if key else chunk)
        process.stdout.close()

    def _process_status(self, conn, run_id, entry, status):
        conn.execute("""UPDATE run_processes SET status=? WHERE run_id=? AND pid=? AND identity IS ?""",
                     (status, run_id, entry["process"].pid, entry["identity"]))

    def _watch(self, run_id, entry):
        rc = entry["process"].wait()
        with self._lock:
            # An old watcher may finish after cancel/retry installed another child.
            if self._children.get(run_id) is not entry:
                return
            current = self.store.run_record(run_id)
            if not current or current["status"] not in {"running_explore", "dreaming", "paused"}:
                with self.store.transaction() as conn:
                    self._process_status(conn, run_id, entry, "stopped")
                self._children.pop(run_id, None)
                return
            payload = None
            try:
                if rc != 0:
                    raise RuntimeError(f"worker_exit:{rc}")
                payload = json.loads(entry["result"].read_text())
                if payload["input_hash"] != current["metadata"]["input_hash"]:
                    raise ValueError("result_input_hash_mismatch")
                if payload["policy_input_ref"] != current["metadata"]["policy_input_ref"]:
                    raise ValueError("result_policy_input_mismatch")
                from ..discovery import DiscoveryTree
                tree = DiscoveryTree.from_dict(payload["tree"])
                from .policy_store import PolicyStore
                policies = PolicyStore(self.store)
                with self.store.transaction() as conn:
                    self.store.ingest_tree(run_id, tree, conn=conn)
                    self.store.patch_run_metadata(run_id, {"dream": payload["dream"], "prompt_provenance": payload["prompt_provenance"],
                        "policy_blob": self.store.blobs.put(payload["policy"]), "best_score": tree.best_score()}, conn=conn)
                    self._deploy_policy(run_id, payload, conn=conn, policies=policies)
                    self.state._transition_conn(conn, run_id, "review_ready", "supervisor", {"pipeline": "explore+dream"})
                    self._process_status(conn, run_id, entry, "completed")
                attached_items = current["metadata"].get("library_item_ids") or []
                if attached_items:
                    from .library import LibraryService
                    lib = LibraryService(self.store)
                    delta = float(tree.best_score()) - float(tree.baseline_score)
                    for item_id in attached_items:
                        try:
                            lib.record_use(item_id, "attached", task_id=current["task_id"],
                                           run_id=run_id, score_delta=delta)
                        except KeyError:
                            pass
                    lib.recompute_utility()
            except Exception as exc:
                with self.store.transaction() as conn:
                    self.store.patch_run_metadata(run_id, {"last_error": str(exc)[:1000],
                        "checkpoint_available": entry["checkpoint"].exists()}, conn=conn)
                    self.store.append_event_auto(run_id, "run.worker_failed",
                        {"error": str(exc)[:500], "returncode": rc}, conn=conn)
                    self.state._transition_conn(conn, run_id, "failed", "supervisor", None)
                    self._process_status(conn, run_id, entry, "failed")
                payload = None
            if self._children.get(run_id) is entry:
                self._children.pop(run_id)

    def _deploy_policy(self, run_id, payload, *, conn, policies):
        deployment = policies.promote(payload["policy"],
            expected_ref=payload["policy_input_ref"], run_id=run_id, conn=conn)
        self.store.patch_run_metadata(run_id, {"policy_deployment": deployment}, conn=conn)
        self.store.append_event_auto(run_id, "run.policy_deployment", deployment, conn=conn)

    def control_command(self, command_id, run_id, action, expected_version):
        if action not in {"pause", "resume", "cancel"}:
            raise ValueError("unsupported_process_action")
        return self._command(command_id, run_id, action, expected_version, {}, lambda: self._control(run_id, action))

    def _control(self, run_id, action):
        entry = self._children.get(run_id)
        current = self.store.run_record(run_id)
        if action == "cancel":
            if current["status"] != "cancelling":
                self.state.transition(run_id, "cancelling", actor="user")
            if entry:
                self._terminate(entry, time.monotonic() + 10)
                if entry["process"].poll() is None:
                    raise RuntimeError("worker_cleanup_incomplete")
            with self.store.transaction() as conn:
                self.state._transition_conn(conn, run_id, "cancelled", "supervisor", None)
                if entry:
                    self._process_status(conn, run_id, entry, "stopped")
                result = self.store.run_record(run_id, conn=conn)
            # Detach only this attempt. Its watcher can still be waiting for _lock.
            if entry and self._children.get(run_id) is entry:
                self._children.pop(run_id)
            return result
        if not entry or entry["process"].poll() is not None:
            raise ValueError("run_process_not_live")
        # Reserve command already committed; replay never reaches this signal.
        if action == "pause":
            entry["groups"].update({p: _identity(p) for p in _descendants(entry["process"].pid)})
            entry["groups"][entry["process"].pid] = entry["identity"]
            _signal_groups(entry["groups"], signal.SIGSTOP)
            return self.state.transition(run_id, "paused", actor="user")
        _signal_groups(entry["groups"], signal.SIGCONT)
        return self.state.resume(run_id, actor="user")

    def _terminate(self, entry, deadline):
        process = entry["process"]
        entry["groups"].update({p: _identity(p) for p in _descendants(process.pid)})
        entry["groups"][process.pid] = entry["identity"]
        _signal_groups(entry["groups"], signal.SIGCONT)
        # Worker receives TERM first to persist a checkpoint; candidate groups are stopped as well.
        _signal_groups(entry["groups"], signal.SIGTERM)
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        _signal_groups(entry["groups"], signal.SIGKILL)
        try:
            process.wait(timeout=max(.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass

    def recover(self):
        with self._lock:
            with self.store._connect() as conn:
                rows = conn.execute("""SELECT r.run_id,p.pid,p.identity FROM runs r
                    LEFT JOIN run_processes p ON r.run_id=p.run_id
                    WHERE p.status='running' OR r.status IN ('running_explore','dreaming','paused','cancelling')""").fetchall()
            for row in rows:
                if row["run_id"] in self._children:
                    continue
                pid = row["pid"]
                if pid and row["identity"] and _identity(pid) == row["identity"]:
                    identities = {p: _identity(p) for p in _descendants(pid)}
                    identities[pid] = row["identity"]
                    _signal_groups(identities, signal.SIGCONT)
                    _signal_groups(identities, signal.SIGKILL)
                with self.store.transaction() as conn:
                    run = self.store.run_record(row["run_id"], conn=conn)
                    if run["status"] in _ACTIVE:
                        target = "cancelled" if (run["status"] == "cancelling"
                            and run["metadata"].get("stop_reason") != "server_shutdown") else "failed"
                        self.state._transition_conn(conn, run["run_id"], target, "recovery", {"reason": "interrupted_worker"})
                        self.store.patch_run_metadata(run["run_id"], {"recovery": "checkpoint_retry_required",
                            "cleanup_pending": False}, conn=conn)
                    else:
                        self.state._sync_task_conn(conn, run["run_id"], run["status"], "recovery")
                    conn.execute("UPDATE run_processes SET status='interrupted' WHERE run_id=?", (row["run_id"],))
            with self.store.transaction() as conn:
                rows = conn.execute("SELECT command_id,run_id,result_json FROM commands").fetchall()
                for row in rows:
                    if json.loads(row["result_json"]).get("_pending"):
                        conn.execute("UPDATE commands SET result_json=? WHERE command_id=?",
                            (json.dumps({"error": "command_interrupted", "retry_with_new_command_id": True}), row["command_id"]))
                        self.store.append_event_auto(row["run_id"], "command.interrupted",
                            {"command_id": row["command_id"]}, actor="recovery", conn=conn)

    def cleanup_run(self, run_id, *, keep=False):
        with self._lock:
            if run_id in self._children:
                raise ValueError("run_process_still_owned")
            run = self.store.run_record(run_id)
            root = self._root(run_id)
            if (Path(run["metadata"]["isolated_workspace"]).resolve() != root / "session_c"
                    or Path(run["metadata"]["runtime_root"]).resolve() != root):
                raise IsolationError("refusing_cleanup_outside_owned_run")
            if not keep:
                import shutil
                shutil.rmtree(root, ignore_errors=False) if root.exists() else None
            result = self.store.patch_run_metadata(run_id, {"cleanup_pending": False, "cleaned_at": utc_now()})
            self.store.append_event_auto(run_id, "run.cleaned", {"keep": keep})
            return result

    def shutdown(self, timeout=20):
        deadline = time.monotonic() + timeout
        with self._lock:
            if self._closing:
                return
            self._closing = True
            entries = list(self._children.items())
            for run_id, entry in entries:
                current = self.store.run_record(run_id)
                if current["status"] in {"running_explore", "dreaming", "paused"}:
                    with self.store.transaction() as conn:
                        self.store.patch_run_metadata(run_id, {"stop_reason": "server_shutdown"}, conn=conn)
                        self.state._transition_conn(conn, run_id, "cancelling", "shutdown", None)
            # Signal every worker before waiting, so the deadline is shared, not per run.
            for _, entry in entries:
                entry["groups"].update({p: _identity(p) for p in _descendants(entry["process"].pid)})
                entry["groups"][entry["process"].pid] = entry["identity"]
                _signal_groups(entry["groups"], signal.SIGCONT)
                _signal_groups(entry["groups"], signal.SIGTERM)
        for _, entry in entries:
            self._terminate(entry, deadline)
        for thread in self._threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        with self._lock:
            for run_id, entry in entries:
                with self.store.transaction() as conn:
                    run = self.store.run_record(run_id, conn=conn)
                    if run["status"] == "cancelling":
                        self.state._transition_conn(conn, run_id, "failed", "shutdown",
                            {"reason": "server_shutdown", "checkpoint_retry_required": True})
                    else:
                        self.state._sync_task_conn(conn, run_id, run["status"], "shutdown")
                    self.store.patch_run_metadata(run_id, {"checkpoint_available": entry["checkpoint"].exists(),
                        "recovery": "checkpoint_retry_required"}, conn=conn)
                    self._process_status(conn, run_id, entry, "interrupted")
            self._children.clear()
        with self.store._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        fcntl.flock(self._owner, fcntl.LOCK_UN)
        self._owner.close()
