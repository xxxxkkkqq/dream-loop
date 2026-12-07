"""Dream-RSI Stage 1 — online exploration.

Loads the current exploration policy from data/policies/policy.py (first cycle
falls back to the built-in hand-written policy) and runs K1 decision rounds on
one task: each round the policy picks a batch of ≤W legal nodes, and every node
gets one real discovery-agent generate+evaluate call, growing one child. The
whole tree is appended to data/dreams/trees.jsonl. The paper's core invariant:
only the policy code is mutable — the model, verifiers, and the execution
interface are all frozen.
"""
import os, random, time

from .discovery import DiscoveryTree, history_lock, load_history, save_history
from .guard import run_with_timeout
from .llm import chat, extract_fence
from .policy_loader import instantiate, load_policy_source
from .prompts import EXPLORER_CODE, EXPLORER_LEAN, PAPER_EXPLORER_SYSTEM
from .question import Question
from .tasks import humaneval as _humaneval, minif2f as _minif2f
from .tasks import paper as _paper
from .verifiers import lean_check
from .verifiers.paper import (autocorr_verify, kernels_verify, lasso_verify,
                              packing_verify, sumdiff_verify)
from .verifiers.python_exec_graded import run_graded

SOURCES = {"humaneval": _humaneval.load, "lean": _minif2f.load,
           "lasso": _paper.lasso.load, "packing": _paper.packing.load,
           "sumdiff": _paper.sumdiff.load, "autocorr": _paper.autocorr.load,
           "kernels": _paper.kernels.load}
SYSTEM = {"code": EXPLORER_CODE, "lean": EXPLORER_LEAN,
          "lasso": PAPER_EXPLORER_SYSTEM, "packing": PAPER_EXPLORER_SYSTEM,
          "sumdiff": PAPER_EXPLORER_SYSTEM, "autocorr": PAPER_EXPLORER_SYSTEM,
          "kernels": PAPER_EXPLORER_SYSTEM}
# Paper task domains: domain -> continuous-scoring verifier (same contract as
# run_graded: (score, verdict, log))
PAPER_VERIFIERS = {"lasso": lasso_verify.run, "packing": packing_verify.run,
                   "sumdiff": sumdiff_verify.run, "autocorr": autocorr_verify.run,
                   "kernels": kernels_verify.run}


def _render_snapshot(task, parent):
    """The child node's workspace: task statement + parent attempt and its
    diagnostics (paper: preserves inherited history). Paper-domain artifacts are
    Python, so their fence stays python (code/lean behavior unchanged)."""
    lines = [task.prompt]
    if parent.parent_id is not None:
        fence = "" if task.domain == "code" else ("lean" if task.domain == "lean" else "python")
        state = "pass" if parent.valid else f"fail({parent.fail_class})"
        lines.append(f"\n# Previous attempt (score={parent.score:.3f}, {state})\n```{fence}\n{parent.artifact}\n```")
        if parent.diagnostics:
            lines.append(f"# Verifier diagnostics (truncated)\n{parent.diagnostics[:1200]}")
        lines.append("\nBased on this attempt, produce a new complete answer: fix it if fixable; "
                     "if not, switch to a different route.")
    return "\n".join(lines)


def _mock_candidate(task, parent):
    """Pipeline self-check: for code tasks the first hop returns a passing complete
    solution, and later improvement steps inherit the parent artifact verbatim
    (score stops rising, but the chain stays alive); without a canonical solution,
    and for lean tasks, always a placeholder destined to fail. Paper domains use
    the task's own runnable weak baseline (meta.mock_artifact: packing's grid
    circles, lasso's slow ISTA solver, kernels' direct ModelNew inheritance);
    improvement steps likewise inherit the parent artifact."""
    if task.domain == "code":
        canon = task.meta.get("canonical_solution")
        if parent.parent_id is None and canon:
            return task.prompt.rstrip() + "\n" + canon
        if parent.valid and parent.artifact:
            return parent.artifact
        entry = task.meta.get("entry_point", "f")
        return f"def {entry}(*args, **kwargs):\n    raise NotImplementedError\n"
    if task.domain in PAPER_VERIFIERS:
        mock = task.meta.get("mock_artifact", "")
        if parent.parent_id is None or not (parent.valid and parent.artifact):
            return mock
        return parent.artifact
    return "sorry"


def _make_executor(cfg, task, temperature):
    """Return a fixed-grid cell executor: one selected cell costs one agent call."""
    def exec_node(parent, target=None):
        snapshot = _render_snapshot(task, parent)
        artifact = ""
        try:
            if os.environ.get("DREAMLOOP_MOCK") == "1":
                artifact = _mock_candidate(task, parent)
            else:
                raw = chat(cfg, SYSTEM[task.domain], snapshot, temperature)
                artifact = extract_fence(raw)
            if task.domain == "code":
                score, verdict, log = run_graded(artifact, task)
            elif task.domain in PAPER_VERIFIERS:
                score, verdict, log = PAPER_VERIFIERS[task.domain](artifact, task, cfg)
            else:
                verdict, log = lean_check.run(artifact, task, cfg)
                score = 1.0 if verdict == "pass" else 0.0
        except Exception as e:
            return dict(snapshot=snapshot, artifact=artifact,
                        diagnostics=f"generation/verification failed: {e}",
                        score=0.0, valid=False, fail_class="harness", agent_calls=1)
        return dict(snapshot=snapshot, artifact=artifact, diagnostics=(log or "")[:2000],
                    score=score, valid=(verdict == "pass"), fail_class=_fail_class(verdict, log),
                    agent_calls=1)
    return exec_node


def _fail_class(verdict, log):
    if verdict == "pass":
        return ""
    log = log or ""
    if "timeout" in log:
        return "timeout"
    if "infeasible" in log:          # constraint violations in packing/sumdiff/autocorr
        return "infeasible"
    if "sorry" in log or "admit" in log:
        return "banned"
    if "assert" in log:
        return "assert"
    if "SyntaxError" in log or "IndentationError" in log:
        return "compile"
    if "Error" in log or "error" in log:
        return "runtime"
    return "wrong" if verdict == "fail" else "runtime"


def explore(cfg, source="humaneval", task_id=None, rounds=None, workers=None):
    d = cfg.get("dream", {})
    W = int(workers or d.get("workers", 4))
    K1 = int(rounds or d.get("rounds", 8))
    temperature = float(d.get("temperature", 0.9))
    history_path = cfg["paths"]["dream_history"]

    tasks = SOURCES[source](cfg["paths"]["task_cache"])
    if not tasks:
        raise SystemExit(f"no tasks for source {source}")
    task = next((t for t in tasks if t.id == task_id), None)
    if task is None:
        task = random.choice(tasks)  # same as wake: unseeded; how tasks are drawn is part of exploration

    with history_lock(history_path):  # exclusive lock around read-modify-write, so concurrent explores don't drop trees
        history = load_history(history_path)
        baseline = max((t.best_score() for t in history if t.task_id == task.id), default=0.0)

        tree = DiscoveryTree.new(
            tree_id=f"t{len(history) + 1:03d}-{task.id.replace('/', '_')}-{int(time.time()) % 100000}",
            task=task, baseline_score=baseline)
        # Official DREAM-RSI scaffolds a fixed B x (R + 1) grid before policy
        # execution. This makes online and replay action spaces identical.
        branches = int(d.get("branches", W))
        refine = int(d.get("refine", max(0, K1 - 1)))
        tree.scaffold_grid(branches, refine)
        q = Question(tree, mode="online", executor=_make_executor(cfg, task, temperature),
                     workers=W, round_limit=K1)

        src = load_policy_source(cfg["paths"]["policy_file"])
        policy = instantiate(src, cfg["paths"]["policy_file"], d.get("policy_config", {}))
        err = None
        try:
            # the policy is LLM-rewritten code: soft timeout against infinite loops (explore_timeout, seconds)
            run_with_timeout(policy.solve, float(d.get("explore_timeout", 600)), q.view)
        except Exception as e:  # keep whatever the tree grew even if the policy crashes
            err = f"{type(e).__name__}: {e}"

        save_history(history + [tree], history_path)

    reveals = ",".join(str(len(s["revealed"])) for s in q.trail)
    print("== Dream-RSI Stage 1 online exploration ==")
    print(f"task: {task.id} ({task.domain})  baseline={baseline:.3f}")
    print(f"policy: {cfg['paths']['policy_file']} (falls back to the built-in hand-written policy for the first cycle)")
    print(f"rounds used {q.rounds_used()}/{K1}  nodes={len(tree.nodes) - 1}  "
          f"discovery-agent calls={tree.agent_calls}")
    print(f"per-round reveals: {reveals or '-'}")
    print(f"best score {tree.best_score():.3f}")
    if err:
        print(f"policy error: {err}")
    print(f"tree -> {history_path} (history size {len(history) + 1})")
    return tree
