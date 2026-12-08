from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pcat.modules import merge_archives, pack_with_profile, split_archive
from pcat.packer import _normalize_rel_path, pack_project, unpack_project


class ArchiveWorkflowTests(unittest.TestCase):
    def test_normalize_preserves_dotfiles(self) -> None:
        self.assertEqual(_normalize_rel_path("./.hidden.py"), ".hidden.py")
        self.assertEqual(_normalize_rel_path(".config/app.py"), ".config/app.py")

    def test_pack_accepts_hidden_entry_point(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / ".hidden.py").write_text("print('hidden')\n", encoding="utf-8")
            (source / ".config").mkdir()
            (source / ".config" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

            packed = pack_project(
                source,
                output_base=root / "hidden.pcat",
                key="test-key",
                entry_point=".hidden.py",
            )
            unpacked = root / "unpacked"
            unpack_project(packed.index_path, unpacked, key="test-key")

            self.assertEqual(packed.entry_point, ".hidden.py")
            self.assertTrue((unpacked / ".hidden.py").is_file())
            self.assertTrue((unpacked / ".config" / "app.py").is_file())

    def test_pack_defaults_to_data_only_without_entry_point(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "data"
            source.mkdir()
            (source / "records.json").write_text("[]\n", encoding="utf-8")

            packed, profile = pack_with_profile(
                source,
                output_base=root / "data.pcat",
                key="test-key",
            )

            self.assertIsNone(profile)
            self.assertFalse(packed.executable)
            self.assertIsNone(packed.entry_point)

    def test_split_accepts_one_part_and_rejects_invalid_options(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "data"
            source.mkdir()
            (source / "a.txt").write_text("a", encoding="utf-8")
            (source / "b.txt").write_text("b", encoding="utf-8")
            packed = pack_project(
                source,
                output_base=root / "data.pcat",
                key="test-key",
                executable=False,
            )

            parts = split_archive(
                packed.index_path,
                output_dir=root / "parts",
                key="test-key",
                num_parts=1,
            )
            self.assertEqual(len(parts), 1)

            with self.assertRaisesRegex(ValueError, "positive"):
                split_archive(packed.index_path, key="test-key", num_parts=0)
            with self.assertRaisesRegex(ValueError, "together"):
                split_archive(
                    packed.index_path,
                    key="test-key",
                    per_file=True,
                    num_parts=1,
                )

    def test_prefix_merge_never_overwrites_prefixed_collision(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first = root / "first"
            second = root / "b"
            (first / "b").mkdir(parents=True)
            second.mkdir()
            (first / "same.txt").write_text("first top-level", encoding="utf-8")
            (first / "b" / "same.txt").write_text("first prefixed", encoding="utf-8")
            (second / "same.txt").write_text("second", encoding="utf-8")

            first_archive = pack_project(
                first,
                output_base=root / "first.pcat",
                key="test-key",
                executable=False,
            )
            second_archive = pack_project(
                second,
                output_base=root / "second.pcat",
                key="test-key",
                executable=False,
            )
            merged = merge_archives(
                [first_archive.index_path, second_archive.index_path],
                root / "merged.pcat",
                key="test-key",
                on_conflict="prefix",
            )
            unpacked = root / "merged"
            unpack_project(merged.index_path, unpacked, key="test-key")

            self.assertEqual(
                (unpacked / "b" / "same.txt").read_text(encoding="utf-8"),
                "first prefixed",
            )
            self.assertEqual(
                (unpacked / "b_1" / "same.txt").read_text(encoding="utf-8"),
                "second",
            )


if __name__ == "__main__":
    unittest.main()
