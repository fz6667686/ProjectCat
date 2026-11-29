from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from pcat import __app_name__ as app_name, __version__ as version
from pcat.box import (
    _is_pid_running,
    _kill_pid,
    box_logs,
    box_ps,
    box_rm,
    box_run_foreground,
    box_stop,
    box_up,
)
from pcat.config import (
    DEFAULT_CONFIG_PATH,
    add_custom_template,
    load_config,
    remove_custom_template,
    reset_config,
    set_config_value,
)
from pcat.modules import (
    get_build_profiles,
    inspect_archive,
    merge_archives,
    pack_with_profile,
    split_archive,
)
from pcat.packer import read_manifest, run_project, unpack_project
from pcat.plugins import DEFAULT_PLUGINS_DIR, create_plugin_template, get_plugin_manager
from pcat.serv import (
    SERV_ROOT,
    SERV_STATE_FILE,
    _find_serv,
    _load_serv_state,
    _refresh_serv_statuses,
    _save_serv_state,
    serv_bg_kill,
    serv_bg_list,
    serv_bg_start,
    serv_connect_cli,
    serv_exec,
    serv_follow,
    serv_logs,
    serv_ps,
    serv_pull_file,
    serv_push_file,
    serv_snap,
    serv_start,
    serv_stop,
)
from pcat.templates import create_many_from_template, list_templates
from pcat.terminal import run_project_cat_terminal

HELP_TEXT = f"""{app_name} v{version}

Usage:
  pcat                                      Show current version
  pcat -h, --help                           Show this help message
  pcat -o                                   Open Project Cat Terminal (multitasking mode)
  pcat new <name1> [name2 ...] [-o dir] [--force]
                                            Create 1+ projects using default_template
  pcat new.<template> <name1> [name2 ...] [-o dir] [--force]
                                            Create 1+ projects using specified template
  pcat new <template> <name1> [name2 ...] [-o dir] [--force]
                                            Same with space-separated template name
  pcat new --list                           List built-in and custom templates (py-cli, script, mod, box, serv)
  pcat pack <path> [-o out] [--key k] [--chunk-kb 64] [--entry file.py] [--data-only] [--profile name]
                                            Pack project into .pcat modules (0 or -1 = 1 single file)
  pcat pack --list-profiles                 List available build profiles and descriptions
  pcat profiles                             List available build profiles and descriptions
  pcat inspect <file.pcat> [--key k] [--json]
                                            Inspect metadata, chunk sizes, and SHA-256 integrity
  pcat merge <out.pcat> <part1.pcat> <part2.pcat> ... [--key k] [--chunk-kb n] [--on-conflict mode]
                                            Merge multiple .pcat archives into one module bundle
  pcat split <file.pcat> [-o dir] [--key k] [--per-file | --parts n]
                                            Split a .pcat archive into smaller .pcat modules
  pcat plugins                              List loaded plugins and custom commands
  pcat plugin init <name> [-o dir]          Generate a starter plugin template
  pcat run <file.pcat> [--key k] [--entry file.py] [-- args...]
                                            Run executable .pcat project directly from terminal
  pcat unpack <file.pcat> [-o dir] [--key k]
                                            Verify & unpack .pcat modules into directory
  pcat info <file.pcat> [--key k]           Inspect manifest and module list of a .pcat archive
  pcat box up <path_or_pcat> [--key k] [--venv]
                                            Start isolated box in background with pcatbox.json env
  pcat box run <path_or_pcat> [--key k] [--venv] [--keep] [-- args...]
                                            Run project inside isolated box in foreground
  pcat box ps                               List boxes and status
  pcat box logs <id_or_name> [--tail 50]   Show stdout/stderr logs of a box
  pcat box stop <id_or_name>                Stop a running box
  pcat box rm <id_or_name> [--force]        Remove a box and its workspace
  pcat serv start [path_or_pcat] [--name n] [--host h] [--port p] [--key k] [--fg]
                                            Start mini-server for multi-terminal control
  pcat serv connect <id_or_name>            Connect interactive client terminal to mini-server
  pcat serv exec <id_or_name> <command...>  Run a command on a running mini-server
  pcat serv bg <id_or_name> <command...>    Run a background job with an ID on mini-server
  pcat serv jobs <id_or_name>               List background jobs on mini-server
  pcat serv kill <id_or_name> <job_id>      Kill a background job by ID
  pcat serv snap <id_or_name> <create|list|restore> [name]
                                            Manage workspace snapshots on mini-server
  pcat serv push <id_or_name> <local> [remote]
                                            Push local file to server workspace
  pcat serv pull <id_or_name> <remote> [local]
                                            Pull file from server workspace to local PC
  pcat serv ps                              List mini-servers and status
  pcat serv logs <id_or_name> [--tail 50]  Show mini-server logs
  pcat serv follow <id_or_name> [--tail 20]
                                            Follow mini-server logs live
  pcat serv stop <id_or_name>               Stop a running mini-server
  pcat serv rm <id1> [id2 ...] [--keep-files]
                                            Stop and remove mini-server records and files
  pcat serv procs [--kill-all]              Find or kill detached background server processes
  pcat config show                          Show saved config
  pcat config set <key> <value>             Update config (default_key, chunk_kb, layout_mode, default_template)
  pcat config template add <name> <dir>     Register custom template folder
  pcat config template remove <name>        Remove custom template
  pcat config template list               List custom templates
  pcat config reset                         Reset config to defaults
"""

BUILTIN_COMMANDS = (
    "pack",
    "profiles",
    "inspect",
    "merge",
    "split",
    "plugins",
    "plugin",
    "run",
    "unpack",
    "info",
    "box",
    "serv",
    "config",
)


def _find_background_serv_pids() -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    if platform.system().lower().startswith("win"):
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" "
                    "| Where-Object { $_.CommandLine -like '*pcat.serv*' } "
                    "| Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            raw = (proc.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("ProcessId"), int):
                        found.append((int(item["ProcessId"]), str(item.get("CommandLine", ""))))
        except Exception:
            pass
    else:
        try:
            proc = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True, timeout=10)
            for line in (proc.stdout or "").splitlines():
                if "pcat.serv" in line and "--daemon-meta" in line:
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2 and parts[0].isdigit():
                        found.append((int(parts[0]), parts[1]))
        except Exception:
            pass
    return found


def _cleanup_servers(targets: list[str], purge_files: bool = True) -> list[str]:
    records = _refresh_serv_statuses(_load_serv_state())
    matched_ids: set[str] = set()

    for ident in targets:
        try:
            rec = _find_serv(records, ident)
            if rec.status == "running":
                serv_stop(rec.serv_id)
                records = _refresh_serv_statuses(_load_serv_state())
            matched_ids.add(rec.serv_id)
        except KeyError:
            pass

    remaining = [r for r in records if r.serv_id not in matched_ids]
    _save_serv_state(remaining)

    if purge_files:
        root_res = SERV_ROOT.resolve()
        for sid in matched_ids:
            s_dir = (SERV_ROOT / sid).resolve()
            if s_dir.exists() and s_dir.is_relative_to(root_res):
                shutil.rmtree(s_dir, ignore_errors=True)

    return sorted(matched_ids)


def _parse_new_invocation(raw_args: list[str]) -> tuple[str | None, list[str], str | None, bool, bool]:
    first_tok = raw_args[0]
    dot_template: str | None = None
    if first_tok.startswith("new."):
        dot_template = first_tok[4:].strip()
        if not dot_template:
            raise ValueError("Template name after 'new.' cannot be empty")
        rest = raw_args[1:]
    else:
        rest = raw_args[1:]
    names: list[str] = []
    output_dir: str | None = None
    force = False
    list_only = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--list":
            list_only = True
            i += 1
        elif tok == "--force":
            force = True
            i += 1
        elif tok in ("-o", "--output"):
            if i + 1 >= len(rest):
                raise ValueError(f"Missing value after {tok}")
            output_dir = rest[i + 1]
            i += 2
        elif tok.startswith("-"):
            raise ValueError(f"Unknown option for 'new': {tok}")
        else:
            names.append(tok)
            i += 1
    if list_only:
        return dot_template, names, output_dir, force, True
    if dot_template is not None:
        if not names:
            raise ValueError(f"Specify at least one project name: pcat new.{dot_template} <name1> [name2...]")
        return dot_template, names, output_dir, force, False
    if not names:
        raise ValueError("Specify at least one project name: pcat new <name1> [name2...]")
    cfg = load_config()
    known_templates = {"py-cli", "script", "mod", "box", "serv"} | set(cfg.custom_templates.keys())
    if len(names) >= 2 and names[0].lower() in known_templates:
        return names[0].lower(), names[1:], output_dir, force, False
    return None, names, output_dir, force, False


def _print_profiles() -> int:
    profiles = get_build_profiles()
    for p_name in sorted(profiles.keys()):
        spec = profiles[p_name]
        desc = str(spec.get("description") or "No description provided.")
        chunk_kb = spec.get("chunk_kb", "cfg")
        exec_flag = spec.get("executable", True)
        print(f"  {p_name:<12} [chunk_kb={chunk_kb}, executable={exec_flag}] - {desc}")
    return 0


def _print_plugins() -> int:
    mgr = get_plugin_manager()
    print(f"Plugins dir : {DEFAULT_PLUGINS_DIR}")
    if not mgr.plugins:
        print("No plugins loaded.")
        return 0
    for pl in mgr.plugins:
        if pl.error:
            status = f"ERROR: {pl.error}"
        elif not pl.enabled:
            status = "DISABLED"
        else:
            cmds = ", ".join(pl.commands) if pl.commands else "-"
            status = f"OK (commands: {cmds})"
        print(f"  {pl.name:<16} v{pl.version:<8} [{status}] - {pl.description}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pcat", add_help=False)
    sub = parser.add_subparsers(dest="command")

    p_pack = sub.add_parser("pack")
    p_pack.add_argument("source", nargs="?", default=None, help="Project directory or file to pack")
    p_pack.add_argument("-o", "--output", default=None, help="Output folder or base .pcat path")
    p_pack.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")
    p_pack.add_argument(
        "--chunk-kb",
        type=int,
        default=None,
        help="Split module size in KB (0 or -1 = single chunk)",
    )
    p_pack.add_argument("--entry", default=None, help="Entry point file inside project (e.g. main.py)")
    p_pack.add_argument(
        "--data-only",
        action="store_true",
        help="Mark archive as data-only (cannot be launched via 'pcat run')",
    )
    p_pack.add_argument("--profile", default=None, help="Named build profile (dev, release, data, or custom)")
    p_pack.add_argument("--list-profiles", action="store_true", help="List build profiles with descriptions")

    sub.add_parser("profiles")

    p_inspect = sub.add_parser("inspect")
    p_inspect.add_argument("archive", help="Path to index .pcat file")
    p_inspect.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")
    p_inspect.add_argument("--json", action="store_true", help="Output inspection report as JSON")

    p_merge = sub.add_parser("merge")
    p_merge.add_argument("output", help="Merged output .pcat path or directory")
    p_merge.add_argument("archives", nargs="+", help="Source .pcat index files to merge")
    p_merge.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")
    p_merge.add_argument("--chunk-kb", type=int, default=None, help="Output chunk size in KB")
    p_merge.add_argument(
        "--on-conflict",
        default="error",
        choices=["error", "overwrite", "prefix"],
        help="File path conflict strategy across archives",
    )

    p_split = sub.add_parser("split")
    p_split.add_argument("archive", help="Path to index .pcat file to split")
    p_split.add_argument("-o", "--output", default=None, help="Output directory for split .pcat modules")
    p_split.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")
    p_split.add_argument("--per-file", action="store_true", help="Create one .pcat module per packed file")
    p_split.add_argument("--parts", type=int, default=None, help="Target number of split modules")

    sub.add_parser("plugins")
    p_plugin = sub.add_parser("plugin")
    pl_sub = p_plugin.add_subparsers(dest="plugin_action")
    pl_sub.add_parser("list")
    p_pl_init = pl_sub.add_parser("init")
    p_pl_init.add_argument("name", help="New plugin name")
    p_pl_init.add_argument("-o", "--output", default=None, help="Target plugins folder")

    p_run = sub.add_parser("run")
    p_run.add_argument("archive", help="Path to index .pcat file")
    p_run.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")
    p_run.add_argument("--entry", default=None, help="Override entry point file")
    p_run.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed to script")

    p_unpack = sub.add_parser("unpack")
    p_unpack.add_argument("archive", help="Path to index .pcat file")
    p_unpack.add_argument("-o", "--output", default=None, help="Destination directory")
    p_unpack.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")

    p_info = sub.add_parser("info")
    p_info.add_argument("archive", help="Path to index .pcat file")
    p_info.add_argument("--key", default=None, help="Obfuscation key (defaults to config)")

    p_box = sub.add_parser("box")
    box_sub = p_box.add_subparsers(dest="box_action")
    p_box_up = box_sub.add_parser("up")
    p_box_up.add_argument("source", help="Project directory or .pcat archive")
    p_box_up.add_argument("--key", default=None, help="Obfuscation key for .pcat")
    p_box_up.add_argument("--venv", action="store_true", help="Create isolated venv and install requirements.txt")

    p_box_run = box_sub.add_parser("run")
    p_box_run.add_argument("source", help="Project directory or .pcat archive")
    p_box_run.add_argument("--key", default=None, help="Obfuscation key for .pcat")
    p_box_run.add_argument("--venv", action="store_true", help="Create isolated venv and install requirements.txt")
    p_box_run.add_argument("--keep", action="store_true", help="Keep workspace copy after run")
    p_box_run.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed to entry")

    box_sub.add_parser("ps")
    p_box_logs = box_sub.add_parser("logs")
    p_box_logs.add_argument("target", help="Box ID or name")
    p_box_logs.add_argument("--tail", type=int, default=50, help="Number of last log lines")
    p_box_stop = box_sub.add_parser("stop")
    p_box_stop.add_argument("target", help="Box ID or name")
    p_box_rm = box_sub.add_parser("rm")
    p_box_rm.add_argument("target", help="Box ID or name")
    p_box_rm.add_argument("--force", action="store_true", help="Force stop and remove running box")

    p_serv = sub.add_parser("serv")
    serv_sub = p_serv.add_subparsers(dest="serv_action")
    p_serv_start = serv_sub.add_parser("start")
    p_serv_start.add_argument("source", nargs="?", default=None, help="Optional project directory or .pcat archive")
    p_serv_start.add_argument("--name", default=None, help="Mini-server name")
    p_serv_start.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_serv_start.add_argument("--port", type=int, default=0, help="Bind port (0 = auto)")
    p_serv_start.add_argument("--key", default=None, help="Obfuscation key for .pcat")
    p_serv_start.add_argument("--fg", action="store_true", help="Run server in foreground")

    p_serv_conn = serv_sub.add_parser("connect")
    p_serv_conn.add_argument("target", help="Server ID or name")

    p_serv_exec = serv_sub.add_parser("exec")
    p_serv_exec.add_argument("target", help="Server ID or name")
    p_serv_exec.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute on server")

    p_serv_bg = serv_sub.add_parser("bg")
    p_serv_bg.add_argument("target", help="Server ID or name")
    p_serv_bg.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run in background")

    p_serv_jobs = serv_sub.add_parser("jobs")
    p_serv_jobs.add_argument("target", help="Server ID or name")

    p_serv_kill = serv_sub.add_parser("kill")
    p_serv_kill.add_argument("target", help="Server ID or name")
    p_serv_kill.add_argument("job_id", help="Job ID (e.g. job_1)")

    p_serv_snap = serv_sub.add_parser("snap")
    p_serv_snap.add_argument("target", help="Server ID or name")
    p_serv_snap.add_argument("snap_action", choices=["create", "list", "restore"])
    p_serv_snap.add_argument("snap_name", nargs="?", default="")

    p_serv_push = serv_sub.add_parser("push")
    p_serv_push.add_argument("target", help="Server ID or name")
    p_serv_push.add_argument("local_file", help="Path to local file")
    p_serv_push.add_argument("dest_rel", nargs="?", default=None)

    p_serv_pull = serv_sub.add_parser("pull")
    p_serv_pull.add_argument("target", help="Server ID or name")
    p_serv_pull.add_argument("src_rel", help="File path relative to server workspace")
    p_serv_pull.add_argument("local_dest", nargs="?", default=None)

    serv_sub.add_parser("ps")

    p_serv_logs = serv_sub.add_parser("logs")
    p_serv_logs.add_argument("target", help="Server ID or name")
    p_serv_logs.add_argument("--tail", type=int, default=50, help="Number of last log lines")

    p_serv_follow = serv_sub.add_parser("follow")
    p_serv_follow.add_argument("target", help="Server ID or name")
    p_serv_follow.add_argument("--tail", type=int, default=20, help="Initial tail lines count")

    p_serv_stop = serv_sub.add_parser("stop")
    p_serv_stop.add_argument("target", help="Server ID or name")

    p_serv_rm = serv_sub.add_parser("rm")
    p_serv_rm.add_argument("targets", nargs="+")
    p_serv_rm.add_argument("--keep-files", action="store_true")

    p_serv_procs = serv_sub.add_parser("procs")
    p_serv_procs.add_argument("--kill-all", action="store_true")

    p_serv_del = serv_sub.add_parser("del", help="Delete a mini-server after confirmation")
    p_serv_del.add_argument("target", help="Server ID or name")
    p_serv_del.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_serv_del.add_argument("--keep-files", action="store_true", help="Keep server directory on disk")
    
    p_cfg = sub.add_parser("config")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_action")
    cfg_sub.add_parser("show")
    p_cfg_set = cfg_sub.add_parser("set")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")
    p_cfg_tpl = cfg_sub.add_parser("template")
    tpl_sub = p_cfg_tpl.add_subparsers(dest="tpl_action")
    tpl_sub.add_parser("list")
    p_tpl_add = tpl_sub.add_parser("add")
    p_tpl_add.add_argument("name")
    p_tpl_add.add_argument("path")
    p_tpl_rm = tpl_sub.add_parser("remove")
    p_tpl_rm.add_argument("name")
    cfg_sub.add_parser("reset")

    mgr = get_plugin_manager()
    for cmd_name, reg_cmd in sorted(mgr.commands.items()):
        if cmd_name in BUILTIN_COMMANDS:
            continue
        p_ext = sub.add_parser(cmd_name, help=reg_cmd.help)
        if reg_cmd.parser_setup is not None:
            reg_cmd.parser_setup(p_ext)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(f"v{version}")
        return 0
    if len(args) == 1 and args[0] in ("-h", "--help", "/?"):
        print(HELP_TEXT.strip())
        return 0
    if len(args) == 1 and args[0] == "-o":
        run_project_cat_terminal(version=version)
        return 0
    if args[0] == "new" or args[0].startswith("new."):
        try:
            tpl, names, out_dir, force, list_only = _parse_new_invocation(args)
            if list_only:
                cfg = load_config()
                print(f"Default template: {cfg.default_template}")
                for tpl_name, kind, info in list_templates():
                    print(f"  {tpl_name:<12} [{kind}] — {info}")
                return 0
            created_paths = create_many_from_template(
                names=names,
                template_name=tpl,
                output_dir=out_dir,
                force=force,
            )
            for p in created_paths:
                print(f"[CREATED] {p}")
            return 0
        except Exception as exc:
            print(f"[ERR] {exc}")
            return 1

    mgr = get_plugin_manager()
    known_cmds = BUILTIN_COMMANDS + tuple(mgr.commands.keys())
    if args[0] in known_cmds:
        parser = _build_parser()
        try:
            ns = parser.parse_args(args)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0
        try:
            if ns.command == "plugins":
                return _print_plugins()

            if ns.command == "plugin":
                if ns.plugin_action in (None, "list"):
                    return _print_plugins()
                if ns.plugin_action == "init":
                    out_d = Path(ns.output) if ns.output else None
                    created = create_plugin_template(ns.name, out_dir=out_d)
                    print(f"[PLUGIN CREATED] {created}")
                    return 0
                print("[ERR] Usage: pcat plugin {list|init <name>}")
                return 1

            if ns.command == "profiles" or (ns.command == "pack" and ns.list_profiles):
                return _print_profiles()

            if ns.command == "pack":
                if not ns.source:
                    print("[ERR] Source path is required for 'pcat pack <source>'")
                    return 1
                exec_flag: bool | None = False if ns.data_only else None
                res, used_profile = pack_with_profile(
                    source_path=ns.source,
                    profile_name=ns.profile,
                    output_base=ns.output,
                    key=ns.key,
                    chunk_size_kb=ns.chunk_kb,
                    entry_point=ns.entry,
                    executable=exec_flag,
                )
                print(f"[PACKED] Index      : {res.index_path}")
                if used_profile:
                    print(f"[PACKED] Profile    : {used_profile}")
                print(f"[PACKED] Modules    : {len(res.chunk_paths)} file(s)")
                print(f"[PACKED] Files      : {res.file_count}")
                print(f"[PACKED] Executable : {'yes' if res.executable else 'no (data-only)'}")
                print(f"[PACKED] Entry point: {res.entry_point or '-'}")
                print(f"[PACKED] Size       : {res.raw_bytes} B -> {res.packed_bytes} B")
                return 0

            if ns.command == "inspect":
                rep = inspect_archive(ns.archive, key=ns.key)
                if ns.json:
                    print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
                    return 0 if rep.ok else 1
                print(f"Archive     : {rep.index_path}")
                print(f"Project     : {rep.project}")
                print(f"Profile     : {rep.profile or '-'}")
                print(f"Executable  : {'yes' if rep.executable else 'no (data-only)'}")
                print(f"Entry point : {rep.entry_point or '-'}")
                print(
                    f"Sizes       : raw={rep.raw_bytes} B | compressed={rep.compressed_bytes} B | "
                    f"index={rep.index_bytes} B | chunks={rep.chunks_total_bytes} B"
                )
                print(f"Integrity   : {'OK' if rep.ok else 'FAILED'}")
                print(f"Chunks ({len(rep.chunks)}):")
                for c in rep.chunks:
                    print(
                        f"  #{c['index']:03d} {c['file']:<28} "
                        f"manifest={c['manifest_size']} B disk={c['disk_size']} B "
                        f"[{c['status']}] sha256={c['sha256'][:12]}..."
                    )
                print(f"Files ({len(rep.files)}):")
                for f_item in rep.files:
                    print(
                        f"  - {f_item['path']:<32} {f_item['size']:>7} B "
                        f"[{f_item['status']}] sha256={f_item['sha256'][:12]}..."
                    )
                if rep.issues:
                    print("Issues:")
                    for issue in rep.issues:
                        print(f"  [ERR] {issue}")
                return 0 if rep.ok else 1

            if ns.command == "merge":
                res = merge_archives(
                    archive_paths=ns.archives,
                    output_base=ns.output,
                    key=ns.key,
                    chunk_size_kb=ns.chunk_kb,
                    on_conflict=ns.on_conflict,
                )
                print(f"[MERGED] Index      : {res.index_path}")
                print(f"[MERGED] Modules    : {len(res.chunk_paths)} file(s)")
                print(f"[MERGED] Files      : {res.file_count}")
                print(f"[MERGED] Size       : {res.raw_bytes} B -> {res.packed_bytes} B")
                return 0

            if ns.command == "split":
                parts = split_archive(
                    index_file=ns.archive,
                    output_dir=ns.output,
                    key=ns.key,
                    per_file=ns.per_file,
                    num_parts=ns.parts,
                )
                print(f"[SPLIT] Created {len(parts)} module bundle(s):")
                for p_res in parts:
                    print(f"  - {p_res.index_path} ({p_res.file_count} file(s), {p_res.packed_bytes} B)")
                return 0

            if ns.command == "run":
                forwarded = list(ns.extra_args)
                if forwarded and forwarded[0] == "--":
                    forwarded = forwarded[1:]
                return run_project(
                    index_file=ns.archive,
                    key=ns.key,
                    entry_override=ns.entry,
                    extra_args=forwarded,
                )
            if ns.command == "unpack":
                out_dir, count = unpack_project(
                    index_file=ns.archive,
                    target_dir=ns.output,
                    key=ns.key,
                )
                print(f"[UNPACKED] {count} file(s) extracted to: {out_dir}")
                return 0
            if ns.command == "info":
                idx_path, _, manifest = read_manifest(ns.archive, key=ns.key)
                print(f"Archive     : {idx_path}")
                print(f"Project     : {manifest['project']}")
                print(f"Executable  : {'yes' if manifest.get('executable', True) else 'no (data-only)'}")
                print(f"Entry point : {manifest.get('entry_point') or '-'}")
                print(f"Modules     : {len(manifest['chunks'])} (.pcat)")
                print(f"Files       : {len(manifest['files'])} ({manifest['raw_size']} B raw)")
                for f_item in manifest["files"]:
                    print(f"  - {f_item['path']} ({f_item['size']} B)")
                return 0
            if ns.command == "box":
                if ns.box_action == "up":
                    rec = box_up(ns.source, key=ns.key, use_venv=ns.venv)
                    print(f"[BOX UP] {rec.box_id} ({rec.name}) PID={rec.pid} entry={rec.entry}")
                    return 0
                if ns.box_action == "run":
                    forwarded = list(ns.extra_args)
                    if forwarded and forwarded[0] == "--":
                        forwarded = forwarded[1:]
                    return box_run_foreground(
                        ns.source,
                        key=ns.key,
                        use_venv=ns.venv,
                        keep_workspace=ns.keep,
                        extra_args=forwarded,
                    )
                if ns.box_action == "ps":
                    rows = box_ps()
                    if not rows:
                        print("No boxes found.")
                        return 0
                    for r in rows:
                        pid_str = str(r.pid) if r.pid else "-"
                        print(f"{r.box_id:<11} {r.name:<18} {r.status:<8} PID={pid_str:<7} entry={r.entry}")
                    return 0
                if ns.box_action == "logs":
                    rec, out_t, err_t = box_logs(ns.target, tail=ns.tail)
                    print(f"=== Box {rec.box_id} ({rec.name}) [{rec.status}] ===")
                    if out_t:
                        print("--- stdout ---")
                        print(out_t)
                    if err_t:
                        print("--- stderr ---")
                        print(err_t)
                    return 0
                if ns.box_action == "stop":
                    rec = box_stop(ns.target)
                    print(f"[BOX STOPPED] {rec.box_id} ({rec.name})")
                    return 0
                if ns.box_action == "rm":
                    rec = box_rm(ns.target, force=ns.force)
                    print(f"[BOX REMOVED] {rec.box_id} ({rec.name})")
                    return 0
                print("[ERR] Usage: pcat box {up|run|ps|logs|stop|rm}")
                return 1
            if ns.command == "serv":
                if ns.serv_action == "start":
                    rec = serv_start(
                        source_path=ns.source,
                        name=ns.name,
                        host=ns.host,
                        port=ns.port,
                        key=ns.key,
                        foreground=ns.fg,
                    )
                    print(f"[SERV STARTED] {rec.serv_id} ({rec.name}) @ {rec.host}:{rec.port} PID={rec.pid}")
                    return 0
                    if ns.serv_action == "del":
                    ok = serv_delete(
                        ns.target,
                        assume_yes=ns.yes,
                        purge_files=not ns.keep_files,
                    )
                    return 0 if ok else 1
                if ns.serv_action == "connect":
                    return serv_connect_cli(ns.target)
                if ns.serv_action == "exec":
                    cmd_str = " ".join(ns.cmd).strip()
                    if not cmd_str:
                        print("[ERR] Usage: pcat serv exec <id_or_name> <command...>")
                        return 1
                    res = serv_exec(ns.target, cmd_str)
                    if res.get("output"):
                        print(res["output"])
                    return int(res.get("exit_code", 0))
                if ns.serv_action == "bg":
                    cmd_str = " ".join(ns.cmd).strip()
                    if not cmd_str:
                        print("[ERR] Usage: pcat serv bg <id_or_name> <command...>")
                        return 1
                    res = serv_bg_start(ns.target, cmd_str)
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0 if res.get("ok") else 1
                if ns.serv_action == "jobs":
                    jobs = serv_bg_list(ns.target)
                    if not jobs:
                        print("No background jobs.")
                        return 0
                    for j in jobs:
                        print(f"{j['job_id']:<8} {j['status']:<8} pid={str(j['pid']):<7} {j['elapsed_sec']}s  {j['cmd']}")
                    return 0
                if ns.serv_action == "kill":
                    res = serv_bg_kill(ns.target, ns.job_id)
                    print(res.get("message", res))
                    return 0 if res.get("ok") else 1
                if ns.serv_action == "snap":
                    res = serv_snap(ns.target, ns.snap_action, ns.snap_name)
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0 if res.get("ok", True) else 1
                if ns.serv_action == "push":
                    res = serv_push_file(ns.target, ns.local_file, ns.dest_rel)
                    print(f"[PUSHED] {res.get('path')} ({res.get('bytes', 0)} B)")
                    return 0
                if ns.serv_action == "pull":
                    res = serv_pull_file(ns.target, ns.src_rel, ns.local_dest)
                    print(f"[PULLED] {res.get('path')} ({res.get('bytes', 0)} B)")
                    return 0
                if ns.serv_action == "ps":
                    rows = serv_ps()
                    if not rows:
                        print("No mini-servers found.")
                        return 0
                    for r in rows:
                        pid_str = str(r.pid) if r.pid else "-"
                        print(f"{r.serv_id:<11} {r.name:<16} {r.status:<8} {r.host}:{r.port} PID={pid_str}")
                    return 0
                if ns.serv_action == "logs":
                    rec, txt = serv_logs(ns.target, tail=ns.tail)
                    print(f"=== Server {rec.serv_id} ({rec.name}) [{rec.status}] ===")
                    if txt:
                        print(txt)
                    return 0
                if ns.serv_action == "follow":
                    return serv_follow(ns.target, tail=ns.tail)
                if ns.serv_action == "stop":
                    rec = serv_stop(ns.target)
                    print(f"[SERV STOPPED] {rec.serv_id} ({rec.name})")
                    return 0
                if ns.serv_action == "rm":
                    removed = _cleanup_servers(ns.targets, purge_files=not ns.keep_files)
                    for sid in removed:
                        print(f"[REMOVED] {sid}")
                    if not removed:
                        print("No matching servers found.")
                    return 0
                if ns.serv_action == "procs":
                    procs = _find_background_serv_pids()
                    if not procs:
                        print("No detached pcat.serv background processes found.")
                        return 0
                    for pid, cmdline in procs:
                        if ns.kill_all:
                            _kill_pid(pid)
                            print(f"[KILLED] PID={pid}")
                        else:
                            print(f"PID={pid:<7} {cmdline}")
                    if ns.kill_all:
                        _refresh_serv_statuses(_load_serv_state())
                    return 0
                print("[ERR] Usage: pcat serv {start|connect|exec|bg|jobs|kill|snap|push|pull|ps|logs|follow|stop|rm|procs}")
                return 1
            if ns.command == "config":
                if ns.cfg_action == "show" or ns.cfg_action is None:
                    cfg = load_config()
                    print(f"Config path : {DEFAULT_CONFIG_PATH}")
                    for k, v in cfg.to_dict().items():
                        print(f"  {k} = {v}")
                    return 0
                if ns.cfg_action == "set":
                    cfg = set_config_value(ns.key, ns.value)
                    print(f"[SAVED] {DEFAULT_CONFIG_PATH}")
                    for k, v in cfg.to_dict().items():
                        print(f"  {k} = {v}")
                    return 0
                if ns.cfg_action == "template":
                    if ns.tpl_action == "add":
                        cfg = add_custom_template(ns.name, ns.path)
                        print(f"[ADDED] template '{ns.name.lower()}' -> {cfg.custom_templates[ns.name.lower()]}")
                        return 0
                    if ns.tpl_action == "remove":
                        remove_custom_template(ns.name)
                        print(f"[REMOVED] template '{ns.name.lower()}'")
                        return 0
                    cfg = load_config()
                    if not cfg.custom_templates:
                        print("No custom templates configured.")
                    else:
                        for t_name, t_path in sorted(cfg.custom_templates.items()):
                            print(f"  {t_name} -> {t_path}")
                    return 0
                if ns.cfg_action == "reset":
                    cfg = reset_config()
                    print(f"[RESET] {DEFAULT_CONFIG_PATH}")
                    for k, v in cfg.to_dict().items():
                        print(f"  {k} = {v}")
                    return 0

            if ns.command in mgr.commands:
                return int(mgr.commands[ns.command].handler(ns))
        except Exception as exc:
            print(f"[ERR] {exc}")
            return 1

    print(f"Unknown argument: {' '.join(args)}")
    print("Use 'pcat -h' or 'pcat --help' to see available commands.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())