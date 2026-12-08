from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from pcat import cli
from pcat.backup import (
    _backup_hmac,
    _canonical_json,
    repair_archive_chunk,
    restore_full_backup,
)
from pcat.modules import inspect_archive
from pcat.packer import (
    MAGIC_CHUNK,
    _xor_transform,
    pack_project,
    read_manifest,
    unpack_project,
)


class ChunkBackupTests(unittest.TestCase):
    def test_backup_is_opt_in_and_repairs_a_corrupted_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            payload = random.Random(12).randbytes(24 * 1024)
            (source / "data.bin").write_bytes(payload)

            without_backup = pack_project(
                source,
                output_base=root / "without-backup" / "app.pcat",
                key="custom-secret",
                chunk_size_kb=1,
            )
            self.assertIsNone(without_backup.backup_path)

            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                key="custom-secret",
                chunk_size_kb=1,
                create_backup=True,
                backup_directory=root / "backup_pcat",
            )
            self.assertIsNotNone(packed.backup_path)
            self.assertLess(packed.backup_path.stat().st_size, packed.packed_bytes // 4)

            damaged_chunk = packed.chunk_paths[3]
            damaged_chunk.write_bytes(b"damaged chunk")

            repaired_paths = repair_archive_chunk(
                packed.index_path,
                key="custom-secret",
                backup_file=packed.backup_path,
            )

            self.assertEqual(repaired_paths, [damaged_chunk])
            self.assertTrue(inspect_archive(packed.index_path, key="custom-secret").ok)

            missing_chunk = packed.chunk_paths[5]
            missing_chunk.unlink()
            repaired_paths = repair_archive_chunk(
                packed.index_path,
                key="custom-secret",
                backup_file=packed.backup_path,
            )
            self.assertEqual(repaired_paths, [missing_chunk])
            self.assertTrue(inspect_archive(packed.index_path, key="custom-secret").ok)

    def test_repairs_two_missing_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.bin").write_bytes(random.Random(9).randbytes(15 * 1024))
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                key="two-chunk-key",
                chunk_size_kb=1,
                create_backup=True,
                backup_directory=root / "backup_pcat",
            )
            damaged = [packed.chunk_paths[2], packed.chunk_paths[7]]
            expected = [path.read_bytes() for path in damaged]
            for path in damaged:
                path.unlink()

            repaired_paths = repair_archive_chunk(
                packed.index_path,
                key="two-chunk-key",
                backup_file=packed.backup_path,
            )

            self.assertEqual(repaired_paths, damaged)
            self.assertEqual([path.read_bytes() for path in damaged], expected)
            self.assertTrue(inspect_archive(packed.index_path, key="two-chunk-key").ok)

    def test_legacy_backup_can_still_repair_one_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.bin").write_bytes(random.Random(15).randbytes(8 * 1024))
            key = "legacy-key"
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                key=key,
                chunk_size_kb=1,
            )
            _, salt, archive_manifest = read_manifest(packed.index_path, key=key)
            chunks = archive_manifest["chunks"]
            parity = bytearray(max(item["size"] for item in chunks))
            header_size = len(MAGIC_CHUNK) + 8
            for path in packed.chunk_paths:
                payload = path.read_bytes()[header_size:]
                for offset, value in enumerate(payload):
                    parity[offset] ^= value
            encrypted_parity = _xor_transform(
                bytes(parity),
                key=key,
                salt=salt,
                chunk_index=0xFFFFFFFE,
            )
            backup_manifest = {
                "format": "pcat-chunk-parity-v1",
                "archive": packed.index_path.name,
                "project": archive_manifest["project"],
                "salt": salt.hex(),
                "chunks": [
                    {
                        "index": item["index"],
                        "file": item["file"],
                        "size": item["size"],
                        "sha256": item["sha256"],
                    }
                    for item in chunks
                ],
                "parity_size": len(parity),
                "parity_sha256": hashlib.sha256(parity).hexdigest(),
                "encrypted_parity_sha256": hashlib.sha256(encrypted_parity).hexdigest(),
            }
            backup_manifest["hmac_sha256"] = _backup_hmac(
                key,
                _canonical_json(backup_manifest),
                encrypted_parity,
            )
            legacy_backup = root / "legacy.backup"
            with zipfile.ZipFile(legacy_backup, "w", compression=zipfile.ZIP_STORED) as archive:
                archive.writestr(
                    "manifest.json",
                    _canonical_json(backup_manifest),
                )
                archive.writestr("parity.bin", encrypted_parity)

            damaged_chunk = packed.chunk_paths[2]
            expected = damaged_chunk.read_bytes()
            damaged_chunk.unlink()
            repaired = repair_archive_chunk(
                packed.index_path,
                key=key,
                backup_file=legacy_backup,
            )

            self.assertEqual(repaired, [damaged_chunk])
            self.assertEqual(damaged_chunk.read_bytes(), expected)

    def test_wrong_key_cannot_use_backup_and_three_damaged_chunks_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.bin").write_bytes(random.Random(5).randbytes(12 * 1024))
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                key="the-real-key",
                chunk_size_kb=1,
                create_backup=True,
                backup_directory=root / "backup_pcat",
            )

            first, second, third = packed.chunk_paths[:3]
            first.write_bytes(b"broken one")
            original_first = first.read_bytes()
            with self.assertRaisesRegex(ValueError, "wrong key or corrupted"):
                repair_archive_chunk(
                    packed.index_path,
                    key="wrong-key",
                    backup_file=packed.backup_path,
                )
            self.assertEqual(first.read_bytes(), original_first)

            second.write_bytes(b"broken two")
            third.write_bytes(b"broken three")
            with self.assertRaisesRegex(ValueError, "found 3"):
                repair_archive_chunk(
                    packed.index_path,
                    key="the-real-key",
                    backup_file=packed.backup_path,
                )
            self.assertEqual(first.read_bytes(), original_first)

    def test_cli_backup_flag_and_repair_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "sample"
            source.mkdir()
            (source / "main.py").write_bytes(random.Random(3).randbytes(5000))
            archive = root / "dist" / "sample.pcat"
            output = io.StringIO()
            previous_cwd = Path.cwd()
            try:
                os.chdir(root)
                with contextlib.redirect_stdout(output):
                    self.assertEqual(
                        cli.main(
                            [
                                "pack",
                                str(source),
                                "-o",
                                str(archive),
                                "-ck",
                                "1",
                            ]
                        ),
                        0,
                    )
                    self.assertFalse((root / "backup_pcat").exists())
                    self.assertEqual(
                        cli.main(
                            [
                                "pack",
                                str(source),
                                "-o",
                                str(archive),
                                "-ck",
                                "0",
                                "-b",
                            ]
                        ),
                        0,
                    )
                    (root / "dist" / "sample_000.pcat").write_bytes(b"corrupt")
                    self.assertEqual(
                        cli.main(
                            [
                                "repair",
                                str(archive),
                                "--backup",
                                str(root / "backup_pcat" / "sample.backup"),
                            ]
                        ),
                        0,
                    )
            finally:
                os.chdir(previous_cwd)

            self.assertIn("[PACKED] Backup", output.getvalue())
            self.assertIn("[WARN] Backup is", output.getvalue())
            self.assertTrue((root / "backup_pcat" / "sample.backup").is_file())
            self.assertIn("[REPAIRED] Module chunk restored", output.getvalue())

    def test_full_backup_restores_archive_from_one_remaining_module(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            original = random.Random(18).randbytes(11 * 1024)
            (source / "data.bin").write_bytes(original)
            index_path = root / "dist" / "sample.pcat"

            self.assertEqual(
                cli.main(
                    [
                        "pack",
                        str(source),
                        "-o",
                        str(index_path),
                        "-ck",
                        "1",
                        "-bf",
                    ]
                ),
                0,
            )
            module_paths = sorted(index_path.parent.glob("sample_*.pcat"))
            survivor = module_paths[4]
            with self.assertRaisesRegex(ValueError, "[Ww]rong key or invalid"):
                restore_full_backup(survivor, key="incorrect")
            info_output = io.StringIO()
            with contextlib.redirect_stdout(info_output):
                self.assertEqual(cli.main(["info", str(index_path)]), 0)
            actual_bundle_size = index_path.stat().st_size + sum(
                path.stat().st_size for path in module_paths
            )
            self.assertIn(f"Bundle size : {actual_bundle_size} B", info_output.getvalue())
            index_path.unlink()
            for module_path in module_paths:
                if module_path != survivor:
                    module_path.unlink()

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    cli.main(
                        [
                            "restore",
                            str(survivor),
                            "-o",
                            str(root / "restored"),
                        ]
                    ),
                    0,
                )
            restored_index = root / "restored" / "sample.pcat"
            self.assertTrue(inspect_archive(restored_index).ok)
            unpacked, count = unpack_project(
                restored_index,
                target_dir=root / "unpacked",
            )
            self.assertEqual(count, 1)
            self.assertEqual((unpacked / "data.bin").read_bytes(), original)

    def test_full_backup_alt_writes_restorable_copies_to_each_volume(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.txt").write_text("recover me", encoding="utf-8")
            volumes = [root / "disk-a", root / "disk-b"]
            for volume in volumes:
                volume.mkdir()

            with patch("pcat.backup._volume_roots", return_value=volumes):
                self.assertEqual(
                    cli.main(
                        [
                            "pack",
                            str(source),
                            "-o",
                            str(root / "dist" / "sample.pcat"),
                            "--backup-full",
                            "alt",
                        ]
                    ),
                    0,
                )

            backup_paths = []
            for volume in volumes:
                paths = list((volume / "pcat" / "backups").glob("*.backup"))
                self.assertEqual(len(paths), 1)
                backup_paths.append(paths[0])
            restored_index, _ = restore_full_backup(
                backup_paths[0],
                target_directory=root / "restored",
            )
            self.assertTrue(inspect_archive(restored_index).ok)

    def test_backup_parity_is_encrypted_and_authenticated(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.bin").write_bytes(random.Random(8).randbytes(8000))
            packed = pack_project(
                source,
                output_base=root / "dist" / "source.pcat",
                key="secret",
                chunk_size_kb=1,
                create_backup=True,
                backup_directory=root / "backup_pcat",
            )
            header_size = len(MAGIC_CHUNK) + 8
            payloads = [path.read_bytes()[header_size:] for path in packed.chunk_paths]
            parity = bytearray(max(map(len, payloads)))
            for chunk_data in payloads:
                for offset, value in enumerate(chunk_data):
                    parity[offset] ^= value
            with zipfile.ZipFile(packed.backup_path) as backup:
                self.assertNotEqual(backup.read("parity_0.bin"), bytes(parity))

            packed.chunk_paths[0].write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "wrong key or corrupted"):
                repair_archive_chunk(
                    packed.index_path,
                    key="wrong-secret",
                    backup_file=packed.backup_path,
                )


if __name__ == "__main__":
    unittest.main()
