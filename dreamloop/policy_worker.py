"""Policy replay worker: spawned as a subprocess (optionally under the dlbox
sandbox) by dream._score_revision.

Usage: python3 policy_worker.py job.json out.json
job = {trees:[tree dicts], policy:policy source, origin:origin name, policy_config:{},
       workers, round_limit, beta1, beta2, timeout}
Crashes/timeouts are handled by the parent as V=None — policy code can never
again take down the main process.
"""
import json, os, sys


def main():
    job = json.load(open(sys.argv[1]))
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from dreamloop.discovery import DiscoveryTree
    from dreamloop.guard import run_with_timeout
    from dreamloop.policy_loader import instantiate
    from dreamloop.question import Question

    policy = instantiate(job["policy"], job["origin"], job.get("policy_config") or {})
    per = []
    for td in job["trees"]:
        tree = DiscoveryTree.from_dict(td)
        q = Question(tree, mode="replay", workers=int(job["workers"]),
                     round_limit=int(job["round_limit"]))
        try:
            run_with_timeout(policy.solve, float(job["timeout"]), q.view)
        except Exception as e:
            per.append({"world": tree.tree_id, "V": None,
                        "error": f"{type(e).__name__}: {e}"})
            continue
        v, parts = q.equation1(float(job["beta1"]), float(job["beta2"]))
        per.append({"world": tree.tree_id, "V": round(v, 6), "N": parts["N"],
                    "k": parts["k"], "best": round(parts["best"], 6), "trail": q.trail})
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        json.dump({"per_world": per}, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
