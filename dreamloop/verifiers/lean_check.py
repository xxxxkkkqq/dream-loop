"""Verify proofs with the Lean 4 compiler. Soundness is guaranteed by the kernel;
our job is only to drive the compilation.

With a lake + mathlib project it goes through `lake env lean` (supports import
Mathlib); otherwise it calls `lean` directly, which only handles core-library
tasks (the 8 built-in self-check tasks exist for exactly that).
Verdict contract: rc==0 and no sorry warning = pass (the kernel decides; we no
longer judge pass by the "error" substring — that would miskill true passes whose
output happens to contain the word error).
"""
import os, re, subprocess, tempfile

FENCE = re.compile(r"```(?:lean|lean4)?\s*\n(.*?)```", re.S)
BAD = re.compile(r"\b(sorry|admit|native_decide)\b")


def extract_proof(text: str) -> str:
    body = max(FENCE.findall(text or ""), key=len).strip() if FENCE.search(text or "") \
        else (text or "").strip()
    # tolerance: the model wrote out the whole theorem -> as long as the body starts
    # with a theorem header, strip up to the first `:= by`
    # (a one-line `theorem t : P := by exact h` still yields `exact h`)
    if re.match(r"^\s*(theorem|lemma|example)\b", body):
        parts = re.split(r":=\s*by\b", body, maxsplit=1)
        if len(parts) == 2:
            body = parts[1].strip()
    return body


def run(proof_text: str, task, cfg: dict, timeout: int | None = None):
    """Returns (verdict, log). verdict ∈ {pass, fail, error}"""
    timeout = timeout or int(cfg.get("lean", {}).get("timeout", 120))
    statement = task.meta["statement"].rstrip()
    if not statement.endswith(":= by"):
        return "error", "statement does not end with ':= by'"

    proof = extract_proof(proof_text)
    if not proof:
        return "error", "empty proof"
    if BAD.search(proof):
        return "fail", "proof contains sorry/admit/native_decide"

    source = statement + "\n  " + "\n  ".join(proof.splitlines()) + "\n"

    project_dir = cfg.get("lean", {}).get("project_dir") or ""
    if project_dir and os.path.isdir(project_dir):
        cmd = ["lake", "env", "lean"]
        cwd = project_dir
    else:
        cmd = ["lean"]
        cwd = None

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "Task.lean")
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        try:
            p = subprocess.run(cmd + [path], capture_output=True, text=True,
                               timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired:
            return "fail", f"lean timeout after {timeout}s"
        except FileNotFoundError:
            return "error", ("lean not found. Run setup/lean_setup.sh first to install elan, "
                             "or point config.yaml's lean.project_dir at a mathlib project")

    out = (p.stderr or "") + (p.stdout or "")
    if p.returncode == 0 and "sorry" not in out:
        return "pass", "lean kernel accepted the proof"
    tail = "\n".join(l for l in out.strip().splitlines() if l)[:2000]
    # rc!=0 with no "error" in the output is the true anomaly case; everything else is a compile failure
    return ("fail", tail) if ("error" in out or p.returncode != 0) else ("error", tail)
