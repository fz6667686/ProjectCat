from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from pcat.packer import _safe_child_path, unpack_project
from pcat.security import reject_root_process

BOXES_ROOT = Path.home() / ".pcat" / "boxes"
BOXES_STATE_FILE = Path.home() / ".pcat" / "boxes.json"


@dataclass
class BoxRecord:
    box_id: str
    name: str
    status: str  # "running" | "stopped"
    pid: int | None
    created_at: int
    source_path: str
    workspace_dir: str
    entry: str
    runtime: str
    stdout_log: str
    stderr_log: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _load_boxes_state() -> list[BoxRecord]:
    if not BOXES_STATE_FILE.is_file():
        return []
    try:
        raw = json.loads(BOXES_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        records: list[BoxRecord] = []
        for item in raw:
            if isinstance(item, dict) and "box_id" in item:
                records.append(
                    BoxRecord(
                        box_id=str(item["box_id"]),
                        name=str(item.get("name", item["box_id"])),
                        status=str(item.get("status", "stopped")),
                        pid=item.get("pid") if isinstance(item.get("pid"), int) else None,
                        created_at=int(item.get("created_at", 0)),
                        source_path=str(item.get("source_path", "")),
                        workspace_dir=str(item.get("workspace_dir", "")),
                        entry=str(item.get("entry", "main.py")),
                        runtime=str(item.get("runtime", "python")),
                        stdout_log=str(item.get("stdout_log", "")),
                        stderr_log=str(item.get("stderr_log", "")),
                    )
                )
        return records
    except Exception:
        return []


def _save_boxes_state(records: list[BoxRecord]) -> None:
    BOXES_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    BOXES_STATE_FILE.write_text(
        json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _decode_win_output(raw: bytes) -> str:
    for enc in ("cp866", "cp1251", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp866", errors="replace")


def _is_pid_running(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if platform.system().lower().startswith("win"):
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                timeout=5,
            )
            out = _decode_win_output(proc.stdout)
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _kill_pid(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if platform.system().lower().startswith("win"):
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
            return True
        except Exception:
            return False
    try:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            os.kill(pid, signal.SIGTERM)
        time.sleep(0.2)
        if _is_pid_running(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                os.kill(pid, signal.SIGKILL)
        return True
    except Exception:
        return False


def _refresh_statuses(records: list[BoxRecord]) -> list[BoxRecord]:
    changed = False
    for rec in records:
        if rec.status == "running" and not _is_pid_running(rec.pid):
            rec.status = "stopped"
            rec.pid = None
            changed = True
    if changed:
        _save_boxes_state(records)
    return records


def _find_box(records: list[BoxRecord], identifier: str) -> BoxRecord:
    ident = identifier.strip()
    for rec in records:
        if rec.box_id == ident or rec.box_id.startswith(ident):
            return rec
    for rec in records:
        if rec.name == ident:
            return rec
    raise KeyError(f"Box not found: '{identifier}'")


def _load_box_manifest(workspace_dir: Path, default_name: str) -> dict[str, Any]:
    cfg_file = workspace_dir / "pcatbox.json"
    manifest: dict[str, Any] = {
        "name": default_name,
        "runtime": "python",
        "entry": "main.py",
        "workdir": ".",
        "env": {},
        "requirements": None,
    }
    if cfg_file.is_file():
        loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            manifest.update({k: v for k, v in loaded.items() if v is not None})
        if not isinstance(manifest.get("env"), dict):
            manifest["env"] = {}
    return manifest


def _prepare_workspace(
    source_path: str | Path,
    dest_workspace: Path,
    key: str | None = None,
) -> tuple[str, dict[str, Any]]:
    src = Path(source_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source not found: {src}")
    dest_resolved = dest_workspace.resolve()
    if dest_resolved.exists():
        shutil.rmtree(dest_resolved)
    dest_resolved.mkdir(parents=True, exist_ok=True)
    if src.is_file() and src.suffix.lower() == ".pcat":
        unpack_project(index_file=src, target_dir=dest_resolved, key=key)
        base_name = src.stem
    elif src.is_file():
        shutil.copy2(src, dest_resolved / src.name)
        base_name = src.stem
    else:
        ignore_names = {
            ".git",
            "__pycache__",
            ".pytest_cache",
            ".mypy_cache",
            ".ruff_cache",
            "venv",
            ".venv",
            "node_modules",
        }

        def _ignore(dirpath: str, names: list[str]) -> set[str]:
            return {n for n in names if n in ignore_names or n.endswith(".pyc")}

        shutil.copytree(src, dest_resolved, ignore=_ignore, dirs_exist_ok=True)
        base_name = src.name
    manifest = _load_box_manifest(dest_resolved, default_name=base_name)
    box_name = str(manifest.get("name") or base_name)
    return box_name, manifest


def _maybe_setup_venv(workspace_dir: Path, manifest: dict[str, Any], use_venv: bool) -> Path | None:
    if not use_venv:
        return None
    req_rel = str(manifest.get("requirements") or "requirements.txt")
    req_file = _safe_child_path(workspace_dir, req_rel)
    venv_dir = workspace_dir / ".pcat_venv"
    python_exe = sys.executable or "python"
    if not venv_dir.exists():
        subprocess.run([python_exe, "-m", "venv", str(venv_dir)], check=True)
    venv_py = (
        venv_dir / "Scripts" / "python.exe"
        if platform.system().lower().startswith("win")
        else venv_dir / "bin" / "python"
    )
    if req_file.is_file():
        content = req_file.read_text(encoding="utf-8").strip()
        if content:
            subprocess.run([str(venv_py), "-m", "pip", "install", "-q", "-r", str(req_file)], check=True)
    return venv_py if venv_py.is_file() else None


def _build_box_env(
    manifest: dict[str, Any],
    box_id: str,
    workdir: Path,
) -> dict[str, str]:
    env = os.environ.copy()
    env["PCAT_BOX"] = "1"
    env["PCAT_BOX_ID"] = box_id
    env["PCAT_BOX_WORKDIR"] = str(workdir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    raw_env = manifest.get("env") or {}
    for k, v in raw_env.items():
        env[str(k)] = str(v)
    return env


def _build_launch_cmd(
    runtime: str,
    entry: str,
    workdir: Path,
    venv_python: Path | None,
    extra_args: list[str],
) -> list[str]:
    rt = runtime.strip().lower()
    script_target = (
        str(_safe_child_path(workdir, entry))
        if not os.path.isabs(entry)
        else str(Path(entry).resolve())
    )
    py_bin = str(venv_python) if venv_python else (sys.executable or "python")
    if rt in ("python", "py"):
        return [py_bin, "-u", script_target, *extra_args]
    if rt in ("cmd", "shell", "sh"):
        full_cmd = f"{entry} {' '.join(extra_args)}".strip()
        if platform.system().lower().startswith("win"):
            return ["cmd.exe", "/c", full_cmd]
        return ["/bin/sh", "-c", full_cmd]
    if rt in ("ps", "powershell", "pwsh"):
        ps_bin = "powershell" if platform.system().lower().startswith("win") else "pwsh"
        full_cmd = f"{entry} {' '.join(extra_args)}".strip()
        return [ps_bin, "-NoProfile", "-Command", full_cmd]
    raise ValueError(f"Unsupported runtime in pcatbox.json: '{runtime}'")


def box_up(
    source_path: str | Path,
    key: str | None = None,
    use_venv: bool = False,
) -> BoxRecord:
    reject_root_process("start project code")
    box_id = uuid.uuid4().hex[:10]
    box_dir = (BOXES_ROOT / box_id).resolve()
    workspace_dir = (box_dir / "workspace").resolve()
    stdout_log = (box_dir / "stdout.log").resolve()
    stderr_log = (box_dir / "stderr.log").resolve()

    box_name, manifest = _prepare_workspace(source_path, workspace_dir, key=key)
    workdir_rel = str(manifest.get("workdir") or ".")
    workdir = workspace_dir if workdir_rel in (".", "./") else _safe_child_path(workspace_dir, workdir_rel)
    workdir.mkdir(parents=True, exist_ok=True)

    venv_py = _maybe_setup_venv(workspace_dir, manifest, use_venv=use_venv)
    runtime = str(manifest.get("runtime") or "python")
    entry = str(manifest.get("entry") or "main.py")

    stdout_log.parent.mkdir(parents=True, exist_ok=True)
    env = _build_box_env(manifest, box_id=box_id, workdir=workdir)
    cmd = _build_launch_cmd(runtime, entry, workdir, venv_py, extra_args=[])

    creationflags = 0
    start_new_session = False
    if platform.system().lower().startswith("win"):
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        start_new_session = True

    with open(stdout_log, "ab") as out_f, open(stderr_log, "ab") as err_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workdir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )

    rec = BoxRecord(
        box_id=box_id,
        name=box_name,
        status="running",
        pid=proc.pid,
        created_at=int(time.time()),
        source_path=str(Path(source_path).resolve()),
        workspace_dir=str(workspace_dir),
        entry=entry,
        runtime=runtime,
        stdout_log=str(stdout_log),
        stderr_log=str(stderr_log),
    )
    records = _refresh_statuses(_load_boxes_state())
    records.append(rec)
    _save_boxes_state(records)
    return rec


def box_run_foreground(
    source_path: str | Path,
    key: str | None = None,
    use_venv: bool = False,
    keep_workspace: bool = False,
    extra_args: list[str] | None = None,
) -> int:
    reject_root_process("run project code")
    box_id = uuid.uuid4().hex[:10]
    tmp_ctx = tempfile.TemporaryDirectory(prefix=f"pcat_box_{box_id}_")
    try:
        workspace_dir = (Path(tmp_ctx.name) / "workspace").resolve()
        _, manifest = _prepare_workspace(source_path, workspace_dir, key=key)
        workdir_rel = str(manifest.get("workdir") or ".")
        workdir = workspace_dir if workdir_rel in (".", "./") else _safe_child_path(workspace_dir, workdir_rel)
        workdir.mkdir(parents=True, exist_ok=True)

        venv_py = _maybe_setup_venv(workspace_dir, manifest, use_venv=use_venv)
        runtime = str(manifest.get("runtime") or "python")
        entry = str(manifest.get("entry") or "main.py")
        env = _build_box_env(manifest, box_id=box_id, workdir=workdir)
        cmd = _build_launch_cmd(runtime, entry, workdir, venv_py, extra_args=extra_args or [])
        proc = subprocess.run(cmd, cwd=str(workdir), env=env)
        if keep_workspace:
            persist_dir = (BOXES_ROOT / box_id / "workspace").resolve()
            persist_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(workspace_dir, persist_dir, dirs_exist_ok=True)
        return proc.returncode
    finally:
        tmp_ctx.cleanup()


def box_ps() -> list[BoxRecord]:
    return _refresh_statuses(_load_boxes_state())


def box_logs(identifier: str, tail: int = 50) -> tuple[BoxRecord, str, str]:
    records = _refresh_statuses(_load_boxes_state())
    rec = _find_box(records, identifier)
    out_text = ""
    err_text = ""
    if rec.stdout_log and Path(rec.stdout_log).is_file():
        lines = Path(rec.stdout_log).read_text(encoding="utf-8", errors="replace").splitlines()
        out_text = "\n".join(lines[-max(1, tail) :])
    if rec.stderr_log and Path(rec.stderr_log).is_file():
        lines = Path(rec.stderr_log).read_text(encoding="utf-8", errors="replace").splitlines()
        err_text = "\n".join(lines[-max(1, tail) :])
    return rec, out_text, err_text


def box_stop(identifier: str) -> BoxRecord:
    records = _refresh_statuses(_load_boxes_state())
    rec = _find_box(records, identifier)
    if rec.status == "running" and rec.pid:
        _kill_pid(rec.pid)
        rec.status = "stopped"
        rec.pid = None
        _save_boxes_state(records)
    return rec


def box_rm(identifier: str, force: bool = False) -> BoxRecord:
    records = _refresh_statuses(_load_boxes_state())
    rec = _find_box(records, identifier)
    if rec.status == "running":
        if not force:
            raise RuntimeError(f"Box '{rec.box_id}' ({rec.name}) is running. Stop it first or pass --force.")
        _kill_pid(rec.pid)
    ws_path = Path(rec.workspace_dir).resolve()
    box_container_dir = ws_path.parent if ws_path.name == "workspace" else ws_path
    boxes_root_resolved = BOXES_ROOT.resolve()
    if box_container_dir.is_relative_to(boxes_root_resolved) and box_container_dir != boxes_root_resolved and box_container_dir.exists():
        shutil.rmtree(box_container_dir, ignore_errors=True)
    records = [r for r in records if r.box_id != rec.box_id]
    _save_boxes_state(records)
    return rec