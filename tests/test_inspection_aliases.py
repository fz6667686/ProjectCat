from __future__ import annotations

import contextlib
import io
import json
import random
import tempfile
import unittest
import zlib
from pathlib import Path

from pcat import cli
from pcat.modules import inspect_archive
from pcat.packer import pack_project, read_manifest


class InspectionAndAliasTests(unittest.TestCase):
    def test_info_is_concise_and_inspect_reports_file_compression(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            payload = b"repeated text " * 400
            (source / "large.txt").write_bytes(payload)
            (source / "small.txt").write_text("small\n", encoding="utf-8")

            archive = pack_project(
                source,
                output_base=root / "legacy.pcat",
                key="k",
                executable=False,
                project_version="1.2.3",
                note="sample",
            )

            info_output = io.StringIO()
            with contextlib.redirect_stdout(info_output):
                self.assertEqual(cli.main(["info", str(archive.index_path), "-k", "k"]), 0)
            info = info_output.getvalue()
            self.assertIn("Version     : 1.2.3", info)
            self.assertIn("Note        : sample", info)
            self.assertIn("Created     :", info)
            self.assertIn("Bundle size :", info)
            self.assertNotIn("large.txt", info)

            report = inspect_archive(archive.index_path, key="k")
            large_file = next(item for item in report.files if item["path"] == "large.txt")
            self.assertTrue(large_file["compressed_size_is_estimate"])
            self.assertEqual(
                large_file["compressed_size"],
                len(zlib.compress(payload, level=9)),
            )
            self.assertIsNotNone(large_file["compression_percent"])

            inspect_output = io.StringIO()
            with contextlib.redirect_stdout(inspect_output):
                self.assertEqual(cli.main(["inspect", str(archive.index_path), "-k", "k"]), 0)
            detailed = inspect_output.getvalue()
            self.assertIn("large.txt", detailed)
            self.assertIn("raw=", detailed)
            self.assertIn("compressed=~", detailed)

            json_output = io.StringIO()
            with contextlib.redirect_stdout(json_output):
                self.assertEqual(cli.main(["inspect", str(archive.index_path), "-k", "k", "-j"]), 0)
            json_report = json.loads(json_output.getvalue())
            self.assertIn("archive_bytes", json_report)
            self.assertIn("compressed_size_is_estimate", json_report["files"][0])

    def test_incremental_inspection_reports_stored_compressed_size(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "content.txt").write_text("compress me " * 100, encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "incremental.pcat",
                key="k",
                executable=False,
                incremental=True,
                workers=1,
            )

            report = inspect_archive(archive.index_path, key="k")
            item = report.files[0]
            manifest_item = read_manifest(archive.index_path, key="k")[2]["files"][0]
            self.assertFalse(item["compressed_size_is_estimate"])
            self.assertEqual(item["compressed_size"], manifest_item["compressed_size"])

    def test_short_aliases_and_chunk_units(self) -> None:
        parser = cli._build_parser(include_plugins=False)
        kb_args = parser.parse_args(
            ["pack", "project", "-ck=64", "-k", "secret", "-e", "main.py", "-w", "2"]
        )
        self.assertEqual(kb_args.chunk_kb, 64)
        self.assertEqual(kb_args.key, "secret")
        self.assertEqual(kb_args.entry, "main.py")
        self.assertEqual(kb_args.workers, 2)

        mb_args = parser.parse_args(["pack", "project", "--chunk-mb=2"])
        self.assertEqual(mb_args.chunk_kb, 2048)
        self.assertEqual(parser.parse_args(["merge", "out", "a.pcat", "b.pcat", "-cm", "1"]).chunk_kb, 1024)

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["pack", "project", "-ck", "32", "-cm", "1"])

    def test_chunk_size_aliases_control_real_pack_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "payload.bin").write_bytes(random.Random(7).randbytes(100_000))

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    cli.main(
                        [
                            "pack",
                            str(source),
                            "-o",
                            str(root / "megabyte.pcat"),
                            "-k",
                            "k",
                            "-cm=1",
                            "-do",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "pack",
                            str(source),
                            "-o",
                            str(root / "kilobytes.pcat"),
                            "-k",
                            "k",
                            "-ck=64",
                            "-do",
                        ]
                    ),
                    0,
                )

            megabyte_manifest = read_manifest(root / "megabyte.pcat", key="k")[2]
            kilobytes_manifest = read_manifest(root / "kilobytes.pcat", key="k")[2]
            self.assertEqual(len(megabyte_manifest["chunks"]), 1)
            self.assertGreater(len(kilobytes_manifest["chunks"]), 1)


if __name__ == "__main__":
    unittest.main()
