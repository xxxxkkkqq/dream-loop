"""Dream-RSI Stage 2 + Stage 3 — dreaming: improve the exploration policy offline
on replay worlds.

The paper's contract:
- Stage 2 replay never executes the agent/evaluators; it only reveals stored tree
  results by the deterministic rule;
- every candidate revision is averaged over all worlds via equation 1,
  V^m = (1/t)Σ V_i^m;
- Stage 3 has a fixed LLM policy-developer agent read the replay trails + per-
  revision scores + prior feedback and rewrite the exploration policy code
  (it is forbidden from solving tasks directly);
- the candidate set includes the incumbent (m=0 = pi_t), and argmax selection
  guarantees the replay score never regresses;
- model, verifiers, and the developer agent itself are all frozen; the only
  rewritten artifact is the policy file.
"""
import json, os, shutil, time

import sys

from .discovery import history_lock, load_history
from .llm import chat, extract_python
from .policy_loader import BUILTIN_POLICY
from .prompts import DREAM_DEVELOPER
from .verifiers.python_exec import dlbox_prefix, minimal_env, sandbox_argv

API_REFERENCE = """Observation API (the `question` object; the same code runs the online
  exploration this way):
  q.observed()        -> list of revealed nodes (branch/parent/attempt/depth/score/valid/
                         fail_class/error/delta_vs_baseline/delta_vs_parent/n_valid/n_total)
  q.legal_actions()   -> selectable nodes (root "r" + revealed childless nodes)
  q.legal_roots()     -> legal roots, always ["r"]
  q.opened_branches() -> revealed children of the root (head of each chain)
  q.meta(node_id)     -> observation of one revealed node; None if unrevealed
  q.max_parallelism() / q.baseline_score() / q.round_limit() / q.rounds_used()
  q.probe_batch(batch, on_reveal=None) -> one decision round: reveal/expand a batch of
                         ≤W legal nodes, returning the new reveals; [] means nothing
                         is left to reveal
Rules: decisions may only rely on the revealed prefix; a batch is a set (the same
node appears at most once per round);
when solve ends or returns, exploration stops.
self.config is pre-filled by the harness: the base class LLMDesignedMethod ships
__init__(self, config=None), so subclasses may omit __init__ and use self.config
directly, or override it to read their own keys."""


def _score_revision(source, origin, history, cfg, W, K2, beta1, beta2, timeout, policy_config):
    """Replay one candidate revision over all worlds (subprocess, optional dlbox sandbox).
    Returns (V^m or None, per_world details). Any crash/timeout/cheating in any world
    => V=None; it does not take part in the argmax."""
    import subprocess, tempfile
    worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy_worker.py")
    beta_grid = (cfg.get("dream", {}) or {}).get("beta_grid", [0.0, 0.25, 0.5, 0.75, 1.0])
    job = {"trees": [t.to_dict() for t in history], "policy": source, "origin": origin,
           "policy_config": policy_config, "workers": W, "round_limit": K2,
           "beta1": beta1, "beta2": beta2, "beta_grid": beta_grid, "timeout": timeout}
    with tempfile.TemporaryDirectory() as td:
        prefix = dlbox_prefix(td, timeout * len(history) + 30, None, 512)
        env = minimal_env()
        env["HOME"] = os.environ.get("HOME", "/tmp")  # the worker imports the repo (/home stays readable, not masked)
        job_path = os.path.join(td, "job.json")
        out_path = os.path.join(td, "out.json")
        with open(job_path, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        cmd = sandbox_argv(prefix, [sys.executable, "-I", worker, job_path, out_path], env)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout * len(history) + 60,
                               cwd=td, env=env)
            if p.returncode != 0 or not os.path.exists(out_path):
                return None, [{"world": "*", "V": None,
                               "error": f"worker failed rc={p.returncode}\n{(p.stderr or '')[-400:]}"}]
            per = json.load(open(out_path, encoding="utf-8"))["per_world"]
        except subprocess.TimeoutExpired:
            return None, [{"world": "*", "V": None, "error": "worker timeout"}]
    for entry in per:  # two more gates inside the parent: zero revelation / tampering
        if entry.get("V") is not None and entry.get("N") == 0:
            entry["V"], entry["error"] = None, "zero revelation: no node revealed in the whole episode; excluded from argmax"
        elif entry.get("V") is not None and entry.get("k") == 0:
            entry["V"], entry["error"] = None, "tampering suspected: nodes revealed with zero rounds"

    # Official ranking is a budget/attainment frontier over rho (represented by
    # beta here), averaged per replay world and penalized by sequential rounds.
    grouped = {}
    for entry in per:
        if entry.get("V") is None:
            continue
        grouped.setdefault(entry["world"], []).append(entry)
    world_rewards = []
    for rows in grouped.values():
        ceiling = max(float(r.get("ceiling", 0.0)) for r in rows)
        if ceiling <= 0:
            continue
        points = sorted((int(r["N"]), max(0.0, min(float(r["best"]) / ceiling, 1.0)),
                         float(r.get("effective_k", r["k"])) / max(1, int(r["N"]))) for r in rows)
        frontier = []
        best_attain = -1.0
        for budget, attain, ratio in points:
            if attain > best_attain:
                frontier.append((budget, attain))
                best_attain = attain
        auc = sum((attain - (frontier[i - 1][1] if i else 0.0)) *
                  max(0.0, max(r["N"] for r in rows) - budget)
                  for i, (budget, attain) in enumerate(frontier)) / max(1, max(r["N"] for r in rows))
        penalty = sum(ratio for _, _, ratio in points) / len(points)
        penalty_weight = float((cfg.get("dream", {}) or {}).get("parallelism_penalty", 0.05))
        world_rewards.append(auc - penalty_weight * penalty)
    pareto = round(sum(world_rewards) / len(world_rewards), 6) if world_rewards else None
    return pareto, per


def _trail_digest(per_world, cap_worlds=10, cap_rounds=8):
    lines = []
    for p in per_world[:cap_worlds]:
        lines.append(f"world {p['world']}: V={p['V']} N={p['N']} rounds={p['k']} best={p['best']}")
        for step in p.get("trail", [])[:cap_rounds]:
            rev = ", ".join(f"{r['branch']}:s={r['score']:.2f},"
                            f"{'ok' if r['valid'] else r['fail_class']}"
                            for r in step["revealed"]) or "∅"
            lines.append(f"  round {step['round']}: pick {step['batch']} -> {rev}")
    if len(per_world) > cap_worlds:
        lines.append(f"... {len(per_world)} worlds total, the rest omitted")
    return "\n".join(lines)


def _dev_prompt(current_src, results, d):
    scored = [r for r in results if r["V"] is not None and r["per_world"]]
    last = scored[-1] if scored else None
    score_table = "\n".join(
        (f"  m={r['m']}: V={r['V']}" if r["V"] is not None else
         f"  m={r['m']}: V=None ({r['error'] or 'failed or judged cheating on some world'})")
        for r in results)
    feedback = ""
    if len(scored) >= 2:
        a, b = scored[-2]["V"], scored[-1]["V"]
        feedback = (f"\nThe latest revision's V {'rose' if b > a else 'fell' if b < a else 'held'} "
                    f"versus the one before ({a} -> {b}); adjust accordingly.")
    return (f"{API_REFERENCE}\n\n# Current policy source\n```python\n{current_src}\n```\n\n"
            f"# Equation-1 score per revision (W={d.get('workers', 4)}, K2={d.get('replay_rounds', 8)}, "
            f"beta1={d.get('beta1', 0.01)}, beta2={d.get('beta2', 0.05)})\n{score_table}\n"
            f"{feedback}\n# Latest revision's replay trail\n{_trail_digest(last['per_world']) if last else '(none)'}\n\n"
            "Output the complete new policy file: keep the OptimalPolicy.solve signature unchanged; only make "
            "exploration-scheduling-level changes (branch opening / advancing / pruning / stop timing / parallel "
            "allocation; you may add or remove self.config keys); "
            "every decision must be explainable from the revealed prefix; do not hardcode any task answers.")


def _revise(cfg, current_src, results, d, mock):
    """Call the fixed policy-developer agent to rewrite the policy code.
    Returns (new source or None, error description)."""
    if mock:  # pipeline self-check: clone verbatim (same V; argmax will keep the incumbent)
        return current_src, None
    try:
        raw = chat(cfg, DREAM_DEVELOPER, _dev_prompt(current_src, results, d),
                   float(d.get("dev_temperature", 0.3)), max_tokens=4096)
    except Exception as e:
        return None, f"api: {e}"
    src = extract_python(raw)
    if not src:
        return None, "no policy code in reply"
    if "OptimalPolicy" not in src or "def solve" not in src:
        return None, "reply does not define OptimalPolicy.solve"
    try:
        compile(src, "revision", "exec")
    except SyntaxError as e:
        return None, f"syntax error: {e}"
    return src, None


def dream(cfg, revisions=None):
    d = cfg.get("dream", {})
    W = int(d.get("workers", 4))
    K2 = int(d.get("replay_rounds", 8))
    M = int(revisions or d.get("revisions", 3))
    beta1, beta2 = float(d.get("beta1", 0.01)), float(d.get("beta2", 0.05))
    timeout = float(d.get("replay_timeout", 30))
    policy_config = d.get("policy_config", {}) or {}
    beta_grid = d.get("beta_grid", [0.0, 0.25, 0.5, 0.75, 1.0])
    paths = cfg["paths"]
    mock = os.environ.get("DREAMLOOP_MOCK") == "1"

    with history_lock(paths["dream_history"], exclusive=False):  # shared lock: read-only history
        history = load_history(paths["dream_history"])
    if not history:
        raise SystemExit("history is empty: run `python -m dreamloop explore` first")

    os.makedirs(paths["policy_dir"], exist_ok=True)
    policy_file = paths["policy_file"]
    if not os.path.exists(policy_file):  # first dream: deploy the built-in hand-written policy as the incumbent
        shutil.copy(BUILTIN_POLICY, policy_file)
    with open(policy_file, encoding="utf-8") as f:
        incumbent_src = f.read()

    # m = 0 is the incumbent (paper: the candidate set includes pi_t^0 = pi_t)
    v0, per0 = _score_revision(incumbent_src, policy_file, history, cfg, W, K2, beta1, beta2,
                               timeout, policy_config)
    results = [{"m": 0, "V": v0, "per_world": per0, "path": policy_file, "error": None}]
    current_src = incumbent_src
    for m in range(1, M):
        src, err = _revise(cfg, current_src, results, d, mock)
        if src is None:
            results.append({"m": m, "V": None, "per_world": [], "path": None, "error": err})
            continue
        rev_dir = os.path.join(paths["policy_dir"], "revisions")
        os.makedirs(rev_dir, exist_ok=True)
        rev_path = os.path.join(rev_dir, f"rev_{m}_{time.strftime('%Y%m%d_%H%M%S')}.py")
        with open(rev_path, "w", encoding="utf-8") as f:
            f.write(src)
        vm, perm = _score_revision(src, rev_path, history, cfg, W, K2, beta1, beta2,
                                   timeout, policy_config)
        results.append({"m": m, "V": vm, "per_world": perm, "path": rev_path, "error": err})
        if vm is not None:  # the next revision continues from the latest runnable version
            current_src = src

    runnable = [r for r in results if r["V"] is not None]
    if not runnable:
        raise SystemExit("no runnable candidate revisions")
    chosen = max(runnable, key=lambda r: (r["V"], -r["m"]))  # ties conservatively keep the incumbent

    redeployed = False
    if chosen["m"] != 0:
        with open(chosen["path"], encoding="utf-8") as f:
            chosen_src = f.read()
        with open(policy_file, "w", encoding="utf-8") as f:
            f.write(chosen_src)
        redeployed = True

    selection = {"ts": time.time(), "mock": mock, "worlds": len(history),
                 "config": {"W": W, "K2": K2, "M": M, "beta1": beta1, "beta2": beta2,
                            "beta_grid": beta_grid,
                            "parallelism_penalty": d.get("parallelism_penalty", 0.05),
                            "replay_timeout": timeout},
                 "revisions": [{"m": r["m"], "V": r["V"], "error": r["error"],
                                "path": r["path"],
                                "per_world": [{k: v for k, v in p.items() if k != "trail"}
                                              for p in r["per_world"]]}
                               for r in results],
                 "chosen_m": chosen["m"], "redeployed": redeployed}
    with open(paths["dream_selection"], "w", encoding="utf-8") as f:
        json.dump(selection, f, ensure_ascii=False, indent=2)
    trails = {"revisions": [{"m": r["m"], "per_world": r["per_world"]} for r in results]}
    with open(os.path.join(os.path.dirname(paths["dream_history"]),
                           "last_replay_trails.json"), "w", encoding="utf-8") as f:
        json.dump(trails, f, ensure_ascii=False, indent=2)

    print("== Dream-RSI Stage 2+3 dreaming ==")
    print(f"worlds={len(history)}  W={W} K2={K2} M={M} beta_grid={beta_grid} beta1={beta1} beta2={beta2}"
          + ("  [MOCK: developer agent skipped; revisions are clones of the incumbent]" if mock else ""))
    for r in results:
        tag = " <- chosen" if r is chosen else ""
        if r["V"] is not None:
            verdict = f"V={r['V']}"
        else:
            verdict = f"V=None ({r['error'] or 'failed or judged cheating on some world'})"
        print(f"  m={r['m']}  {verdict}{tag}")
    print(f"chosen m={chosen['m']}  redeployed={'yes -> ' + policy_file if redeployed else 'no (incumbent stays)'}")
    print(f"selection -> {paths['dream_selection']}")
    print(" dreaming stage discovery-agent calls = 0 (replay executes nothing; the developer agent's LLM calls are outside the paper's cost accounting)")
    return selection
