from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pcat import cli
from pcat.hooks import add_hook, get_hooks, remove_hook, run_hook


class ProjectHookTests(unittest.TestCase):
    def test_hook_runs_argument_vector_and_preserves_project_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "pcat.json"
            config_path.write_text(
                json.dumps({"tasks": {"test": ["python", "-m", "pytest"]}}),
                encoding="utf-8",
            )

            add_hook("build1", ["pcat", "pack", ".", "-cm", "16"], root)

            self.assertEqual(get_hooks(root)["build1"], ["pcat", "pack", ".", "-cm", "16"])
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["tasks"]["test"],
                             ["python", "-m", "pytest"])

            completed = subprocess.CompletedProcess(args=[], returncode=7)
            with patch("pcat.hooks.subprocess.run", return_value=completed) as run:
                self.assertEqual(run_hook("build1", ["--dry-run"], root), 7)
            run.assert_called_once_with(
                ["pcat", "pack", ".", "-cm", "16", "--dry-run"],
                cwd=root.resolve(),
                check=False,
            )

    def test_cli_adds_and_runs_hook_alias(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "pcat.json").write_text("{}", encoding="utf-8")
            original_cwd = Path.cwd()
            try:
                os.chdir(root)
                output = io.StringIO()
                with (
                    patch(
                        "pcat.cli.get_plugin_manager",
                        return_value=SimpleNamespace(commands={}),
                    ),
                    contextlib.redirect_stdout(output),
                ):
                    self.assertEqual(
                        cli.main(
                            [
                                "hook",
                                "add",
                                "--project",
                                ".",
                                "build",
                                "--",
                                "python",
                                "build.py",
                            ]
                        ),
                        0,
                    )
                    completed = subprocess.CompletedProcess(args=[], returncode=0)
                    with patch("pcat.hooks.subprocess.run", return_value=completed) as run:
                        self.assertEqual(cli.main(["build", "--release"]), 0)
                        self.assertEqual(
                            cli.main(
                                [
                                    "hook",
                                    "run",
                                    "--project",
                                    ".",
                                    "build",
                                    "--",
                                    "--debug",
                                ]
                            ),
                            0,
                        )
                self.assertIn("[HOOK ADDED] build", output.getvalue())
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [
                        ["python", "build.py", "--release"],
                        ["python", "build.py", "--debug"],
                    ],
                )
            finally:
                os.chdir(original_cwd)

    def test_hook_names_and_commands_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "pcat.json").write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "Hook names"):
                add_hook("not a name", ["echo", "hello"], root)
            with self.assertRaisesRegex(ValueError, "non-empty"):
                add_hook("empty", [], root)

            add_hook("build", ["python", "build.py"], root)
            remove_hook("build", root)
            self.assertEqual(get_hooks(root), {})


if __name__ == "__main__":
    unittest.main()
