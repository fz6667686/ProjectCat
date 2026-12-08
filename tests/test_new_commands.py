from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcat import cli
from pcat.packer import _entry_command, pack_project, run_project
from pcat.serv import MiniServerDaemon


class FinishedProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode = 0
        self.stdout = io.BytesIO()

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


class RunningProcess(FinishedProcess):
    def __init__(self, pid: int) -> None:
        super().__init__(pid)
        self.returncode = None

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = -15
        return self.returncode


class InertThread:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def start(self) -> None:
        pass

    def join(self, timeout: float | None = None) -> None:
        pass


class NewCommandTests(unittest.TestCase):
    def test_verify_command_reports_valid_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_text("print('ok')\n", encoding="utf-8")
            packed = pack_project(
                source,
                output_base=root / "app.pcat",
                key="test-key",
                entry_point="main.py",
            )
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                result = cli.main(["verify", str(packed.index_path), "--key", "test-key"])

            self.assertEqual(result, 0)
            self.assertIn("[VERIFIED]", output.getvalue())

            chunk_path = packed.chunk_paths[0]
            chunk = chunk_path.read_bytes()
            chunk_path.write_bytes(chunk[:-1] + bytes([chunk[-1] ^ 0xFF]))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = cli.main(["verify", str(packed.index_path), "--key", "test-key"])

            self.assertEqual(result, 1)
            self.assertIn("[VERIFY FAILED]", output.getvalue())

    def test_run_uses_node_for_javascript_entry_point(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.js").write_text("process.exit(0);\n", encoding="utf-8")
            packed = pack_project(
                source,
                output_base=root / "app.pcat",
                key="test-key",
                entry_point="main.js",
            )

            completed = subprocess.CompletedProcess([], 7)
            with (
                patch("pcat.packer.shutil.which", return_value="node"),
                patch("pcat.packer.subprocess.run", return_value=completed) as run,
            ):
                result = run_project(
                    packed.index_path,
                    key="test-key",
                    extra_args=["--sample"],
                )

            self.assertEqual(result, 7)
            command = run.call_args.args[0]
            self.assertEqual(command[0], "node")
            self.assertTrue(command[1].endswith("main.js"))
            self.assertEqual(command[2], "--sample")

    def test_windows_executable_entry_point_runs_directly(self) -> None:
        executable = Path("app.exe")
        with patch("pcat.packer.os.name", "nt"):
            command = _entry_command(executable, ["--version"])

        self.assertEqual(command, [str(executable), "--version"])

    def test_pack_auto_detects_windows_executable_entry_point(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.exe").write_bytes(b"binary")

            packed = pack_project(
                source,
                output_base=root / "app.pcat",
                key="test-key",
            )

            self.assertTrue(packed.executable)
            self.assertEqual(packed.entry_point, "main.exe")

    def test_serv_job_commands_parse_server_and_job_ids(self) -> None:
        restart = cli._build_parser().parse_args(
            ["serv", "job", "restart", "my-server", "job_2"]
        )
        delete = cli._build_parser().parse_args(
            ["serv", "job", "del", "my-server", "job_2"]
        )

        self.assertEqual((restart.job_action, restart.target, restart.job_id), ("restart", "my-server", "job_2"))
        self.assertEqual((delete.job_action, delete.target, delete.job_id), ("del", "my-server", "job_2"))

    def test_restart_reuses_job_id_and_delete_removes_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            daemon = MiniServerDaemon(
                serv_id="test-server",
                name="test",
                host="127.0.0.1",
                port=0,
                workspace_dir=root,
                log_file=root / "server.log",
            )
            with (
                patch(
                    "pcat.serv.subprocess.Popen",
                    side_effect=[RunningProcess(101), RunningProcess(102)],
                ),
                patch("pcat.serv.threading.Thread", InertThread),
                patch("pcat.serv._kill_pid", side_effect=lambda pid: setattr(daemon.jobs["job_1"].proc, "returncode", -9)),
            ):
                started = daemon._start_bg_job("echo ready")
                ok, _, restarted = daemon._restart_bg_job(started.job_id)
                self.assertTrue(ok)
                self.assertIsNotNone(restarted)
                self.assertEqual(restarted["job_id"], started.job_id)
                self.assertEqual(restarted["pid"], 102)
                self.assertEqual(restarted["status"], "running")

                deleted, _ = daemon._delete_bg_job(started.job_id)
                self.assertTrue(deleted)
                self.assertNotIn(started.job_id, daemon.jobs)


if __name__ == "__main__":
    unittest.main()
