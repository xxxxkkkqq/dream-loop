"""Turn the hippocampus's successful episodes into an SFT corpus.

Key points:
1. Only the assistant's output is trained on (TRL assistant_only_loss / chat
   template handles the mask); environment observations and test code never enter
   the assistant side.
2. Each task contributes at most max_episodes_per_task records, so a few tasks
   can't flood the corpus.
3. Old successes are mixed in at replay_ratio (replay consolidation against
   forgetting): the CLI's --replay-days N puts successes older than N days into
   the replay pool.
"""
import json, os, random

from ..hippocampus import Hippocampus


def _messages(task_prompt, code):
    return [{"role": "user", "content": task_prompt},
            {"role": "assistant", "content": code}]


def build(cfg, hippocampus: Hippocampus, out_name="sft", replay_ts=0.0, seed=0):
    eps = [e for e in hippocampus.all() if e["verdict"] == "pass" and e["code"]]
    if not eps:
        raise SystemExit("no passing episodes yet — wake hasn't banked experience; run wake first")

    by_task = {}
    for e in eps:
        by_task.setdefault(e["task_id"], []).append(e)

    rng = random.Random(seed)
    max_per = cfg["night"].get("max_episodes_per_task", 1)
    fresh, replay = [], []
    for tid, group in by_task.items():
        rng.shuffle(group)
        for e in group[:max_per]:
            (replay if (replay_ts and e["ts"] <= replay_ts) else fresh).append(e)

    n_replay = int(len(fresh) * cfg["night"].get("replay_ratio", 0.3))
    if replay and n_replay:
        replay = rng.sample(replay, min(n_replay, len(replay)))
    selected = [(e, False) for e in fresh] + [(e, True) for e in replay]
    rng.shuffle(selected)

    out = [{"task_id": e["task_id"], "domain": e["domain"], "replay": is_replay,
            "messages": _messages(e["prompt"], e["code"])} for e, is_replay in selected]

    out_dir = cfg["paths"]["sft_out"]
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{out_name}.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    rep = sum(1 for _, is_replay in selected if is_replay)
    print(f"SFT corpus: {path}\n  fresh={len(fresh)} replay={rep} total={len(out)}")
    return path
