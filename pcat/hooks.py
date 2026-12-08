from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from pcat.project import load_project_config

_HOOK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def get_hooks(project_dir: str | Path = ".") -> dict[str, list[str]]:
    config = load_project_config(project_dir)
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' in pcat.json must be an object")

    normalized: dict[str, list[str]] = {}
    for name, command in hooks.items():
        if not isinstance(name, str) or not _HOOK_NAME.fullmatch(name):
            raise ValueError("Hook names must contain only letters, digits, '-' or '_'")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) for arg in command)
        ):
            raise ValueError(f"Hook '{name}' must be a non-empty argument list")
        normalized[name] = command
    return normalized


def add_hook(
    name: str,
    command: list[str],
    project_dir: str | Path = ".",
) -> None:
    if not _HOOK_NAME.fullmatch(name):
        raise ValueError("Hook names must contain only letters, digits, '-' or '_'")
    if not command or not all(isinstance(arg, str) for arg in command):
        raise ValueError("A hook command must be a non-empty argument list")

    root = Path(project_dir).resolve()
    config_path = root / "pcat.json"
    config = load_project_config(root)
    hooks = config.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' in pcat.json must be an object")
    hooks[name] = command
    _write_project_config(config_path, config)


def remove_hook(name: str, project_dir: str | Path = ".") -> None:
    root = Path(project_dir).resolve()
    config_path = root / "pcat.json"
    config = load_project_config(root)
    hooks = config.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' in pcat.json must be an object")
    if name not in hooks:
        raise KeyError(f"Hook not found: {name}")
    del hooks[name]
    _write_project_config(config_path, config)


def run_hook(
    name: str,
    extra_args: list[str] | None = None,
    project_dir: str | Path = ".",
) -> int:
    root = Path(project_dir).resolve()
    hooks = get_hooks(root)
    if name not in hooks:
        raise KeyError(f"Hook not found: {name}")
    completed = subprocess.run(
        [*hooks[name], *(extra_args or [])],
        cwd=root,
        check=False,
    )
    return completed.returncode


def _write_project_config(config_path: Path, config: dict[str, object]) -> None:
    contents = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{config_path.name}.",
        suffix=".tmp",
        dir=config_path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as target:
            target.write(contents)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, config_path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
