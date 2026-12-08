from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcat import cli
from pcat.local import (
    add_to_vault,
    compare_snapshot,
    create_snapshot,
    find_duplicate_files,
    find_orphaned_chunks,
    list_snapshots,
    list_vault,
    remove_from_vault,
    restore_snapshot,
)
from pcat.modules import compare_archive_to_directory, inspect_archive
from pcat.packer import MAGIC_CHUNK, pack_project, read_manifest, run_project, unpack_project
from pcat.project import get_tasks, run_task


class LocalToolsTests(unittest.TestCase):
    def test_snapshot_preview_restore_and_explicit_delete(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            project.mkdir()
            (project / "changed.txt").write_text("before\n", encoding="utf-8")
            (project / "removed.txt").write_text("restore me\n", encoding="utf-8")
            storage = root / "snapshots"

            first = create_snapshot(project, storage_root=storage)
            (project / "changed.txt").write_text("after\n", encoding="utf-8")
            (project / "removed.txt").unlink()
            (project / "new.txt").write_text("keep until --delete\n", encoding="utf-8")

            changes = compare_snapshot(project, first.snapshot_id, storage_root=storage)
            self.assertEqual([item["path"] for item in changes.added], ["new.txt"])
            self.assertEqual([item["path"] for item in changes.modified], ["changed.txt"])
            self.assertEqual([item["path"] for item in changes.deleted], ["removed.txt"])
            self.assertEqual(len(list_snapshots(project, storage_root=storage)), 1)

            restore_snapshot(project, first.snapshot_id, preview=True, storage_root=storage)
            self.assertEqual((project / "changed.txt").read_text(encoding="utf-8"), "after\n")

            restore_snapshot(project, first.snapshot_id, storage_root=storage)
            self.assertEqual((project / "changed.txt").read_text(encoding="utf-8"), "before\n")
            self.assertEqual((project / "removed.txt").read_text(encoding="utf-8"), "restore me\n")
            self.assertTrue((project / "new.txt").exists())

            restore_snapshot(
                project,
                first.snapshot_id,
                delete_extra=True,
                storage_root=storage,
            )
            self.assertFalse((project / "new.txt").exists())

    def test_compare_archive_to_directory_reports_differences(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            original = root / "original"
            current = root / "current"
            original.mkdir()
            current.mkdir()
            (original / "same.txt").write_text("same\n", encoding="utf-8")
            (original / "changed.txt").write_text("old\n", encoding="utf-8")
            (original / "archive-only.txt").write_text("archive\n", encoding="utf-8")
            (current / "same.txt").write_text("same\n", encoding="utf-8")
            (current / "changed.txt").write_text("new\n", encoding="utf-8")
            (current / "folder-only.txt").write_text("folder\n", encoding="utf-8")
            archive = pack_project(
                original,
                output_base=root / "project.pcat",
                key="k",
                executable=False,
            )

            report = compare_archive_to_directory(archive.index_path, current, key="k")

            self.assertEqual([item["path"] for item in report.only_archive], ["archive-only.txt"])
            self.assertEqual([item["path"] for item in report.only_directory], ["folder-only.txt"])
            self.assertEqual([item["path"] for item in report.changed], ["changed.txt"])
            self.assertEqual(report.unchanged_count, 1)

    def test_vault_add_find_remove_copies_archive_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            source.mkdir()
            (source / "readme.txt").write_text("archive data\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "release.pcat",
                key="k",
                executable=False,
                project_version="1.2.3",
            )
            vault = root / "vault"

            record = add_to_vault(archive.index_path, key="k", vault_root=vault)
            found = list_vault("1.2.3", vault_root=vault)

            self.assertEqual(record["version"], "1.2.3")
            self.assertEqual(len(found), 1)
            archived_index = vault / record["id"] / archive.index_path.name
            self.assertTrue(archived_index.is_file())
            copied_manifest = read_manifest(archived_index, key="k")[2]
            self.assertEqual(copied_manifest["project_version"], "1.2.3")

            remove_from_vault(record["id"], vault_root=vault)
            self.assertEqual(list_vault(vault_root=vault), [])

    def test_clean_identifies_only_unreferenced_archive_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            source.mkdir()
            (source / "data.txt").write_text("data\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "project.pcat",
                key="k",
                executable=False,
            )
            orphan = root / "orphan_999.pcat"
            orphan.write_bytes(MAGIC_CHUNK + b"\x00" * 8 + b"orphan")

            self.assertEqual(find_orphaned_chunks(root, key="k"), [orphan])

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = cli.main(["clean", str(root), "--key", "k"])
            self.assertEqual(result, 0)
            self.assertTrue(orphan.exists())
            self.assertIn("Pass --yes", output.getvalue())

            with contextlib.redirect_stdout(io.StringIO()):
                result = cli.main(["clean", str(root), "--key", "k", "--yes"])
            self.assertEqual(result, 0)
            self.assertFalse(orphan.exists())
            self.assertTrue(archive.index_path.exists())
            self.assertTrue(archive.chunk_paths[0].exists())

    def test_duplicate_finder_groups_identical_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            (project / "nested").mkdir(parents=True)
            (project / "a.txt").write_text("same\n", encoding="utf-8")
            (project / "nested" / "b.txt").write_text("same\n", encoding="utf-8")
            (project / "other.txt").write_text("different\n", encoding="utf-8")

            groups = find_duplicate_files(project)

            self.assertEqual(len(groups), 1)
            self.assertEqual([item["path"] for item in groups[0]], ["a.txt", "nested/b.txt"])

    def test_selective_unpack_extracts_only_matching_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            (source / "src").mkdir(parents=True)
            (source / "docs").mkdir()
            (source / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "src" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
            (source / "docs" / "readme.md").write_text("# docs\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "project.pcat",
                key="k",
                executable=False,
            )

            extracted, count = unpack_project(
                archive.index_path,
                root / "extract",
                key="k",
                include_patterns=["src/*.py"],
            )

            self.assertEqual(count, 2)
            self.assertTrue((extracted / "src" / "main.py").is_file())
            self.assertTrue((extracted / "src" / "helper.py").is_file())
            self.assertFalse((extracted / "docs" / "readme.md").exists())

    def test_pack_workers_and_archive_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            source.mkdir()
            for index in range(8):
                (source / f"file-{index}.txt").write_text(f"payload {index}\n", encoding="utf-8")

            serial = pack_project(
                source,
                output_base=root / "serial.pcat",
                key="k",
                executable=False,
                workers=1,
                project_version="2.0.0",
                note="A test release",
            )
            threaded = pack_project(
                source,
                output_base=root / "threaded.pcat",
                key="k",
                executable=False,
                workers=4,
            )
            serial_manifest = read_manifest(serial.index_path, key="k")[2]
            threaded_manifest = read_manifest(threaded.index_path, key="k")[2]

            self.assertEqual(serial_manifest["project_version"], "2.0.0")
            self.assertEqual(serial_manifest["note"], "A test release")
            self.assertEqual(
                [(item["path"], item["sha256"]) for item in serial_manifest["files"]],
                [(item["path"], item["sha256"]) for item in threaded_manifest["files"]],
            )
            self.assertEqual(inspect_archive(serial.index_path, key="k").project_version, "2.0.0")
            with self.assertRaisesRegex(ValueError, "positive"):
                pack_project(source, output_base=root / "invalid.pcat", workers=0)

    def test_incremental_pack_reuses_compressed_files_and_remains_readable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            source.mkdir()
            (source / "same.txt").write_text("unchanged payload\n", encoding="utf-8")
            (source / "changed.txt").write_text("first version\n", encoding="utf-8")
            cache = root / "cache"

            with patch("pcat.packer.PACK_CACHE_ROOT", cache):
                first = pack_project(
                    source,
                    output_base=root / "first.pcat",
                    key="k",
                    executable=False,
                    incremental=True,
                    workers=2,
                )
                first_manifest = read_manifest(first.index_path, key="k")[2]
                first_cache_files = {
                    path.name: path.read_bytes()
                    for path in cache.rglob("*.z")
                }
                (source / "changed.txt").write_text("second version\n", encoding="utf-8")
                second = pack_project(
                    source,
                    output_base=root / "second.pcat",
                    key="k",
                    executable=False,
                    incremental=True,
                    workers=2,
                )
                second_manifest = read_manifest(second.index_path, key="k")[2]
                second_cache_files = {
                    path.name: path.read_bytes()
                    for path in cache.rglob("*.z")
                }
                report = inspect_archive(second.index_path, key="k")
                extracted, _ = unpack_project(
                    second.index_path,
                    root / "incremental-unpacked",
                    key="k",
                )

            self.assertEqual(first_manifest["payload_format"], "per-file-zlib-v1")
            self.assertEqual(second_manifest["payload_format"], "per-file-zlib-v1")
            self.assertGreater(len(second_cache_files), len(first_cache_files))
            same_hash = next(
                item["sha256"]
                for item in first_manifest["files"]
                if item["path"] == "same.txt"
            )
            self.assertEqual(first_cache_files[f"{same_hash}.z"], second_cache_files[f"{same_hash}.z"])
            self.assertTrue(report.ok)
            self.assertEqual(
                (extracted / "changed.txt").read_text(encoding="utf-8"),
                "second version\n",
            )

    def test_run_profile_uses_profile_entry_and_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "project"
            source.mkdir()
            (source / "main.py").write_text("print('main')\n", encoding="utf-8")
            (source / "alternate.py").write_text("print('alternate')\n", encoding="utf-8")
            (source / "pcat.json").write_text(
                json.dumps(
                    {
                        "run_profiles": {
                            "debug": {
                                "entry": "alternate.py",
                                "args": ["--debug"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            archive = pack_project(
                source,
                output_base=root / "project.pcat",
                key="k",
            )

            with patch("pcat.packer.subprocess.run", return_value=type("Proc", (), {"returncode": 0})()) as run:
                status = run_project(
                    archive.index_path,
                    key="k",
                    run_profile="debug",
                    extra_args=["--verbose"],
                )

            self.assertEqual(status, 0)
            command = run.call_args.args[0]
            self.assertTrue(command[1].endswith("alternate.py"))
            self.assertEqual(command[2:], ["--debug", "--verbose"])

    def test_task_runner_executes_argument_arrays_without_a_shell(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "pcat.json").write_text(
                json.dumps(
                    {
                        "tasks": {
                            "test": ["python", "-m", "unittest"],
                            "checks": [
                                ["python", "-c", "print('first')"],
                                ["python", "-c", "print('second')"],
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            tasks = get_tasks(root)
            self.assertEqual(tasks["test"], [["python", "-m", "unittest"]])
            with patch("pcat.project.subprocess.run", return_value=type("Proc", (), {"returncode": 0})()) as run:
                self.assertEqual(run_task(root, "checks"), 0)

            self.assertEqual(run.call_count, 2)
            self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_compare_archive_to_directory_cli_and_snapshot_restore_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "item.txt").write_text("before\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "source.pcat",
                key="k",
                executable=False,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["compare", str(archive.index_path), str(source), "--key", "k"]), 0)

            store = root / "snapshots"
            with patch("pcat.local.SNAPSHOTS_ROOT", store):
                snapshot = create_snapshot(source)
                (source / "item.txt").write_text("after\n", encoding="utf-8")
                output = io.StringIO()
                with patch("builtins.input", return_value="no"), contextlib.redirect_stdout(output):
                    result = cli.main(
                        ["snapshot", "restore", str(source), "--from", snapshot.snapshot_id]
                    )

            self.assertEqual(result, 1)
            self.assertEqual((source / "item.txt").read_text(encoding="utf-8"), "after\n")
            self.assertIn("Restore cancelled", output.getvalue())


if __name__ == "__main__":
    unittest.main()
