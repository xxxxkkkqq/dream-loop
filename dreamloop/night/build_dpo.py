"""Success/failure pairs on the same task -> DPO corpus. The lesson lives in the diff."""
import json, os

from ..hippocampus import Hippocampus


def build(cfg, hippocampus: Hippocampus, out_name="dpo"):
    eps = hippocampus.all()
    by_task = {}
    for e in eps:
        if e["verdict"] in ("pass", "fail") and e["code"]:
            by_task.setdefault(e["task_id"], []).append(e)

    pairs = []
    for tid, group in by_task.items():
        good = [e for e in group if e["verdict"] == "pass"]
        bad = [e for e in group if e["verdict"] == "fail"]
        if not (good and bad):
            continue
        prompt = group[0]["prompt"]
        pairs.append({"task_id": tid, "prompt": prompt,
                      "chosen": good[0]["code"], "rejected": bad[0]["code"]})

    out_dir = cfg["paths"]["dpo_out"]
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{out_name}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for p in pairs:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    print(f"DPO pairs: {path}  ({len(pairs)} pairs)")
    return path
