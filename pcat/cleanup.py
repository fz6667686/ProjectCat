from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STALE_WORKSPACE_AGE_SECONDS = 24 * 60 * 60
RUN_WORKSPACE_PREFIXES = ("pcat_run_", "pcat_remote_run_")


def cleanup_stale_run_workspaces(
    temp_root: str | Path | None = None,
    now: float | None = None,
) -> int:
    root = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    cutoff = (time.time() if now is None else now) - STALE_WORKSPACE_AGE_SECONDS
    removed = 0

    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return 0
    except OSError as exc:
        print(f"[WARN] Could not inspect pcat temporary workspaces in {root}: {exc}", file=sys.stderr)
        return 0

    for path in entries:
        is_junction = getattr(path, "is_junction", lambda: False)
        if (
            not path.name.startswith(RUN_WORKSPACE_PREFIXES)
            or path.is_symlink()
            or is_junction()
        ):
            continue
        try:
            if not path.is_dir():
                continue
            owner_pid = _workspace_owner_pid(path.name)
            if owner_pid is not None and _is_process_running(owner_pid):
                continue
            if os.name != "nt" and path.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(path)
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            print(f"[WARN] Could not clean stale pcat workspace {path}: {exc}", file=sys.stderr)

    if removed:
        print(
            f"[CLEANUP] Removed {removed} stale pcat run workspace(s).",
            file=sys.stderr,
        )
    return removed


def _workspace_owner_pid(name: str) -> int | None:
    for prefix in RUN_WORKSPACE_PREFIXES:
        if not name.startswith(prefix):
            continue
        pid_text = name[len(prefix) :].split("_", 1)[0]
        if pid_text.isdecimal():
            return int(pid_text)
    return None


def _is_process_running(pid: int) -> bool:
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(
                f"[WARN] Could not check owner process {pid}; keeping its workspace: {exc}",
                file=sys.stderr,
            )
            return True
        if result.returncode != 0:
            print(
                f"[WARN] Could not check owner process {pid}; keeping its workspace.",
                file=sys.stderr,
            )
            return True
        output = result.stdout
        if not isinstance(output, bytes):
            print(
                f"[WARN] Could not check owner process {pid}; keeping its workspace.",
                file=sys.stderr,
            )
            return True
        return any(
            len(row) > 1 and row[1] == str(pid)
            for row in csv.reader(output.decode("ascii", errors="ignore").splitlines())
        )

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        print(
            f"[WARN] Could not check owner process {pid}; keeping its workspace: {exc}",
            file=sys.stderr,
        )
        return True
    return True
