"""Authenticated local Workbench API and graceful supervised-worker server."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import threading
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

import yaml

from .api import ReadOnlyWorkbenchAPI
from .persistence import WorkbenchStore, import_legacy_jsonl
from .processes import ProcessSupervisor
from .preflight import check as preflight_check


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    block_on_close = False
    _ready_event = None

    def service_actions(self):
        super().service_actions()
        if self._ready_event:
            self._ready_event.set()


def build_store(config_path: str, db_path: str | None = None,
                blob_root: str | None = None, runtime_root: str | None = None) -> WorkbenchStore:
    config_dir = Path(config_path).expanduser().resolve().parent
    root = Path(runtime_root).expanduser().resolve() if runtime_root else config_dir
    def anchored(value: str | None, default: Path) -> Path:
        if not value:
            return default
        path = Path(value).expanduser()
        return path.resolve() if path.is_absolute() else (root / path).resolve()
    db = anchored(db_path, root / "data" / "workbench" / "state.sqlite")
    blobs = anchored(blob_root, root / "data" / "workbench" / "blobs")
    return WorkbenchStore(db, blobs)


def _arguments(argv=None):
    parser = argparse.ArgumentParser("dreamloop-workbench")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--repo-root", default=None,
                        help="read-only repository/resources root (defaults to config directory)")
    parser.add_argument("--runtime-root", default=None,
                        help="persistent writable root for database, blobs, runs, logs and checkpoints")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787,
                        help="use 0 to bind an ephemeral port; configured ports must be >=1024")
    parser.add_argument("--db", default=None)
    parser.add_argument("--blobs", default=None)
    parser.add_argument("--import-history", action="store_true")
    parser.add_argument("--preflight", action="store_true", help="check production prerequisites and exit")
    parser.add_argument("--backup", default=None, help="write a consistent SQLite backup and exit")
    return parser.parse_args(argv)


def main(argv=None):
    args = _arguments(argv)
    config_path = Path(args.config).expanduser().resolve()
    repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else config_path.parent
    runtime_root = Path(args.runtime_root).expanduser().resolve() if args.runtime_root else (config_path.parent / "data" / "workbench")
    if args.port != 0 and args.port < 1024:
        raise SystemExit("configured port must be 0 or >=1024")
    token = os.environ.get("WORKBENCH_ADMIN_TOKEN", "")
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not token:
        raise SystemExit("WORKBENCH_ADMIN_TOKEN is required when binding a non-loopback host")
    if args.preflight:
        result = preflight_check(repo_root)
        for key, value in result["checks"].items():
            print(f"{'PASS' if value else 'BLOCKED'} {key}")
        print(f"preflight: {result['status']}")
        return 0 if result["status"] == "ready" else 1
    if not config_path.is_file():
        raise SystemExit(f"config file does not exist: {config_path}")
    with config_path.open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream) or {}
    store = build_store(str(config_path), args.db, args.blobs, str(runtime_root))
    if args.backup:
        print(store.backup(args.backup), flush=True)
        return 0
    if args.import_history:
        history = repo_root / "data" / "dreams" / "trees.jsonl"
        if history.exists():
            print(f"imported legacy trees: {import_legacy_jsonl(history, store)}", flush=True)

    processes = ProcessSupervisor(store, repo_root, config_path, runtime_root)
    app = ReadOnlyWorkbenchAPI(store, token=token or None,
                               process_supervisor=processes, runtime_root=runtime_root, config=config)
    with make_server(args.host, args.port, app, server_class=ThreadingWSGIServer) as httpd:
        stopping = threading.Event()
        original = {}

        def stop(signum, frame):
            if stopping.is_set():
                return
            stopping.set()
            app.begin_shutdown()
            processes.shutdown(timeout=20)
            # shutdown() must run outside serve_forever's thread.
            threading.Thread(target=httpd.shutdown, name="workbench-http-shutdown", daemon=True).start()

        for sig in (signal.SIGTERM, signal.SIGINT):
            original[sig] = signal.signal(sig, stop)
        httpd._ready_event = threading.Event()
        serve_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="workbench-http", daemon=False)
        try:
            serve_thread.start()
            if not httpd._ready_event.wait(timeout=5):
                raise RuntimeError("http_server_not_ready")
            port = httpd.socket.getsockname()[1]
            # This marker is emitted only once the socket is bound and serving.
            print("DREAMLOOP_BACKEND_READY " + json.dumps({"port": port}, separators=(",", ":")), flush=True)
            serve_thread.join()
        finally:
            if not stopping.is_set():
                stopping.set()
                app.begin_shutdown()
                processes.shutdown(timeout=20)
                httpd.shutdown()
            serve_thread.join(timeout=1)
            httpd.server_close()
            for sig, handler in original.items():
                signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
