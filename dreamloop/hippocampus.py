"""Hippocampus: append-only experience store.

One episode per line:
  {id, ts, domain, task_id, source, attempt, temperature, raw, code, verdict, log}
Only wake writes; night is read-only. verdict ∈ {pass, fail, error}.
"""
import fcntl, json, os, time, uuid


class Hippocampus:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def append(self, ep: dict):
        ep.setdefault("id", uuid.uuid4().hex[:12])
        ep.setdefault("ts", time.time())
        with open(self.path, "a", encoding="utf-8") as f:
            # a single record can exceed the pipe buffer, where O_APPEND atomicity
            # no longer covers it: cross-process writes need an explicit lock
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(json.dumps(ep, ensure_ascii=False) + "\n")
                f.flush()
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return ep["id"]

    def all(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        eps = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        eps.append(json.loads(line))
                    except json.JSONDecodeError as e:
                        print(f"warning: hippocampus skipping bad line: {e}")
        return eps

    def stats(self) -> dict:
        eps = self.all()
        by = {}
        for e in eps:
            k = (e["domain"], e["verdict"])
            by[k] = by.get(k, 0) + 1
        solved = {e["task_id"] for e in eps if e["verdict"] == "pass"}
        return {"total": len(eps), "solved_tasks": len(solved),
                "by_domain_verdict": {f"{d}/{v}": n for (d, v), n in sorted(by.items())}}

    def solved_task_ids(self, domain=None) -> set:
        return {e["task_id"] for e in self.all()
                if e["verdict"] == "pass" and (domain is None or e["domain"] == domain)}
