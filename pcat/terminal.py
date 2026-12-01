from __future__ import annotations

import asyncio
import ctypes
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from pcat.config import load_config, save_config
from pcat.serv import _find_serv, _refresh_serv_statuses, _load_serv_state, _send_rpc, serv_exec, serv_ps, serv_start, serv_stop


def _decode_windows_output(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("cp866", "utf-8", "cp1251"):
        try:
            text = data.decode(enc)
            if text.count("\ufffd") == 0:
                return text
        except UnicodeDecodeError:
            continue
    return data.decode("cp866", errors="replace")


def _decode_bytes_utf8_first(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            text = data.decode(enc)
            if text.count("\ufffd") == 0:
                return text
        except UnicodeDecodeError:
            continue
    return data.decode("cp866", errors="replace")


def _close_parent_console_windows() -> None:
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            WM_CLOSE = 0x0010
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    except Exception:
        pass
    try:
        ppid = os.getppid()
        if ppid and ppid > 4:
            subprocess.Popen(
                ["taskkill", "/F", "/T", "/PID", str(ppid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def _get_clipboard_text() -> str:
    if platform.system().lower().startswith("win"):
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13
            CF_TEXT = 1
            if user32.OpenClipboard(None):
                try:
                    if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                        handle = user32.GetClipboardData(CF_UNICODETEXT)
                        if handle:
                            kernel32.GlobalLock.restype = ctypes.c_void_p
                            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                            ptr = kernel32.GlobalLock(handle)
                            if ptr:
                                try:
                                    return ctypes.wstring_at(ptr)
                                finally:
                                    kernel32.GlobalUnlock(handle)
                    elif user32.IsClipboardFormatAvailable(CF_TEXT):
                        handle = user32.GetClipboardData(CF_TEXT)
                        if handle:
                            kernel32.GlobalLock.restype = ctypes.c_void_p
                            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                            ptr = kernel32.GlobalLock(handle)
                            if ptr:
                                try:
                                    raw = ctypes.string_at(ptr)
                                    return _decode_windows_output(raw)
                                finally:
                                    kernel32.GlobalUnlock(handle)
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout:
                return _decode_windows_output(proc.stdout).rstrip("\r\n")
        except Exception:
            pass
    elif platform.system().lower() == "linux":
        for command in (
            ["wl-paste", "--no-newline"],
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ):
            if shutil.which(command[0]) is None:
                continue
            try:
                proc = subprocess.run(command, capture_output=True, timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode == 0:
                return proc.stdout.decode("utf-8", errors="replace")
    return ""


def _toggle_console_fullscreen_state(is_fullscreen: bool) -> bool:
    if not platform.system().lower().startswith("win"):
        return is_fullscreen
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return is_fullscreen
        SW_RESTORE = 9
        SW_MAXIMIZE = 3
        target_is_fs = not is_fullscreen
        cmd = SW_MAXIMIZE if target_is_fs else SW_RESTORE
        user32.ShowWindow(hwnd, cmd)
        return target_is_fs
    except Exception:
        return is_fullscreen


@dataclass
class SimpleEditorState:
    active: bool = False
    file_path: str = ""
    lines: list[str] = field(default_factory=lambda: [""])
    row: int = 0
    col: int = 0
    h_scroll: int = 0
    mode: str = "EDIT"  # "EDIT" or "CMD"
    status_msg: str = ""
    dirty: bool = False

    def open_file(self, path: str) -> None:
        abs_path = os.path.abspath(path)
        self.file_path = abs_path
        if os.path.isfile(abs_path):
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read().splitlines()
            self.lines = content if content else [""]
            self.status_msg = f'Opened "{os.path.basename(abs_path)}" ({len(self.lines)} lines)'
        else:
            self.lines = [""]
            self.status_msg = f'New file "{os.path.basename(abs_path)}"'
        self.row = 0
        self.col = 0
        self.h_scroll = 0
        self.mode = "EDIT"
        self.dirty = False
        self.active = True

    def close(self) -> None:
        self.active = False
        self.mode = "EDIT"
        self.h_scroll = 0
        self.status_msg = ""

    def toggle_mode(self) -> str:
        self.mode = "CMD" if self.mode == "EDIT" else "EDIT"
        if self.mode == "CMD":
            self.status_msg = "CMD mode: s, sq, q, py/python/runbypython/rbp"
        else:
            self.status_msg = "EDIT mode: type text directly into editor"
        return self.mode

    def save_file(self) -> bool:
        if not self.file_path:
            self.status_msg = "No file path specified"
            return False
        try:
            parent = os.path.dirname(self.file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.file_path, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(self.lines) + ("\n" if self.lines else ""))
            self.dirty = False
            self.status_msg = f'Saved "{os.path.basename(self.file_path)}"'
            return True
        except Exception as exc:
            self.status_msg = f"Save error: {exc}"
            return False

    def _sync_h_scroll(self, width: int = 72) -> None:
        win_w = max(16, width)
        if self.col < self.h_scroll:
            self.h_scroll = self.col
        elif self.col >= self.h_scroll + win_w:
            self.h_scroll = self.col - win_w + 1

    def _clamp_cursor(self) -> None:
        self.row = max(0, min(self.row, len(self.lines) - 1))
        self.col = max(0, min(self.col, len(self.lines[self.row])))
        self._sync_h_scroll()

    def move_left(self) -> None:
        if self.col > 0:
            self.col -= 1
        elif self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])
        self._sync_h_scroll()

    def move_right(self) -> None:
        if self.col < len(self.lines[self.row]):
            self.col += 1
        elif self.row + 1 < len(self.lines):
            self.row += 1
            self.col = 0
        self._sync_h_scroll()

    def move_up(self) -> None:
        if self.row > 0:
            self.row -= 1
            self._clamp_cursor()

    def move_down(self) -> None:
        if self.row + 1 < len(self.lines):
            self.row += 1
            self._clamp_cursor()

    def move_home(self) -> None:
        self.col = 0
        self._sync_h_scroll()

    def move_end(self) -> None:
        self.col = len(self.lines[self.row])
        self._sync_h_scroll()

    def insert_char(self, ch: str) -> None:
        line = self.lines[self.row]
        self.lines[self.row] = line[: self.col] + ch + line[self.col :]
        self.col += len(ch)
        self.dirty = True
        self._sync_h_scroll()

    def insert_text(self, text: str) -> None:
        if not text:
            return
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        parts = normalized.split("\n")
        line = self.lines[self.row]
        before = line[: self.col]
        after = line[self.col :]
        if len(parts) == 1:
            self.lines[self.row] = before + parts[0] + after
            self.col += len(parts[0])
        else:
            self.lines[self.row] = before + parts[0]
            middle = parts[1:-1]
            last = parts[-1] + after
            for offset, mid_line in enumerate(middle, start=1):
                self.lines.insert(self.row + offset, mid_line)
            self.lines.insert(self.row + 1 + len(middle), last)
            self.row = self.row + 1 + len(middle)
            self.col = len(parts[-1])
        self.dirty = True
        self._sync_h_scroll()

    def insert_newline(self) -> None:
        line = self.lines[self.row]
        left = line[: self.col]
        right = line[self.col :]
        self.lines[self.row] = left
        self.lines.insert(self.row + 1, right)
        self.row += 1
        self.col = 0
        self.dirty = True
        self._sync_h_scroll()

    def backspace(self) -> None:
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[: self.col - 1] + line[self.col :]
            self.col -= 1
            self.dirty = True
        elif self.row > 0:
            prev_len = len(self.lines[self.row - 1])
            self.lines[self.row - 1] += self.lines.pop(self.row)
            self.row -= 1
            self.col = prev_len
            self.dirty = True
        self._sync_h_scroll()

    def delete_forward(self) -> None:
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
            self.dirty = True
        elif self.row + 1 < len(self.lines):
            self.lines[self.row] = line + self.lines.pop(self.row + 1)
            self.dirty = True
        self._sync_h_scroll()

    def render(self) -> FormattedText:
        tokens: list[tuple[str, str]] = []
        fname = os.path.basename(self.file_path) if self.file_path else "[No Name]"
        dirty_mark = " *" if self.dirty else ""
        top_bar = (
            f" EDITOR | {fname}{dirty_mark} | Mode: {self.mode} (Ctrl+I) | "
            f"Ln {self.row + 1}/{len(self.lines)}, Col {self.col + 1}\n"
        )
        tokens.append(("class:vim-header", top_bar))
        view_height = 20
        view_width = 72
        start_row = max(0, min(self.row - view_height // 2, max(0, len(self.lines) - view_height)))
        end_row = min(len(self.lines), start_row + view_height)
        for r in range(start_row, end_row):
            line = self.lines[r]
            lineno = f"{r + 1:4d} "
            tokens.append(("class:vim-lineno", lineno))
            sliced = line[self.h_scroll : self.h_scroll + view_width]
            if r == self.row:
                c_idx = max(0, min(self.col - self.h_scroll, len(sliced)))
                before = sliced[:c_idx]
                cursor_ch = sliced[c_idx : c_idx + 1] if c_idx < len(sliced) else " "
                after = sliced[c_idx + 1 :] if c_idx < len(sliced) else ""
                tokens.append(("class:vim-text", before))
                tokens.append(("class:vim-cursor", cursor_ch))
                tokens.append(("class:vim-text", after + "\n"))
            else:
                tokens.append(("class:vim-text", sliced + "\n"))
        hint = (
            self.status_msg
            or "Ctrl+I: EDIT <-> CMD | CMD: s, sq, q, py/python/runbypython/rbp"
        )
        tokens.append(("class:vim-status", hint))
        return FormattedText(tokens)


@dataclass
class TerminalPane:
    pane_id: int
    title: str = ""
    cwd: str = field(default_factory=os.getcwd)
    history: list[str] = field(default_factory=list)
    cmd_history: list[str] = field(default_factory=list)
    cmd_history_idx: int | None = None
    draft_input: str = ""
    scroll_offset: int = 0
    editor: SimpleEditorState = field(default_factory=SimpleEditorState)
    running_proc: subprocess.Popen | None = None
    attached_serv_id: str = ""
    attached_serv_label: str = ""
    input_area: TextArea = field(init=False)
    output_control: FormattedTextControl = field(init=False)
    output_window: Window = field(init=False)
    container: HSplit = field(init=False)
    _refresh_cb: object = field(default=None, repr=False)
    _io_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if not self.title:
            self.title = f"Tab #{self.pane_id}"
        self.history.append(f"[Pane #{self.pane_id}] cwd: {self.cwd}")
        self.history.append(
            "Commands: edit <file>, cd <path>, ps <cmd>, cmd <cmd>, serv-start/connect/exec/ps/stop, clear"
        )
        self.output_control = FormattedTextControl(
            text=self._render_output,
            focusable=False,
        )
        self.output_window = Window(
            content=self.output_control,
            wrap_lines=False,
            height=Dimension(min=3, weight=1),
        )
        self.input_area = TextArea(
            height=1,
            prompt=self._render_prompt,
            multiline=False,
            wrap_lines=False,
        )
        self.container = HSplit(
            [
                self.output_window,
                Window(height=1, char="─", style="class:pane-divider"),
                self.input_area,
            ],
            height=Dimension(min=6, weight=1),
        )

    def _render_prompt(self) -> FormattedText:
        if self.attached_serv_id:
            return FormattedText([("class:cmd", f"#{self.pane_id} [SERV:{self.attached_serv_label}]> ")])
        if self.editor.active:
            return FormattedText([("class:meta", f"#{self.pane_id} [{self.editor.mode}]> ")])
        return FormattedText([("class:out", f"#{self.pane_id}> ")])

    def _notify_ui(self) -> None:
        if callable(self._refresh_cb):
            try:
                self._refresh_cb()
            except Exception:
                pass

    def disconnect_serv(self) -> None:
        if self.attached_serv_id:
            lbl = self.attached_serv_label or self.attached_serv_id
            self.attached_serv_id = ""
            self.attached_serv_label = ""
            self.append_line(f"[SERV DISCONNECTED] {lbl}")
            self._notify_ui()

    def connect_serv(self, identifier: str) -> None:
        try:
            records = _refresh_serv_statuses(_load_serv_state())
            rec = _find_serv(records, identifier)
            if rec.status != "running":
                self.append_line(f"[ERR] Server '{rec.serv_id}' ({rec.name}) is not running.")
                self._notify_ui()
                return
            ping = _send_rpc(rec.host, rec.port, {"op": "ping"}, timeout=2.0)
            if not ping.get("ok"):
                self.append_line(f"[ERR] Server unreachable: {ping}")
                self._notify_ui()
                return
            self.attached_serv_id = rec.serv_id
            self.attached_serv_label = f"{rec.name}:{rec.serv_id[:6]}"
            self.append_line(f"[SERV CONNECTED] {self.attached_serv_label} @ {rec.host}:{rec.port}")
            self._notify_ui()
        except Exception as exc:
            self.append_line(f"[ERR] serv-connect failed: {exc}")
            self._notify_ui()

    def terminate_running_proc(self) -> None:
        proc = self.running_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.running_proc = None
        self.disconnect_serv()

    def _stream_process_async(
        self,
        exec_args: list[str],
        cwd: str,
        env: dict[str, str],
        start_msg: str,
        done_prefix: str,
        tmp_path: str = "",
        from_editor: bool = False,
    ) -> None:
        if self.running_proc is not None and self.running_proc.poll() is None:
            self.append_line("[ERR] Another process is already running in this pane.")
            self._notify_ui()
            return
        self.append_line(start_msg)
        if from_editor:
            self.editor.status_msg = "Running in background..."
        self._notify_ui()

        def _worker() -> None:
            is_windows = platform.system().lower().startswith("win")
            try:
                proc = subprocess.Popen(
                    exec_args,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                )
                self.running_proc = proc
                line_buf = bytearray()
                assert proc.stdout is not None
                while True:
                    b = proc.stdout.read(1)
                    if not b:
                        break
                    if b == b"\n":
                        decoded = (
                            _decode_bytes_utf8_first(bytes(line_buf))
                            if from_editor or not is_windows
                            else _decode_windows_output(bytes(line_buf))
                        ).rstrip("\r")
                        line_buf.clear()
                        self.append_line(decoded)
                        self._notify_ui()
                    else:
                        line_buf.extend(b)
                if line_buf:
                    tail_txt = (
                        _decode_bytes_utf8_first(bytes(line_buf))
                        if from_editor or not is_windows
                        else _decode_windows_output(bytes(line_buf))
                    ).rstrip("\r")
                    self.append_line(tail_txt)
                code = proc.wait()
                self.running_proc = None
                self.append_line(f"[{done_prefix} DONE] exit={code}")
                if from_editor:
                    self.editor.status_msg = f"Python finished (exit={code})"
                self._notify_ui()
            except Exception as exc:
                self.running_proc = None
                self.append_line(f"[ERR] {done_prefix} failed: {exc}")
                if from_editor:
                    self.editor.status_msg = f"Run error: {exc}"
                self._notify_ui()
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True).start()

    def start_python_live(self, file_label: str, code_text: str) -> None:
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                prefix="pcat_run_",
                encoding="utf-8",
                delete=False,
            ) as tmp:
                tmp.write(code_text)
                tmp_path = tmp.name
        except Exception as exc:
            self.append_line(f"[ERR] Temp file error: {exc}")
            self._notify_ui()
            return
        python_exe = sys.executable or "python"
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        self._stream_process_async(
            exec_args=[python_exe, "-u", tmp_path],
            cwd=self.cwd,
            env=env,
            start_msg=f"[PYTHON RUN] {file_label}",
            done_prefix="PYTHON",
            tmp_path=tmp_path,
            from_editor=True,
        )

    def execute_editor_cmd(self, raw_cmd: str) -> bool:
        cmd = raw_cmd.strip().lower()
        if not cmd:
            return False
        if cmd == "s":
            ok = self.editor.save_file()
            self.append_line(f"[EDITOR] {self.editor.status_msg}" if ok else f"[ERR] {self.editor.status_msg}")
            return False
        if cmd == "sq":
            ok = self.editor.save_file()
            if ok:
                path = self.editor.file_path
                self.editor.close()
                self.append_line(f"[EDITOR] Saved & closed: {path}")
                return True
            self.append_line(f"[ERR] {self.editor.status_msg}")
            return False
        if cmd == "q":
            self.terminate_running_proc()
            path = self.editor.file_path
            self.editor.close()
            self.append_line(f"[EDITOR] Closed without saving: {path}")
            return True
        if cmd in ("py", "python", "runbypython", "rbp"):
            code_text = "\n".join(self.editor.lines) + ("\n" if self.editor.lines else "")
            self.start_python_live(self.editor.file_path or "<buffer>", code_text)
            return False
        msg = f"Unknown editor CMD '{raw_cmd.strip()}'. Use: s, sq, q, py, python, runbypython, rbp"
        self.editor.status_msg = msg
        self.append_line(f"[ERR] {msg}")
        return False

    def record_command(self, cmd: str) -> None:
        if not self.cmd_history or self.cmd_history[-1] != cmd:
            self.cmd_history.append(cmd)
        self.cmd_history_idx = None
        self.draft_input = ""

    def history_prev(self) -> None:
        if not self.cmd_history:
            return
        if self.cmd_history_idx is None:
            self.draft_input = self.input_area.text
            self.cmd_history_idx = len(self.cmd_history) - 1
        elif self.cmd_history_idx > 0:
            self.cmd_history_idx -= 1
        self.input_area.text = self.cmd_history[self.cmd_history_idx]
        self.input_area.buffer.cursor_position = len(self.input_area.text)

    def history_next(self) -> None:
        if self.cmd_history_idx is None:
            return
        if self.cmd_history_idx + 1 < len(self.cmd_history):
            self.cmd_history_idx += 1
            self.input_area.text = self.cmd_history[self.cmd_history_idx]
        else:
            self.cmd_history_idx = None
            self.input_area.text = self.draft_input
        self.input_area.buffer.cursor_position = len(self.input_area.text)

    def scroll_up(self, step: int = 5) -> None:
        with self._io_lock:
            max_offset = max(0, len(self.history) - 1)
            self.scroll_offset = min(max_offset, self.scroll_offset + step)

    def scroll_down(self, step: int = 5) -> None:
        with self._io_lock:
            self.scroll_offset = max(0, self.scroll_offset - step)

    def scroll_to_bottom(self) -> None:
        with self._io_lock:
            self.scroll_offset = 0

    def _render_output(self) -> FormattedText:
        if self.editor.active:
            return self.editor.render()
        with self._io_lock:
            total = len(self.history)
            window_size = 60
            end_idx = max(0, total - self.scroll_offset)
            start_idx = max(0, end_idx - window_size)
            visible = self.history[start_idx:end_idx]
            offset = self.scroll_offset
        tokens: list[tuple[str, str]] = []
        if offset > 0:
            tokens.append(
                (
                    "class:meta",
                    f"--- scrolled up: -{offset} lines (Ctrl+K — bottom) ---\n",
                )
            )
        for line in visible:
            if line.startswith("[ERR]"):
                tokens.append(("class:err", line + "\n"))
            elif (
                line.startswith("[Pane #")
                or line.startswith("[PYTHON")
                or line.startswith("[CMD")
                or line.startswith("[SERV")
            ):
                tokens.append(("class:meta", line + "\n"))
            elif line.startswith("$ "):
                tokens.append(("class:cmd", line + "\n"))
            else:
                tokens.append(("class:out", line + "\n"))
        return FormattedText(tokens)

    def append_line(self, text: str) -> None:
        with self._io_lock:
            for part in text.splitlines() or [""]:
                self.history.append(part)
            self.scroll_offset = 0

    def execute(self, raw_cmd: str) -> None:
        cmd = raw_cmd.strip()
        if not cmd:
            return
        self.record_command(cmd)

        if self.attached_serv_id:
            if cmd in ("serv-disconnect", ":quit", "detach"):
                self.append_line(f"$ {cmd}")
                self.disconnect_serv()
                return
            self.append_line(f"[SERV {self.attached_serv_label}] $ {cmd}")
            try:
                res = serv_exec(self.attached_serv_id, cmd)
                if res.get("output"):
                    self.append_line(str(res["output"]))
                self.append_line(f"[SERV EXIT] code={res.get('exit_code', -1)}")
            except Exception as exc:
                self.append_line(f"[ERR] {exc}")
            return

        self.append_line(f"$ {cmd}")
        if cmd in ("clear", "cls"):
            with self._io_lock:
                self.history.clear()
                self.history.append(f"[Pane #{self.pane_id}] cwd: {self.cwd}")
                self.scroll_offset = 0
            return
        if cmd == "pwd":
            self.append_line(self.cwd)
            return
        if cmd == "serv-ps":
            rows = serv_ps()
            if not rows:
                self.append_line("No mini-servers found.")
            for r in rows:
                self.append_line(f"{r.serv_id:<11} {r.name:<16} {r.status:<8} {r.host}:{r.port} PID={r.pid or '-'}")
            return
        if cmd == "serv-start" or cmd.startswith("serv-start "):
            parts = cmd.split(maxsplit=1)
            src = parts[1].strip().strip('"').strip("'") if len(parts) > 1 else None
            if src:
                src = os.path.abspath(os.path.join(self.cwd, src))
            try:
                rec = serv_start(source_path=src)
                self.append_line(f"[SERV STARTED] {rec.serv_id} ({rec.name}) @ {rec.host}:{rec.port} PID={rec.pid}")
            except Exception as exc:
                self.append_line(f"[ERR] {exc}")
            return
        if cmd.startswith("serv-connect "):
            target = cmd.split(maxsplit=1)[1].strip()
            self.connect_serv(target)
            return
        if cmd.startswith("serv-exec "):
            rest = cmd.split(maxsplit=2)
            if len(rest) < 3:
                self.append_line("[ERR] Usage: serv-exec <id_or_name> <command>")
                return
            try:
                res = serv_exec(rest[1].strip(), rest[2].strip())
                if res.get("output"):
                    self.append_line(str(res["output"]))
                self.append_line(f"[SERV EXIT] code={res.get('exit_code', -1)}")
            except Exception as exc:
                self.append_line(f"[ERR] {exc}")
            return
        if cmd.startswith("serv-stop "):
            target = cmd.split(maxsplit=1)[1].strip()
            try:
                rec = serv_stop(target)
                self.append_line(f"[SERV STOPPED] {rec.serv_id} ({rec.name})")
            except Exception as exc:
                self.append_line(f"[ERR] {exc}")
            return
        if cmd == "edit" or cmd.startswith("edit ") or cmd == "vim" or cmd.startswith("vim "):
            parts = cmd.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                self.append_line("[ERR] Usage: edit <file_path>")
                return
            target_file = parts[1].strip().strip('"').strip("'")
            resolved = os.path.abspath(os.path.join(self.cwd, target_file))
            self.editor.open_file(resolved)
            self.append_line(f"[EDITOR] Opened {resolved}")
            return
        if cmd == "cd" or cmd.startswith("cd "):
            target = cmd[2:].strip().strip('"').strip("'")
            if not target:
                target = os.path.expanduser("~")
            next_dir = os.path.abspath(os.path.join(self.cwd, target))
            if os.path.isdir(next_dir):
                self.cwd = next_dir
                self.title = os.path.basename(next_dir) or next_dir
                self.append_line(f"-> {self.cwd}")
            else:
                self.append_line(f"[ERR] Directory not found: {next_dir}")
            return

        is_windows = platform.system().lower().startswith("win")
        if cmd.startswith("ps "):
            ps_cmd = cmd[3:].strip()
            exec_args = (
                ["powershell", "-NoProfile", "-Command", ps_cmd]
                if is_windows
                else ["pwsh", "-NoProfile", "-Command", ps_cmd]
            )
        elif cmd.startswith("cmd "):
            sub_cmd = cmd[4:].strip()
            exec_args = ["cmd.exe", "/c", sub_cmd] if is_windows else ["/bin/sh", "-c", sub_cmd]
        else:
            exec_args = ["cmd.exe", "/c", cmd] if is_windows else ["/bin/sh", "-c", cmd]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        self._stream_process_async(
            exec_args=exec_args,
            cwd=self.cwd,
            env=env,
            start_msg=f"[CMD RUN] {cmd}",
            done_prefix="CMD",
            from_editor=False,
        )


class ProjectCatTerminalApp:
    def __init__(self, version: str) -> None:
        self.version = version
        self.cfg = load_config()
        self.mode: str = self.cfg.layout_mode if self.cfg.layout_mode in ("grid", "tabs") else "grid"
        self.panes: list[TerminalPane] = []
        self.active_index: int = 0
        self.exit_prompt_open: bool = False
        self.exit_choice_index: int = 0
        self.kill_parent_on_exit: bool = False
        self.is_fullscreen: bool = False
        self.app: Application | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        first_pane = self._create_pane(pane_id=1, cwd=os.getcwd())
        self.panes.append(first_pane)
        self.header_window = Window(
            content=FormattedTextControl(self._render_header),
            height=1,
            style="class:header",
        )
        self.tab_bar_window = Window(
            content=FormattedTextControl(self._render_tab_bar),
            height=1,
            style="class:tabbar",
        )
        self.body_container = HSplit(
            [self._build_body()],
            height=Dimension(min=6, weight=1),
        )
        base_layout = HSplit(
            [self.header_window, self.tab_bar_window, self.body_container],
            height=Dimension(min=8, weight=1),
        )
        self.modal_window = Window(
            content=FormattedTextControl(self._render_exit_modal),
            width=60,
            height=9,
            style="class:modal",
        )
        self.modal_container = ConditionalContainer(
            content=self.modal_window,
            filter=Condition(lambda: self.exit_prompt_open),
        )
        self.root_container = FloatContainer(
            content=base_layout,
            floats=[
                Float(content=self.modal_container),
            ],
        )
        self.layout = Layout(self.root_container)
        self.kb = self._build_keybindings()
        self.style = Style.from_dict(
            {
                "header": "bg:#141414 fg:#ffffff bold",
                "tabbar": "bg:#1c1c1c fg:#ffffff",
                "tab-active": "bg:#323232 fg:#ffffff bold",
                "tab-inactive": "bg:#141414 fg:#bbbbbb",
                "pane-active": "bg:#1e1e1e border:#ffffff",
                "pane-inactive": "bg:#0b0b0b border:#3a3a3a",
                "pane-active-body": "bg:#1e1e1e",
                "pane-inactive-body": "bg:#0b0b0b",
                "pane-divider": "fg:#3a3a3a",
                "meta": "fg:#999999",
                "cmd": "fg:#ff4d67 bold",
                "out": "fg:#e6e6e6",
                "err": "fg:#ff3b5c bold",
                "modal": "bg:#141414 fg:#ffffff border:#ff1635",
                "modal-title": "bg:#ff1635 fg:#ffffff bold",
                "modal-selected": "bg:#2a2a2a fg:#ffffff bold",
                "modal-option": "bg:#141414 fg:#cccccc",
                "vim-header": "bg:#242424 fg:#ffffff bold",
                "vim-lineno": "fg:#666666",
                "vim-text": "fg:#f2f2f2",
                "vim-cursor": "bg:#ffffff fg:#000000 bold",
                "vim-status": "bg:#181818 fg:#ffffff",
            }
        )
        self._focus_active_pane()

    def _invalidate_safe(self) -> None:
        app = self.app
        if app is None:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(app.invalidate)
                return
            except Exception:
                pass
        try:
            app.invalidate()
        except Exception:
            pass

    def _start_ui_ticker(self, stop_event: threading.Event) -> None:
        def _tick() -> None:
            while not stop_event.is_set():
                self._invalidate_safe()
                stop_event.wait(0.05)

        threading.Thread(target=_tick, daemon=True).start()

    def _current_pane(self) -> TerminalPane:
        return self.panes[self.active_index]

    def _create_pane(self, pane_id: int, cwd: str) -> TerminalPane:
        pane = TerminalPane(pane_id=pane_id, cwd=cwd, _refresh_cb=self._invalidate_safe)

        def _on_accept(buf: Buffer) -> bool:
            if self.exit_prompt_open:
                return True
            text = buf.text
            buf.reset()
            if pane.editor.active:
                if pane.editor.mode == "CMD":
                    exited = pane.execute_editor_cmd(text)
                    if exited:
                        pane.scroll_to_bottom()
                else:
                    pane.editor.insert_newline()
                self._invalidate_safe()
                return True
            pane.execute(text)
            self._invalidate_safe()
            return True

        pane.input_area.accept_handler = _on_accept
        return pane

    def toggle_mode(self) -> None:
        self.mode = "tabs" if self.mode == "grid" else "grid"
        self.cfg.layout_mode = self.mode
        save_config(self.cfg)
        self._rebuild_layout()
        self._focus_active_pane()
        self._invalidate_safe()

    def add_pane(self, focus: bool = True) -> None:
        next_id = max((p.pane_id for p in self.panes), default=0) + 1
        base_cwd = self._current_pane().cwd if self.panes else os.getcwd()
        pane = self._create_pane(pane_id=next_id, cwd=base_cwd)
        self.panes.append(pane)
        if focus:
            self.active_index = len(self.panes) - 1
        self._rebuild_layout()
        self._focus_active_pane()
        self._invalidate_safe()

    def close_current_pane(self) -> None:
        if len(self.panes) <= 1:
            self.exit_prompt_open = True
            self.exit_choice_index = 0
            self._invalidate_safe()
            return
        self.panes[self.active_index].terminate_running_proc()
        del self.panes[self.active_index]
        if self.active_index >= len(self.panes):
            self.active_index = len(self.panes) - 1
        self._rebuild_layout()
        self._focus_active_pane()
        self._invalidate_safe()

    def move_focus(self, direction: str) -> None:
        count = len(self.panes)
        if count <= 1:
            return
        if self.mode == "tabs":
            if direction in ("left", "up"):
                self.active_index = (self.active_index - 1) % count
            elif direction in ("right", "down"):
                self.active_index = (self.active_index + 1) % count
            self._rebuild_layout()
            self._focus_active_pane()
            self._invalidate_safe()
            return
        cols = max(1, math.ceil(math.sqrt(count)))
        row = self.active_index // cols
        col = self.active_index % cols
        if direction == "left":
            col = max(0, col - 1)
        elif direction == "right":
            col = min(cols - 1, col + 1)
        elif direction == "up":
            row = max(0, row - 1)
        elif direction == "down":
            row = min((count - 1) // cols, row + 1)
        candidate = row * cols + col
        if candidate < count:
            self.active_index = candidate
        elif direction in ("right", "down"):
            self.active_index = min(count - 1, self.active_index + 1)
        elif direction in ("left", "up"):
            self.active_index = max(0, self.active_index - 1)
        self._rebuild_layout()
        self._focus_active_pane()
        self._invalidate_safe()

    def _focus_active_pane(self) -> None:
        if 0 <= self.active_index < len(self.panes):
            target_control = self.panes[self.active_index].input_area.control
            try:
                self.layout.focus(target_control)
            except Exception:
                pass

    def _build_grid(self) -> HSplit:
        count = len(self.panes)
        cols = max(1, math.ceil(math.sqrt(count)))
        rows: list[VSplit] = []
        for r_start in range(0, count, cols):
            chunk = self.panes[r_start : r_start + cols]
            row_items = []
            for idx_offset, pane in enumerate(chunk):
                global_idx = r_start + idx_offset
                is_active = global_idx == self.active_index
                border_style = "class:pane-active" if is_active else "class:pane-inactive"
                body_style = "class:pane-active-body" if is_active else "class:pane-inactive-body"
                row_items.append(
                    HSplit(
                        [HSplit([pane.container], style=body_style)],
                        style=border_style,
                        padding=0,
                        height=Dimension(min=6, weight=1),
                        width=Dimension(min=16, weight=1),
                    )
                )
            rows.append(
                VSplit(
                    row_items,
                    padding=1,
                    height=Dimension(min=6, weight=1),
                )
            )
        return HSplit(rows, padding=0, height=Dimension(min=6, weight=1))

    def _build_body(self) -> HSplit:
        if self.mode == "tabs":
            return HSplit([self._current_pane().container], height=Dimension(min=6, weight=1))
        return self._build_grid()

    def _render_header(self) -> FormattedText:
        active_pane = self._current_pane()
        mode_label = "GRID" if self.mode == "grid" else "TABS"
        ed_suffix = ""
        if active_pane.editor.active:
            ed_suffix = f" | ED:{active_pane.editor.mode} (Ctrl+I)"
        text = (
            f" PROJECT CAT TERMINAL v{self.version} | Mode: {mode_label} (Ctrl+T) | "
            f"Panes: {len(self.panes)} | Focus: #{active_pane.pane_id}{ed_suffix} | "
            f"Ctrl+N: +pane | Ctrl+D: close | Ctrl+U/J: scroll | Ctrl+K: bottom "
        )
        return FormattedText([("class:header", text)])

    def _render_tab_bar(self) -> FormattedText:
        tokens: list[tuple[str, str]] = [("class:tabbar", " Tabs: ")]
        for idx, pane in enumerate(self.panes):
            style = "class:tab-active" if idx == self.active_index else "class:tab-inactive"
            marker = "*" if idx == self.active_index else " "
            tokens.append((style, f"[{marker}#{pane.pane_id} {pane.title}]"))
            tokens.append(("class:tabbar", " "))
        return FormattedText(tokens)

    def _render_exit_modal(self) -> FormattedText:
        opt0_style = "class:modal-selected" if self.exit_choice_index == 0 else "class:modal-option"
        opt1_style = "class:modal-selected" if self.exit_choice_index == 1 else "class:modal-option"
        mark0 = ">" if self.exit_choice_index == 0 else " "
        mark1 = ">" if self.exit_choice_index == 1 else " "
        return FormattedText(
            [
                ("class:modal-title", "  CLOSE LAST TERMINAL                                       \n"),
                ("class:modal", "\n"),
                ("class:modal", "  Only one terminal pane is open. Choose an action:       \n"),
                ("class:modal", "\n"),
                (opt0_style, f"  {mark0} [1] Close pcat only (return to CMD)                   \n"),
                (opt1_style, f"  {mark1} [2] Close CMD completely                            \n"),
                ("class:modal", "\n"),
                ("class:meta", "  Up/Down or 1/2 — select | Enter — confirm | Esc — cancel\n"),
            ]
        )

    def _rebuild_layout(self) -> None:
        self.body_container.children = [self._build_body()]

    def _confirm_exit_modal(self, event) -> None:
        self.kill_parent_on_exit = self.exit_choice_index == 1
        self.exit_prompt_open = False
        for p in self.panes:
            p.terminate_running_proc()
        event.app.exit()

    def _build_keybindings(self) -> KeyBindings:
        kb = KeyBindings()
        in_modal = Condition(lambda: self.exit_prompt_open)
        not_in_modal = Condition(lambda: not self.exit_prompt_open)
        in_editor = Condition(lambda: not self.exit_prompt_open and self._current_pane().editor.active)
        in_editor_edit = Condition(
            lambda: not self.exit_prompt_open
            and self._current_pane().editor.active
            and self._current_pane().editor.mode == "EDIT"
        )
        normal_term = Condition(
            lambda: not self.exit_prompt_open and not self._current_pane().editor.active
        )

        @kb.add("up", filter=in_modal)
        @kb.add("down", filter=in_modal)
        def _(event) -> None:
            self.exit_choice_index = 1 - self.exit_choice_index
            event.app.invalidate()

        @kb.add("1", filter=in_modal)
        def _(event) -> None:
            self.exit_choice_index = 0
            self._confirm_exit_modal(event)

        @kb.add("2", filter=in_modal)
        def _(event) -> None:
            self.exit_choice_index = 1
            self._confirm_exit_modal(event)

        @kb.add("enter", filter=in_modal)
        def _(event) -> None:
            self._confirm_exit_modal(event)

        @kb.add("escape", filter=in_modal)
        @kb.add("c-d", filter=in_modal)
        def _(event) -> None:
            self.exit_prompt_open = False
            self._focus_active_pane()
            event.app.invalidate()

        @kb.add("c-i", filter=in_editor)
        def _(event) -> None:
            pane = self._current_pane()
            pane.editor.toggle_mode()
            pane.input_area.buffer.reset()
            event.app.invalidate()

        @kb.add("left", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_left()
            event.app.invalidate()

        @kb.add("right", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_right()
            event.app.invalidate()

        @kb.add("up", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_up()
            event.app.invalidate()

        @kb.add("down", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_down()
            event.app.invalidate()

        @kb.add("home", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_home()
            event.app.invalidate()

        @kb.add("end", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.move_end()
            event.app.invalidate()

        @kb.add("tab", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.insert_text("    ")
            event.app.invalidate()

        @kb.add("backspace", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.backspace()
            event.app.invalidate()

        @kb.add("delete", filter=in_editor_edit)
        def _(event) -> None:
            self._current_pane().editor.delete_forward()
            event.app.invalidate()

        @kb.add("c-v", filter=in_editor_edit)
        def _(event) -> None:
            pasted = _get_clipboard_text()
            if pasted:
                self._current_pane().editor.insert_text(pasted)
                event.app.invalidate()

        @kb.add("<any>", filter=in_editor_edit)
        def _(event) -> None:
            if event.data and event.data.isprintable():
                self._current_pane().editor.insert_char(event.data)
                event.app.invalidate()

        @kb.add("c-v", filter=normal_term)
        def _(event) -> None:
            pasted = _get_clipboard_text()
            if not pasted:
                return
            clean = pasted.replace("\r\n", " ").replace("\n", " ")
            buf = self._current_pane().input_area.buffer
            buf.insert_text(clean)
            event.app.invalidate()

        @kb.add("f11")
        def _(event) -> None:
            self.is_fullscreen = _toggle_console_fullscreen_state(self.is_fullscreen)
            event.app.invalidate()

        @kb.add("up", filter=normal_term)
        def _(event) -> None:
            self._current_pane().history_prev()
            event.app.invalidate()

        @kb.add("down", filter=normal_term)
        def _(event) -> None:
            self._current_pane().history_next()
            event.app.invalidate()

        @kb.add("c-n", filter=not_in_modal)
        def _(event) -> None:
            self.add_pane(focus=True)

        @kb.add("c-d", filter=not_in_modal)
        def _(event) -> None:
            self.close_current_pane()

        @kb.add("c-t", filter=not_in_modal)
        def _(event) -> None:
            self.toggle_mode()

        @kb.add("c-left", filter=not_in_modal)
        def _(event) -> None:
            self.move_focus("left")

        @kb.add("c-right", filter=not_in_modal)
        def _(event) -> None:
            self.move_focus("right")

        @kb.add("c-up", filter=not_in_modal)
        def _(event) -> None:
            self.move_focus("up")

        @kb.add("c-down", filter=not_in_modal)
        def _(event) -> None:
            self.move_focus("down")

        @kb.add("c-u", filter=normal_term)
        def _(event) -> None:
            self._current_pane().scroll_up(step=5)
            event.app.invalidate()

        @kb.add("c-j", filter=normal_term)
        def _(event) -> None:
            self._current_pane().scroll_down(step=5)
            event.app.invalidate()

        @kb.add("escape", "u", filter=normal_term)
        def _(event) -> None:
            self._current_pane().scroll_up(step=25)
            event.app.invalidate()

        @kb.add("escape", "j", filter=normal_term)
        def _(event) -> None:
            self._current_pane().scroll_down(step=25)
            event.app.invalidate()

        @kb.add("c-k", filter=normal_term)
        def _(event) -> None:
            self._current_pane().scroll_to_bottom()
            event.app.invalidate()

        @kb.add("c-q", filter=not_in_modal)
        def _(event) -> None:
            for p in self.panes:
                p.terminate_running_proc()
            event.app.exit()

        return kb

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        stop_ticker = threading.Event()

        self.app = Application(
            layout=self.layout,
            key_bindings=self.kb,
            style=self.style,
            full_screen=True,
            mouse_support=False,
        )
        self._focus_active_pane()
        self._start_ui_ticker(stop_ticker)
        try:
            self.app.run()
        finally:
            stop_ticker.set()
            self._loop = None
            try:
                loop.close()
            except Exception:
                pass
        if self.kill_parent_on_exit and platform.system().lower().startswith("win"):
            _close_parent_console_windows()


def run_project_cat_terminal(version: str = "0.2.0") -> None:
    ProjectCatTerminalApp(version=version).run()