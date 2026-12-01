from __future__ import annotations

import base64
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pcat.box import _is_pid_running, _kill_pid, _prepare_workspace
from pcat.packer import _safe_child_path
from pcat.security import reject_root_process

SERV_ROOT = Path.home() / ".pcat" / "servers"
SERV_STATE_FILE = Path.home() / ".pcat" / "serv_state.json"
TRANSFER_CHUNK_BYTES = 16384


@dataclass
class ServRecord:
    serv_id: str
    name: str
    status: str  # "running" | "stopped"
    pid: int | None
    host: str
    port: int
    created_at: int
    source_path: str
    workspace_dir: str
    log_file: str
    unblock: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BgJob:
    job_id: str
    cmd: str
    started_at: float
    proc: subprocess.Popen[bytes] | None = None
    status: str = "running"
    exit_code: int | None = None
    generation: int = 0
    pump_thread: threading.Thread | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "cmd": self.cmd,
            "pid": self.proc.pid if self.proc else None,
            "status": self.status,
            "exit_code": self.exit_code,
            "elapsed_sec": round(time.time() - self.started_at, 1),
        }


def _format_progress(filename: str, elapsed_sec: float, done: int, total: int, bar_width: int = 24) -> str:
    sec_int = max(0, int(round(elapsed_sec)))
    pct = 100 if total <= 0 else max(0, min(100, int((done * 100) / total)))
    filled = max(0, min(bar_width, int((pct * bar_width) / 100)))
    bar = ("=" * filled) + ("-" * (bar_width - filled))
    return f"({filename})| {sec_int:02d}sec | {bar}| {pct}%"


def _print_progress_line(line: str, final: bool = False) -> None:
    end = "\n" if final else "\r"
    sys.stdout.write(f"\r{line:<96}{end}")
    sys.stdout.flush()


def _load_serv_state() -> list[ServRecord]:
    if not SERV_STATE_FILE.is_file():
        return []
    try:
        raw = json.loads(SERV_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        out: list[ServRecord] = []
        for item in raw:
            if isinstance(item, dict) and "serv_id" in item:
                out.append(
                    ServRecord(
                        serv_id=str(item["serv_id"]),
                        name=str(item.get("name", item["serv_id"])),
                        status=str(item.get("status", "stopped")),
                        pid=item.get("pid") if isinstance(item.get("pid"), int) else None,
                        host=str(item.get("host", "127.0.0.1")),
                        port=int(item.get("port", 0)),
                        created_at=int(item.get("created_at", 0)),
                        source_path=str(item.get("source_path", "")),
                        workspace_dir=str(item.get("workspace_dir", "")),
                        log_file=str(item.get("log_file", "")),
                        unblock=bool(item.get("unblock", False)),
                    )
                )
        return out
    except Exception:
        return []


def _save_serv_state(records: list[ServRecord]) -> None:
    SERV_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SERV_STATE_FILE.write_text(
        json.dumps([r.to_dict() for r in records], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _refresh_serv_statuses(records: list[ServRecord]) -> list[ServRecord]:
    changed = False
    for rec in records:
        if rec.status == "running" and not _is_pid_running(rec.pid):
            rec.status = "stopped"
            rec.pid = None
            changed = True
    if changed:
        _save_serv_state(records)
    return records


def _find_serv(records: list[ServRecord], identifier: str) -> ServRecord:
    ident = identifier.strip()
    for rec in records:
        if rec.serv_id == ident or rec.serv_id.startswith(ident):
            return rec
    for rec in records:
        if rec.name == ident:
            return rec
    raise KeyError(f"Server not found: '{identifier}'")


def _read_rpc_response(conn: socket.socket, timeout: float = 15.0) -> dict[str, Any]:
    conn.settimeout(timeout)
    buf = bytearray()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            while b"\n" in buf:
                raw_line, rest = buf.split(b"\n", 1)
                buf = bytearray(rest)
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "log":
                    line_txt = str(msg.get("line", ""))
                    if line_txt:
                        print(f"[LIVE] {line_txt}")
                    continue
                if isinstance(msg, dict) and "ok" in msg:
                    return msg
        except socket.timeout:
            continue
    return {"ok": False, "error": "No valid RPC response received from server"}


def _send_rpc(host: str, port: int, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    with socket.create_connection((host, port), timeout=min(timeout, 5.0)) as conn:
        raw_req = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        conn.sendall(raw_req)
        return _read_rpc_response(conn, timeout=timeout)


class MiniServerDaemon:
    def __init__(
        self,
        serv_id: str,
        name: str,
        host: str,
        port: int,
        workspace_dir: Path,
        log_file: Path,
        entry_script: Path | None = None,
    ) -> None:
        self.serv_id = serv_id
        self.name = name
        self.host = host
        self.port = port
        self.workspace_dir = workspace_dir.resolve()
        self.log_file = log_file.resolve()
        self.snaps_dir = (self.log_file.parent / "snaps").resolve()
        self.entry_script = entry_script
        self.started_at = int(time.time())
        self.stop_event = threading.Event()
        self.state_lock = threading.Lock()
        self.clients: list[socket.socket] = []
        self.clients_lock = threading.Lock()
        self.command_count = 0
        self.child_proc: subprocess.Popen[bytes] | None = None
        self.jobs: dict[str, BgJob] = {}
        self._job_seq = 0
        self._upload_buffers: dict[str, bytearray] = {}

    def append_log(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        formatted = f"[{ts}] {line}"
        with self.state_lock:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(formatted + "\n")
                f.flush()
        self.broadcast({"type": "log", "line": formatted})

    def broadcast(self, event: dict[str, Any]) -> None:
        encoded = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        with self.clients_lock:
            dead: list[socket.socket] = []
            for c in self.clients:
                try:
                    c.sendall(encoded)
                except OSError:
                    dead.append(c)
            for c in dead:
                self.clients.remove(c)
                try:
                    c.close()
                except OSError:
                    pass

    def _refresh_jobs(self) -> None:
        with self.state_lock:
            for job in self.jobs.values():
                if job.status == "running" and job.proc is not None:
                    code = job.proc.poll()
                    if code is not None:
                        job.status = "exited"
                        job.exit_code = int(code)

    def _start_bg_job(self, cmd_text: str) -> BgJob:
        with self.state_lock:
            self._job_seq += 1
            job_id = f"job_{self._job_seq}"

        job = BgJob(job_id=job_id, cmd=cmd_text, started_at=time.time())
        with self.state_lock:
            self.jobs[job_id] = job
        try:
            self._launch_bg_job(job)
        except Exception:
            with self.state_lock:
                self.jobs.pop(job_id, None)
            raise
        return job

    def _launch_bg_job(self, job: BgJob) -> None:
        is_win = platform.system().lower().startswith("win")
        exec_args = ["cmd.exe", "/c", job.cmd] if is_win else ["/bin/sh", "-c", job.cmd]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PCAT_SERV_ID"] = self.serv_id
        env["PCAT_SERV_NAME"] = self.name
        env["PCAT_JOB_ID"] = job.job_id

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if is_win else 0
        proc = subprocess.Popen(
            exec_args,
            cwd=str(self.workspace_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=creationflags,
            start_new_session=not is_win,
        )

        with self.state_lock:
            job.proc = proc
            job.started_at = time.time()
            job.status = "running"
            job.exit_code = None
            job.generation += 1
            generation = job.generation
        self.append_log(f"BG START [{job.job_id}] pid={proc.pid}: {job.cmd}")

        def _pump() -> None:
            assert proc.stdout is not None
            enc = "cp866" if is_win else "utf-8"
            for raw in iter(proc.stdout.readline, b""):
                if not raw:
                    break
                txt = raw.decode(enc, errors="replace").rstrip("\r\n")
                self.append_log(f"[{job.job_id}] {txt}")
            code = proc.wait()
            with self.state_lock:
                is_current = (
                    self.jobs.get(job.job_id) is job
                    and job.generation == generation
                )
                if is_current:
                    job.status = "exited"
                    job.exit_code = int(code)
            if is_current:
                self.append_log(f"BG EXIT [{job.job_id}] code={code}")

        thread = threading.Thread(target=_pump, daemon=True)
        with self.state_lock:
            job.pump_thread = thread
        thread.start()

    def _stop_bg_process(self, job: BgJob) -> None:
        proc = job.proc
        if proc is None or proc.poll() is not None:
            return

        is_win = platform.system().lower().startswith("win")
        is_own_process_group = False
        if is_win:
            _kill_pid(proc.pid)
        else:
            try:
                is_own_process_group = os.getpgid(proc.pid) == proc.pid
            except OSError:
                is_own_process_group = False
            if is_own_process_group:
                _kill_pid(proc.pid)
            else:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if not is_win and is_own_process_group:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            proc.wait(timeout=5)

        if proc.poll() is None:
            raise RuntimeError(f"Could not stop background job '{job.job_id}'")
        if job.pump_thread is not None:
            job.pump_thread.join(timeout=1)

    def _kill_bg_job(self, job_id: str) -> tuple[bool, str]:
        self._refresh_jobs()
        with self.state_lock:
            job = self.jobs.get(job_id)
            if not job:
                return False, f"Unknown job '{job_id}'"
            if job.status != "running":
                return True, f"Job '{job_id}' already {job.status} (code={job.exit_code})"
            job.generation += 1
            job.status = "killed"
        try:
            self._stop_bg_process(job)
        except Exception as exc:
            with self.state_lock:
                job.status = "running" if job.proc and job.proc.poll() is None else "failed"
            return False, f"Could not stop '{job_id}': {exc}"
        with self.state_lock:
            job.exit_code = job.proc.poll() if job.proc else None
        self.append_log(f"BG KILLED [{job_id}]")
        return True, f"Killed {job_id}"

    def _restart_bg_job(self, job_id: str) -> tuple[bool, str, dict[str, Any] | None]:
        self._refresh_jobs()
        with self.state_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False, f"Unknown job '{job_id}'", None
            job.generation += 1
            job.status = "restarting"

        try:
            self._stop_bg_process(job)
        except Exception as exc:
            with self.state_lock:
                job.status = "running" if job.proc and job.proc.poll() is None else "failed"
            return False, f"Could not stop '{job_id}' for restart: {exc}", job.to_dict()
        try:
            self._launch_bg_job(job)
        except Exception as exc:
            with self.state_lock:
                job.status = "failed"
            self.append_log(f"BG RESTART FAILED [{job_id}]: {exc}")
            return False, f"Could not restart '{job_id}': {exc}", job.to_dict()

        self.append_log(f"BG RESTARTED [{job_id}]")
        return True, f"Restarted {job_id}", job.to_dict()

    def _delete_bg_job(self, job_id: str) -> tuple[bool, str]:
        self._refresh_jobs()
        with self.state_lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False, f"Unknown job '{job_id}'"
            job.generation += 1
            job.status = "deleting"

        try:
            self._stop_bg_process(job)
        except Exception as exc:
            with self.state_lock:
                job.status = "running" if job.proc and job.proc.poll() is None else "failed"
            return False, f"Could not stop '{job_id}' before deletion: {exc}"
        with self.state_lock:
            self.jobs.pop(job_id, None)
        self.append_log(f"BG DELETED [{job_id}]")
        return True, f"Deleted {job_id}"

    def _snap_create(self, snap_name: str) -> str:
        clean = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in snap_name.strip()) or time.strftime("snap_%H%M%S")
        dest = (self.snaps_dir / clean).resolve()
        if dest.exists():
            shutil.rmtree(dest)
        self.snaps_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.workspace_dir, dest, dirs_exist_ok=True)
        self.append_log(f"SNAP CREATED: {clean}")
        return clean

    def _snap_list(self) -> list[str]:
        if not self.snaps_dir.is_dir():
            return []
        return sorted(p.name for p in self.snaps_dir.iterdir() if p.is_dir())

    def _snap_restore(self, snap_name: str) -> str:
        clean = snap_name.strip()
        src = (self.snaps_dir / clean).resolve()
        if not src.is_dir() or not src.is_relative_to(self.snaps_dir):
            raise FileNotFoundError(f"Snapshot not found: '{clean}'")
        if self.workspace_dir.exists():
            for child in list(self.workspace_dir.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
        else:
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, self.workspace_dir, dirs_exist_ok=True)
        self.append_log(f"SNAP RESTORED: {clean}")
        return clean

    def _run_shell_command(self, cmd_text: str) -> tuple[int, str]:
        with self.state_lock:
            self.command_count += 1
            cmd_num = self.command_count
        self.append_log(f"EXEC #{cmd_num}: {cmd_text}")

        is_win = platform.system().lower().startswith("win")
        exec_args = ["cmd.exe", "/c", cmd_text] if is_win else ["/bin/sh", "-c", cmd_text]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PCAT_SERV_ID"] = self.serv_id
        env["PCAT_SERV_NAME"] = self.name

        try:
            proc = subprocess.run(
                exec_args,
                cwd=str(self.workspace_dir),
                env=env,
                capture_output=True,
                timeout=120,
            )
            enc = "cp866" if is_win else "utf-8"
            out_txt = proc.stdout.decode(enc, errors="replace")
            err_txt = proc.stderr.decode(enc, errors="replace")
            combined = (out_txt + ("\n" + err_txt if err_txt else "")).strip()
            if combined:
                for ln in combined.splitlines():
                    self.append_log(f"  {ln}")
            self.append_log(f"EXIT #{cmd_num}: code={proc.returncode}")
            return proc.returncode, combined
        except Exception as exc:
            self.append_log(f"ERR #{cmd_num}: {exc}")
            return 1, str(exc)

    def _maybe_start_entry_worker(self) -> None:
        if self.entry_script and self.entry_script.is_file():
            py_bin = sys.executable or "python"
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["PCAT_SERV_ID"] = self.serv_id
            env["PCAT_SERV_NAME"] = self.name
            env["PCAT_SERV_HOST"] = self.host
            env["PCAT_SERV_PORT"] = str(self.port)
            self.append_log(f"Starting entry script: {self.entry_script.name}")
            proc = subprocess.Popen(
                [py_bin, "-u", str(self.entry_script)],
                cwd=str(self.workspace_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
            self.child_proc = proc

            def _pump() -> None:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, b""):
                    if not raw_line:
                        break
                    txt = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    self.append_log(f"[app] {txt}")
                code = proc.wait()
                self.append_log(f"Entry script exited with code={code}")

            threading.Thread(target=_pump, daemon=True).start()

    def _handle_client(self, conn: socket.socket, addr: tuple[str, int]) -> None:
        with self.clients_lock:
            self.clients.append(conn)
        self.append_log(f"Client connected from {addr[0]}:{addr[1]}")
        try:
            buf = bytearray()
            while not self.stop_event.is_set():
                try:
                    data = conn.recv(65536)
                    if not data:
                        break
                    buf.extend(data)
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        req = json.loads(text)
                        op = str(req.get("op", "")).strip().lower()

                        if op == "ping":
                            resp = {
                                "ok": True,
                                "serv_id": self.serv_id,
                                "name": self.name,
                                "uptime": int(time.time()) - self.started_at,
                            }
                        elif op == "status":
                            with self.clients_lock:
                                cli_cnt = len(self.clients)
                            self._refresh_jobs()
                            resp = {
                                "ok": True,
                                "serv_id": self.serv_id,
                                "name": self.name,
                                "pid": os.getpid(),
                                "host": self.host,
                                "port": self.port,
                                "workspace": str(self.workspace_dir),
                                "uptime": int(time.time()) - self.started_at,
                                "commands_executed": self.command_count,
                                "connected_clients": cli_cnt,
                                "active_jobs": sum(1 for j in self.jobs.values() if j.status == "running"),
                            }
                        elif op == "exec":
                            cmd_str = str(req.get("cmd", "")).strip()
                            if not cmd_str:
                                resp = {"ok": False, "error": "Empty command"}
                            else:
                                code, output = self._run_shell_command(cmd_str)
                                resp = {"ok": True, "exit_code": code, "output": output}
                        elif op == "bg_start":
                            cmd_str = str(req.get("cmd", "")).strip()
                            if not cmd_str:
                                resp = {"ok": False, "error": "Empty bg command"}
                            else:
                                job = self._start_bg_job(cmd_str)
                                resp = {"ok": True, "job": job.to_dict()}
                        elif op == "bg_list":
                            self._refresh_jobs()
                            resp = {"ok": True, "jobs": [j.to_dict() for j in self.jobs.values()]}
                        elif op == "bg_kill":
                            jid = str(req.get("job_id", "")).strip()
                            ok_k, msg_k = self._kill_bg_job(jid)
                            resp = {"ok": ok_k, "message": msg_k}
                        elif op == "bg_restart":
                            jid = str(req.get("job_id", "")).strip()
                            ok_r, msg_r, restarted_job = self._restart_bg_job(jid)
                            resp = {"ok": ok_r, "message": msg_r, "job": restarted_job}
                        elif op == "bg_delete":
                            jid = str(req.get("job_id", "")).strip()
                            ok_d, msg_d = self._delete_bg_job(jid)
                            resp = {"ok": ok_d, "message": msg_d}
                        elif op == "snap_create":
                            sname = self._snap_create(str(req.get("name", "")))
                            resp = {"ok": True, "snapshot": sname}
                        elif op == "snap_list":
                            resp = {"ok": True, "snapshots": self._snap_list()}
                        elif op == "snap_restore":
                            sname = self._snap_restore(str(req.get("name", "")))
                            resp = {"ok": True, "restored": sname}
                        elif op == "upload_chunk":
                            tid = str(req.get("transfer_id", ""))
                            chunk_b64 = str(req.get("data_b64", ""))
                            if tid not in self._upload_buffers:
                                self._upload_buffers[tid] = bytearray()
                            self._upload_buffers[tid].extend(base64.b64decode(chunk_b64))
                            resp = {"ok": True, "received": len(self._upload_buffers[tid])}
                        elif op == "upload_finish":
                            tid = str(req.get("transfer_id", ""))
                            rel_dst = str(req.get("dest_rel", ""))
                            dest_file = _safe_child_path(self.workspace_dir, rel_dst)
                            dest_file.parent.mkdir(parents=True, exist_ok=True)
                            raw_bytes = bytes(self._upload_buffers.pop(tid, bytearray()))
                            dest_file.write_bytes(raw_bytes)
                            self.append_log(f"UPLOAD DONE: {rel_dst} ({len(raw_bytes)} B)")
                            resp = {"ok": True, "path": str(dest_file), "bytes": len(raw_bytes)}
                        elif op == "download_stat":
                            rel_src = str(req.get("src_rel", ""))
                            src_file = _safe_child_path(self.workspace_dir, rel_src)
                            if not src_file.is_file():
                                resp = {"ok": False, "error": f"File not found on server: {rel_src}"}
                            else:
                                resp = {"ok": True, "filename": src_file.name, "size": src_file.stat().st_size}
                        elif op == "download_chunk":
                            rel_src = str(req.get("src_rel", ""))
                            offset = int(req.get("offset", 0))
                            length = int(req.get("length", TRANSFER_CHUNK_BYTES))
                            src_file = _safe_child_path(self.workspace_dir, rel_src)
                            with open(src_file, "rb") as f:
                                f.seek(offset)
                                part = f.read(length)
                            resp = {"ok": True, "data_b64": base64.b64encode(part).decode("ascii"), "bytes": len(part)}
                        elif op == "logs":
                            tail = int(req.get("tail", 50))
                            lines: list[str] = []
                            with self.state_lock:
                                if self.log_file.is_file():
                                    lines = self.log_file.read_text(
                                        encoding="utf-8", errors="replace"
                                    ).splitlines()[-max(1, tail) :]
                            resp = {"ok": True, "lines": lines}
                        elif op == "shutdown":
                            self.append_log("Shutdown requested by client.")
                            conn.sendall(
                                (json.dumps({"ok": True, "message": "Shutting down"}) + "\n").encode("utf-8")
                            )
                            self.stop_event.set()
                            return
                        else:
                            resp = {"ok": False, "error": f"Unknown op '{op}'"}

                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                except socket.timeout:
                    continue
                except OSError:
                    break
        finally:
            with self.clients_lock:
                if conn in self.clients:
                    self.clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass
            self.append_log(f"Client disconnected {addr[0]}:{addr[1]}")

    def serve_forever(self) -> None:
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind((self.host, self.port))
        srv_sock.listen(32)
        srv_sock.settimeout(0.4)
        self.port = srv_sock.getsockname()[1]

        def _sig_handler(signum, frame):
            self.stop_event.set()

        try:
            signal.signal(signal.SIGTERM, _sig_handler)
            signal.signal(signal.SIGINT, _sig_handler)
        except Exception:
            pass

        self.append_log(f"MiniServer '{self.name}' ({self.serv_id}) listening on {self.host}:{self.port}")
        self._maybe_start_entry_worker()

        try:
            while not self.stop_event.is_set():
                try:
                    conn, addr = srv_sock.accept()
                    conn.settimeout(0.4)
                    threading.Thread(target=self._handle_client, args=(conn, addr), daemon=True).start()
                except socket.timeout:
                    continue
                except OSError:
                    break
        finally:
            self.stop_event.set()
            for job in self.jobs.values():
                if job.status == "running":
                    try:
                        self._stop_bg_process(job)
                    except Exception as exc:
                        self.append_log(f"Could not stop background job '{job.job_id}': {exc}")
            if self.child_proc and self.child_proc.poll() is None:
                try:
                    self.child_proc.terminate()
                except Exception:
                    pass
            with self.clients_lock:
                for c in self.clients:
                    try:
                        c.close()
                    except OSError:
                        pass
                self.clients.clear()
            try:
                srv_sock.close()
            except OSError:
                pass
            self.append_log(f"MiniServer '{self.name}' ({self.serv_id}) stopped.")


def _run_daemon_entry() -> int:
    if "--daemon-meta" not in sys.argv:
        return 1
    idx = sys.argv.index("--daemon-meta")
    meta_path = Path(sys.argv[idx + 1])
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    log_file = Path(meta["log_file"])
    try:
        reject_root_process("run a server")
        daemon = MiniServerDaemon(
            serv_id=meta["serv_id"],
            name=meta["name"],
            host=meta["host"],
            port=int(meta["port"]),
            workspace_dir=Path(meta["workspace_dir"]),
            log_file=log_file,
            entry_script=Path(meta["entry_script"]) if meta.get("entry_script") else None,
        )
        daemon.serve_forever()
        return 0
    except Exception:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] DAEMON CRASH:\n{traceback.format_exc()}\n")
        return 1


def serv_start(
    source_path: str | Path | None = None,
    name: str | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    key: str | None = None,
    foreground: bool = False,
    unblock: bool = False,
) -> ServRecord:
    reject_root_process("start a server")
    serv_id = uuid.uuid4().hex[:10]
    serv_dir = (SERV_ROOT / serv_id).resolve()
    workspace_dir = (serv_dir / "workspace").resolve()
    workspace_dir.mkdir(parents=True, exist_ok=True)
    log_file = (serv_dir / "server.log").resolve()

    entry_script: Path | None = None
    default_name = name.strip() if name and name.strip() else f"serv_{serv_id[:6]}"
    src_str = ""

    if source_path is not None:
        src_p = Path(source_path).resolve()
        src_str = str(src_p)
        srv_name, _ = _prepare_workspace(src_p, workspace_dir, key=key)
        if not name:
            default_name = srv_name
        cfg_file = workspace_dir / "pcatserv.json"
        entry_rel = "server.py"
        if cfg_file.is_file():
            try:
                s_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(s_cfg, dict):
                    if isinstance(s_cfg.get("entry"), str) and s_cfg["entry"].strip():
                        entry_rel = s_cfg["entry"].strip()
                    if not name and isinstance(s_cfg.get("name"), str) and s_cfg["name"].strip():
                        default_name = s_cfg["name"].strip()
            except Exception:
                pass
        candidate = workspace_dir / entry_rel
        if candidate.is_file():
            entry_script = candidate

    bound_port = int(port)
    if bound_port == 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((host, 0))
            bound_port = probe.getsockname()[1]

    if foreground:
        rec = ServRecord(
            serv_id=serv_id,
            name=default_name,
            status="running",
            pid=os.getpid(),
            host=host,
            port=bound_port,
            created_at=int(time.time()),
            source_path=src_str,
            workspace_dir=str(workspace_dir),
            log_file=str(log_file),
            unblock=unblock,
        )
        records = _refresh_serv_statuses(_load_serv_state())
        records.append(rec)
        _save_serv_state(records)
        try:
            daemon = MiniServerDaemon(
                serv_id=serv_id,
                name=default_name,
                host=host,
                port=bound_port,
                workspace_dir=workspace_dir,
                log_file=log_file,
                entry_script=entry_script,
            )
            daemon.serve_forever()
        finally:
            recs_after = _load_serv_state()
            for r in recs_after:
                if r.serv_id == serv_id:
                    r.status = "stopped"
                    r.pid = None
            _save_serv_state(recs_after)
        return rec

    meta_file = serv_dir / "daemon_meta.json"
    meta_file.write_text(
        json.dumps(
            {
                "serv_id": serv_id,
                "name": default_name,
                "host": host,
                "port": bound_port,
                "workspace_dir": str(workspace_dir),
                "log_file": str(log_file),
                "entry_script": str(entry_script) if entry_script else "",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    py_exe = sys.executable or "python"
    creationflags = 0
    start_new_session = False
    if platform.system().lower().startswith("win"):
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        start_new_session = True

    proc = subprocess.Popen(
        [py_exe, "-m", "pcat.serv", "--daemon-meta", str(meta_file)],
        cwd=str(workspace_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=start_new_session,
    )

    deadline = time.time() + 4.0
    while time.time() < deadline:
        try:
            res = _send_rpc(host, bound_port, {"op": "ping"}, timeout=0.5)
            if res.get("ok"):
                break
        except Exception:
            time.sleep(0.05)

    rec = ServRecord(
        serv_id=serv_id,
        name=default_name,
        status="running",
        pid=proc.pid,
        host=host,
        port=bound_port,
        created_at=int(time.time()),
        source_path=src_str,
        workspace_dir=str(workspace_dir),
        log_file=str(log_file),
        unblock=unblock,
    )
    records = _refresh_serv_statuses(_load_serv_state())
    records.append(rec)
    _save_serv_state(records)
    return rec


def serv_ps() -> list[ServRecord]:
    return _refresh_serv_statuses(_load_serv_state())


def serv_exec(identifier: str, cmd: str) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    return _send_rpc(rec.host, rec.port, {"op": "exec", "cmd": cmd}, timeout=125.0)


def serv_bg_start(identifier: str, cmd: str) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    return _send_rpc(rec.host, rec.port, {"op": "bg_start", "cmd": cmd}, timeout=10.0)


def serv_bg_list(identifier: str) -> list[dict[str, Any]]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    resp = _send_rpc(rec.host, rec.port, {"op": "bg_list"}, timeout=10.0)
    return list(resp.get("jobs") or [])


def serv_bg_kill(identifier: str, job_id: str) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    return _send_rpc(rec.host, rec.port, {"op": "bg_kill", "job_id": job_id}, timeout=10.0)


def serv_bg_restart(identifier: str, job_id: str) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    return _send_rpc(rec.host, rec.port, {"op": "bg_restart", "job_id": job_id}, timeout=15.0)


def serv_bg_delete(identifier: str, job_id: str) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    return _send_rpc(rec.host, rec.port, {"op": "bg_delete", "job_id": job_id}, timeout=15.0)


def serv_snap(identifier: str, action: str, name: str = "") -> Any:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")
    act = action.strip().lower()
    if act == "create":
        return _send_rpc(rec.host, rec.port, {"op": "snap_create", "name": name}, timeout=30.0)
    if act == "list":
        return _send_rpc(rec.host, rec.port, {"op": "snap_list"}, timeout=10.0)
    if act == "restore":
        if not name.strip():
            raise ValueError("Snapshot name is required for restore")
        return _send_rpc(rec.host, rec.port, {"op": "snap_restore", "name": name}, timeout=30.0)
    raise ValueError(f"Unknown snap action '{action}'. Use: create, list, restore")


def serv_push_file(identifier: str, local_file: str | Path, dest_rel: str | None = None) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")

    src = Path(local_file).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Local file not found: {src}")
    rel_target = (dest_rel or src.name).strip().replace("\\", "/").lstrip("./")
    total_size = src.stat().st_size
    tid = uuid.uuid4().hex[:12]
    start_ts = time.time()
    sent = 0

    _print_progress_line(_format_progress(src.name, 0.0, 0, total_size), final=False)
    with open(src, "rb") as f:
        while True:
            chunk = f.read(TRANSFER_CHUNK_BYTES)
            if not chunk:
                break
            _send_rpc(
                rec.host,
                rec.port,
                {
                    "op": "upload_chunk",
                    "transfer_id": tid,
                    "data_b64": base64.b64encode(chunk).decode("ascii"),
                },
                timeout=30.0,
            )
            sent += len(chunk)
            _print_progress_line(_format_progress(src.name, time.time() - start_ts, sent, total_size), final=False)

    res = _send_rpc(
        rec.host,
        rec.port,
        {"op": "upload_finish", "transfer_id": tid, "dest_rel": rel_target},
        timeout=30.0,
    )
    _print_progress_line(_format_progress(src.name, time.time() - start_ts, total_size, total_size), final=True)
    return res


def serv_pull_file(identifier: str, src_rel: str, local_dest: str | Path | None = None) -> dict[str, Any]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")

    stat_res = _send_rpc(rec.host, rec.port, {"op": "download_stat", "src_rel": src_rel}, timeout=15.0)
    if not stat_res.get("ok"):
        raise FileNotFoundError(stat_res.get("error") or f"Remote file not found: {src_rel}")

    fname = str(stat_res.get("filename") or Path(src_rel).name)
    total_size = int(stat_res.get("size", 0))
    out_path = Path(local_dest).resolve() if local_dest else (Path.cwd() / fname).resolve()
    if out_path.is_dir():
        out_path = out_path / fname
    out_path.parent.mkdir(parents=True, exist_ok=True)

    start_ts = time.time()
    received = 0
    _print_progress_line(_format_progress(fname, 0.0, 0, total_size), final=False)

    with open(out_path, "wb") as f:
        while received < total_size:
            to_read = min(TRANSFER_CHUNK_BYTES, total_size - received)
            part_res = _send_rpc(
                rec.host,
                rec.port,
                {"op": "download_chunk", "src_rel": src_rel, "offset": received, "length": to_read},
                timeout=30.0,
            )
            if not part_res.get("ok"):
                raise RuntimeError(part_res.get("error") or "Download chunk failed")
            raw = base64.b64decode(str(part_res.get("data_b64") or ""))
            if not raw:
                break
            f.write(raw)
            received += len(raw)
            _print_progress_line(_format_progress(fname, time.time() - start_ts, received, total_size), final=False)

    _print_progress_line(_format_progress(fname, time.time() - start_ts, received, total_size), final=True)
    return {"ok": True, "path": str(out_path), "bytes": received}


def serv_logs(identifier: str, tail: int = 50) -> tuple[ServRecord, str]:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status == "running":
        resp = _send_rpc(rec.host, rec.port, {"op": "logs", "tail": tail}, timeout=5.0)
        if resp.get("ok"):
            return rec, "\n".join(resp.get("lines") or [])
    if rec.log_file and Path(rec.log_file).is_file():
        lines = Path(rec.log_file).read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, tail) :]
        return rec, "\n".join(lines)
    return rec, ""


def serv_follow(identifier: str, tail: int = 20) -> int:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    log_p = Path(rec.log_file) if rec.log_file else None
    print(f"[FOLLOW] {rec.name} ({rec.serv_id}) — press Ctrl+C to stop")
    seen_lines = 0
    if log_p and log_p.is_file():
        all_lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()
        seen_lines = len(all_lines)
        for ln in all_lines[-max(1, tail) :]:
            print(ln)
    try:
        while True:
            time.sleep(0.35)
            if log_p and log_p.is_file():
                cur_lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()
                if len(cur_lines) > seen_lines:
                    for ln in cur_lines[seen_lines:]:
                        print(ln)
                    seen_lines = len(cur_lines)
            if not _is_pid_running(rec.pid):
                print("[FOLLOW] Server process stopped.")
                return 0
    except KeyboardInterrupt:
        print("\n[FOLLOW STOPPED]")
        return 0


def serv_stop(identifier: str) -> ServRecord:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status == "running":
        try:
            _send_rpc(rec.host, rec.port, {"op": "shutdown"}, timeout=1.5)
        except Exception:
            pass
        time.sleep(0.15)
        if _is_pid_running(rec.pid):
            _kill_pid(rec.pid)
        rec.status = "stopped"
        rec.pid = None
        _save_serv_state(records)
    return rec
    
def serv_delete(identifier: str, assume_yes: bool = False, purge_files: bool = True) -> bool:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)

    if not assume_yes:
        prompt = f"Are you sure you want to delete server {rec.serv_id} ({rec.name})? [y/n]: "
        try:
            ans = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return False
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return False

    if rec.status == "running":
        serv_stop(rec.serv_id)
        records = _refresh_serv_statuses(_load_serv_state())

    remaining = [r for r in records if r.serv_id != rec.serv_id]
    _save_serv_state(remaining)

    if purge_files and rec.serv_id:
        root_res = SERV_ROOT.resolve()
        s_dir = (SERV_ROOT / rec.serv_id).resolve()
        if s_dir.exists() and s_dir.is_relative_to(root_res):
            shutil.rmtree(s_dir, ignore_errors=True)

    print(f"[DELETED] {rec.serv_id} ({rec.name})")
    return True
    

def serv_connect_cli(identifier: str) -> int:
    records = _refresh_serv_statuses(_load_serv_state())
    rec = _find_serv(records, identifier)
    if rec.status != "running":
        raise RuntimeError(f"Server '{rec.serv_id}' ({rec.name}) is not running.")

    if not rec.unblock:
        if not _confirm_serv_action(
            "Connect to this server? Commands entered in the session can run project code."
        ):
            return 1

    print(
        f"[SERV CONNECTED] {rec.name} ({rec.serv_id}) @ {rec.host}:{rec.port}\n"
        "Commands: :status, :logs [n], :follow, :bg <cmd>, :jobs, :kill <job_id>,\n"
        "          :restart <job_id>, :del <job_id>,\n"
        "          :snap create|list|restore <name>, :push <local> [remote], :pull <remote> [local],\n"
        "          :shutdown, :quit (or any shell command)"
    )
    while True:
        try:
            line = input(f"serv[{rec.name}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[SERV DISCONNECTED]")
            return 0
        if not line:
            continue
        if line in (":quit", ":q", "exit"):
            print("[SERV DISCONNECTED]")
            return 0
        if line == ":status":
            print(json.dumps(_send_rpc(rec.host, rec.port, {"op": "status"}), ensure_ascii=False, indent=2))
            continue
        if line.startswith(":logs"):
            parts = line.split()
            n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 30
            lg = _send_rpc(rec.host, rec.port, {"op": "logs", "tail": n})
            for ln in lg.get("lines") or []:
                print(ln)
            continue
        if line == ":follow":
            serv_follow(rec.serv_id, tail=15)
            continue
        if line.startswith(":bg "):
            if not _confirm_serv_record_action(rec, "Start a background process"):
                continue
            bg_cmd = line[4:].strip()
            r = _send_rpc(rec.host, rec.port, {"op": "bg_start", "cmd": bg_cmd})
            print(r)
            continue
        if line == ":jobs":
            r = _send_rpc(rec.host, rec.port, {"op": "bg_list"})
            for j in r.get("jobs") or []:
                print(f"  {j['job_id']} [{j['status']}] pid={j['pid']} ({j['elapsed_sec']}s) — {j['cmd']}")
            continue
        if line.startswith(":kill "):
            jid = line[6:].strip()
            print(_send_rpc(rec.host, rec.port, {"op": "bg_kill", "job_id": jid}))
            continue
        if line.startswith(":restart "):
            if not _confirm_serv_record_action(rec, "Restart a background process"):
                continue
            jid = line[9:].strip()
            print(_send_rpc(rec.host, rec.port, {"op": "bg_restart", "job_id": jid}, timeout=15.0))
            continue
        if line.startswith(":del "):
            jid = line[5:].strip()
            print(_send_rpc(rec.host, rec.port, {"op": "bg_delete", "job_id": jid}, timeout=15.0))
            continue
        if line.startswith(":snap"):
            sp = line.split()
            act = sp[1] if len(sp) > 1 else "list"
            sname = sp[2] if len(sp) > 2 else ""
            if act == "create":
                print(_send_rpc(rec.host, rec.port, {"op": "snap_create", "name": sname}, timeout=30.0))
            elif act == "restore":
                if not _confirm_serv_record_action(rec, "Restore a server snapshot"):
                    continue
                print(_send_rpc(rec.host, rec.port, {"op": "snap_restore", "name": sname}, timeout=30.0))
            else:
                print(_send_rpc(rec.host, rec.port, {"op": "snap_list"}))
            continue
        if line.startswith(":push "):
            if not _confirm_serv_record_action(rec, "Push a local file to the server"):
                continue
            sp = line[6:].strip().split()
            if sp:
                serv_push_file(rec.serv_id, sp[0], sp[1] if len(sp) > 1 else None)
            continue
        if line.startswith(":pull "):
            sp = line[6:].strip().split()
            if sp:
                serv_pull_file(rec.serv_id, sp[0], sp[1] if len(sp) > 1 else None)
            continue
        if line == ":shutdown":
            if not _confirm_serv_record_action(rec, "Shut down the server"):
                continue
            print(_send_rpc(rec.host, rec.port, {"op": "shutdown"}))
            return 0
        if not _confirm_serv_record_action(rec, "Execute a command on the server"):
            continue
        res = _send_rpc(rec.host, rec.port, {"op": "exec", "cmd": line}, timeout=125.0)
        if res.get("output"):
            print(res["output"])
        print(f"[exit={res.get('exit_code', -1)}]")


def _confirm_serv_action(action: str) -> bool:
    print(
        "[WARNING] pcat does not sandbox server processes or restrict filesystem access. "
        "Project code and server commands run with this user's permissions."
    )
    try:
        answer = input(f"{action} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _confirm_serv_record_action(rec: ServRecord, action: str) -> bool:
    return rec.unblock or _confirm_serv_action(action)


if __name__ == "__main__":
    raise SystemExit(_run_daemon_entry())