# pcat/plugins.py
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pcat.config import DEFAULT_CONFIG_PATH, load_config

CommandHandler = Callable[[argparse.Namespace], int]
ParserSetup = Callable[[argparse.ArgumentParser], None]

DEFAULT_PLUGINS_DIR = DEFAULT_CONFIG_PATH.parent / "plugins"


@dataclass
class RegisteredCommand:
    name: str
    handler: CommandHandler
    help: str = ""
    parser_setup: ParserSetup | None = None
    plugin_name: str = ""


@dataclass
class LoadedPlugin:
    name: str
    file_path: Path
    version: str = "0.1.0"
    description: str = "User-defined ProjectCats plugin."
    enabled: bool = True
    commands: list[str] = field(default_factory=list)
    error: str | None = None


class PluginContext:
    def __init__(self, plugin_name: str, registry: dict[str, RegisteredCommand]) -> None:
        self.plugin_name = plugin_name
        self._registry = registry

    def register_command(
        self,
        name: str,
        handler: CommandHandler,
        help: str = "",
        parser_setup: ParserSetup | None = None,
    ) -> None:
        cmd_name = name.strip().lower()
        if not cmd_name:
            raise ValueError(f"Plugin '{self.plugin_name}' tried to register an empty command name")
        self._registry[cmd_name] = RegisteredCommand(
            name=cmd_name,
            handler=handler,
            help=help or f"Command '{cmd_name}' from plugin '{self.plugin_name}'.",
            parser_setup=parser_setup,
            plugin_name=self.plugin_name,
        )


class PluginManager:
    def __init__(self, plugins_dirs: list[Path] | None = None) -> None:
        if plugins_dirs is None:
            dirs = [DEFAULT_PLUGINS_DIR]
            local_dir = Path.cwd() / "plugins"
            if local_dir.is_dir() and local_dir.resolve() != DEFAULT_PLUGINS_DIR.resolve():
                dirs.append(local_dir)
            env_dir = os.environ.get("PCAT_PLUGINS_DIR", "").strip()
            if env_dir:
                p_env = Path(env_dir)
                if p_env not in dirs:
                    dirs.append(p_env)
            self.plugins_dirs = dirs
        else:
            self.plugins_dirs = [Path(d) for d in plugins_dirs]

        self.plugins: list[LoadedPlugin] = []
        self.commands: dict[str, RegisteredCommand] = {}

    def discover_and_load(self) -> None:
        self.plugins.clear()
        self.commands.clear()
        _ = load_config()

        seen_files: list[Path] = []
        for p_dir in self.plugins_dirs:
            if not p_dir.is_dir():
                continue
            for entry in sorted(p_dir.iterdir()):
                if entry.is_file() and entry.suffix.lower() == ".py" and not entry.name.startswith("_"):
                    resolved = entry.resolve()
                    if resolved not in seen_files:
                        seen_files.append(resolved)

        for file_path in seen_files:
            plugin_name = file_path.stem
            mod_name = f"pcat_user_plugin_{plugin_name}_{abs(hash(str(file_path)))}"
            loaded = LoadedPlugin(name=plugin_name, file_path=file_path)

            try:
                spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
                if spec is None or spec.loader is None:
                    raise ImportError(f"Cannot create module spec for {file_path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)

                if hasattr(module, "PLUGIN_VERSION") and isinstance(module.PLUGIN_VERSION, str):
                    loaded.version = module.PLUGIN_VERSION
                if hasattr(module, "PLUGIN_DESCRIPTION") and isinstance(module.PLUGIN_DESCRIPTION, str):
                    loaded.description = module.PLUGIN_DESCRIPTION
                if hasattr(module, "ENABLED") and isinstance(module.ENABLED, bool):
                    loaded.enabled = module.ENABLED

                if not loaded.enabled:
                    self.plugins.append(loaded)
                    continue

                before_cmds = set(self.commands.keys())
                ctx = PluginContext(plugin_name=plugin_name, registry=self.commands)

                if hasattr(module, "register") and callable(module.register):
                    module.register(ctx)
                elif hasattr(module, "Plugin") and callable(module.Plugin):
                    inst = module.Plugin()
                    if hasattr(inst, "register") and callable(inst.register):
                        inst.register(ctx)
                    else:
                        raise AttributeError("Plugin class must implement register(ctx)")
                else:
                    raise AttributeError("Plugin module must define register(ctx) or Plugin.register(ctx)")

                after_cmds = [k for k in self.commands.keys() if k not in before_cmds]
                loaded.commands = after_cmds
            except Exception as exc:
                loaded.error = str(exc)

            self.plugins.append(loaded)


_MANAGER_CACHE: PluginManager | None = None


def get_plugin_manager(reload: bool = False) -> PluginManager:
    global _MANAGER_CACHE
    if _MANAGER_CACHE is None or reload:
        mgr = PluginManager()
        mgr.discover_and_load()
        _MANAGER_CACHE = mgr
    return _MANAGER_CACHE


def create_plugin_template(name: str, out_dir: Path | None = None) -> Path:
    clean = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in name.strip().lower()).strip("_")
    if not clean:
        raise ValueError("Invalid plugin name")
    target_dir = (out_dir or DEFAULT_PLUGINS_DIR).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{clean}.py"
    if target_file.exists():
        raise FileExistsError(f"Plugin file already exists: {target_file}")

    template_code = f'''"""Example ProjectCats plugin: {clean}."""

from __future__ import annotations

import argparse

PLUGIN_VERSION = "0.1.0"
PLUGIN_DESCRIPTION = "Custom command plugin '{clean}' for ProjectCats."
ENABLED = True


def _setup_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--text", default="hello from plugin", help="Message to print")


def _handle_cmd(args: argparse.Namespace) -> int:
    print(f"[{clean}] {{args.text}}")
    return 0


def register(ctx) -> None:
    ctx.register_command(
        name="{clean}",
        handler=_handle_cmd,
        help="Run custom command '{clean}'.",
        parser_setup=_setup_parser,
    )
'''
    target_file.write_text(template_code, encoding="utf-8")
    return target_file