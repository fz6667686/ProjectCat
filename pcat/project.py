from __future__ import annotations

import json
import subprocess
from pathlib import Path


def load_project_config(project_dir: str | Path) -> dict[str, object]:
    root = Path(project_dir).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Project directory not found: {root}")
    config_path = root / "pcat.json"
    if not config_path.is_file():
        raise FileNotFoundError(f"Project config not found: {config_path}")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read project config {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Project config must be a JSON object: {config_path}")
    return config


def get_tasks(project_dir: str | Path) -> dict[str, list[list[str]]]:
    config = load_project_config(project_dir)
    tasks = config.get("tasks", {})
    if not isinstance(tasks, dict):
        raise ValueError("'tasks' in pcat.json must be an object")

    normalized: dict[str, list[list[str]]] = {}
    for name, value in tasks.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Task names in pcat.json must be non-empty strings")
        commands = [value] if isinstance(value, list) and all(
            isinstance(arg, str) for arg in value
        ) else value
        if (
            not isinstance(commands, list)
            or not commands
            or not all(
                isinstance(command, list)
                and command
                and all(isinstance(arg, str) for arg in command)
                for command in commands
            )
        ):
            raise ValueError(
                f"Task '{name}' must be an argument list or a list of argument lists"
            )
        normalized[name] = commands
    return normalized


def run_task(
    project_dir: str | Path,
    task_name: str,
    extra_args: list[str] | None = None,
) -> int:
    root = Path(project_dir).resolve()
    tasks = get_tasks(root)
    if task_name not in tasks:
        raise KeyError(f"Task not found: {task_name}")
    commands = tasks[task_name]
    for index, command in enumerate(commands):
        args = [*command, *(extra_args or [])] if index == len(commands) - 1 else command
        completed = subprocess.run(args, cwd=root, check=False)
        if completed.returncode != 0:
            return completed.returncode
    return 0
