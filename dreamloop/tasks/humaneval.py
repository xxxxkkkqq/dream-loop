import gzip, json, os, urllib.request

from .base import Task, save_cache, load_cache

HUMANEVAL_URL = "https://raw.githubusercontent.com/openai/human-eval/master/data/HumanEval.jsonl.gz"


def _download_raw(cache_dir):
    gz = os.path.join(cache_dir, "HumanEval.jsonl.gz")
    if not os.path.exists(gz):
        os.makedirs(cache_dir, exist_ok=True)
        print(f"downloading {HUMANEVAL_URL} ...")
        with urllib.request.urlopen(HUMANEVAL_URL, timeout=60) as r, open(gz, "wb") as fo:
            fo.write(r.read())  # explicit timeout: a hung network must not stall the whole wake
    tasks = []
    with gzip.open(gz, "rt", encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            tasks.append(Task(
                id=d["task_id"],
                domain="code",
                prompt=d["prompt"],
                meta={"entry_point": d["entry_point"], "test": d["test"],
                      "canonical_solution": d.get("canonical_solution", "")},
            ))
    return tasks


def load(cache_dir):
    cached = load_cache(cache_dir, "humaneval")
    if cached is not None:
        return cached
    tasks = _download_raw(cache_dir)
    save_cache(tasks, cache_dir, "humaneval")
    return tasks
