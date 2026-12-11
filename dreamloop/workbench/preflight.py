"""Production preflight checks for Workbench deployment."""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

from ..isolation import strong_backend_available


def check(repo_root: str | os.PathLike[str]) -> dict:
    root = Path(repo_root).resolve()
    checks = {}
    checks["python_version"] = sys.version_info >= (3, 12)
    checks["config"] = (root / "config.yaml").is_file()
    checks["requirements"] = (root / "requirements.txt").is_file()
    checks["numpy"] = importlib.util.find_spec("numpy") is not None
    checks["scikit_learn"] = importlib.util.find_spec("sklearn") is not None
    checks["strong_sandbox"] = strong_backend_available()
    checks["git"] = shutil.which("git") is not None
    checks["cargo"] = shutil.which("cargo") is not None
    checks["workbench_token"] = bool(os.environ.get("WORKBENCH_ADMIN_TOKEN"))
    return {"status": "ready" if all(checks.values()) else "blocked", "checks": checks}


def main(argv=None) -> int:
    result = check(Path(__file__).resolve().parents[2])
    for key, value in result["checks"].items():
        print(f"{'PASS' if value else 'BLOCKED'} {key}")
    print(f"preflight: {result['status']}")
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
