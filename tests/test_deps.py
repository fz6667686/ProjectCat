from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pcat import cli
from pcat.deps import (
    bundle_dependencies,
    inspect_dependency_library,
    scan_python_dependencies,
)


def _fake_pip_download(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    destination = Path(command[command.index("--dest") + 1])
    wheel_path = destination / "demo_pkg-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as wheel:
        wheel.writestr(
            "demo_pkg-1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0\n\n",
        )
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class DependencyLibraryTests(unittest.TestCase):
    def test_bundle_contains_wheels_and_verifies_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "requirements.txt").write_text(
                "demo-pkg==1.0\n",
                encoding="utf-8",
            )
            library_path = root / "dist" / "app-deps.pcatlib"

            with patch("pcat.deps.subprocess.run", side_effect=_fake_pip_download) as run:
                result = bundle_dependencies(project, library_path)

            command = run.call_args.args[0]
            self.assertIn("--only-binary=:all:", command)
            self.assertIn(str(project / "requirements.txt"), command)
            self.assertEqual(result["wheel_count"], 1)
            self.assertEqual(
                result["packages"],
                [{"name": "demo-pkg", "version": "1.0"}],
            )
            self.assertTrue(library_path.is_file())
            self.assertEqual(
                inspect_dependency_library(library_path)["wheel_count"],
                1,
            )

            with zipfile.ZipFile(library_path, "r") as original:
                entries = [
                    (item.filename, original.read(item.filename))
                    for item in original.infolist()
                ]
            changed_entries = [
                (
                    name,
                    data + b"tampered" if name.endswith(".whl") else data,
                )
                for name, data in entries
            ]
            with zipfile.ZipFile(library_path, "w", compression=zipfile.ZIP_STORED) as changed:
                for name, data in changed_entries:
                    changed.writestr(name, data)
            with self.assertRaisesRegex(ValueError, "failed checksum"):
                inspect_dependency_library(library_path)

    def test_bundle_reads_pep621_dependencies_from_pyproject(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "pyproject.toml").write_text(
                '[project]\nname = "sample"\nversion = "1.0"\n'
                'dependencies = ["demo-pkg==1.0"]\n',
                encoding="utf-8",
            )
            library_path = root / "app-deps.pcatlib"
            captured_requirements: list[str] = []

            def fake_download(
                command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                requirement_path = Path(
                    command[command.index("--requirement") + 1]
                )
                captured_requirements.append(
                    requirement_path.read_text(encoding="utf-8")
                )
                return _fake_pip_download(command, **kwargs)

            with patch("pcat.deps.subprocess.run", side_effect=fake_download):
                bundle_dependencies(project, library_path)

            self.assertEqual(captured_requirements, ["demo-pkg==1.0\n"])

    def test_auto_scan_maps_installed_imports_and_warns_before_download(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "app_local.py").write_text("value = 1\n", encoding="utf-8")
            (project / "main.py").write_text(
                "import os\n"
                "import app_local\n"
                "import demo_pkg\n"
                "import importlib\n"
                "importlib.import_module('missing_pkg')\n",
                encoding="utf-8",
            )
            library_path = root / "app-deps.pcatlib"
            events: list[str] = []

            def on_scan(report: dict[str, object]) -> None:
                events.append("scan")
                self.assertEqual(report["requirements"], ["Demo-Dist==1.2"])
                self.assertEqual(report["missing_imports"], ["missing_pkg"])

            def fake_download(
                command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                events.append("download")
                requirement_path = Path(
                    command[command.index("--requirement") + 1]
                )
                self.assertEqual(
                    requirement_path.read_text(encoding="utf-8"),
                    "Demo-Dist==1.2\n",
                )
                return _fake_pip_download(command, **kwargs)

            distribution = SimpleNamespace(
                metadata={"Name": "Demo-Dist"},
                version="1.2",
            )
            with (
                patch(
                    "pcat.deps.importlib_metadata.packages_distributions",
                    return_value={"demo_pkg": ["Demo-Dist"]},
                ),
                patch(
                    "pcat.deps.importlib_metadata.distribution",
                    return_value=distribution,
                ),
                patch(
                    "pcat.deps.importlib_util.find_spec",
                    side_effect=lambda name: object()
                    if name == "demo_pkg"
                    else None,
                ),
                patch("pcat.deps.subprocess.run", side_effect=fake_download),
            ):
                result = bundle_dependencies(
                    project,
                    library_path,
                    on_scan=on_scan,
                )

            self.assertEqual(events, ["scan", "download"])
            self.assertFalse(result["manifest"]["complete"])
            self.assertEqual(
                result["manifest"]["dependency_scan"]["missing_imports"],
                ["missing_pkg"],
            )
            self.assertEqual(scan_python_dependencies(project)["files_scanned"], 2)

    def test_cli_warns_when_auto_detected_import_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "main.py").write_text(
                "import missing_pkg\n",
                encoding="utf-8",
            )
            output = io.StringIO()

            with (
                patch(
                    "pcat.deps.importlib_metadata.packages_distributions",
                    return_value={},
                ),
                patch("pcat.deps.importlib_util.find_spec", return_value=None),
                contextlib.redirect_stdout(output),
            ):
                result = cli.main(
                    [
                        "deps",
                        "bundle",
                        str(project),
                        "-o",
                        str(root / "app-deps.pcatlib"),
                    ]
                )

            self.assertEqual(result, 1)
            self.assertIn("[AUTO-SCAN]", output.getvalue())
            self.assertIn("[WARN] Import 'missing_pkg' is not installed", output.getvalue())

    def test_auto_scan_can_exclude_optional_debugger_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            project = Path(temp_dir) / "project"
            debugger_dir = project / "imgui" / "misc" / "debuggers"
            debugger_dir.mkdir(parents=True)
            (project / "main.py").write_text("import os\n", encoding="utf-8")
            (debugger_dir / "imgui_lldb.py").write_text(
                "import lldb\n",
                encoding="utf-8",
            )

            report = scan_python_dependencies(
                project,
                exclude_patterns=["imgui/misc/debuggers/**"],
            )

            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["imports"], ["os"])
            self.assertEqual(report["missing_imports"], [])

    def test_cli_bundles_and_verifies_dependency_library(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "requirements.txt").write_text(
                "demo-pkg==1.0\n",
                encoding="utf-8",
            )
            library_path = root / "app-deps.pcatlib"
            output = io.StringIO()

            with patch("pcat.deps.subprocess.run", side_effect=_fake_pip_download):
                with contextlib.redirect_stdout(output):
                    self.assertEqual(
                        cli.main(
                            [
                                "deps",
                                "bundle",
                                str(project),
                                "-o",
                                str(library_path),
                            ]
                        ),
                        0,
                    )
                    self.assertEqual(
                        cli.main(["deps", "verify", str(library_path)]),
                        0,
                    )

            self.assertIn("[DEPENDENCIES BUNDLED]", output.getvalue())
            self.assertIn("[DEPENDENCY LIBRARY VALID]", output.getvalue())


if __name__ == "__main__":
    unittest.main()
