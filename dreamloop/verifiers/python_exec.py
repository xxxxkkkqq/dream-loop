"""Binary Python verification with trusted tests outside the candidate sandbox."""


def run(code: str, task, timeout: int = 15):
    from ._python_rpc import run_checks
    _, verdict, log = run_checks(code, task, timeout=timeout, graded=False)
    return verdict, log
