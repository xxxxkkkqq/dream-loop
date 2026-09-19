"""In-process soft timeout gate for policy revisions (LLM-rewritten code).

In the paper, replay always has zero execution cost, but the policy itself is
code and may loop forever. This wraps a call in a SIGALRM soft timeout (Unix
only); on timeout the revision is treated as failed on that world. This is not
a sandbox: run untrusted code inside a container (same caveat as
verifiers/python_exec.py).
"""
import signal


def run_with_timeout(fn, seconds, *args, **kwargs):
    if seconds and seconds > 0 and hasattr(signal, "SIGALRM"):
        def _handler(signum, frame):
            raise TimeoutError(f"exceeded {seconds}s soft timeout")

        try:
            old = signal.signal(signal.SIGALRM, _handler)
        except ValueError:  # not the main thread: SIGALRM unavailable, degrade to no timeout
            return fn(*args, **kwargs)
        signal.alarm(max(1, int(seconds)))  # sub-second configs still get >=1s; alarm(0) disarms
        try:
            return fn(*args, **kwargs)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
    return fn(*args, **kwargs)
