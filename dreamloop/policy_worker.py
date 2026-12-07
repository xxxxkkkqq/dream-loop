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

    per = []
    beta_grid = job.get("beta_grid") or [1.0]
    for beta in beta_grid:
        policy_config = dict(job.get("policy_config") or {})
        policy_config["beta"] = float(beta)
        for td in job["trees"]:
            tree = DiscoveryTree.from_dict(td)
            q = Question(tree, mode="replay", workers=int(job["workers"]),
                         round_limit=int(job["round_limit"]))
            policy = instantiate(job["policy"], job["origin"], policy_config)
            try:
                run_with_timeout(policy.solve, float(job["timeout"]), q.view)
            except Exception as e:
                per.append({"beta": beta, "world": tree.tree_id, "V": None,
                            "error": f"{type(e).__name__}: {e}"})
                continue
            v, parts = q.equation1(float(job["beta1"]), float(job["beta2"]))
            per.append({"beta": beta, "world": tree.tree_id, "V": round(v, 6), "N": parts["N"],
                        "k": parts["k"], "effective_k": parts.get("effective_k", parts["k"]),
                        "best": round(parts["best"], 6),
                        "ceiling": round(max((n.score for n in tree.nodes.values()
                                               if getattr(n, "evaluated", True) and n.parent_id), default=0.0), 6),
                        "trail": q.trail})
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        json.dump({"per_world": per}, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
