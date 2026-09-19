from dataclasses import dataclass, field, asdict
import json, os


@dataclass
class Task:
    id: str
    domain: str            # "code" | "lean" | paper domains
    prompt: str            # the task text as shown to the model
    meta: dict = field(default_factory=dict)  # entry_point / test / statement etc., whatever the verifier needs

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(id=d["id"], domain=d["domain"], prompt=d["prompt"], meta=d.get("meta", {}))


def save_cache(tasks, cache_dir, name):
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{name}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for t in tasks:
            f.write(json.dumps(t.to_dict(), ensure_ascii=False) + "\n")
    return path


def load_cache(cache_dir, name):
    path = os.path.join(cache_dir, f"{name}.jsonl")
    if not os.path.exists(path):
        return None
    tasks = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                tasks.append(Task.from_dict(json.loads(line)))
    return tasks
