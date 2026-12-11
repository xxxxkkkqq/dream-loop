"""Continuous score with trusted assertions outside the candidate process.

The parent retains tests and pass accounting; the sandbox receives only candidate
source and a generic, data-only RPC worker. Printing a success marker or exiting
zero cannot make an incorrect function pass. Arguments/results must be built-in
JSON-compatible data (plus tuple/set/bytes); arbitrary objects are not unpickled.
"""
from ._python_rpc import run_checks


def run_graded(code, task, timeout: int = 15):
    return run_checks(code, task, timeout=timeout, graded=True)
