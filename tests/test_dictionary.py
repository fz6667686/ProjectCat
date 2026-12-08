from __future__ import annotations

import contextlib
import hashlib
import json
import io
import os
import random
import tempfile
import unittest
from pathlib import Path

from pcat import cli
from pcat.dictionary import (
    decode_words,
    decode_words_v1,
    encode_words,
    load_dictionary,
    train_dictionary,
    words_from_metadata,
)
from pcat.modules import inspect_archive
from pcat.packer import pack_project, preview_pack, read_manifest, unpack_project


class DictionaryTests(unittest.TestCase):
    def test_length_and_prefix_index_checks_full_word_and_round_trips_bytes(self) -> None:
        words = [b"alpha", b"algae"]
        source = b"alpha algae alone \x00print"

        encoded, used_ids = encode_words(source, words)

        self.assertNotEqual(encoded, source)
        self.assertEqual(used_ids, {1, 2})
        self.assertEqual(decode_words(encoded, words), source)
        self.assertEqual(decode_words_v1(b"\x00\x01", words), b"alpha")

    def test_manifest_dictionary_checksum_is_validated(self) -> None:
        words, dictionary_hash = load_dictionary()
        metadata = {
            "format": "pcatlib-word-map-v1",
            "sha256": dictionary_hash,
            "words": [word.decode("ascii") for word in words],
        }

        self.assertEqual(words_from_metadata(metadata), (words, dictionary_hash))
        metadata["words"][0] = "changed"
        with self.assertRaisesRegex(ValueError, "checksum"):
            words_from_metadata(metadata)

    def test_dictionary_supports_tokens_beyond_one_byte_ids(self) -> None:
        words = [f"token{index:05d}".encode("ascii") for index in range(300)]
        source = words[0] + b" " + words[-1]

        encoded, used_ids = encode_words(source, words)

        self.assertEqual(used_ids, {1, 300})
        self.assertEqual(decode_words(encoded, words), source)

        with tempfile.TemporaryDirectory() as temp_dir:
            library = Path(temp_dir) / "large.pcatlib"
            library.write_text(
                json.dumps(
                    {
                        "format": "pcatlib-word-map-v1",
                        "words": [word.decode("ascii") for word in words],
                    }
                ),
                encoding="utf-8",
            )
            loaded, _ = load_dictionary(library)
            self.assertEqual(len(loaded), 300)
            rng = random.Random(3)
            payload = b" ".join(rng.choice(words[200:]) for _ in range(10000))
            source_dir = Path(temp_dir) / "source"
            source_dir.mkdir()
            (source_dir / "data.txt").write_bytes(payload)
            result = pack_project(
                source_dir,
                output_base=Path(temp_dir) / "dist" / "large.pcat",
                executable=False,
                dictionary=library,
            )
            _, _, manifest = read_manifest(result.index_path)
            extracted, _ = unpack_project(
                result.index_path,
                target_dir=Path(temp_dir) / "unpacked",
            )
            self.assertTrue(result.dictionary_used)
            self.assertEqual(
                manifest["payload_format"],
                "per-file-dictionary-zlib-v2",
            )
            self.assertEqual((extracted / "data.txt").read_bytes(), payload)

    def test_dictionary_pack_is_smaller_and_round_trips(self) -> None:
        words, _ = load_dictionary()
        rng = random.Random(7)
        source_bytes = b" ".join(rng.choice(words) for _ in range(30000))

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "main.py").write_bytes(source_bytes)

            preview = preview_pack(source, executable=False, dictionary=True)
            baseline = pack_project(
                source,
                output_base=root / "baseline" / "sample.pcat",
                executable=False,
            )
            result = pack_project(
                source,
                output_base=root / "dist" / "sample.pcat",
                executable=False,
                dictionary=True,
            )
            _, _, manifest = read_manifest(result.index_path)
            extracted, count = unpack_project(
                result.index_path,
                target_dir=root / "unpacked",
            )
            inspection = inspect_archive(result.index_path)

            self.assertTrue(preview.dictionary_used)
            self.assertLess(result.packed_bytes, baseline.packed_bytes)
            self.assertEqual(
                manifest["payload_format"],
                "per-file-dictionary-zlib-v2",
            )
            self.assertEqual((extracted / "main.py").read_bytes(), source_bytes)
            self.assertEqual(count, 1)
            self.assertTrue(inspection.ok, inspection.issues)
            self.assertEqual(
                hashlib.sha256((extracted / "main.py").read_bytes()).hexdigest(),
                hashlib.sha256(source_bytes).hexdigest(),
            )

    def test_dictionary_cannot_be_combined_with_incremental_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_text("repeated words", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                pack_project(source, incremental=True, dictionary=True)

    def test_dictionary_option_keeps_plain_format_when_it_does_not_help(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            payload = b"small unique payload"
            (source / "data.txt").write_bytes(payload)

            result = pack_project(
                source,
                output_base=root / "dist" / "plain.pcat",
                executable=False,
                dictionary=True,
            )
            _, _, manifest = read_manifest(result.index_path)
            extracted, _ = unpack_project(
                result.index_path,
                target_dir=root / "unpacked",
            )

            self.assertNotEqual(
                manifest.get("payload_format"),
                "per-file-dictionary-zlib-v2",
            )
            self.assertEqual((extracted / "data.txt").read_bytes(), payload)

    def test_training_writes_a_loadable_dictionary_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "training.py"
            source.write_text(
                "custom_identifier = custom_identifier + custom_identifier\n",
                encoding="utf-8",
            )
            library = root / "custom.pcatlib"

            created = train_dictionary(source, library, limit=8)

            self.assertEqual(created, library.resolve())
            words, _ = load_dictionary(library)
            self.assertIn(b"custom_identifier", words)
            with self.assertRaises(FileExistsError):
                train_dictionary(source, library, limit=8)

    def test_cli_trains_and_uses_a_custom_library(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            source_file = source / "main.py"
            dictionary_words, _ = load_dictionary()
            rng = random.Random(7)
            source_file.write_bytes(
                b" ".join(rng.choice(dictionary_words) for _ in range(30000))
            )
            library = root / "custom.pcatlib"
            archive = root / "dist" / "app.pcat"
            output = io.StringIO()
            previous_cwd = Path.cwd()

            try:
                os.chdir(root)
                with contextlib.redirect_stdout(output):
                    self.assertEqual(
                        cli.main(
                            [
                                "dictionary",
                                "train",
                                str(source),
                                "-o",
                                str(library),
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
                                str(archive),
                                "--data-only",
                                "--dictionary-file",
                                str(library),
                            ]
                        ),
                        0,
                    )
            finally:
                os.chdir(previous_cwd)

            _, _, manifest = read_manifest(archive)
            self.assertEqual(manifest["payload_format"], "per-file-dictionary-zlib-v2")
            self.assertIn("[PACKED] Dictionary : used", output.getvalue())
            extracted, _ = unpack_project(
                archive,
                target_dir=root / "unpacked",
            )
            self.assertEqual((extracted / "main.py").read_bytes(), source_file.read_bytes())


if __name__ == "__main__":
    unittest.main()
