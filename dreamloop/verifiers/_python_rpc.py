"""Trusted tests call an untrusted Python function over a data-only pipe.

Only candidate.py and the generic RPC worker enter the sandbox. Hidden tests,
expected values and the pass counter stay in the trusted parent. Candidate
stdout, exit codes and self-reported success markers never decide a score.
This adapter is for trusted HumanEval-style tests, not arbitrary evaluator code.
"""
from __future__ import annotations

import ast
import inspect
import json
import math
import os
from pathlib import Path
import select
import subprocess
import tempfile
import time
import uuid

from ..isolation import IsolationError, candidate_hidden_paths, kill_process_group, spawn_command

MAX_MESSAGE = 1024 * 1024
_WORKER_SOURCE: str | None = None
_RPC_EXCEPTIONS = {
    "AssertionError": AssertionError, "AttributeError": AttributeError,
    "EOFError": EOFError, "ImportError": ImportError,
    "IndexError": IndexError, "KeyError": KeyError,
    "MemoryError": MemoryError, "NameError": NameError,
    "NotImplementedError": NotImplementedError,
    "OverflowError": OverflowError, "RecursionError": RecursionError,
    "RuntimeError": RuntimeError, "StopIteration": StopIteration,
    "SyntaxError": SyntaxError, "SystemError": SystemError,
    "TypeError": TypeError, "UnboundLocalError": UnboundLocalError,
    "ValueError": ValueError, "ZeroDivisionError": ZeroDivisionError,
    "TimeoutError": TimeoutError, "OSError": OSError,
    "FileNotFoundError": FileNotFoundError, "PermissionError": PermissionError,
    "UnicodeError": UnicodeError, "UnicodeDecodeError": UnicodeDecodeError,
}


def _worker_source() -> str:
    global _WORKER_SOURCE
    if _WORKER_SOURCE is None:
        codec = inspect.getsource(_encode) + "\n" + inspect.getsource(_decode)
        _WORKER_SOURCE = WORKER.format(codec=codec, max_message=MAX_MESSAGE)
    return _WORKER_SOURCE


def _encode(value, memo=None):
    if value is None or type(value) in (bool, int, str):
        return ["value", value]
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite candidate data")
        return ["value", value]
    if type(value) is bytes:
        return ["bytes", value.hex()]
    if type(value) not in (list, tuple, set, frozenset, dict):
        raise TypeError("RPC supports built-in data types only")
    memo = {} if memo is None else memo
    identity = id(value)
    if identity in memo:
        return ["ref", memo[identity]]
    reference = len(memo)
    memo[identity] = reference
    if type(value) is dict:
        payload = [[_encode(key, memo), _encode(item, memo)] for key, item in value.items()]
        return ["object", reference, "dict", payload]
    return ["object", reference, type(value).__name__, [_encode(item, memo) for item in value]]


def _decode(value, memo=None):
    memo = {} if memo is None else memo
    if not isinstance(value, list) or not value:
        raise ValueError("invalid candidate data")
    tag = value[0]
    if tag == "value" and len(value) == 2:
        payload = value[1]
        if payload is None or type(payload) in (bool, int, float, str):
            if type(payload) is float and not math.isfinite(payload):
                raise ValueError("non-finite candidate data")
            return payload
    if tag == "bytes" and len(value) == 2 and isinstance(value[1], str):
        return bytes.fromhex(value[1])
    if tag == "ref" and len(value) == 2 and isinstance(value[1], int):
        if value[1] not in memo:
            raise ValueError("invalid or cyclic immutable candidate data")
        return memo[value[1]]
    if tag == "object" and len(value) == 4:
        _, reference, kind, payload = value
        if not isinstance(reference, int) or reference in memo or not isinstance(payload, list):
            raise ValueError("invalid candidate object reference")
        if kind == "list":
            result = []
            memo[reference] = result
            result.extend(_decode(item, memo) for item in payload)
            return result
        if kind == "dict":
            result = {}
            memo[reference] = result
            for pair in payload:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError("invalid candidate mapping")
                result[_decode(pair[0], memo)] = _decode(pair[1], memo)
            return result
        if kind == "set":
            result = set()
            memo[reference] = result
            for item in payload:
                result.add(_decode(item, memo))
            return result
        if kind == "tuple":
            result = tuple(_decode(item, memo) for item in payload)
            memo[reference] = result
            return result
        if kind == "frozenset":
            result = frozenset(_decode(item, memo) for item in payload)
            memo[reference] = result
            return result
    raise ValueError("invalid candidate data type")


WORKER = '''import json, math, os, signal, sys, traceback
{codec}
_output = os.fdopen(os.dup(1), 'w', buffering=1)
_null = open(os.devnull, 'w')
os.dup2(_null.fileno(), 1)
os.dup2(_null.fileno(), 2)
_send_json = json.dumps
_read_json = json.loads
_pack = _encode
_unpack = _decode
_signal = signal.signal
_alarm = signal.alarm

def _send(value):
    _output.write(_send_json(value, allow_nan=False) + '\\n')
    _output.flush()

def _timeout(*args):
    raise TimeoutError('candidate call timeout')

try:
    _namespace = {{'__name__': '__candidate__'}}
    with open('candidate.py', encoding='utf-8') as _file:
        exec(compile(_file.read(), 'candidate.py', 'exec'), _namespace)
    _send({{'ready': True}})
except BaseException as _error:
    _send({{'ready': False, 'error': type(_error).__name__ + ': ' + str(_error)[:1000]}})
    raise SystemExit(1)

for _line in sys.stdin:
    _args, _kwargs, _request = (), {{}}, {{}}
    try:
        if len(_line) > {max_message}:
            raise ValueError('candidate request too large')
        _request = _read_json(_line)
        _memo = {{}}
        _args = _unpack(_request['args'], _memo)
        _kwargs = _unpack(_request['kwargs'], _memo)
        _signal(signal.SIGALRM, _timeout)
        _alarm(_request['timeout'])
        try:
            _value = _namespace[_request['entry']](*_args, **_kwargs)
        finally:
            _alarm(0)
        _memo = {{}}
        _send({{'id': _request['id'], 'value': _pack(_value, _memo),
               'args': _pack(_args, _memo), 'kwargs': _pack(_kwargs, _memo)}})
    except BaseException as _error:
        _alarm(0)
        _memo = {{}}
        try:
            _message = str(_error)[:1000]
        except BaseException:
            _message = type(_error).__name__
        _send({{'id': _request.get('id'), 'error': _message,
               'error_type': type(_error).__name__, 'args': _pack(_args, _memo),
               'kwargs': _pack(_kwargs, _memo)}})
'''


class CandidateFailure(Exception):
    pass


class CandidateRPC:
    def __init__(self, root, program, entry, timeout, calls):
        self.entry, self.timeout = entry, max(1, int(timeout))
        self.call_timeout = max(1, int(timeout) // max(1, calls))
        self.deadline = time.monotonic() + timeout + 5
        self.buffer = b""
        root = Path(root)
        self.root = root
        (root / "candidate.py").write_text(program, encoding="utf-8")
        (root / "worker.py").write_text(_worker_source(), encoding="utf-8")
        self.worker = root / "worker.py"
        self.hidden_paths = candidate_hidden_paths(root)
        self.process = None
        self.tainted = False
        self._start()

    def _start(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("candidate budget exhausted")
        self.buffer = b""
        self.process = spawn_command(
            ["python3", "-I", str(self.worker)], cwd=self.root,
            timeout=max(1, self.deadline - time.monotonic()), mem_mb=1024,
            nproc=64, require_strong=True, force_strong=True,
            hidden_paths=self.hidden_paths, stderr=subprocess.DEVNULL,
            interactive=True,
        )
        os.set_blocking(self.process.stdout.fileno(), False)
        os.set_blocking(self.process.stdin.fileno(), False)
        try:
            ready = self.read(min(self.deadline, time.monotonic() + 3))
            if not ready.get("ready"):
                raise CandidateFailure(ready.get("error", "candidate initialization failed"))
        except BaseException:
            self.close()
            raise

    def read(self, deadline):
        fd = self.process.stdout.fileno()
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], max(0, remaining))[0]:
                raise TimeoutError("candidate call timeout")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise CandidateFailure(f"candidate process died rc={self.process.poll()}")
            self.buffer += chunk
            if len(self.buffer) > MAX_MESSAGE:
                raise CandidateFailure("candidate response exceeded message limit")
        line, self.buffer = self.buffer.split(b"\n", 1)
        try:
            value = json.loads(line)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise CandidateFailure("invalid candidate response") from exc
        if not isinstance(value, dict):
            raise CandidateFailure("invalid candidate response object")
        return value

    def __call__(self, *args, **kwargs):
        if self.process.poll() is not None:
            if self.tainted:
                raise CandidateFailure(f"candidate process died rc={self.process.returncode}")
            # PID-namespace init may exit on SIGALRM rather than delivering a
            # Python TimeoutError. Rebuild the isolated worker before the next
            # assertion so one expired call does not erase later score signal.
            if time.monotonic() >= self.deadline:
                raise TimeoutError("candidate budget exhausted")
            self._start()
        started = time.monotonic()
        deadline = min(self.deadline, started + self.call_timeout + 1)
        request_id = uuid.uuid4().hex
        memo = {}
        data = (json.dumps({"id": request_id, "entry": self.entry, "timeout": self.call_timeout,
                            "args": _encode(args, memo), "kwargs": _encode(kwargs, memo)}, allow_nan=False) + "\n").encode()
        if len(data) > MAX_MESSAGE:
            raise CandidateFailure("candidate request exceeded message limit")
        fd = self.process.stdin.fileno()
        try:
            while data:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], max(0, remaining))[1]:
                    raise TimeoutError("candidate request timeout")
                data = data[os.write(fd, data):]
            result = self.read(deadline)
            if result.get("id") != request_id:
                raise CandidateFailure("unexpected candidate response id")
            memo = {}
            value = _decode(result["value"], memo) if "value" in result else None
            returned_args = _decode(result.get("args", ["object", 0, "tuple", []]), memo)
            returned_kwargs = _decode(result.get("kwargs", ["object", 0, "dict", []]), memo)
            original_objects = {}
            seen = set()
            for original, updated in zip(args, returned_args):
                self._associate_and_update(original, updated, original_objects, seen)
            for key, original in kwargs.items():
                if key in returned_kwargs:
                    self._associate_and_update(original, returned_kwargs[key], original_objects, seen)
            if "error" in result:
                exception = _RPC_EXCEPTIONS.get(result.get("error_type"), CandidateFailure)
                raise exception(str(result["error"])[:1000])
            if type(value) in (list, tuple, dict, set, frozenset) and id(value) in original_objects:
                value = original_objects[id(value)]
            return value
        except (BrokenPipeError, OSError, CandidateFailure) as exc:
            elapsed = time.monotonic() - started
            self.close()
            if elapsed >= self.call_timeout - 0.2:
                raise TimeoutError(f"candidate call timeout (>{self.call_timeout}s)") from exc
            self.tainted = True
            raise CandidateFailure("candidate process died") from exc
        except TimeoutError:
            self.close()
            raise

    @staticmethod
    def _associate_and_update(original, updated, mapping, seen):
        kind = type(original)
        if kind not in (list, tuple, dict, set, frozenset) or type(updated) is not kind:
            return
        mapping[id(updated)] = original
        if id(original) in seen:
            return
        seen.add(id(original))
        if kind is list:
            for left, right in zip(original, updated):
                CandidateRPC._associate_and_update(left, right, mapping, seen)
            original[:] = updated
        elif kind is dict:
            for key, value in original.items():
                if key in updated:
                    CandidateRPC._associate_and_update(value, updated[key], mapping, seen)
            original.clear()
            original.update(updated)
        elif kind is set:
            original.clear()
            original.update(updated)
        elif kind is tuple:
            for left, right in zip(original, updated):
                CandidateRPC._associate_and_update(left, right, mapping, seen)

    def close(self):
        if self.process.poll() is None:
            kill_process_group(self.process)
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_process_group(self.process); self.process.wait(timeout=5)
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe:
                pipe.close()


class RecordAsserts(ast.NodeTransformer):
    def __init__(self):
        self.count = 0

    def visit_Assert(self, node):
        index = self.count
        self.count += 1
        template = ast.parse(
            f"try:\n    assert True\nexcept BaseException as _assert_error:\n"
            f"    _record({index}, _assert_error)\nelse:\n    _record({index}, None)\n"
        ).body[0]
        template.body = [node]
        return ast.copy_location(template, node)


def run_checks(code, task, timeout=15, graded=True):
    """Execute trusted assertions in the parent; only function data crosses IPC."""
    entry, test_source = task.meta.get("entry_point"), task.meta.get("test", "")
    if not entry:
        return 0.0, "error", "task has no entry_point"
    if not test_source:
        return 0.0, "error", "task has no trusted tests"
    try:
        tree = ast.parse(test_source)
    except SyntaxError as exc:
        return 0.0, "error", f"invalid trusted tests: {exc}"
    transformer = RecordAsserts()
    if graded:
        tree = transformer.visit(tree)
        ast.fix_missing_locations(tree)
    count = transformer.count
    program = code
    try:
        names = {node.name for node in ast.parse(code).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    except SyntaxError:
        names = set()
    if entry not in names:
        program = task.prompt.rstrip() + "\n" + code
    passed, failed, executed, failures = set(), set(), set(), []

    def record(index, error):
        executed.add(index)
        if error is None and index not in failed:
            passed.add(index)
        elif error is not None:
            failed.add(index)
            passed.discard(index)
            failures.append(f"assert {index}: {type(error).__name__}: {str(error)[:1000]}")

    try:
        with tempfile.TemporaryDirectory(prefix="dreamloop-python-rpc-") as root:
            rpc = CandidateRPC(root, program, entry, timeout, max(1, count))
            try:
                namespace = {"__name__": "__trusted_tests__", "_record": record, "candidate": rpc}
                if entry:
                    namespace[entry] = rpc
                try:
                    exec(compile(tree, "<trusted-tests>", "exec"), namespace)
                    if entry and callable(namespace.get("check")):
                        namespace["check"](rpc)
                except BaseException as exc:
                    failures.append(f"{type(exc).__name__}: {str(exc)[:1000]}")
                if graded and count:
                    # Count reached assertion sites; unused helpers and untaken
                    # branches cannot dilute a correct candidate's score. One
                    # failed iteration permanently fails its assertion site.
                    score = len(passed) / max(1, len(executed))
                    complete = bool(executed) and not failed and not failures
                    if failures and score == 1.0:
                        score = len(passed) / (len(executed) + 1)
                else:
                    complete = not failures
                    score = float(complete)
                return score, "pass" if complete else "fail", "all asserts passed" if complete else "\n".join(failures[:3]) or "trusted assertions were not reached"
            finally:
                rpc.close()
    except IsolationError as exc:
        return 0.0, "error", str(exc)
    except (CandidateFailure, TimeoutError, ValueError, OSError) as exc:
        return 0.0, "fail", f"{type(exc).__name__}: {exc}"
