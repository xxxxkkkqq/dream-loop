import argparse, os

import yaml


def load_config(path="config.yaml"):
    """Load config; relative paths are anchored to the config file's directory so
    startup from any cwd behaves identically."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    base = os.path.dirname(os.path.abspath(path))

    def _anchor(p):
        return os.path.join(base, p) if isinstance(p, str) and p and not os.path.isabs(p) else p

    for k, v in (cfg.get("paths") or {}).items():
        cfg["paths"][k] = _anchor(v)
    cfg.setdefault("lean", {})
    cfg["lean"]["project_dir"] = _anchor(cfg["lean"].get("project_dir"))
    return cfg


def main():
    ap = argparse.ArgumentParser("dream-loop")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # Dream-RSI policy-evolution line (model weights stay frozen; only exploration policy code evolves)
    p = sub.add_parser("explore", help="Dream-RSI Stage 1: online exploration, grow one discovery tree")
    p.add_argument("--source", default="humaneval",
                   choices=["humaneval", "lean",
                            "lasso", "packing", "sumdiff", "autocorr", "kernels"],
                   help="lasso/packing/sumdiff/autocorr/kernels are the paper task domains "
                        "(kernels evaluates CUDA kernels and needs a GPU)")
    p.add_argument("--task-id", default=None, help="pick a specific task id (default: random)")
    p.add_argument("--rounds", type=int, default=None, help="K1 decision rounds")
    p.add_argument("--workers", type=int, default=None, help="W parallel expansions")

    p = sub.add_parser("dream", help="Dream-RSI Stage 2+3: replay scoring, policy rewrite, argmax")
    p.add_argument("--revisions", type=int, default=None, help="M candidate revisions (incl. incumbent)")

    sub.add_parser("toolchain-status", help="show Lean/Lake/mathlib availability")
    p = sub.add_parser("toolchain-install", help="install Lean toolchain after confirmation")
    p.add_argument("--yes", action="store_true", help="confirm and run setup/lean_setup.sh")

    args = ap.parse_args()
    cfg = load_config(args.config)

    if args.cmd == "explore":
        from .explore import explore
        explore(cfg, args.source, task_id=args.task_id,
                rounds=args.rounds, workers=args.workers)
    elif args.cmd == "dream":
        from .dream import dream
        dream(cfg, revisions=args.revisions)
    elif args.cmd == "toolchain-status":
        from .toolchain import discover
        status = discover(cfg.get("lean", {}).get("project_dir") or None)
        print(f"status={status.code} lean={status.lean or '-'} lake={status.lake or '-'} "
              f"mathlib_project={status.mathlib_project} missing={','.join(status.missing) or '-'}")
    elif args.cmd == "toolchain-install":
        from .toolchain import install
        if not args.yes:
            raise SystemExit("Lean installation requires confirmation; rerun with --yes")
        ok, output = install(os.path.dirname(os.path.abspath(args.config)), confirmed=True)
        print(output)
        if not ok:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
