from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcat import cli
from pcat.config import PcatConfig
from pcat.doctor import run_doctor
from pcat.modules import diff_archives
from pcat.packer import pack_project, preview_pack, unpack_project
from pcat.templates import create_from_template, list_templates


class RequestedFeatureTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows launcher uses the .exe suffix")
    def test_doctor_finds_windows_console_launcher_without_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            launcher = root / "pcat.exe"
            launcher.write_text("", encoding="utf-8")
            with patch("pcat.doctor.sys.argv", [str(root / "pcat")]):
                report = run_doctor(config_path=root / "missing-config.json")

            cli_check = next(check for check in report.checks if check.name == "CLI")
            self.assertEqual(cli_check.status, "OK")
            self.assertEqual(Path(cli_check.message), launcher.resolve())

    def test_new_builtin_templates_create_expected_files_and_valid_python(self) -> None:
        expected_files = {
            "fastapi": ["main.py", "requirements.txt", "pyproject.toml"],
            "py-lib": [
                "pyproject.toml",
                "src/sample_app/__init__.py",
                "src/sample_app/core.py",
                "tests/test_core.py",
            ],
            "async-worker": ["main.py"],
            "data": ["process.py", "data/input.csv"],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch("pcat.templates.load_config", return_value=PcatConfig()):
                for template, files in expected_files.items():
                    project = create_from_template(
                        "Sample App",
                        template_name=template,
                        output_dir=root / template,
                    )
                    for relative_path in files:
                        self.assertTrue((project / relative_path).is_file(), relative_path)
                    for source_file in project.rglob("*.py"):
                        compile(source_file.read_text(encoding="utf-8"), str(source_file), "exec")
                    if template == "async-worker":
                        completed = subprocess.run(
                            [sys.executable, str(project / "main.py")],
                            cwd=project,
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        self.assertIn("Processed: third", completed.stdout)
                    if template == "data":
                        subprocess.run(
                            [sys.executable, str(project / "process.py")],
                            cwd=project,
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        self.assertTrue((project / "data" / "output.csv").is_file())

                names = {name for name, kind, _ in list_templates() if kind == "builtin"}

            self.assertTrue(set(expected_files).issubset(names))

    def test_new_command_recognizes_each_new_builtin_template(self) -> None:
        with patch("pcat.cli.load_config", return_value=PcatConfig()):
            for template in ("fastapi", "py-lib", "async-worker", "data"):
                parsed_template, names, _, _, list_only = cli._parse_new_invocation(
                    ["new", template, "demo"]
                )
                self.assertEqual(parsed_template, template)
                self.assertEqual(names, ["demo"])
                self.assertFalse(list_only)

    def test_pack_exclude_filters_files_and_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            (source / "logs" / "archive").mkdir(parents=True)
            (source / "docs").mkdir()
            (source / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "logs" / "debug.log").write_text("log\n", encoding="utf-8")
            (source / "logs" / "archive" / "old.log").write_text("old log\n", encoding="utf-8")
            (source / "docs" / "draft.txt").write_text("draft\n", encoding="utf-8")
            (source / "keep.txt").write_text("keep\n", encoding="utf-8")

            packed = pack_project(
                source,
                output_base=root / "filtered.pcat",
                key="test-key",
                exclude_patterns=["*.log", "docs/"],
            )
            unpacked, _ = unpack_project(packed.index_path, root / "unpacked", key="test-key")

            self.assertTrue((unpacked / "main.py").is_file())
            self.assertTrue((unpacked / "keep.txt").is_file())
            self.assertFalse((unpacked / "logs" / "debug.log").exists())
            self.assertFalse((unpacked / "logs" / "archive" / "old.log").exists())
            self.assertFalse((unpacked / "docs").exists())

    def test_pack_dry_run_lists_files_and_does_not_create_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "notes.tmp").write_text("skip\n", encoding="utf-8")
            output = root / "not-created" / "app.pcat"
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                result = cli.main(
                    [
                        "pack",
                        str(source),
                        "-o",
                        str(output),
                        "--exclude",
                        "*.tmp",
                        "--dry-run",
                    ]
                )

            self.assertEqual(result, 0)
            self.assertFalse(output.parent.exists())
            self.assertIn("main.py", stdout.getvalue())
            self.assertNotIn("notes.tmp", stdout.getvalue())
            self.assertIn("Est. archive", stdout.getvalue())

            preview = preview_pack(
                source,
                output_base=output,
                exclude_patterns=["*.tmp"],
            )
            packed = pack_project(
                source,
                output_base=output,
                exclude_patterns=["*.tmp"],
            )
            self.assertLessEqual(
                abs(preview.estimated_packed_bytes - packed.packed_bytes),
                64,
            )

    def test_diff_archives_reports_added_removed_changed_and_same_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            left = root / "left"
            right = root / "right"
            left.mkdir()
            right.mkdir()
            (left / "same.txt").write_text("same\n", encoding="utf-8")
            (right / "same.txt").write_text("same\n", encoding="utf-8")
            (left / "changed.txt").write_text("old\n", encoding="utf-8")
            (right / "changed.txt").write_text("new and longer\n", encoding="utf-8")
            (left / "removed.txt").write_text("left\n", encoding="utf-8")
            (right / "added.txt").write_text("right\n", encoding="utf-8")

            left_archive = pack_project(
                left,
                output_base=root / "left.pcat",
                key="test-key",
                executable=False,
            )
            right_archive = pack_project(
                right,
                output_base=root / "right.pcat",
                key="test-key",
                executable=False,
            )

            report = diff_archives(left_archive.index_path, right_archive.index_path, key="test-key")

            self.assertEqual([item["path"] for item in report.only_left], ["removed.txt"])
            self.assertEqual([item["path"] for item in report.only_right], ["added.txt"])
            self.assertEqual([item["path"] for item in report.changed], ["changed.txt"])
            self.assertEqual(report.unchanged_count, 1)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = cli.main(
                    [
                        "diff",
                        str(left_archive.index_path),
                        str(right_archive.index_path),
                        "--key",
                        "test-key",
                        "--json",
                    ]
                )
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(stdout.getvalue())["unchanged_count"], 1)

    def test_doctor_checks_optional_archive_and_config_without_writing_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "records.json").write_text("[]\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "data.pcat",
                key="test-key",
                executable=False,
            )
            config_path = root / "missing-config.json"
            with (
                patch("pcat.modules.load_config", return_value=PcatConfig()),
                patch("pcat.packer.load_config", return_value=PcatConfig()),
            ):
                report = run_doctor(
                    archive=archive.index_path,
                    key="test-key",
                    config_path=config_path,
                )

            self.assertTrue(report.ok)
            self.assertFalse(config_path.exists())
            self.assertTrue(any(check.name == "Archive" and check.status == "OK" for check in report.checks))

    def test_doctor_reports_invalid_archive_key(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "records.json").write_text("[]\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "data.pcat",
                key="correct-key",
                executable=False,
            )
            with (
                patch("pcat.modules.load_config", return_value=PcatConfig()),
                patch("pcat.packer.load_config", return_value=PcatConfig()),
            ):
                report = run_doctor(
                    archive=archive.index_path,
                    key="wrong-key",
                    config_path=root / "missing-config.json",
                )

            self.assertFalse(report.ok)
            self.assertTrue(any(check.name == "Archive" and check.status == "ERROR" for check in report.checks))

    def test_doctor_reports_malformed_custom_templates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            config_path.write_text(
                '{"default_template":"missing","custom_templates":7}\n',
                encoding="utf-8",
            )

            report = run_doctor(config_path=config_path)

            self.assertFalse(report.ok)
            self.assertTrue(
                any(check.name == "Configuration" and check.status == "ERROR" for check in report.checks)
            )

    def test_doctor_does_not_overwrite_malformed_config_when_checking_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "records.json").write_text("[]\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "data.pcat",
                key=PcatConfig().default_key,
                executable=False,
            )
            config_path = root / "config.json"
            malformed_config = "{not valid json"
            config_path.write_text(malformed_config, encoding="utf-8")

            with (
                patch("pcat.modules.load_config", side_effect=AssertionError("unexpected config load")),
                patch("pcat.packer.load_config", side_effect=AssertionError("unexpected config load")),
            ):
                report = run_doctor(
                    archive=archive.index_path,
                    config_path=config_path,
                )

            self.assertFalse(report.ok)
            self.assertEqual(config_path.read_text(encoding="utf-8"), malformed_config)
            self.assertTrue(any(check.name == "Archive" and check.status == "OK" for check in report.checks))

    def test_doctor_command_does_not_load_plugins_or_rewrite_invalid_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.json"
            malformed_config = "{invalid"
            config_path.write_text(malformed_config, encoding="utf-8")
            stdout = io.StringIO()
            with (
                patch("pcat.doctor.DEFAULT_CONFIG_PATH", config_path),
                patch("pcat.plugins.load_config", side_effect=AssertionError("unexpected config load")),
                contextlib.redirect_stdout(stdout),
            ):
                result = cli.main(["doctor"])

            self.assertEqual(result, 1)
            self.assertEqual(config_path.read_text(encoding="utf-8"), malformed_config)
            self.assertIn("[ERROR] Configuration:", stdout.getvalue())

    def test_pack_rejects_an_excluded_explicit_entry_point(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "keep.txt").write_text("keep\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "not found in packed files"):
                pack_project(
                    source,
                    output_base=root / "app.pcat",
                    key="test-key",
                    entry_point="main.py",
                    exclude_patterns=["main.py"],
                )


if __name__ == "__main__":
    unittest.main()
