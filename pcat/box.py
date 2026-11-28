# pcat/box.py
from __future__ import annotations
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from pcat.packer import unpack_project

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
    console_port: int | None = None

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
                        console_port=(
                            item.get("console_port")
                            if isinstance(item.get("console_port"), int)
                            else None
                        ),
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
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.2)
        if _is_pid_running(pid):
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
            rec.console_port = None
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
    if dest_workspace.exists():
        shutil.rmtree(dest_workspace)
    dest_workspace.mkdir(parents=True, exist_ok=True)
    if src.is_file() and src.suffix.lower() == ".pcat":
        unpack_project(index_file=src, target_dir=dest_workspace, key=key)
        base_name = src.stem
    elif src.is_file():
        shutil.copy2(src, dest_workspace / src.name)
        base_name = src.stem
    else:
        ignore_names = {
            ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
            "venv", ".venv", "node_modules",
        }
        def _ignore(dirpath: str, names: list[str]) -> set[str]:
            return {n for n in names if n in ignore_names or n.endswith(".pyc")}
        shutil.copytree(src, dest_workspace, ignore=_ignore, dirs_exist_ok=True)
        base_name = src.name
    manifest = _load_box_manifest(dest_workspace, default_name=base_name)
    box_name = str(manifest.get("name") or base_name)
    return box_name, manifest

def _maybe_setup_venv(workspace_dir: Path, manifest: dict[str, Any], use_venv: bool) -> Path | None:
    if not use_venv:
        return None
    req_rel = manifest.get("requirements") or "requirements.txt"
    req_file = workspace_dir / str(req_rel)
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
    console_port: int | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env["PCAT_BOX"] = "1"
    env["PCAT_BOX_ID"] = box_id
    env["PCAT_BOX_WORKDIR"] = str(workdir)
    if console_port is not None:
        env["PCAT_BOX_CONSOLE_PORT"] = str(console_port)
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
    script_target = str((workdir / entry).resolve()) if not os.path.isabs(entry) else entry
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

def _start_box_console(
    proc: subprocess.Popen[bytes],
    stdout_log: Path,
    stderr_log: Path,
    sock: socket.socket,
) -> tuple[int, list[threading.Thread]]:
    port = sock.getsockname()[1]
    clients: list[socket.socket] = []
    clients_lock = threading.Lock()

    def _broadcast(data: bytes) -> None:
        with clients_lock:
            dead = []
            for c in clients:
                try:
                    c.sendall(data)
                except OSError:
                    dead.append(c)
            for c in dead:
                clients.remove(c)

    def _accept_loop() -> None:
        while proc.poll() is None:
            try:
                conn, _ = sock.accept()
                with clients_lock:
                    clients.append(conn)
                
                def _client_reader(c: socket.socket) -> None:
                    try:
                        while proc.poll() is None:
                            data = c.recv(4096)
                            if not data:
                                break
                            if proc.stdin and not proc.stdin.closed:
                                proc.stdin.write(data)
                                proc.stdin.flush()
                    except OSError:
                        pass
                    finally:
                        with clients_lock:
                            if c in clients:
                                clients.remove(c)
                        try:
                            c.close()
                        except OSError:
                            pass
                
                threading.Thread(target=_client_reader, args=(conn,), daemon=True).start()
            except socket.timeout:
                continue
            except OSError:
                break
        try:
            sock.close()
        except OSError:
            pass

    def _pipe_reader(pipe, log_file: Path) -> None:
        try:
            with open(log_file, "ab") as f:
                while True:
                    data = pipe.read(1024)
                    if not data:
                        break
                    f.write(data)
                    f.flush()
                    _broadcast(data)
        except Exception:
            pass

    threads = []
    t_accept = threading.Thread(target=_accept_loop, daemon=True)
    t_accept.start()
    threads.append(t_accept)

    if proc.stdout:
        t_out = threading.Thread(target=_pipe_reader, args=(proc.stdout, stdout_log), daemon=True)
        t_out.start()
        threads.append(t_out)
    
    if proc.stderr:
        t_err = threading.Thread(target=_pipe_reader, args=(proc.stderr, stderr_log), daemon=True)
        t_err.start()
        threads.append(t_err)

    return port, threads

def box_up(
    source_path: str | Path,
    key: str | None = None,
    use_venv: bool = False,
) -> BoxRecord:
    box_id = uuid.uuid4().hex[:10]
    box_dir = BOXES_ROOT / box_id
    workspace_dir = box_dir / "workspace"
    stdout_log = box_dir / "stdout.log"
    stderr_log = box_dir / "stderr.log"
    box_name, manifest = _prepare_workspace(source_path, workspace_dir, key=key)
    workdir_rel = str(manifest.get("workdir") or ".")
    workdir = (workspace_dir / workdir_rel).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    venv_py = _maybe_setup_venv(workspace_dir, manifest, use_venv=use_venv)
    runtime = str(manifest.get("runtime") or "python")
    entry = str(manifest.get("entry") or "main.py")
    
    stdout_log.parent.mkdir(parents=True, exist_ok=True)
    
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.settimeout(0.5)
    console_port = sock.getsockname()[1]

    env = _build_box_env(manifest, box_id=box_id, workdir=workdir, console_port=console_port)
    cmd = _build_launch_cmd(runtime, entry, workdir, venv_py, extra_args=[])
    
    creationflags = 0
    if platform.system().lower().startswith("win"):
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        
    proc = subprocess.Popen(
        cmd,
        cwd=str(workdir),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        creationflags=creationflags,
    )
    
    port, _ = _start_box_console(proc, stdout_log, stderr_log, sock)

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
        console_port=port,
    )
    records = _refresh_statuses(_load_boxes_state())
    records.append(rec)
    _save_boxes_state(records)
    return rec

def box_attach(identifier: str) -> int:
    records = _refresh_statuses(_load_boxes_state())
    rec = _find_box(records, identifier)
    if rec.status != "running" or not rec.console_port:
        raise RuntimeError(f"Box '{rec.box_id}' ({rec.name}) is not running or has no console port.")
    
    print(f"[ATTACHED] Box {rec.box_id} ({rec.name}) @ 127.0.0.1:{rec.console_port} (type a line + Enter; Ctrl+C to detach)")
    
    stop_event = threading.Event()
    try:
        client = socket.create_connection(("127.0.0.1", rec.console_port), timeout=2)
        client.settimeout(0.2)
    except Exception as e:
        raise RuntimeError(f"Failed to connect to box console: {e}")
        
    def _input_pump() -> None:
        while not stop_event.is_set():
            try:
                line = sys.stdin.readline()
                if not line:
                    time.sleep(0.05)
                    continue
                client.sendall(line.encode("utf-8"))
            except OSError:
                break
            except Exception:
                break

    pump_thread = threading.Thread(target=_input_pump, daemon=True)
    pump_thread.start()
    
    try:
        buf = bytearray()
        while not stop_event.is_set():
            try:
                data = client.recv(4096)
                if not data:
                    break
                buf.extend(data)
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    sys.stdout.write(line.decode("utf-8", errors="replace").rstrip("\r") + "\n")
                    sys.stdout.flush()
            except socket.timeout:
                continue
            except OSError:
                break
        
        if buf:
            sys.stdout.write(buf.decode("utf-8", errors="replace").rstrip("\r") + "\n")
            sys.stdout.flush()
            
    except KeyboardInterrupt:
        print("\n[DETACHED]")
    finally:
        stop_event.set()
        try:
            client.close()
        except Exception:
            pass
            
    return 0

def box_run_foreground(
    source_path: str | Path,
    key: str | None = None,
    use_venv: bool = False,
    keep_workspace: bool = False,
    extra_args: list[str] | None = None,
) -> int:
    box_id = uuid.uuid4().hex[:10]
    tmp_ctx = tempfile.TemporaryDirectory(prefix=f"pcat_box_{box_id}_")
    try:
        workspace_dir = Path(tmp_ctx.name) / "workspace"
        _, manifest = _prepare_workspace(source_path, workspace_dir, key=key)
        workdir_rel = str(manifest.get("workdir") or ".")
        workdir = (workspace_dir / workdir_rel).resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        venv_py = _maybe_setup_venv(workspace_dir, manifest, use_venv=use_venv)
        runtime = str(manifest.get("runtime") or "python")
        entry = str(manifest.get("entry") or "main.py")
        env = _build_box_env(manifest, box_id=box_id, workdir=workdir)
        cmd = _build_launch_cmd(runtime, entry, workdir, venv_py, extra_args=extra_args or [])
        proc = subprocess.run(cmd, cwd=str(workdir), env=env)
        if keep_workspace:
            persist_dir = BOXES_ROOT / box_id / "workspace"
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
        rec.console_port = None
        _save_boxes_state(records)
    return rec

def box_rm(identifier: str, force: bool = False) -> BoxRecord:
    records = _refresh_statuses(_load_boxes_state())
    rec = _find_box(records, identifier)
    if rec.status == "running":
        if not force:
            raise RuntimeError(f"Box '{rec.box_id}' ({rec.name}) is running. Stop it first or pass --force.")
        _kill_pid(rec.pid)
    ws_path = Path(rec.workspace_dir)
    box_container_dir = ws_path.parent if ws_path.name == "workspace" else ws_path
    if str(box_container_dir.resolve()).startswith(str(BOXES_ROOT.resolve())) and box_container_dir.exists():
        shutil.rmtree(box_container_dir, ignore_errors=True)
    records = [r for r in records if r.box_id != rec.box_id]
    _save_boxes_state(records)
    return rec