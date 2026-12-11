import json, os

from .base import Task, save_cache
from ..verifiers.lean_check import manifest_for

# Lean 4 statement set. v0 ships 8 theorems that depend only on the Lean core
# library (verifiable once elan is installed, no mathlib needed), enough to get
# the whole dreaming pipeline working end to end.
# To plug in miniF2F / mathlib corpora later, drop the expanded statements.jsonl
# at data/tasks/lean_extra.jsonl, one {"id": ..., "statement": ...} per line,
# where statement is a complete theorem header ending in `:= by` (the model fills
# in the proof).

BUILTIN = [
    ("lean/core/001", "theorem t001 : 2 + 2 = 4 := by"),
    ("lean/core/002", "theorem t002 (n : Nat) : n + 0 = n := by"),
    ("lean/core/003", "theorem t003 (a b : Nat) : a + b = b + a := by"),
    ("lean/core/004", "theorem t004 (a b c : Nat) : a + b + c = a + c + b := by"),
    ("lean/core/005", "theorem t005 (n : Nat) : n * 1 = n := by"),
    ("lean/core/006", "theorem t006 (a b : Nat) : a * b = b * a := by"),
    ("lean/core/007", "theorem t007 (n : Nat) : n * 0 = 0 := by"),
    ("lean/core/008", "theorem t008 (a b : Nat) (h : a ≤ b) : a ≤ a + b := by"),
]


def _builtin_tasks():
    tasks = []
    for tid, stmt in BUILTIN:
        tasks.append(Task(
            id=tid,
            domain="lean",
            prompt=(f"Prove the following Lean 4 theorem. Output only the proof body after `:= by`, "
                    f"inside one ```lean code block; do not use sorry and do not modify the theorem statement.\n\n```lean\n{stmt}\n```"),
            meta={"statement": stmt, "manifest": manifest_for(stmt)},

        ))
    return tasks


def _load_extra(cache_dir):
    extra = os.path.join(cache_dir, "lean_extra.jsonl")
    if not os.path.exists(extra):
        return []
    tasks = []
    with open(extra, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            stmt = d["statement"].rstrip()
            if not stmt.rstrip().endswith(":= by"):
                stmt = stmt.rstrip() + " := by"
            tasks.append(Task(id=d["id"], domain="lean",
                              prompt=f"Prove the following Lean 4 theorem. Output only the proof body after `:= by`, "
                                     f"inside one ```lean code block; do not use sorry.\n\n```lean\n{stmt}\n```",
                              meta={"statement": stmt, "manifest": manifest_for(stmt)}))
    return tasks


def load(cache_dir):
    # This corpus is local and cheap to load. Rebuild from its canonical source,
    # not a stale generated cache (which may contain obsolete manifest hashes or
    # changed built-in theorem signatures).
    tasks = _builtin_tasks() + _load_extra(cache_dir)
    if tasks:
        save_cache(tasks, cache_dir, "lean")
    return tasks
