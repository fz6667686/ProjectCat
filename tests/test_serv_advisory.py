from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pcat import cli
from pcat import serv
from pcat.security import reject_root_process


def _record(unblock: bool = False) -> serv.ServRecord:
    return serv.ServRecord(
        serv_id="abc123",
        name="demo",
        status="running",
        pid=123,
        host="127.0.0.1",
        port=8000,
        created_at=1,
        source_path="",
        workspace_dir="",
        log_file="",
        unblock=unblock,
    )


class ServAdvisoryTests(unittest.TestCase):
    def test_server_state_loads_old_and_new_unblock_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            state_file = Path(temp_dir) / "serv_state.json"
            state_file.write_text(
                '[{"serv_id":"old"},{"serv_id":"new","unblock":true}]',
                encoding="utf-8",
            )
            with patch.object(serv, "SERV_STATE_FILE", state_file):
                records = serv._load_serv_state()
            self.assertEqual([record.unblock for record in records], [False, True])

    def test_exec_requires_confirmation_unless_server_is_unblocked(self) -> None:
        record = _record()
        with (
            patch.object(cli, "_refresh_serv_statuses", return_value=[record]),
            patch("builtins.input", return_value="n"),
            patch.object(cli, "serv_exec") as execute,
        ):
            self.assertEqual(cli.main(["serv", "exec", "abc123", "echo", "hello"]), 1)
            execute.assert_not_called()

        record.unblock = True
        with (
            patch.object(cli, "_refresh_serv_statuses", return_value=[record]),
            patch.object(cli, "serv_exec", return_value={"exit_code": 0}) as execute,
        ):
            self.assertEqual(cli.main(["serv", "exec", "abc123", "echo", "hello"]), 0)
            execute.assert_called_once_with("abc123", "echo hello")

    def test_root_launches_are_rejected(self) -> None:
        with (
            patch("pcat.security.os.name", "posix"),
            patch("pcat.security.os.geteuid", return_value=0, create=True),
        ):
            with self.assertRaisesRegex(PermissionError, "as root"):
                reject_root_process("start a server")

    def test_box_launch_requires_confirmation_or_yes_flag(self) -> None:
        with (
            patch.object(cli, "_confirm_project_launch", return_value=False),
            patch.object(cli, "box_up") as launch,
        ):
            self.assertEqual(cli.main(["box", "up", "project"]), 1)
            launch.assert_not_called()

        with (
            patch.object(
                cli,
                "box_up",
                return_value=SimpleNamespace(
                    box_id="box1", name="demo", pid=123, entry="main.py"
                ),
            ) as launch,
        ):
            self.assertEqual(cli.main(["box", "up", "project", "--yes"]), 0)
            launch.assert_called_once()

    def test_server_unblock_flag_is_persisted_by_start_call(self) -> None:
        with (
            patch.object(cli, "serv_start", return_value=_record()) as start,
            patch.object(cli, "_confirm_project_launch") as confirm,
        ):
            self.assertEqual(cli.main(["serv", "start", "--unblock"]), 0)
            self.assertTrue(start.call_args.kwargs["unblock"])
            confirm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
