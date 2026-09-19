"""Acceptance gate: a candidate adapter must pass the frozen probe set before promotion.

Usage: first start two services with vLLM (or one service with --adapter),
  baseline: vllm serve Qwen/Qwen3-1.7B --port 8000
  candidate: vllm serve Qwen/Qwen3-1.7B --adapter data/adapters/<run> --port 8001
then gate-eval compares them automatically; results are appended to
data/adapters/gate_log.jsonl, and with --candidate-meta the status is written
back into the candidate's meta.json (promoted/rejected).
The probe set is frozen against the training distribution (wake skips probe
tasks); under mock mode the gate refuses to run.
"""
import json, os, time

import requests


def _probe_tasks(cfg):
    path = cfg["gate"]["probes_file"]
    if not os.path.exists(path):
        raise SystemExit("probe set missing; run first: python -m dreamloop init-probes")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def evaluate_endpoint(cfg, base_url, n_attempts=3, temperature=0.2):
    """Run all probes against one served model, returning the pass rate
    (pass@n_attempts: any successful sample counts)."""
    from ..agent import solve
    from ..wake import verify

    tasks = _probe_tasks(cfg)
    ok = 0
    old = dict(cfg["api"])
    try:
        cfg["api"]["base_url"] = base_url
        for t in tasks:
            task = type("T", (), {"id": t["id"], "domain": t["domain"],
                                  "prompt": t["prompt"], "meta": t.get("meta", {})})()
            attempts = solve(cfg, task, n_attempts, temperature)
            verdicts = [verify(cfg, task, a["code"])[0] for a in attempts]
            ok += "pass" in verdicts
            print(f"  probe {t['id']}: {verdicts}")
    finally:
        cfg["api"].clear()  # restore the original endpoint no matter what, so later calls don't hit the wrong service
        cfg["api"].update(old)
    return ok / len(tasks), len(tasks)


def gate(cfg, base_url_baseline, base_url_candidate, candidate_meta=None):
    if os.environ.get("DREAMLOOP_MOCK") == "1":
        # mock short-circuits the generator: what it measures is the mock stub, not
        # endpoint capability — the gate must make real calls
        raise SystemExit("gate-eval refuses to run under DREAMLOOP_MOCK=1: probe evaluation "
                         "must call the endpoints for real")
    g = cfg["gate"]
    n_attempts = int(g.get("n_attempts", 3))
    temperature = float(g.get("temperature", 0.2))
    print(f"probes: {g['probes_file']}  n_attempts={n_attempts}  temperature={temperature}")

    base_rate, n = evaluate_endpoint(cfg, base_url_baseline, n_attempts, temperature)
    cand_rate, _ = evaluate_endpoint(cfg, base_url_candidate, n_attempts, temperature)
    passed = (cand_rate >= g["min_probe_pass"] and
              base_rate - cand_rate <= g["regression_tolerance"])
    print(f"\nbaseline {base_rate:.0%}  candidate {cand_rate:.0%}  (probes={n}, pass@{n_attempts})")
    print("GATE:", "PASS -> mark the adapter as promoted" if passed else "REJECT -> discard this dream")

    log_dir = cfg["paths"].get("adapters") or "data/adapters"
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "gate_log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "baseline_url": base_url_baseline,
                            "candidate_url": base_url_candidate, "baseline_rate": base_rate,
                            "candidate_rate": cand_rate, "probes": n, "n_attempts": n_attempts,
                            "passed": passed}, ensure_ascii=False) + "\n")
    if candidate_meta and os.path.exists(candidate_meta):
        with open(candidate_meta, encoding="utf-8") as f:
            meta = json.load(f)
        meta["gate"] = {"ts": time.time(), "passed": passed,
                        "baseline_rate": base_rate, "candidate_rate": cand_rate}
        meta["status"] = "promoted" if passed else "rejected"
        with open(candidate_meta, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
        print(f"meta.json written back: status={meta['status']}  ({candidate_meta})")
    return passed


def init_probes(cfg, n_code=10, n_lean=4):
    """Freeze n tasks from the tail/head of the task pools as probes (wake always skips
    them — the contract is enforced by wake._probe_ids)."""
    he = sorted(__import__("dreamloop.tasks.humaneval", fromlist=["load"])
                .load(cfg["paths"]["task_cache"]), key=lambda t: t.id)
    le = sorted(__import__("dreamloop.tasks.minif2f", fromlist=["load"])
                .load(cfg["paths"]["task_cache"]), key=lambda t: t.id)
    probes = [t.to_dict() for t in he[-n_code:]] + [t.to_dict() for t in le[:n_lean]]
    with open(cfg["gate"]["probes_file"], "w", encoding="utf-8") as f:
        json.dump(probes, f, ensure_ascii=False, indent=1)
    print(f"frozen {len(probes)} probes -> {cfg['gate']['probes_file']}")
    return probes
