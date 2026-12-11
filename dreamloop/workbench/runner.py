"""Trusted CLI worker for pinned Workbench inputs; never loads tasks from cache.

The host worker can call the configured API. Only candidate execution and policy
replay enter dlbox, with no credentials, fixtures, database or other run mounts.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal

from ..discovery import DiscoveryTree
from ..policy_runtime import IsolatedPolicy, decision_payload, score_tree
from ..llm import extract_fence, extract_python
from ..policy_loader import BUILTIN_POLICY
from ..question import Question
from ..tasks.base import Task
from .evaluation import WorkbenchEvaluator, require_runtime
from .harness import resolve
from .prompts import digest, public_context


_STOP = False


def atomic_json(path, value):
    from ..policy_runtime import atomic_policy_write
    atomic_policy_write(path, json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _stop(*_):
    global _STOP
    _STOP = True


def load_job(path, expected_hash):
    raw = Path(path).read_text(encoding="utf-8")
    if digest(raw) != expected_hash:
        raise ValueError("runner_input_hash_mismatch")
    job = json.loads(raw)
    manifest = job["manifest"]
    engine = job["engine_task"]
    for text, ref in ((engine["prompt"], manifest["problem_blob"]),
                      (job["baseline"], manifest["baseline_blob"]),
                      (json.dumps(engine, ensure_ascii=False, sort_keys=True, allow_nan=False), job["engine_task_ref"]),
                      (json.dumps(manifest, ensure_ascii=False, sort_keys=True), job["manifest_ref"])):
        if digest(text) != ref:
            raise ValueError("runner_manifest_binding_mismatch")
    if digest(engine["meta"].get("statement", engine["prompt"])) != manifest["statement_hash"]:
        raise ValueError("runner_statement_hash_mismatch")
    descriptor = json.loads(job["evaluator_content"])
    if (digest(job["evaluator_content"]) != manifest["evaluator_blob"]
            or descriptor["engine_task_blob"] != job["engine_task_ref"]):
        raise ValueError("runner_evaluator_hash_mismatch")
    return job


def score_policy(source, tree, cfg, workers, rounds):
    """Keep replay truth outside the untrusted policy's address space."""
    value, rows = score_tree(source, tree, workers=workers, round_limit=rounds,
                             beta1=.01, beta2=.05, beta_grid=[0, .5, 1], timeout=5,
                             hidden_paths=cfg.get("workbench", {}).get("hidden_paths", ()))
    if any(row.get("N", 0) == 0 or row.get("k", 0) == 0 for row in rows):
        return None
    return value


def execute(job, checkpoint_path, result_path):
    require_runtime()
    cfg = job["config"]
    selection = job["harness"]
    adapter = resolve(cfg, selection["id"], selection["model"], selection["effort"])
    task = Task(**job["engine_task"])
    pinned = job.get("policy")
    incumbent = pinned["source"] if pinned else Path(BUILTIN_POLICY).read_text(encoding="utf-8")
    policy_input_ref = digest(incumbent)
    if pinned and pinned["ref"] != policy_input_ref:
        raise ValueError("pinned_policy_hash_mismatch")
    evaluator = WorkbenchEvaluator(cfg)
    checkpoint_path = Path(checkpoint_path)
    if checkpoint_path.exists():
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        if checkpoint["input_hash"] != job["input_hash"]:
            raise ValueError("checkpoint_input_mismatch")
        tree = DiscoveryTree.from_dict(checkpoint["tree"])
        phase = checkpoint["phase"]
    else:
        tree = DiscoveryTree.new(job["run_id"], task, baseline_score=job["manifest"]["sanity"]["baseline"]["score"])
        tree.scaffold_grid(job["workers"], max(0, job["rounds"] - 1))
        phase = "explore"
    library_matches = job.get("library_matches") or []
    # C receives public fields + prior candidate + metadata-only Top-K library matches. No baseline evaluator logs or full library bodies.
    def executor(parent, target=None):
        public = json.loads(public_context(task))
        if library_matches:
            public["library_matches"] = library_matches
        if adapter.id != "mock":
            public.update(previous_candidate=parent.artifact,
                          previous_result={"score": parent.score, "passed": parent.valid})
        snapshot = json.dumps(public, ensure_ascii=False, sort_keys=True)
        artifact = extract_fence(adapter.complete("C", snapshot))
        result = evaluator.evaluate(artifact, task)
        return {"snapshot": snapshot, "artifact": artifact, "diagnostics": result.diagnostics,
                "score": result.score, "valid": result.verdict == "pass", "fail_class": "" if result.verdict == "pass" else result.verdict,
                "agent_calls": 1}

    trail = checkpoint.get("trail", []) if checkpoint_path.exists() else []

    def save(phase):
        atomic_json(checkpoint_path, {"input_hash": job["input_hash"], "phase": phase,
                                     "tree": tree.to_dict(), "trail": trail})

    if phase == "explore":
        q = Question(tree, mode="online", executor=executor, workers=job["workers"], round_limit=job["rounds"])
        # Re-run only saved observations through the policy to recover local state.
        # No model/evaluator calls are repeated for previously completed waves.
        with IsolatedPolicy(incumbent, {}, timeout=float(cfg.get("dream", {}).get("explore_timeout", 600)),
                            hidden_paths=cfg.get("workbench", {}).get("hidden_paths", ())) as policy:
            for saved in trail:
                actions = policy.decide(decision_payload(q))
                ordered = sorted(actions[:job["workers"]],
                                 key=lambda cell: (tree.nodes[cell].branch, tree.nodes[cell].attempt))
                if ordered != saved["batch"]:
                    raise ValueError("checkpoint_policy_decisions_changed")
                q.revealed.update(row["branch"] for row in saved["revealed"])
                q.rounds += 1
                q.effective_sequential_rounds += 1
            while q.rounds_used() < job["rounds"]:
                if _STOP:
                    save("explore")
                    return 75
                cells = policy.decide(decision_payload(q))
                if not cells:
                    break
                q.probe_batch(cells)
                trail.append(q.trail[-1])
                save("explore")
                print(json.dumps({"event": "explore.round", "round": q.rounds_used()}), flush=True)
            if q.rounds_used() >= job["rounds"] and policy.decide(decision_payload(q)):
                raise ValueError("policy proposed actions after the round cap")
        phase = "dream"
        save(phase)
    if _STOP:
        save(phase)
        return 75
    # Replay and policy revision remain real but isolated; no hidden fixtures in trees.
    v0 = score_policy(incumbent, tree, cfg, job["workers"], job["rounds"])
    if v0 is None:
        raise RuntimeError("dream_replay_failed")
    context = json.dumps({"incumbent": incumbent, "replay_score": v0,
                          "observations": [{"score": n.score, "valid": n.valid, "attempt": n.attempt,
                                            "branch": n.branch} for n in tree.nodes.values() if n.evaluated]}, sort_keys=True)
    revised = extract_python(adapter.complete("D", context))
    v1 = score_policy(revised, tree, cfg, job["workers"], job["rounds"]) if revised else None
    selected = revised if v1 is not None and v1 > v0 else incumbent
    save("done")
    atomic_json(result_path, {"input_hash": job["input_hash"], "tree": tree.to_dict(),
                             "policy": selected, "policy_input_ref": policy_input_ref, "dream": {"incumbent_score": v0, "revision_score": v1,
                                                            "selected": "revision" if selected != incumbent else "incumbent"},
                             "prompt_provenance": adapter.calls})
    print(json.dumps({"event": "dream.completed", "incumbent_score": v0, "revision_score": v1}), flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser("dreamloop-workbench-runner")
    parser.add_argument("--job", required=True)
    parser.add_argument("--job-hash", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    job = load_job(args.job, args.job_hash)
    return execute(job, args.checkpoint, args.result)


if __name__ == "__main__":
    raise SystemExit(main())
