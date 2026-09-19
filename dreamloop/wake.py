"""The daytime loop: pick tasks -> sample k attempts -> verify -> write to the hippocampus."""
import json, os, random

from .agent import solve
from .tasks import humaneval, minif2f
from .verifiers import python_exec, lean_check

SOURCES = {"humaneval": humaneval, "lean": minif2f}


def _probe_ids(cfg):
    """Probe ids frozen by init-probes: those tasks are used only for gate metrics;
    wake never trains on them."""
    path = cfg.get("gate", {}).get("probes_file")
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as f:
        return {t["id"] for t in json.load(f)}


def verify(cfg, task, code):
    if task.domain == "code":
        return python_exec.run(code, task)
    return lean_check.run(code, task, cfg)


def wake(cfg, source: str, n_tasks: int, attempts: int, temperature: float,
         hippocampus, verbose=True):
    tasks = SOURCES[source].load(cfg["paths"]["task_cache"])
    if not tasks:
        raise SystemExit(f"no tasks from source '{source}'")

    rng = random.Random(cfg["wake"].get("seed"))  # seed=null doesn't reproduce; an int makes task picks reproducible
    rng.shuffle(tasks)
    done = hippocampus.solved_task_ids() if cfg["wake"].get("skip_solved", True) else set()
    probes = _probe_ids(cfg)  # probe set is frozen for the gate: wake never samples it, never trains on it
    todo = [t for t in tasks if t.id not in done and t.id not in probes][:n_tasks]

    passed = failed = errored = 0
    for i, task in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {task.id}")
        results = solve(cfg, task, attempts, temperature)
        verdicts = []
        for k, att in enumerate(results):
            verdict, log = verify(cfg, task, att["code"])
            hippocampus.append({
                "domain": task.domain, "task_id": task.id, "source": source,
                "prompt": task.prompt,
                "attempt": k, "temperature": att.get("temperature", temperature),
                "raw": att["raw"], "code": att["code"],
                "verdict": verdict, "log": log[:2000],
            })
            passed += verdict == "pass"
            failed += verdict == "fail"
            errored += verdict == "error"
            verdicts.append(verdict)
        # if solve fails entirely (e.g. endpoint down) it returns an empty list —
        # this used to print the previous task's stale verdicts or even NameError
        print(f"    {'/'.join(verdicts) if verdicts else 'no attempts (all API calls failed)'}"
              f"  (run: {passed}P/{failed}F/{errored}E)")

    s = hippocampus.stats()
    print(f"\nhippocampus: {s['total']} episodes, {s['solved_tasks']} tasks solved, {s['by_domain_verdict']}")
    return passed, failed, errored
