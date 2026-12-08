from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pcat import cli
from pcat.packer import pack_project, read_manifest
from pcat.signatures import (
    STAMP_FIELD,
    _write_embedded_manifest,
    generate_publisher_keypair,
    stamp_archive,
    verify_archive_stamp,
)


class PublisherStampTests(unittest.TestCase):
    def test_stamp_is_embedded_and_binds_the_offset_and_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_text("print('hello')\n", encoding="utf-8")
            private_key = root / "publisher.key"
            public_key = root / "publisher.pub"
            generate_publisher_keypair(private_key, public_key)
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                key="archive-key",
                executable=False,
            )

            with patch(
                "pcat.signatures.TRUSTED_PUBLISHER_KEY_FILE",
                public_key,
            ):
                stamped = stamp_archive(
                    packed.index_path,
                    private_key_file=private_key,
                    archive_key="archive-key",
                )
                self.assertEqual(stamped, packed.index_path)
                self.assertTrue(
                    verify_archive_stamp(
                        packed.index_path,
                        archive_key="archive-key",
                    )
                )

                _, salt, manifest = read_manifest(
                    packed.index_path,
                    key="archive-key",
                )
                offset = manifest[STAMP_FIELD]["offset"]
                self.assertEqual(len(offset), 32)
                self.assertFalse(packed.index_path.with_suffix(".pcat.sig").exists())

                manifest[STAMP_FIELD]["offset"] = "0" * 32
                _write_embedded_manifest(
                    packed.index_path,
                    salt,
                    manifest,
                    "archive-key",
                )
                self.assertFalse(
                    verify_archive_stamp(
                        packed.index_path,
                        archive_key="archive-key",
                    )
                )

    def test_stamp_rejects_a_private_key_not_pinned_in_this_build(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_text("sample", encoding="utf-8")
            trusted_private = root / "trusted.key"
            trusted_public = root / "trusted.pub"
            other_private = root / "other.key"
            other_public = root / "other.pub"
            generate_publisher_keypair(trusted_private, trusted_public)
            generate_publisher_keypair(other_private, other_public)
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                executable=False,
            )

            with patch(
                "pcat.signatures.TRUSTED_PUBLISHER_KEY_FILE",
                trusted_public,
            ):
                with self.assertRaisesRegex(ValueError, "does not match"):
                    stamp_archive(
                        packed.index_path,
                        private_key_file=other_private,
                    )

    def test_verification_fails_if_a_module_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_bytes(b"original")
            private_key = root / "publisher.key"
            public_key = root / "publisher.pub"
            generate_publisher_keypair(private_key, public_key)
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                executable=False,
            )

            with patch(
                "pcat.signatures.TRUSTED_PUBLISHER_KEY_FILE",
                public_key,
            ):
                stamp_archive(packed.index_path, private_key_file=private_key)
                packed.chunk_paths[0].write_bytes(
                    packed.chunk_paths[0].read_bytes() + b"changed"
                )
                self.assertFalse(verify_archive_stamp(packed.index_path))

    def test_stamp_refuses_full_backup_archives(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_text("full backup", encoding="utf-8")
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                executable=False,
                full_backup="embedded",
            )

            with self.assertRaisesRegex(ValueError, "recovery copy would remain unsigned"):
                stamp_archive(packed.index_path)

    def test_cli_stamps_and_verifies_without_a_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_text("cli test", encoding="utf-8")
            private_key = root / "publisher.key"
            public_key = root / "publisher.pub"
            generate_publisher_keypair(private_key, public_key)
            packed = pack_project(
                source,
                output_base=root / "dist" / "app.pcat",
                executable=False,
            )
            output = io.StringIO()

            with patch(
                "pcat.signatures.TRUSTED_PUBLISHER_KEY_FILE",
                public_key,
            ), contextlib.redirect_stdout(output):
                self.assertEqual(
                    cli.main(
                        [
                            "stamp",
                            str(packed.index_path),
                            "--key-file",
                            str(private_key),
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(["verify-stamp", str(packed.index_path)]),
                    0,
                )

            self.assertIn("[OFFSET]", output.getvalue())
            self.assertIn("[TRUSTED STAMP VALID]", output.getvalue())
            self.assertFalse(packed.index_path.with_suffix(".pcat.sig").exists())


if __name__ == "__main__":
    unittest.main()
