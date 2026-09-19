import argparse, os, time

import yaml

from .hippocampus import Hippocampus


def load_config(path="config.yaml"):
    """Load config; relative paths are anchored to the config file's directory so
    startup from any cwd behaves identically."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    base = os.path.dirname(os.path.abspath(path))

    def _anchor(p):
        return os.path.join(base, p) if isinstance(p, str) and p and not os.path.isabs(p) else p

    for k, v in (cfg.get("paths") or {}).items():
        cfg["paths"][k] = _anchor(v)
    cfg.setdefault("gate", {})
    cfg["gate"]["probes_file"] = _anchor(cfg["gate"].get("probes_file"))
    cfg.setdefault("lean", {})
    cfg["lean"]["project_dir"] = _anchor(cfg["lean"].get("project_dir"))
    return cfg


def main():
    ap = argparse.ArgumentParser("dream-loop")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("wake", help="daytime: solve tasks and bank experience")
    p.add_argument("--source", default="humaneval", choices=["humaneval", "lean"])
    p.add_argument("-n", type=int, default=None, help="how many new tasks this run")
    p.add_argument("-k", type=int, default=None, help="samples per task")

    sub.add_parser("stats", help="inspect the hippocampus")
    sub.add_parser("init-probes", help="freeze the probe set")

    p = sub.add_parser("night-build-sft", help="night: build the SFT corpus")
    p.add_argument("--name", default=None)
    p.add_argument("--replay-days", type=float, default=None,
                   help="treat successes older than N days as the replay pool, mixed in by "
                        "ratio (default: everything counts as fresh)")

    p = sub.add_parser("night-build-dpo", help="night: build DPO pairs")
    p.add_argument("--name", default=None)

    p = sub.add_parser("night-train", help="night: train a LoRA (needs a GPU)")
    p.add_argument("--sft", default=None, help="SFT jsonl (at least one of --sft/--dpo; "
                                               "with both, SFT runs before DPO)")
    p.add_argument("--dpo", default=None, help="DPO pair jsonl (output of night-build-dpo)")
    p.add_argument("--base", default=None)

    p = sub.add_parser("gate-eval", help="gate: baseline vs candidate")
    p.add_argument("--baseline", required=True, help="baseline service base_url")
    p.add_argument("--candidate", required=True, help="candidate adapter service base_url")
    p.add_argument("--candidate-meta", default=None,
                   help="path to the candidate's meta.json; when given, the result is "
                        "written back (status=promoted/rejected)")

    # ----- Dream-RSI paper mechanism line (model frozen; only exploration policy code changes) -----
    p = sub.add_parser("explore", help="Dream-RSI Stage 1: online exploration, grow one discovery tree")
    p.add_argument("--source", default="humaneval",
                   choices=["humaneval", "lean",
                            "lasso", "packing", "sumdiff", "autocorr", "kernels"],
                   help="lasso/packing/sumdiff/autocorr/kernels are the paper task domains "
                        "(kernels needs a GPU)")
    p.add_argument("--task-id", default=None, help="pick a specific task id (default: random)")
    p.add_argument("--rounds", type=int, default=None, help="K1 decision rounds")
    p.add_argument("--workers", type=int, default=None, help="W parallel expansions")

    p = sub.add_parser("dream", help="Dream-RSI Stage 2+3: replay scoring, policy rewrite, argmax")
    p.add_argument("--revisions", type=int, default=None, help="M candidate revisions (incl. incumbent)")

    args = ap.parse_args()
    cfg = load_config(args.config)
    hip = Hippocampus(cfg["paths"]["hippocampus"])

    if args.cmd == "wake":
        from .wake import wake
        wake(cfg, args.source,
             n_tasks=args.n if args.n is not None else cfg["wake"]["tasks_per_run"],
             attempts=args.k if args.k is not None else cfg["wake"]["attempts_per_task"],
             temperature=cfg["wake"]["temperature"], hippocampus=hip)
    elif args.cmd == "stats":
        s = hip.stats()
        print(f"episodes={s['total']}  solved_tasks={s['solved_tasks']}")
        for k, v in s["by_domain_verdict"].items():
            print(f"  {k:12s} {v}")
    elif args.cmd == "init-probes":
        from .night.gate import init_probes
        init_probes(cfg)
    elif args.cmd == "night-build-sft":
        from .night.build_sft import build
        replay_ts = time.time() - args.replay_days * 86400 if args.replay_days else 0.0
        build(cfg, hip, out_name=args.name or time.strftime("day-%Y%m%d"), replay_ts=replay_ts)
    elif args.cmd == "night-build-dpo":
        from .night.build_dpo import build
        build(cfg, hip, out_name=args.name or time.strftime("day-%Y%m%d"))
    elif args.cmd == "night-train":
        from .night.train_lora import train
        if not args.sft and not args.dpo:
            raise SystemExit("night-train requires at least one of --sft or --dpo")
        train(cfg, args.sft, base_model=args.base, dpo_path=args.dpo)
    elif args.cmd == "gate-eval":
        from .night.gate import gate
        gate(cfg, args.baseline, args.candidate, candidate_meta=args.candidate_meta)
    elif args.cmd == "explore":
        from .explore import explore
        explore(cfg, args.source, task_id=args.task_id,
                rounds=args.rounds, workers=args.workers)
    elif args.cmd == "dream":
        from .dream import dream
        dream(cfg, revisions=args.revisions)


if __name__ == "__main__":
    main()
