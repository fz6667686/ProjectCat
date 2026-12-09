from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from pcat import __app_name__ as app_name, __version__ as version
from pcat.audit import audit_project
from pcat.cleanup import cleanup_stale_run_workspaces
from pcat.backup import (
    BACKUP_SIZE_WARNING_RATIO,
    repair_archive_chunk,
    restore_full_backup,
)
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
from pcat.deps import bundle_dependencies, inspect_dependency_library
from pcat.dictionary import (
    DICTIONARY_FORMAT,
    MAX_DICTIONARY_WORDS,
    load_dictionary,
    train_dictionary,
)
from pcat.doctor import run_doctor
from pcat.hooks import add_hook, get_hooks, remove_hook, run_hook
from pcat.local import (
    add_to_vault,
    clear_pack_cache,
    compare_snapshot,
    create_snapshot,
    find_duplicate_files,
    find_orphaned_chunks,
    list_snapshots,
    list_vault,
    pack_cache_stats,
    remove_from_vault,
    restore_snapshot,
)
from pcat.modules import (
    compare_archive_to_directory,
    diff_archives,
    get_build_profiles,
    inspect_archive,
    merge_archives,
    pack_with_profile,
    preview_with_profile,
    split_archive,
)
from pcat.packer import (
    MAGIC_CHUNK,
    _safe_child_path,
    read_manifest,
    run_project,
    unpack_project,
)
from pcat.project import get_tasks, run_task
from pcat.plugins import DEFAULT_PLUGINS_DIR, create_plugin_template, get_plugin_manager
from pcat.remote import fetch_archive
from pcat.serv import (
    SERV_ROOT,
    SERV_STATE_FILE,
    _find_serv,
    _load_serv_state,
    _refresh_serv_statuses,
    _save_serv_state,
    serv_bg_kill,
    serv_bg_list,
    serv_bg_delete,
    serv_bg_restart,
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
    serv_delete,
)
from pcat.signatures import (
    DEFAULT_PUBLISHER_KEY_FILE,
    DEFAULT_SIGNING_KEY_FILE,
    TRUSTED_PUBLISHER_KEY_FILE,
    generate_publisher_keypair,
    generate_signing_key,
    sign_archive,
    stamp_archive,
    verify_archive_signature,
    verify_archive_stamp,
)
from pcat.templates import (
    BUILTIN_TEMPLATE_NAMES,
    create_many_from_template,
    list_templates,
)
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
  pcat new --list                           List built-in and custom project templates
  pcat pack <path> [-o out] [--key k] [--chunk-kb n | --chunk-mb n] [--entry file]
                                            [--exclude glob] [--dry-run]
                                            [--data-only] [--profile name] [--workers n] [--dictionary]
                                            [--dictionary-file file.pcatlib]
                                            [--incremental] [--backup | --backup-full [alt]]
                                            [--version v] [--note text]
                                            Pack project into .pcat modules (0 or -1 = 1 single file)
  pcat pack --list-profiles                 List available build profiles and descriptions
  pcat profiles                             List available build profiles and descriptions
  pcat diff <a.pcat> <b.pcat> [--key k] [--json]
                                            Compare file paths, sizes, and SHA-256 checksums
  pcat doctor [--archive file.pcat] [--key k]
                                            Diagnose installation, config, runtimes, and optional archive
  pcat audit <directory> [--max-file-mb n] [--exclude glob] [--entry file] [--json]
                                            Report large files, links, credential patterns, and executables
  pcat signing-keygen [-o keyfile]          Generate a private HMAC signing key
  pcat publisher-keygen [-o private] [--public-key file]
                                            Generate an Ed25519 publisher keypair
  pcat sign <file.pcat> [--key-file file] [--signature file] [--archive-key k]
                                            Sign an archive and its referenced modules
  pcat verify-signature <file.pcat> [--key-file file] [--signature file] [--archive-key k]
                                            Verify an archive HMAC signature
  pcat stamp <file.pcat> [--key-file private] [--archive-key k]
                                            Embed a publisher signature and signed offset
  pcat verify-stamp <file.pcat> [--archive-key k]
                                            Verify the embedded publisher signature
  pcat inspect <file.pcat> [-k key] [-j]
                                            Show archive structure and per-file compression/integrity
  pcat verify <file.pcat> [--key k]          Verify archive chunks and file payloads
  pcat merge <out.pcat> <part1.pcat> <part2.pcat> ... [--key k] [--chunk-kb n | --chunk-mb n]
                                            Merge multiple .pcat archives into one module bundle
  pcat split <file.pcat> [-o dir] [--key k] [--per-file | --parts n]
                                            Split a .pcat archive into smaller .pcat modules
  pcat plugins                              List loaded plugins and custom commands
  pcat plugin init <name> [-o dir]          Generate a starter plugin template
  pcat run <file.pcat> [--key k] [--entry file] [--profile name] [-- args...]
                                            Run executable or interpreted .pcat entry point
  pcat fetch <owner/repo|https-url> [-o dir] [--tag tag] [--asset file.pcat]
                                            Download and verify a release archive
  pcat run-remote <owner/repo|https-url> [--tag tag] [--asset file.pcat] [-- args...]
                                            Confirm, download, verify, and run a release archive
  pcat unpack <file.pcat> [-o dir] [--key k]
                                            Verify & unpack .pcat modules into directory
  pcat repair <file.pcat> [--key k] [--backup file.backup]
                                            Repair up to two damaged or missing module chunks
  pcat restore <module.pcat|file.backup> [-o dir] [--key k]
                                            Restore a full .pcat bundle from a full backup
  pcat info <file.pcat> [-k key]            Show a concise archive summary
  pcat snapshot <create|list|diff|restore> ...
                                            Save, compare, and restore local project snapshots
  pcat vault <add|list|find|remove> ...     Manage a local library of .pcat archives
  pcat clean [directory] [--yes] [--cache]  List or remove orphaned modules / pack cache
  pcat compare <file.pcat> <directory>      Compare an archive with a project directory
  pcat duplicates <directory>               Find identical files by SHA-256
  pcat task <list|run> ...                  Run project tasks configured in pcat.json
  pcat hook add --project dir <name> -- <command...>
                                            Register a named project command alias
  pcat hook list [--project dir]            List named project command aliases
  pcat hook run --project dir <name> [-- args...]
                                            Run a named command with extra arguments
  pcat hook remove <name> [--project dir]   Remove a named command alias
  pcat dictionary info [file]                Show a bundled or custom .pcatlib dictionary
  pcat dictionary train <path> -o <file.pcatlib> [--limit n]
                                            Generate a word dictionary from source files
  pcat deps bundle <project> -o <file.pcatlib> [-r requirements.txt] [--force]
                                            Bundle declared or detected Python dependencies
  pcat deps info <file.pcatlib>              Verify and list dependency library contents
  pcat deps verify <file.pcatlib>            Verify dependency wheel hashes
  Common option aliases: --chunk-kb/-ck, --chunk-mb/-cm, --key/-k, --entry/-e,
                         --profile/-pr, --workers/-w, --exclude/-ex, --dry-run/-dr,
                         --dictionary/-di, --dictionary-file/-df, --backup/-b,
                         --backup-full/-bf
  pcat box up <path_or_pcat> [--key k] [--venv] [-y]
                                            Start project in a box workspace (not an OS sandbox)
  pcat box run <path_or_pcat> [--key k] [--venv] [--keep] [-y] [-- args...]
                                            Run project in a temporary box workspace
  pcat box ps                               List boxes and status
  pcat box logs <id_or_name> [--tail 50]   Show stdout/stderr logs of a box
  pcat box stop <id_or_name>                Stop a running box
  pcat box rm <id_or_name> [--force]        Remove a box and its workspace
  pcat serv start [path_or_pcat] [--name n] [--host h] [--port p] [--key k] [--fg] [-y] [--unblock]
                                            Start mini-server for multi-terminal control
  pcat serv connect <id_or_name>            Connect interactive client terminal to mini-server
  pcat serv exec <id_or_name> <command...>  Run a command on a running mini-server
  pcat serv bg <id_or_name> <command...>    Run a background job with an ID on mini-server
  pcat serv jobs <id_or_name>               List background jobs on mini-server
  pcat serv kill <id_or_name> <job_id>      Kill a background job by ID
  pcat serv job restart <server> <job_id>   Restart a job and keep its ID
  pcat serv job del <server> <job_id>       Stop and delete a job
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

ASCII_ART = r"""
        _..---...,""-._     ,/}/)
     .''        ,      ``..'(/-<
    /   _      {      )         \
   ;   _ `.     `.   <         a(
 ,'   ( \  )      `.  \ __.._ .: y
(  <\_-) )'-.____...\  `._   //-'
 `. `-' /-._)))      `-._)))
   `...'         
"""

BUILTIN_COMMANDS = (
    "pack",
    "profiles",
    "inspect",
    "verify",
    "repair",
    "restore",
    "diff",
    "doctor",
    "dictionary",
    "deps",
    "audit",
    "signing-keygen",
    "publisher-keygen",
    "sign",
    "verify-signature",
    "stamp",
    "verify-stamp",
    "snapshot",
    "vault",
    "clean",
    "compare",
    "duplicates",
    "task",
    "hook",
    "merge",
    "split",
    "plugins",
    "plugin",
    "run",
    "fetch",
    "run-remote",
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
    known_templates = BUILTIN_TEMPLATE_NAMES | set(cfg.custom_templates.keys())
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


def _print_snapshot_changes(changes) -> None:
    if not changes.added and not changes.modified and not changes.deleted:
        print("No changes.")
        return
    for item in changes.added:
        print(f"  + {item['path']} ({item['size']} B)")
    for item in changes.modified:
        print(
            f"  * {item['path']} ({item['current_size']} B -> {item['snapshot_size']} B)"
        )
    for item in changes.deleted:
        print(f"  - {item['path']} ({item['size']} B)")


def _confirm_action(prompt: str) -> bool:
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _confirm_project_launch(action: str) -> bool:
    print(
        "[WARNING] pcat does not sandbox launched code or restrict filesystem access. "
        "It runs with the current user's permissions."
    )
    return _confirm_action(f"{action}?")


def _confirm_server_action(target: str, action: str) -> bool:
    rec = _find_serv(_refresh_serv_statuses(_load_serv_state()), target)
    if rec.unblock:
        return True
    return _confirm_project_launch(action)


def _megabytes_to_kilobytes(value: str) -> int:
    try:
        return int(value) * 1024
    except ValueError as exc:
        raise argparse.ArgumentTypeError("chunk size in MB must be an integer") from exc


def _format_created_at(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "-"
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return f"{value} (invalid timestamp)"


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


def _build_parser(include_plugins: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pcat", add_help=False)
    sub = parser.add_subparsers(dest="command")

    p_pack = sub.add_parser("pack")
    p_pack.add_argument("source", nargs="?", default=None, help="Project directory or file to pack")
    p_pack.add_argument("-o", "--output", default=None, help="Output folder or base .pcat path")
    p_pack.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    pack_chunk_args = p_pack.add_mutually_exclusive_group()
    pack_chunk_args.add_argument(
        "-ck",
        "--chunk-kb",
        dest="chunk_kb",
        type=int,
        default=None,
        metavar="KB",
        help="Split module size in KB (0 or -1 = single chunk)",
    )
    pack_chunk_args.add_argument(
        "-cm",
        "--chunk-mb",
        dest="chunk_kb",
        type=_megabytes_to_kilobytes,
        metavar="MB",
        help="Split module size in MB (1 MB = 1024 KB)",
    )
    p_pack.add_argument("-e", "--entry", default=None, help="Entry point file inside project")
    p_pack.add_argument(
        "-do",
        "--data-only",
        action="store_true",
        help="Mark archive as data-only (cannot be launched via 'pcat run')",
    )
    p_pack.add_argument("-pr", "--profile", default=None, help="Named build profile (dev, release, data, or custom)")
    p_pack.add_argument("-lp", "--list-profiles", action="store_true", help="List build profiles with descriptions")
    p_pack.add_argument("-w", "--workers", type=int, default=None, help="Parallel file reads and hashing (default: CPU count)")
    p_pack.add_argument("-v", "--version", dest="project_version", default=None, help="Project version to record in the archive")
    p_pack.add_argument("-nt", "--note", default=None, help="Release note to record in the archive")
    p_pack.add_argument(
        "-ex",
        "--exclude",
        action="append",
        default=None,
        help="Exclude a relative-path glob (can be specified more than once)",
    )
    p_pack.add_argument(
        "-dr",
        "--dry-run",
        action="store_true",
        help="List included files and estimate packed size without writing an archive",
    )
    p_pack.add_argument(
        "-in",
        "--incremental",
        action="store_true",
        help="Cache per-file compression results for reuse in later builds",
    )
    p_pack.add_argument(
        "-di",
        "--dictionary",
        action="store_true",
        help="Try the bundled .pcatlib word map when it makes the archive smaller",
    )
    p_pack.add_argument(
        "-df",
        "--dictionary-file",
        default=None,
        help="Use this .pcatlib word map (also enables dictionary encoding)",
    )
    pack_backup_args = p_pack.add_mutually_exclusive_group()
    pack_backup_args.add_argument(
        "-b",
        "--backup",
        action="store_true",
        help="Create a key-protected parity backup for repairing up to two module chunks",
    )
    pack_backup_args.add_argument(
        "-bf",
        "--backup-full",
        nargs="?",
        const="embedded",
        default=None,
        choices=("embedded", "alt"),
        help=(
            "Embed a full archive backup in every module; use 'alt' to also copy it "
            "to pcat\\backups on writable volumes"
        ),
    )

    p_dictionary = sub.add_parser("dictionary")
    p_dictionary_sub = p_dictionary.add_subparsers(dest="dictionary_action")
    p_dictionary_info = p_dictionary_sub.add_parser(
        "info",
        help="Show bundled or custom dictionary details",
    )
    p_dictionary_info.add_argument(
        "library",
        nargs="?",
        default=None,
        help="Optional .pcatlib/JSON dictionary path",
    )
    p_dictionary_train = p_dictionary_sub.add_parser(
        "train",
        help="Generate a .pcatlib word map from source files",
    )
    p_dictionary_train.add_argument("source", help="Source file or project directory")
    p_dictionary_train.add_argument("-o", "--output", required=True, help="Output .pcatlib path")
    p_dictionary_train.add_argument(
        "--limit",
        type=int,
        default=25000,
        help=f"Maximum number of dictionary words (1-{MAX_DICTIONARY_WORDS})",
    )
    p_dictionary_train.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Replace an existing output dictionary",
    )

    p_deps = sub.add_parser("deps")
    p_deps_sub = p_deps.add_subparsers(dest="deps_action")
    p_deps_bundle = p_deps_sub.add_parser(
        "bundle",
        help="Bundle Python dependency wheels into a .pcatlib file",
    )
    p_deps_bundle.add_argument("project", help="Project directory")
    p_deps_bundle.add_argument("-o", "--output", required=True, help="Output .pcatlib path")
    p_deps_bundle.add_argument(
        "-r",
        "--requirements",
        default=None,
        help=(
            "Requirements file (defaults to requirements.txt, then pyproject.toml; "
            "otherwise scans .py imports)"
        ),
    )
    p_deps_bundle.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Replace an existing dependency library",
    )
    p_deps_bundle.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Skip matching project paths during automatic .py import scanning (repeatable)",
    )
    for action in ("info", "verify"):
        p_deps_check = p_deps_sub.add_parser(
            action,
            help="Inspect and verify a dependency library",
        )
        p_deps_check.add_argument("library", help="Dependency .pcatlib path")

    sub.add_parser("profiles")

    p_inspect = sub.add_parser("inspect")
    p_inspect.add_argument("archive", help="Path to index .pcat file")
    p_inspect.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    p_inspect.add_argument("-j", "--json", action="store_true", help="Output inspection report as JSON")

    p_verify = sub.add_parser("verify")
    p_verify.add_argument("archive", help="Path to index .pcat file")
    p_verify.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("left", help="First .pcat archive")
    p_diff.add_argument("right", help="Second .pcat archive")
    p_diff.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    p_diff.add_argument("-j", "--json", action="store_true", help="Output comparison report as JSON")

    p_doctor = sub.add_parser("doctor")
    p_doctor.add_argument("-a", "--archive", default=None, help="Optional .pcat archive to verify")
    p_doctor.add_argument("-k", "--key", default=None, help="Obfuscation key for --archive")

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("directory", help="Project directory to inspect")
    p_audit.add_argument(
        "-m",
        "--max-file-mb",
        type=int,
        default=100,
        metavar="MB",
        help="Warn about files larger than this size (default: 100 MB)",
    )
    p_audit.add_argument(
        "-ex",
        "--exclude",
        action="append",
        default=None,
        help="Exclude a relative-path glob (can be specified more than once)",
    )
    p_audit.add_argument("-e", "--entry", default=None, help="Declared entry point to treat as expected")
    p_audit.add_argument("-j", "--json", action="store_true", help="Output audit report as JSON")

    p_keygen = sub.add_parser("signing-keygen")
    p_keygen.add_argument(
        "-o",
        "--output",
        default=str(DEFAULT_SIGNING_KEY_FILE),
        help="Destination key file (default: ~/.pcat/signing.key)",
    )

    p_publisher_keygen = sub.add_parser("publisher-keygen")
    p_publisher_keygen.add_argument(
        "-o",
        "--output",
        default=str(DEFAULT_PUBLISHER_KEY_FILE),
        help="Destination private key (default: ~/.pcat/publisher.key)",
    )
    p_publisher_keygen.add_argument(
        "--public-key",
        default="publisher.pub",
        help="Output public key; pin it in the trusted pcat build",
    )

    p_sign = sub.add_parser("sign")
    p_sign.add_argument("archive", help="Archive index file to sign")
    p_sign.add_argument(
        "-sk",
        "--key-file",
        default=str(DEFAULT_SIGNING_KEY_FILE),
        help="HMAC secret key file (default: ~/.pcat/signing.key)",
    )
    p_sign.add_argument("-sf", "--signature", default=None, help="Signature sidecar output path")
    p_sign.add_argument("-ak", "--archive-key", default=None, help="Archive obfuscation key")

    p_signature_verify = sub.add_parser("verify-signature")
    p_signature_verify.add_argument("archive", help="Archive index file to verify")
    p_signature_verify.add_argument(
        "-sk",
        "--key-file",
        default=str(DEFAULT_SIGNING_KEY_FILE),
        help="HMAC secret key file (default: ~/.pcat/signing.key)",
    )
    p_signature_verify.add_argument("-sf", "--signature", default=None, help="Signature sidecar path")
    p_signature_verify.add_argument("-ak", "--archive-key", default=None, help="Archive obfuscation key")

    p_stamp = sub.add_parser("stamp")
    p_stamp.add_argument("archive", help="Archive index file to stamp")
    p_stamp.add_argument(
        "-sk",
        "--key-file",
        default=str(DEFAULT_PUBLISHER_KEY_FILE),
        help="Publisher Ed25519 private key (default: ~/.pcat/publisher.key)",
    )
    p_stamp.add_argument("-ak", "--archive-key", default=None, help="Archive obfuscation key")

    p_verify_stamp = sub.add_parser("verify-stamp")
    p_verify_stamp.add_argument("archive", help="Archive index file to verify")
    p_verify_stamp.add_argument("-ak", "--archive-key", default=None, help="Archive obfuscation key")

    p_snapshot = sub.add_parser("snapshot")
    snapshot_sub = p_snapshot.add_subparsers(dest="snapshot_action")
    p_snapshot_create = snapshot_sub.add_parser("create")
    p_snapshot_create.add_argument("project", help="Project directory to snapshot")
    p_snapshot_list = snapshot_sub.add_parser("list")
    p_snapshot_list.add_argument("project", help="Project directory")
    p_snapshot_diff = snapshot_sub.add_parser("diff")
    p_snapshot_diff.add_argument("project", help="Project directory")
    p_snapshot_diff.add_argument("-fr", "--from", dest="snapshot_id", required=True, help="Snapshot ID")
    p_snapshot_restore = snapshot_sub.add_parser("restore")
    p_snapshot_restore.add_argument("project", help="Project directory")
    p_snapshot_restore.add_argument("-fr", "--from", dest="snapshot_id", required=True, help="Snapshot ID")
    p_snapshot_restore.add_argument("-pv", "--preview", action="store_true", help="Show changes without restoring")
    p_snapshot_restore.add_argument("-d", "--delete", action="store_true", help="Delete files added after the snapshot")
    p_snapshot_restore.add_argument("-y", "--yes", action="store_true", help="Skip the restore confirmation")

    p_vault = sub.add_parser("vault")
    vault_sub = p_vault.add_subparsers(dest="vault_action")
    p_vault_add = vault_sub.add_parser("add")
    p_vault_add.add_argument("archive", help="Archive index file")
    p_vault_add.add_argument("-k", "--key", default=None, help="Archive key")
    vault_sub.add_parser("list")
    p_vault_find = vault_sub.add_parser("find")
    p_vault_find.add_argument("query", help="Project name, version, or entry ID")
    p_vault_remove = vault_sub.add_parser("remove")
    p_vault_remove.add_argument("entry_id", help="Vault entry ID")
    p_vault_remove.add_argument("-y", "--yes", action="store_true", help="Skip confirmation")

    p_clean = sub.add_parser("clean")
    p_clean.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Directory containing .pcat indexes and modules",
    )
    p_clean.add_argument("-k", "--key", default=None, help="Archive key used to read indexes")
    p_clean.add_argument("-y", "--yes", action="store_true", help="Delete orphaned modules after listing them")
    p_clean.add_argument("-c", "--cache", action="store_true", help="Remove cached incremental-compression data instead")

    p_compare = sub.add_parser("compare")
    p_compare.add_argument("archive", help="Archive index file")
    p_compare.add_argument("directory", help="Project directory to compare")
    p_compare.add_argument("-k", "--key", default=None, help="Archive key")

    p_duplicates = sub.add_parser("duplicates")
    p_duplicates.add_argument("directory", help="Project directory to scan")

    p_task = sub.add_parser("task")
    task_sub = p_task.add_subparsers(dest="task_action")
    p_task_list = task_sub.add_parser("list")
    p_task_list.add_argument("project", nargs="?", default=".", help="Project directory")
    p_task_run = task_sub.add_parser("run")
    p_task_run.add_argument("name", help="Task name from pcat.json")
    p_task_run.add_argument("project", nargs="?", default=".", help="Project directory")
    p_task_run.add_argument("-y", "--yes", action="store_true", help="Run without confirmation")

    p_hook = sub.add_parser("hook")
    hook_sub = p_hook.add_subparsers(dest="hook_action")
    p_hook_add = hook_sub.add_parser("add")
    p_hook_add.add_argument("--project", default=".", help="Project directory")
    p_hook_add.add_argument("name", help="Hook name used as 'pcat <name>'")
    p_hook_add.add_argument(
        "hook_command",
        nargs=argparse.REMAINDER,
        help="Command and arguments, separated from options with '--'",
    )
    p_hook_list = hook_sub.add_parser("list")
    p_hook_list.add_argument("--project", default=".", help="Project directory")
    p_hook_run = hook_sub.add_parser("run")
    p_hook_run.add_argument("--project", default=".", help="Project directory")
    p_hook_run.add_argument("name", help="Hook name")
    p_hook_run.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed to the command")
    p_hook_remove = hook_sub.add_parser("remove")
    p_hook_remove.add_argument("name", help="Hook name")
    p_hook_remove.add_argument("--project", default=".", help="Project directory")

    p_merge = sub.add_parser("merge")
    p_merge.add_argument("output", help="Merged output .pcat path or directory")
    p_merge.add_argument("archives", nargs="+", help="Source .pcat index files to merge")
    p_merge.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    merge_chunk_args = p_merge.add_mutually_exclusive_group()
    merge_chunk_args.add_argument(
        "-ck",
        "--chunk-kb",
        dest="chunk_kb",
        type=int,
        default=None,
        metavar="KB",
        help="Output chunk size in KB",
    )
    merge_chunk_args.add_argument(
        "-cm",
        "--chunk-mb",
        dest="chunk_kb",
        type=_megabytes_to_kilobytes,
        metavar="MB",
        help="Output chunk size in MB (1 MB = 1024 KB)",
    )
    p_merge.add_argument(
        "-oc",
        "--on-conflict",
        default="error",
        choices=["error", "overwrite", "prefix"],
        help="File path conflict strategy across archives",
    )

    p_split = sub.add_parser("split")
    p_split.add_argument("archive", help="Path to index .pcat file to split")
    p_split.add_argument("-o", "--output", default=None, help="Output directory for split .pcat modules")
    p_split.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    p_split.add_argument("-pf", "--per-file", action="store_true", help="Create one .pcat module per packed file")
    p_split.add_argument("-p", "--parts", type=int, default=None, help="Target number of split modules")

    sub.add_parser("plugins")
    p_plugin = sub.add_parser("plugin")
    pl_sub = p_plugin.add_subparsers(dest="plugin_action")
    pl_sub.add_parser("list")
    p_pl_init = pl_sub.add_parser("init")
    p_pl_init.add_argument("name", help="New plugin name")
    p_pl_init.add_argument("-o", "--output", default=None, help="Target plugins folder")

    p_run = sub.add_parser("run")
    p_run.add_argument("archive", help="Path to index .pcat file")
    p_run.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    p_run.add_argument("-e", "--entry", default=None, help="Override entry point file")
    p_run.add_argument("-pr", "--profile", default=None, help="Named run profile from the project's pcat.json")
    p_run.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed to script")

    p_fetch = sub.add_parser("fetch")
    p_fetch.add_argument(
        "source",
        help="GitHub/GitLab repository (owner/repo) or direct HTTPS .pcat index URL",
    )
    p_fetch.add_argument("-o", "--output", default=None, help="Directory for the index and its modules")
    p_fetch.add_argument("-k", "--key", default=None, help="Archive key (defaults to config)")
    p_fetch.add_argument("--tag", default=None, help="Release tag (defaults to the latest release)")
    p_fetch.add_argument("--asset", default=None, help="Index .pcat asset when the release has multiple archives")
    p_fetch.add_argument(
        "--token-env",
        default=None,
        help="Environment variable containing a GitHub/GitLab API token",
    )

    p_run_remote = sub.add_parser("run-remote")
    p_run_remote.add_argument(
        "source",
        help="GitHub/GitLab repository (owner/repo) or direct HTTPS .pcat index URL",
    )
    p_run_remote.add_argument("-k", "--key", default=None, help="Archive key (defaults to config)")
    p_run_remote.add_argument("-e", "--entry", default=None, help="Override the archive entry point")
    p_run_remote.add_argument("-pr", "--profile", default=None, help="Named run profile from the archive")
    p_run_remote.add_argument("--tag", default=None, help="Release tag (defaults to the latest release)")
    p_run_remote.add_argument("--asset", default=None, help="Index .pcat asset when the release has multiple archives")
    p_run_remote.add_argument(
        "--token-env",
        default=None,
        help="Environment variable containing a GitHub/GitLab API token",
    )
    p_run_remote.add_argument("-y", "--yes", action="store_true", help="Skip the run confirmation")
    p_run_remote.add_argument(
        "extra_args",
        nargs="*",
        help="Arguments passed to the archive entry point after '--'",
    )

    p_unpack = sub.add_parser("unpack")
    p_unpack.add_argument("archive", help="Path to index .pcat file")
    p_unpack.add_argument("-o", "--output", default=None, help="Destination directory")
    p_unpack.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")
    p_unpack.add_argument(
        "-i",
        "--include",
        action="append",
        default=None,
        help="Extract matching relative-path glob (can be specified more than once)",
    )

    p_repair = sub.add_parser("repair")
    p_repair.add_argument(
        "archive",
        help="Archive index whose module chunk needs repair",
    )
    p_repair.add_argument(
        "-k",
        "--key",
        default=None,
        help="Archive key (defaults to configured default_key)",
    )
    p_repair.add_argument(
        "-b",
        "--backup",
        default=None,
        help="Parity backup path (default: backup_pcat/<project>.backup)",
    )

    p_restore = sub.add_parser("restore")
    p_restore.add_argument(
        "backup",
        help="Full-backup module or .backup file",
    )
    p_restore.add_argument(
        "-o",
        "--output",
        default=None,
        help="Directory for the restored index and module files",
    )
    p_restore.add_argument(
        "-k",
        "--key",
        default=None,
        help="Archive key (defaults to configured default_key)",
    )

    p_info = sub.add_parser("info")
    p_info.add_argument("archive", help="Path to index .pcat file")
    p_info.add_argument("-k", "--key", default=None, help="Obfuscation key (defaults to config)")

    p_box = sub.add_parser("box")
    box_sub = p_box.add_subparsers(dest="box_action")
    p_box_up = box_sub.add_parser("up")
    p_box_up.add_argument("source", help="Project directory or .pcat archive")
    p_box_up.add_argument("-k", "--key", default=None, help="Obfuscation key for .pcat")
    p_box_up.add_argument("-ve", "--venv", action="store_true", help="Create isolated venv and install requirements.txt")
    p_box_up.add_argument("-y", "--yes", action="store_true", help="Skip the launch confirmation")

    p_box_run = box_sub.add_parser("run")
    p_box_run.add_argument("source", help="Project directory or .pcat archive")
    p_box_run.add_argument("-k", "--key", default=None, help="Obfuscation key for .pcat")
    p_box_run.add_argument("-ve", "--venv", action="store_true", help="Create isolated venv and install requirements.txt")
    p_box_run.add_argument("-kp", "--keep", action="store_true", help="Keep workspace copy after run")
    p_box_run.add_argument("-y", "--yes", action="store_true", help="Skip the launch confirmation")
    p_box_run.add_argument("extra_args", nargs=argparse.REMAINDER, help="Arguments passed to entry")

    box_sub.add_parser("ps")
    p_box_logs = box_sub.add_parser("logs")
    p_box_logs.add_argument("target", help="Box ID or name")
    p_box_logs.add_argument("-t", "--tail", type=int, default=50, help="Number of last log lines")
    p_box_stop = box_sub.add_parser("stop")
    p_box_stop.add_argument("target", help="Box ID or name")
    p_box_rm = box_sub.add_parser("rm")
    p_box_rm.add_argument("target", help="Box ID or name")
    p_box_rm.add_argument("-f", "--force", action="store_true", help="Force stop and remove running box")

    p_serv = sub.add_parser("serv")
    serv_sub = p_serv.add_subparsers(dest="serv_action")
    p_serv_start = serv_sub.add_parser("start")
    p_serv_start.add_argument("source", nargs="?", default=None, help="Optional project directory or .pcat archive")
    p_serv_start.add_argument("-n", "--name", default=None, help="Mini-server name")
    p_serv_start.add_argument("-ho", "--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_serv_start.add_argument("-p", "--port", type=int, default=0, help="Bind port (0 = auto)")
    p_serv_start.add_argument("-k", "--key", default=None, help="Obfuscation key for .pcat")
    p_serv_start.add_argument("-fg", "--fg", action="store_true", help="Run server in foreground")
    p_serv_start.add_argument("-y", "--yes", action="store_true", help="Skip the launch confirmation")
    p_serv_start.add_argument("-ub", "--unblock", action="store_true", help="Disable confirmations for this server")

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

    p_serv_job = serv_sub.add_parser("job")
    job_sub = p_serv_job.add_subparsers(dest="job_action")
    p_serv_job_restart = job_sub.add_parser("restart")
    p_serv_job_restart.add_argument("target", help="Server ID or name")
    p_serv_job_restart.add_argument("job_id", help="Job ID (e.g. job_1)")
    p_serv_job_del = job_sub.add_parser("del")
    p_serv_job_del.add_argument("target", help="Server ID or name")
    p_serv_job_del.add_argument("job_id", help="Job ID (e.g. job_1)")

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
    p_serv_logs.add_argument("-t", "--tail", type=int, default=50, help="Number of last log lines")

    p_serv_follow = serv_sub.add_parser("follow")
    p_serv_follow.add_argument("target", help="Server ID or name")
    p_serv_follow.add_argument("-t", "--tail", type=int, default=20, help="Initial tail lines count")

    p_serv_stop = serv_sub.add_parser("stop")
    p_serv_stop.add_argument("target", help="Server ID or name")

    p_serv_rm = serv_sub.add_parser("rm")
    p_serv_rm.add_argument("targets", nargs="+")
    p_serv_rm.add_argument("-kf", "--keep-files", action="store_true")

    p_serv_procs = serv_sub.add_parser("procs")
    p_serv_procs.add_argument("-ka", "--kill-all", action="store_true")

    p_serv_del = serv_sub.add_parser("del", help="Delete a mini-server after confirmation")
    p_serv_del.add_argument("target", help="Server ID or name")
    p_serv_del.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_serv_del.add_argument("-kf", "--keep-files", action="store_true", help="Keep server directory on disk")
    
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

    if include_plugins:
        mgr = get_plugin_manager()
        for cmd_name, reg_cmd in sorted(mgr.commands.items()):
            if cmd_name in BUILTIN_COMMANDS:
                continue
            p_ext = sub.add_parser(cmd_name, help=reg_cmd.help)
            if reg_cmd.parser_setup is not None:
                reg_cmd.parser_setup(p_ext)

    return parser


def main(argv: list[str] | None = None) -> int:
    cleanup_stale_run_workspaces()
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(f"{ASCII_ART}v{version}")
        return 0
    if len(args) == 1 and args[0] in ("-h", "--help", "/?"):
        print(f"{ASCII_ART}{HELP_TEXT.strip()}")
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

    mgr = None if args[0] == "doctor" else get_plugin_manager()
    known_cmds = BUILTIN_COMMANDS + (tuple(mgr.commands.keys()) if mgr is not None else ())
    if (
        args[0] not in known_cmds
        and not args[0].startswith("-")
        and (Path.cwd() / "pcat.json").is_file()
    ):
        try:
            if args[0] in get_hooks():
                return run_hook(args[0], args[1:])
        except Exception as exc:
            print(f"[ERR] {exc}")
            return 1
    if args[0] in known_cmds:
        parser = _build_parser(include_plugins=mgr is not None)
        try:
            ns = parser.parse_args(args)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0
        try:
            if ns.command == "plugins":
                return _print_plugins()

            if ns.command == "dictionary":
                if ns.dictionary_action == "info":
                    words, words_id = load_dictionary(ns.library)
                    print(
                        f"Dictionary    : "
                        f"{Path(ns.library).resolve() if ns.library else 'bundled dictionary.pcatlib'}"
                    )
                    print(f"Format        : {DICTIONARY_FORMAT}")
                    print(f"Words         : {len(words)}")
                    print(f"SHA-256       : {words_id}")
                    return 0
                if ns.dictionary_action == "train":
                    output_path = train_dictionary(
                        ns.source,
                        ns.output,
                        limit=ns.limit,
                        force=ns.force,
                    )
                    words, words_id = load_dictionary(output_path)
                    print(f"[DICTIONARY CREATED] {output_path}")
                    print(f"Words         : {len(words)}")
                    print(f"SHA-256       : {words_id}")
                    return 0
                print("[ERR] Usage: pcat dictionary {info|train <path> -o <file.pcatlib>}")
                return 1

            if ns.command == "deps":
                if ns.deps_action == "bundle":
                    def report_scan(report: dict[str, Any]) -> None:
                        print(
                            f"[AUTO-SCAN] {report['files_scanned']} Python file(s); "
                            f"{len(report['imports'])} import(s)"
                        )
                        for requirement in report["requirements"]:
                            print(f"[FOUND] {requirement}")
                        for warning in report["warnings"]:
                            print(f"[WARN] {warning}")

                    library = bundle_dependencies(
                        ns.project,
                        ns.output,
                        requirements_file=ns.requirements,
                        force=ns.force,
                        on_scan=report_scan,
                        exclude_patterns=ns.exclude,
                    )
                    print(f"[DEPENDENCIES BUNDLED] {library['path']}")
                    print(f"Packages      : {library['wheel_count']}")
                    print(f"Wheel bytes   : {library['wheel_bytes']}")
                    if not library["manifest"].get("complete", True):
                        print(
                            "[WARN] This dependency library may be incomplete; "
                            "review the import warnings above."
                        )
                    print(
                        "Target        : "
                        f"Python {library['manifest']['python_version']} / "
                        f"{library['manifest']['platform']}"
                    )
                    return 0
                if ns.deps_action in {"info", "verify"}:
                    library = inspect_dependency_library(ns.library)
                    if ns.deps_action == "info":
                        manifest = library["manifest"]
                        print(f"Library       : {library['path']}")
                        print(f"Format        : {manifest['format']}")
                        print(
                            f"Target        : Python {manifest['python_version']} / "
                            f"{manifest['platform']}"
                        )
                        print(f"Packages      : {library['wheel_count']}")
                        print(f"Wheel bytes   : {library['wheel_bytes']}")
                        if not manifest.get("complete", True):
                            print("Status        : incomplete (some imports were unresolved)")
                            scan = manifest.get("dependency_scan", {})
                            for warning in scan.get("warnings", []):
                                print(f"  [WARN] {warning}")
                        else:
                            print("Status        : complete")
                        for package in library["packages"]:
                            print(f"  {package['name']}=={package['version']}")
                    else:
                        status = (
                            "; import scan incomplete"
                            if not library["manifest"].get("complete", True)
                            else ""
                        )
                        print(
                            f"[DEPENDENCY LIBRARY VALID] {library['path']} "
                            f"({library['wheel_count']} wheel(s){status})"
                        )
                    return 0
                print("[ERR] Usage: pcat deps {bundle|info|verify} ...")
                return 1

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
                if ns.dry_run:
                    preview, used_profile, output_base = preview_with_profile(
                        source_path=ns.source,
                        profile_name=ns.profile,
                        output_base=ns.output,
                        key=ns.key,
                        chunk_size_kb=ns.chunk_kb,
                        entry_point=ns.entry,
                        executable=exec_flag,
                        exclude_patterns=ns.exclude,
                        workers=ns.workers,
                        project_version=ns.project_version,
                        note=ns.note,
                        incremental=ns.incremental,
                        dictionary=ns.dictionary_file or ns.dictionary,
                    )
                    target = (
                        Path(output_base).resolve()
                        if output_base is not None
                        else (Path.cwd() / "dist_pcat")
                    )
                    output_index = (
                        target
                        if target.suffix.lower() == ".pcat"
                        else target / f"{preview.project}.pcat"
                    )
                    print(f"[DRY RUN] Output index : {output_index}")
                    if used_profile:
                        print(f"[DRY RUN] Profile     : {used_profile}")
                    print(f"[DRY RUN] Files       : {len(preview.files)}")
                    for rel_path, file_size in preview.files:
                        print(f"  - {rel_path} ({file_size} B)")
                    print(f"[DRY RUN] Raw size    : {preview.raw_bytes} B")
                    print(f"[DRY RUN] Compressed  : {preview.compressed_bytes} B")
                    print(
                        f"[DRY RUN] Dictionary  : "
                        f"{'used' if preview.dictionary_used else 'not used'}"
                    )
                    print(
                        f"[DRY RUN] Est. archive: ~{preview.estimated_packed_bytes} B "
                        f"({preview.chunk_count} module(s))"
                    )
                    if ns.backup_full is not None:
                        estimated_full_size = preview.estimated_packed_bytes * (
                            preview.chunk_count + 1
                        )
                        print(
                            f"[DRY RUN] Est. with full backup: ~{estimated_full_size} B "
                            "(one full archive copy embedded per module)"
                        )
                    print(
                        f"[DRY RUN] Executable  : "
                        f"{'yes' if preview.executable else 'no (data-only)'}"
                    )
                    print(f"[DRY RUN] Entry point : {preview.entry_point or '-'}")
                    return 0

                res, used_profile = pack_with_profile(
                    source_path=ns.source,
                    profile_name=ns.profile,
                    output_base=ns.output,
                    key=ns.key,
                    chunk_size_kb=ns.chunk_kb,
                    entry_point=ns.entry,
                    executable=exec_flag,
                    exclude_patterns=ns.exclude,
                    workers=ns.workers,
                    project_version=ns.project_version,
                    note=ns.note,
                    incremental=ns.incremental,
                    dictionary=ns.dictionary_file or ns.dictionary,
                    create_backup=ns.backup,
                    full_backup=ns.backup_full,
                )
                print(f"[PACKED] Index      : {res.index_path}")
                if used_profile:
                    print(f"[PACKED] Profile    : {used_profile}")
                print(f"[PACKED] Modules    : {len(res.chunk_paths)} file(s)")
                print(f"[PACKED] Files      : {res.file_count}")
                print(f"[PACKED] Executable : {'yes' if res.executable else 'no (data-only)'}")
                print(f"[PACKED] Entry point: {res.entry_point or '-'}")
                print(
                    f"[PACKED] Dictionary : "
                    f"{'used' if res.dictionary_used else 'not used'}"
                )
                if res.backup_path is not None:
                    print(f"[PACKED] Backup    : {res.backup_path}")
                    backup_ratio = res.backup_path.stat().st_size / max(1, res.packed_bytes)
                    if backup_ratio > BACKUP_SIZE_WARNING_RATIO:
                        print(
                            "[WARN] Backup is "
                            f"{backup_ratio:.0%} of the .pcat bundle; smaller chunks "
                            "can reduce parity-backup size."
                        )
                for path in res.full_backup_paths:
                    print(f"[PACKED] Full backup: {path}")
                for warning in res.full_backup_warnings:
                    print(f"[WARN] Full backup copy skipped on {warning}")
                if ns.backup_full is not None:
                    print(
                        "[PACKED] Full recovery data embedded in "
                        f"{len(res.chunk_paths)} module(s)"
                    )
                print(f"[PACKED] Size       : {res.raw_bytes} B -> {res.packed_bytes} B")
                return 0

            if ns.command == "diff":
                report = diff_archives(ns.left, ns.right, key=ns.key)
                if ns.json:
                    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
                    return 0

                print(f"Left archive  : {report.left_archive}")
                print(f"Right archive : {report.right_archive}")
                if report.only_left:
                    print("Only in left:")
                    for item in report.only_left:
                        print(f"  - {item['path']} ({item['size']} B, sha256={item['sha256']})")
                if report.only_right:
                    print("Only in right:")
                    for item in report.only_right:
                        print(f"  + {item['path']} ({item['size']} B, sha256={item['sha256']})")
                if report.changed:
                    print("Changed:")
                    for item in report.changed:
                        print(
                            f"  * {item['path']}: {item['left_size']} B -> {item['right_size']} B"
                        )
                        print(f"      left  sha256={item['left_sha256']}")
                        print(f"      right sha256={item['right_sha256']}")
                print(f"Unchanged files: {report.unchanged_count}")
                if not report.only_left and not report.only_right and not report.changed:
                    print("No file-content differences.")
                return 0

            if ns.command == "doctor":
                report = run_doctor(archive=ns.archive, key=ns.key)
                for check in report.checks:
                    print(f"[{check.status}] {check.name}: {check.message}")
                return 0 if report.ok else 1

            if ns.command == "audit":
                if ns.max_file_mb < 1:
                    raise ValueError("--max-file-mb must be a positive integer")
                report = audit_project(
                    ns.directory,
                    max_file_bytes=ns.max_file_mb * 1024 * 1024,
                    exclude_patterns=ns.exclude,
                    entry_point=ns.entry,
                )
                if ns.json:
                    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
                else:
                    print(f"Project      : {report.root}")
                    print(f"Files scanned: {report.files_scanned}")
                    print(f"Large-file limit: {report.max_file_bytes} B")
                    if not report.findings:
                        print("No audit findings.")
                    for finding in report.findings:
                        print(
                            f"[{finding.severity}] {finding.code}: "
                            f"{finding.path} — {finding.message}"
                        )
                    print(f"Findings     : {len(report.findings)}")
                return 1 if report.has_errors else 0

            if ns.command == "signing-keygen":
                key_path = generate_signing_key(ns.output)
                print(f"[KEY GENERATED] {key_path}")
                print("Keep this key private and provide the same key file to signature verifiers.")
                return 0

            if ns.command == "publisher-keygen":
                private_path, public_path = generate_publisher_keypair(
                    ns.output,
                    ns.public_key,
                )
                print(f"[PRIVATE KEY] {private_path}")
                print(f"[PUBLIC KEY]  {public_path}")
                print(
                    "Pin the public key in the pcat build used by verifiers; "
                    "keep the private key private."
                )
                return 0

            if ns.command == "sign":
                signature_path = sign_archive(
                    ns.archive,
                    key_file=ns.key_file,
                    signature_file=ns.signature,
                    archive_key=ns.archive_key,
                )
                print(f"[SIGNED] {ns.archive}")
                print(f"[SIGNATURE] {signature_path}")
                return 0

            if ns.command == "verify-signature":
                valid = verify_archive_signature(
                    ns.archive,
                    key_file=ns.key_file,
                    signature_file=ns.signature,
                    archive_key=ns.archive_key,
                )
                if valid:
                    print(f"[SIGNATURE VALID] {ns.archive}")
                    return 0
                print(f"[SIGNATURE INVALID] {ns.archive}")
                return 1

            if ns.command == "stamp":
                stamp_path = stamp_archive(
                    ns.archive,
                    private_key_file=ns.key_file,
                    archive_key=ns.archive_key,
                )
                _, _, stamped_manifest = read_manifest(
                    stamp_path,
                    key=ns.archive_key,
                )
                print(f"[STAMPED] {stamp_path}")
                print(
                    f"[OFFSET] "
                    f"{stamped_manifest['publisher_signature']['offset']}"
                )
                return 0

            if ns.command == "verify-stamp":
                valid = verify_archive_stamp(
                    ns.archive,
                    archive_key=ns.archive_key,
                )
                if valid:
                    print(f"[TRUSTED STAMP VALID] {ns.archive}")
                    return 0
                print(f"[STAMP INVALID] {ns.archive}")
                return 1

            if ns.command == "snapshot":
                if ns.snapshot_action == "create":
                    record = create_snapshot(ns.project)
                    print(
                        f"[SNAPSHOT] {record.snapshot_id} "
                        f"({record.file_count} file(s), {record.total_bytes} B)"
                    )
                    return 0

                if ns.snapshot_action == "list":
                    records = list_snapshots(ns.project)
                    if not records:
                        print("No snapshots found.")
                        return 0
                    for record in records:
                        print(
                            f"{record.snapshot_id}  {record.created_at}  "
                            f"{record.file_count} file(s)  {record.total_bytes} B"
                        )
                    return 0
                if ns.snapshot_action == "diff":
                    changes = compare_snapshot(ns.project, ns.snapshot_id)
                    _print_snapshot_changes(changes)
                    return 0
                if ns.snapshot_action == "restore":
                    changes = restore_snapshot(
                        ns.project,
                        ns.snapshot_id,
                        delete_extra=ns.delete,
                        preview=True,
                    )
                    print("Restore plan:")
                    for item in changes.deleted:
                        print(f"  + restore {item['path']} ({item['size']} B)")
                    for item in changes.modified:
                        print(
                            f"  * replace {item['path']} "
                            f"({item['current_size']} B -> {item['snapshot_size']} B)"
                        )
                    if ns.delete:
                        for item in changes.added:
                            print(f"  - delete {item['path']} ({item['size']} B)")
                    elif changes.added:
                        print(f"  = keep {len(changes.added)} file(s) created after this snapshot")
                    if ns.preview:
                        return 0
                    if not changes.deleted and not changes.modified and not (ns.delete and changes.added):
                        print("Project already matches this snapshot.")
                        return 0
                    if not ns.yes and not _confirm_action("Apply this restore plan?"):
                        print("Restore cancelled.")
                        return 1
                    restore_snapshot(
                        ns.project,
                        ns.snapshot_id,
                        delete_extra=ns.delete,
                    )
                    print("[RESTORED] Snapshot applied.")
                    return 0
                print("[ERR] Usage: pcat snapshot {create|list|diff|restore} ...")
                return 1

            if ns.command == "vault":
                if ns.vault_action == "add":
                    record = add_to_vault(ns.archive, key=ns.key)
                    print(
                        f"[VAULT ADDED] {record['id']}  {record['project']} "
                        f"({record['files']} file(s), {record['size']} B)"
                    )
                    return 0
                if ns.vault_action in ("list", "find"):
                    records = list_vault(ns.query if ns.vault_action == "find" else None)
                    if not records:
                        print("No matching archives found.")
                        return 0
                    for record in records:
                        version_label = f" v{record['version']}" if record.get("version") else ""
                        print(
                            f"{record['id']}  {record['project']}{version_label}  "
                            f"{record['files']} file(s)  {record['size']} B"
                        )
                    return 0
                if ns.vault_action == "remove":
                    matches = [item for item in list_vault() if item["id"] == ns.entry_id]
                    if not matches:
                        raise KeyError(f"Vault entry not found: {ns.entry_id}")
                    if not ns.yes and not _confirm_action(
                        f"Remove {matches[0]['project']} ({ns.entry_id}) from the local vault?"
                    ):
                        print("Removal cancelled.")
                        return 1
                    remove_from_vault(ns.entry_id)
                    print(f"[VAULT REMOVED] {ns.entry_id}")
                    return 0
                print("[ERR] Usage: pcat vault {add|list|find|remove} ...")
                return 1

            if ns.command == "clean":
                if ns.cache:
                    file_count, size_bytes = pack_cache_stats()
                    print(f"Incremental pack cache: {file_count} file(s), {size_bytes} B")
                    if not file_count:
                        return 0
                    if not ns.yes:
                        print("Nothing deleted. Pass --yes to clear the cache.")
                        return 0
                    clear_pack_cache()
                    print("[CLEANED] Incremental pack cache removed.")
                    return 0
                orphaned = find_orphaned_chunks(ns.directory, key=ns.key)
                if not orphaned:
                    print("No orphaned .pcat modules found.")
                    return 0
                print(f"Orphaned module(s) in {Path(ns.directory).resolve()}:")
                for path in orphaned:
                    print(f"  {path.name} ({path.stat().st_size} B)")
                if not ns.yes:
                    print("Nothing deleted. Pass --yes to remove the listed modules.")
                    return 0
                for path in orphaned:
                    path.unlink()
                print(f"[CLEANED] Removed {len(orphaned)} orphaned module(s).")
                return 0

            if ns.command == "compare":
                report = compare_archive_to_directory(ns.archive, ns.directory, key=ns.key)
                print(f"Archive   : {report.archive}")
                print(f"Directory : {report.directory}")
                if report.only_archive:
                    print("Only in archive:")
                    for item in report.only_archive:
                        print(f"  - {item['path']} ({item['size']} B)")
                if report.only_directory:
                    print("Only in directory:")
                    for item in report.only_directory:
                        print(f"  + {item['path']} ({item['size']} B)")
                if report.changed:
                    print("Changed:")
                    for item in report.changed:
                        print(
                            f"  * {item['path']}: {item['archive_size']} B -> "
                            f"{item['directory_size']} B"
                        )
                print(f"Unchanged files: {report.unchanged_count}")
                return 0

            if ns.command == "duplicates":
                groups = find_duplicate_files(ns.directory)
                if not groups:
                    print("No duplicate files found.")
                    return 0
                for group in groups:
                    print(f"{group[0]['size']} B  sha256={group[0]['sha256']}")
                    for item in group:
                        print(f"  {item['path']}")
                print(f"Duplicate groups: {len(groups)}")
                return 0

            if ns.command == "task":
                if ns.task_action == "list":
                    tasks = get_tasks(ns.project)
                    if not tasks:
                        print("No tasks configured in pcat.json.")
                        return 0
                    for name, commands in sorted(tasks.items()):
                        rendered = " && ".join(" ".join(command) for command in commands)
                        print(f"{name}: {rendered}")
                    return 0
                if ns.task_action == "run":
                    tasks = get_tasks(ns.project)
                    if ns.name not in tasks:
                        raise KeyError(f"Task not found: {ns.name}")
                    commands = tasks[ns.name]
                    print(f"Task '{ns.name}' will run {len(commands)} command(s):")
                    for command in commands:
                        print(f"  {' '.join(command)}")
                    if not ns.yes and not _confirm_action("Run this configured task?"):
                        print("Task cancelled.")
                        return 1
                    return run_task(ns.project, ns.name)
                print("[ERR] Usage: pcat task {list|run <name> [project]}")
                return 1

            if ns.command == "hook":
                if ns.hook_action == "add":
                    command = (
                        ns.hook_command[1:]
                        if ns.hook_command[:1] == ["--"]
                        else ns.hook_command
                    )
                    if not command:
                        raise ValueError("Provide a command after '--'")
                    reserved = BUILTIN_COMMANDS + (
                        tuple(mgr.commands.keys()) if mgr is not None else ()
                    )
                    if ns.name in reserved or ns.name == "new":
                        raise ValueError(f"Hook name conflicts with a pcat command: {ns.name}")
                    add_hook(ns.name, command, ns.project)
                    print(f"[HOOK ADDED] {ns.name}")
                    return 0
                if ns.hook_action == "list":
                    hooks = get_hooks(ns.project)
                    if not hooks:
                        print("No hooks configured in pcat.json.")
                        return 0
                    for name, command in sorted(hooks.items()):
                        print(f"{name}: {' '.join(command)}")
                    return 0
                if ns.hook_action == "run":
                    extra_args = (
                        ns.extra_args[1:]
                        if ns.extra_args[:1] == ["--"]
                        else ns.extra_args
                    )
                    return run_hook(ns.name, extra_args, ns.project)
                if ns.hook_action == "remove":
                    remove_hook(ns.name, ns.project)
                    print(f"[HOOK REMOVED] {ns.name}")
                    return 0
                print("[ERR] Usage: pcat hook {add|list|run|remove} ...")
                return 1

            if ns.command == "verify":
                rep = inspect_archive(ns.archive, key=ns.key)
                if rep.ok:
                    print(
                        f"[VERIFIED] {rep.index_path} "
                        f"({len(rep.files)} file(s), {len(rep.chunks)} chunk(s))"
                    )
                    return 0
                print(f"[VERIFY FAILED] {rep.index_path}")
                for issue in rep.issues:
                    print(f"  [ERR] {issue}")
                return 1

            if ns.command == "inspect":
                rep = inspect_archive(ns.archive, key=ns.key)
                if ns.json:
                    print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
                    return 0 if rep.ok else 1
                print(f"Archive     : {rep.index_path}")
                print(f"Project     : {rep.project}")
                print(f"Version     : {rep.project_version or '-'}")
                if rep.note:
                    print(f"Note        : {rep.note}")
                print(f"Created     : {_format_created_at(rep.created_at)}")
                print(f"Profile     : {rep.profile or '-'}")
                print(f"Executable  : {'yes' if rep.executable else 'no (data-only)'}")
                print(f"Entry point : {rep.entry_point or '-'}")
                print(
                    f"Sizes       : raw={rep.raw_bytes} B | compressed={rep.compressed_bytes} B | "
                    f"index={rep.index_bytes} B | chunks={rep.chunks_total_bytes} B | "
                    f"archive={rep.archive_bytes} B"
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
                    estimate_mark = "~" if f_item["compressed_size_is_estimate"] else ""
                    ratio = (
                        f"{f_item['compression_percent']}%"
                        if f_item["compression_percent"] is not None
                        else "n/a"
                    )
                    actual_size = f_item["actual_size"]
                    raw_size = f"{f_item['size']} B"
                    if actual_size is not None and actual_size != f_item["size"]:
                        raw_size += f" (actual {actual_size} B)"
                    hash_text = f"sha256={f_item['sha256'][:12]}..."
                    if f_item["actual_sha256"] and f_item["actual_sha256"] != f_item["sha256"]:
                        hash_text += f" actual={f_item['actual_sha256'][:12]}..."
                    print(
                        f"  - {f_item['path']:<32} raw={raw_size} "
                        f"compressed={estimate_mark}{f_item['compressed_size']} B "
                        f"({ratio}) [{f_item['status']}] "
                        f"{hash_text}"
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
                    run_profile=ns.profile,
                )
            if ns.command == "fetch":
                index_path = fetch_archive(
                    ns.source,
                    output_dir=ns.output,
                    key=ns.key,
                    asset_name=ns.asset,
                    tag=ns.tag,
                    token_env=ns.token_env,
                )
                print(f"[VERIFIED] {index_path}")
                return 0
            if ns.command == "run-remote":
                if not ns.yes and not _confirm_project_launch(
                    f"Download and run archive from '{ns.source}'"
                ):
                    print("Remote run cancelled.")
                    return 1
                if ns.yes:
                    print(
                        "[WARNING] pcat does not sandbox launched code or restrict "
                        "filesystem access. It runs with the current user's permissions."
                    )
                forwarded = list(ns.extra_args)
                if forwarded and forwarded[0] == "--":
                    forwarded = forwarded[1:]
                with tempfile.TemporaryDirectory(
                    prefix=f"pcat_remote_run_{os.getpid()}_"
                ) as temporary:
                    index_path = fetch_archive(
                        ns.source,
                        output_dir=temporary,
                        key=ns.key,
                        asset_name=ns.asset,
                        tag=ns.tag,
                        token_env=ns.token_env,
                        announce=False,
                    )
                    print(f"[VERIFIED] Downloaded remote archive: {ns.source}")
                    return run_project(
                        index_file=index_path,
                        key=ns.key,
                        entry_override=ns.entry,
                        extra_args=forwarded,
                        run_profile=ns.profile,
                    )
            if ns.command == "unpack":
                out_dir, count = unpack_project(
                    index_file=ns.archive,
                    target_dir=ns.output,
                    key=ns.key,
                    include_patterns=ns.include,
                )
                print(f"[UNPACKED] {count} file(s) extracted to: {out_dir}")
                return 0
            if ns.command == "repair":
                repaired_chunks = repair_archive_chunk(
                    ns.archive,
                    key=ns.key,
                    backup_file=ns.backup,
                )
                if repaired_chunks:
                    for chunk_path in repaired_chunks:
                        print(f"[REPAIRED] Module chunk restored: {chunk_path}")
                else:
                    print("[REPAIR] All module chunks are already valid.")
                return 0
            if ns.command == "restore":
                index_path, restored_paths = restore_full_backup(
                    ns.backup,
                    target_directory=ns.output,
                    key=ns.key,
                )
                print(f"[RESTORED] Index   : {index_path}")
                print(
                    f"[RESTORED] Modules : "
                    f"{len(restored_paths) - 1} file(s) in {index_path.parent}"
                )
                return 0
            if ns.command == "info":
                idx_path, _, manifest = read_manifest(ns.archive, key=ns.key)
                chunk_header_bytes = len(MAGIC_CHUNK) + 8
                declared_module_bytes = 0
                for chunk in manifest.get("chunks", []):
                    declared_size = int(chunk.get("size", 0)) + chunk_header_bytes
                    try:
                        chunk_path = _safe_child_path(
                            idx_path.parent,
                            str(chunk.get("file", "")),
                        )
                    except ValueError:
                        chunk_path = None
                    declared_module_bytes += (
                        chunk_path.stat().st_size
                        if chunk_path is not None and chunk_path.is_file()
                        else declared_size
                    )
                print(f"Archive     : {idx_path}")
                print(f"Project     : {manifest['project']}")
                print(f"Version     : {manifest.get('project_version') or '-'}")
                if manifest.get("note"):
                    print(f"Note        : {manifest['note']}")
                print(f"Created     : {_format_created_at(manifest.get('created_at'))}")
                print(f"Executable  : {'yes' if manifest.get('executable', True) else 'no (data-only)'}")
                print(f"Entry point : {manifest.get('entry_point') or '-'}")
                print(f"Modules     : {len(manifest['chunks'])} (.pcat)")
                print(f"Files       : {len(manifest['files'])}")
                print(f"Raw size    : {manifest.get('raw_size', 0)} B")
                print(f"Compressed  : {manifest.get('compressed_size', 0)} B")
                print(
                    f"Bundle size : {idx_path.stat().st_size + declared_module_bytes} B "
                    "(index + declared modules)"
                )
                return 0
            if ns.command == "box":
                if ns.box_action == "up":
                    if not ns.yes and not _confirm_project_launch("Start project code in a box"):
                        return 1
                    rec = box_up(ns.source, key=ns.key, use_venv=ns.venv)
                    print(f"[BOX UP] {rec.box_id} ({rec.name}) PID={rec.pid} entry={rec.entry}")
                    return 0
                if ns.box_action == "run":
                    if not ns.yes and not _confirm_project_launch("Run project code in a box"):
                        return 1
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
                    print(
                        "[WARNING] The mini-server RPC has no authentication. Keep the default "
                        "loopback host unless the network is trusted."
                    )
                    if ns.unblock:
                        print(
                            "[WARNING] --unblock disables pcat confirmations for this server; "
                            "it does not sandbox the process or restrict filesystem access."
                        )
                    elif not ns.yes and not _confirm_project_launch("Start the server and run its project code"):
                        return 1
                    rec = serv_start(
                        source_path=ns.source,
                        name=ns.name,
                        host=ns.host,
                        port=ns.port,
                        key=ns.key,
                        foreground=ns.fg,
                        unblock=ns.unblock,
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
                    if not _confirm_server_action(ns.target, "Execute a command on the server"):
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
                    if not _confirm_server_action(ns.target, "Start a background process on the server"):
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
                if ns.serv_action == "job":
                    if ns.job_action == "restart":
                        if not _confirm_server_action(ns.target, "Restart a background process on the server"):
                            return 1
                        res = serv_bg_restart(ns.target, ns.job_id)
                    elif ns.job_action == "del":
                        res = serv_bg_delete(ns.target, ns.job_id)
                    else:
                        print("[ERR] Usage: pcat serv job {restart|del} <server> <job_id>")
                        return 1
                    print(res.get("message", res))
                    return 0 if res.get("ok") else 1
                if ns.serv_action == "snap":
                    if ns.snap_action == "restore" and not _confirm_server_action(
                        ns.target, "Restore a server snapshot"
                    ):
                        return 1
                    res = serv_snap(ns.target, ns.snap_action, ns.snap_name)
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0 if res.get("ok", True) else 1
                if ns.serv_action == "push":
                    if not _confirm_server_action(ns.target, "Push a local file to the server"):
                        return 1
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

            if mgr is not None and ns.command in mgr.commands:
                return int(mgr.commands[ns.command].handler(ns))
        except Exception as exc:
            print(f"[ERR] {exc}")
            return 1

    print(f"Unknown argument: {' '.join(args)}")
    print("Use 'pcat -h' or 'pcat --help' to see available commands.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())