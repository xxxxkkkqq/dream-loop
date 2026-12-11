"""Offline toolchain discovery and explicit user-approved Lean installation.

Discovery never executes elan shims: even ``lean --version`` on a shim can
silently install a missing toolchain. Resolve only already-installed binaries,
then require a successful, recognisable version response.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib


@dataclass(frozen=True)
class ToolchainStatus:
    lean: str | None
    lake: str | None
    project_dir: str | None
    mathlib_project: bool
    missing: tuple[str, ...]
    lean_version: str | None = None
    lake_version: str | None = None

    @property
    def ready(self) -> bool:
        return not self.missing

    @property
    def code(self) -> str:
        return "ready" if self.ready else "toolchain_missing"


@dataclass(frozen=True)
class RocqToolchainStatus:
    compiler: str | None
    command: tuple[str, ...]
    version: str | None
    missing: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.missing

    @property
    def code(self) -> str:
        return "ready" if self.ready else "toolchain_missing"


def _version(command: list[str], pattern: str) -> str | None:
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=5,
                                stdin=subprocess.DEVNULL,
                                env={k: os.environ[k] for k in ("PATH", "HOME", "LANG")
                                     if k in os.environ})
    except (OSError, subprocess.SubprocessError):
        return None
    text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return text if result.returncode == 0 and re.search(pattern, text, re.I) else None


def _installed_lean_binary(path: str | None, name: str, cwd: Path) -> str | None:
    if not path:
        return None
    binary = Path(path)
    elan = binary.with_name("elan")
    try:
        is_shim = binary.resolve().name == "elan" or (elan.exists() and binary.samefile(elan))
    except OSError:
        return None
    if not is_shim:
        return str(binary.resolve())

    home = Path(os.environ.get("ELAN_HOME", str(binary.parent.parent)))
    try:
        settings = tomllib.loads((home / "settings.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    selector = os.environ.get("ELAN_TOOLCHAIN")
    if not selector:
        overrides = settings.get("overrides", {})
        if not isinstance(overrides, dict):
            return None
        for directory in (cwd, *cwd.parents):
            if str(directory) in overrides:
                selector = overrides[str(directory)]
                break
            pin = directory / "lean-toolchain"
            if pin.is_file():
                try:
                    selector = pin.read_text(encoding="utf-8").strip()
                except OSError:
                    return None
                # An explicit but empty/invalid pin must not fall back to a default.
                if not selector:
                    return None
                break
    selector = selector or settings.get("default_toolchain")
    if not isinstance(selector, str) or not selector or "\x00" in selector:
        return None
    # elan encodes remote names this way; linked local toolchains keep their name.
    encoded = selector.replace("/", "--").replace(":", "---")
    toolchains = home / "toolchains"
    selected = toolchains / encoded
    if not selected.is_dir() and selector in {"stable", "leanprover/lean4:stable"}:
        # Elan itself falls back to the newest installed stable release offline.
        # Do that locally, without its attempted release query. Never substitute
        # a different version for an exact project pin.
        releases = []
        if toolchains.is_dir():
            for directory in toolchains.iterdir():
                match = re.fullmatch(r"leanprover--lean4---v(\d+)\.(\d+)\.(\d+)", directory.name)
                if match and directory.is_dir():
                    releases.append((tuple(map(int, match.groups())), directory))
        if releases:
            selected = max(releases)[1]
    candidate = selected / "bin" / name
    # A malformed pin is not an invitation to execute an arbitrary path/shim.
    try:
        if candidate.is_file() and os.access(candidate, os.X_OK) and not candidate.samefile(elan):
            return str(candidate.resolve())
    except OSError:
        pass
    return None


def discover(project_dir: str | None = None) -> ToolchainStatus:
    project = Path(project_dir).resolve() if project_dir else None
    cwd = project or Path.cwd()
    lean = _installed_lean_binary(shutil.which("lean"), "lean", cwd)
    lake = _installed_lean_binary(shutil.which("lake"), "lake", cwd)
    lean_version = _version([lean, "--version"], r"\bLean\s*\(version\s+\d+\.") if lean else None
    lake_version = _version([lake, "--version"], r"\bLake\s+version\s+\d+\.") if lake else None
    lean = lean if lean_version else None
    lake = lake if lake_version else None
    mathlib = bool(project and ((project / "lakefile.toml").is_file()
                               or (project / "lakefile.lean").is_file())
                   and (project / "lake-manifest.json").is_file())
    missing = []
    if not lean:
        missing.append("lean")
    if project_dir and not lake:
        missing.append("lake")
    if project_dir and not mathlib:
        missing.append("mathlib_project")
    return ToolchainStatus(lean, lake, str(project) if project else None, mathlib,
                           tuple(missing), lean_version, lake_version)


def discover_rocq() -> RocqToolchainStatus:
    """Accept Rocq 9's driver or the compatible legacy coqc compiler, offline."""
    for name, args in (("rocq", ("compile",)), ("coqc", ())):
        compiler = shutil.which(name)
        if not compiler:
            continue
        command = (str(Path(compiler).resolve()), *args)
        version = _version([*command, "--version"], r"\b(?:Rocq|Coq)\b.*\bversion\s+\d+\.")
        if version:
            return RocqToolchainStatus(command[0], command, version, ())
    return RocqToolchainStatus(None, (), None, ("rocq",))


def install_script(repo_root: str | os.PathLike[str]) -> Path:
    path = Path(repo_root).resolve() / "setup" / "lean_setup.sh"
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError(path)
    return path


def install(repo_root: str | os.PathLike[str], *, confirmed: bool = False,
            timeout: int = 900) -> tuple[bool, str]:
    """Run the repository installer only after an explicit caller confirmation."""
    if not confirmed:
        return False, "installation requires explicit user confirmation"
    script = install_script(repo_root)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
           "LANG": os.environ.get("LANG", "C")}
    try:
        result = subprocess.run([str(script)], cwd=script.parent.parent, env=env,
                                text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return False, f"toolchain installation timed out after {timeout}s\n{exc}"
    output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return result.returncode == 0, output[-4000:]
