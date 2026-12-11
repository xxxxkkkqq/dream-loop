"""Decision boundary for untrusted exploration-policy source.

The trusted scheduler owns the discovery tree. A policy worker receives only a
serialized observation prefix and the legal actions for one decision; it never
receives the tree, evaluator, history, API credentials, or host filesystem.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time

from .isolation import IsolationError, candidate_hidden_paths, kill_process_group, spawn_command


class PolicyError(RuntimeError):
    """The isolated policy worker failed or returned an illegal action."""


def decision_payload(question) -> dict:
    """Copy only the policy-facing, currently legal observation prefix."""
    observed = question.observed()
    rows = list(observed.values()) if isinstance(observed, dict) else list(observed)
    legal = list(question.legal_actions())
    meta = {}
    for action in legal:
        item = question.meta(action)
        if item is not None:
            meta[action] = asdict(item) if is_dataclass(item) else item
    return {
        "observed": [asdict(item) if is_dataclass(item) else item for item in rows],
        "fixed_grid": isinstance(observed, dict),
        "legal": legal,
        "meta": meta,
        "roots": list(question.legal_roots()),
        "opened": list(question.opened_branches()),
        "workers": int(question.max_parallelism()),
        "baseline": float(question.baseline_score()),
        "round_limit": int(question.round_limit()),
        "rounds_used": int(question.rounds_used()),
        "budget_spent": int(question.budget_spent),
        "best_so_far": float(question.best_so_far),
    }


class IsolatedPolicy:
    """Keep a stateful policy in a secret-free, strong-sandbox child process."""

    def __init__(self, source: str, config: dict, *, timeout: float = 10,
                 hidden_paths=()):
        self.timeout = max(0.1, float(timeout))
        self.deadline = time.monotonic() + self.timeout
        self._temp = tempfile.TemporaryDirectory(prefix="dreamloop-policy-")
        self._root = Path(self._temp.name).resolve()
        self._process = None
        self._buffer = bytearray()
        try:
            repo_root = Path(__file__).resolve().parent.parent
            hidden = set(candidate_hidden_paths(self._root))
            hidden.add(str(repo_root))
            hidden.update(str(Path(path).resolve()) for path in hidden_paths if Path(path).exists())
            worker = self._root / "worker.py"
            shutil.copyfile(Path(__file__).with_name("policy_runtime_worker.py"), worker)
            argv = [sys.executable, "-I", str(worker)]
            self._process = spawn_command(
                argv, cwd=self._root, timeout=max(2.0, self.timeout), mem_mb=512,
                nproc=64, env={"PYTHONUNBUFFERED": "1"}, mask_home=True,
                require_strong=True, force_strong=True,
                hidden_paths=tuple(sorted(hidden)), interactive=True,
                stderr=subprocess.DEVNULL,
            )
            os.set_blocking(self._process.stdin.fileno(), False)
            self._send({"op": "init", "source": source, "config": dict(config or {})})
            reply = self._receive(time.monotonic() + self.timeout)
            if not reply.get("ready"):
                raise PolicyError(reply.get("error", "policy initialization failed"))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _wire(message):
        return (json.dumps(message, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")) + "\n").encode("utf-8")

    def _send(self, message):
        if self._process is None or self._process.poll() is not None:
            raise PolicyError("policy worker exited")
        payload = self._wire(message)
        try:
            fd = self._process.stdin.fileno()
            view = memoryview(payload)
            while view:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("policy episode timed out")
                _, writable, _ = select.select([], [fd], [], remaining)
                if not writable:
                    raise TimeoutError("policy worker input timeout")
                count = os.write(fd, view)
                view = view[count:]
        except (OSError, BrokenPipeError, TimeoutError) as exc:
            raise PolicyError(f"policy worker input failed: {exc}") from exc

    def _receive(self, deadline):
        if self._process is None:
            raise PolicyError("policy worker is closed")
        fd = self._process.stdout.fileno()
        deadline = min(deadline, self.deadline)
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PolicyError("policy decision timed out")
            readable, _, _ = select.select([fd], [], [], remaining)
            if not readable:
                raise PolicyError("policy decision timed out")
            chunk = os.read(fd, 65536)
            if not chunk:
                err = self._process.poll()
                raise PolicyError(f"policy worker closed output (exit={err})")
            self._buffer.extend(chunk)
            if len(self._buffer) > 128 * 1024 and b"\n" not in self._buffer:
                raise PolicyError("policy response exceeds size limit")
        end = self._buffer.index(b"\n")
        if end > 128 * 1024:
            raise PolicyError("policy response exceeds size limit")
        raw = bytes(self._buffer[:end])
        del self._buffer[:end + 1]
        try:
            response = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PolicyError("policy returned invalid response data") from exc
        if not isinstance(response, dict):
            raise PolicyError("policy returned invalid response type")
        return response

    def decide(self, payload: dict) -> list[str]:
        legal = payload.get("legal")
        if not isinstance(legal, list) or any(not isinstance(item, str) for item in legal):
            raise PolicyError("trusted scheduler supplied malformed legal actions")
        self._send({"op": "decide", "question": payload})
        response = self._receive(time.monotonic() + self.timeout)
        if not response.get("ok"):
            raise PolicyError(response.get("error", "policy solve failed"))
        actions = response.get("actions")
        if not isinstance(actions, list) or any(not isinstance(item, str) for item in actions):
            raise PolicyError("policy returned malformed actions")
        if len(actions) != len(set(actions)) or any(item not in legal for item in actions):
            raise PolicyError("policy returned duplicate or illegal actions")
        return actions

    def close(self):
        process, self._process = self._process, None
        try:
            if process is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
                # EOF lets dlbox reap normally and remove its temporary root.
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    kill_process_group(process)
                    process.wait(timeout=2)
                # dlbox's PID namespace destroys any remaining candidate forks.
                process.stdout.close()
                if process.stderr:
                    process.stderr.close()
        finally:
            self._temp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def score_tree(source: str, tree, *, workers: int, round_limit: int,
               beta1: float, beta2: float, beta_grid, timeout: float,
               policy_config=None, hidden_paths=()) -> tuple[float | None, list[dict]]:
    """Replay one revision using an isolated policy and trusted tree simulator."""
    from .question import Question

    entries = []
    for beta in beta_grid:
        config = dict(policy_config or {})
        config["beta"] = float(beta)
        q = Question(tree, mode="replay", workers=workers, round_limit=round_limit)
        try:
            with IsolatedPolicy(source, config, timeout=timeout,
                                hidden_paths=hidden_paths) as policy:
                while q.rounds_used() < q.round_limit():
                    actions = policy.decide(decision_payload(q))
                    if not actions:
                        break
                    q.probe_batch(actions)
                if q.rounds_used() >= q.round_limit():
                    # Resume solve after the final reveal: post-probe crashes and
                    # infinite loops must not be silently accepted at the cap.
                    if policy.decide(decision_payload(q)):
                        raise PolicyError("policy proposed actions after the round cap")
            value, parts = q.equation1(beta1, beta2)
            if parts["N"] == 0 or parts["k"] == 0:
                raise PolicyError("zero revelation: candidate is disqualified")
            ceiling = max((node.score for node in tree.nodes.values()
                           if getattr(node, "evaluated", True) and node.parent_id), default=0.0)
            entries.append({"beta": float(beta), "world": tree.tree_id,
                            "V": round(value, 6), "N": parts["N"],
                            "k": parts["k"], "effective_k": parts.get("effective_k", parts["k"]),
                            "best": round(parts["best"], 6), "ceiling": round(ceiling, 6),
                            "trail": q.trail})
        except (PolicyError, IsolationError, OSError, ValueError, TypeError) as exc:
            entries.append({"beta": float(beta), "world": tree.tree_id,
                            "V": None, "N": q.budget_spent,
                            "k": q.rounds_used(), "best": q.best_so_far,
                            "ceiling": 0.0, "trail": q.trail,
                            "error": f"{type(exc).__name__}: {exc}"})
    if not entries or any(entry["V"] is None for entry in entries):
        return None, entries
    values = [float(entry["V"]) for entry in entries]
    return sum(values) / len(values), entries


def atomic_policy_write(path: str | os.PathLike[str], source: str) -> None:
    """Durably deploy a selected, already replay-scored policy."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(target.name + f".{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)
