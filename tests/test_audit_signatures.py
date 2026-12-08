from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from pcat import cli
from pcat.audit import audit_project
from pcat.packer import pack_project
from pcat.signatures import (
    generate_signing_key,
    sign_archive,
    verify_archive_signature,
)


class AuditAndSignatureTests(unittest.TestCase):
    def test_audit_reports_risks_without_changing_project_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "large.txt").write_text("0123456789abcdef", encoding="utf-8")
            (root / "runner.bat").write_text("@echo off\n", encoding="utf-8")
            credential_assignment = (
                "password = 'changeme'\n"
                + "API_"
                + "TOKEN = "
                + '"this-is-a-test-secret-value-123"'
            )
            credential_file = root / "settings.env"
            credential_file.write_text(credential_assignment, encoding="utf-8")
            original_content = credential_file.read_bytes()

            report = audit_project(root, max_file_bytes=8)

            codes = {finding.code for finding in report.findings}
            self.assertIn("LARGE_FILE", codes)
            self.assertIn("EXECUTABLE_REVIEW", codes)
            self.assertIn("POSSIBLE_SECRET", codes)
            self.assertTrue(report.has_errors)
            self.assertEqual(credential_file.read_bytes(), original_content)
            self.assertNotIn("this-is-a-test-secret-value-123", json.dumps(report.to_dict()))

            excluded_report = audit_project(
                root,
                max_file_bytes=8,
                exclude_patterns=["settings.env"],
            )
            self.assertFalse(excluded_report.has_secret_findings)

    def test_audit_cli_json_reports_findings_and_returns_error_for_secret_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "config.txt").write_text(
                "pass" + "word = " + "'example-sensitive-value-987'\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = cli.main(["audit", str(root), "-j"])

            self.assertEqual(result, 1)
            report = json.loads(output.getvalue())
            self.assertTrue(report["has_secret_findings"])
            self.assertEqual(report["findings"][0]["code"], "POSSIBLE_SECRET")
            self.assertNotIn("example-sensitive-value-987", output.getvalue())

    def test_audit_reports_symlinks_without_reading_their_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            outside = root / "outside.txt"
            project.mkdir()
            outside.write_text("outside content\n", encoding="utf-8")
            link = project / "external.txt"
            try:
                os.symlink(outside, link)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Symlink creation is unavailable: {exc}")

            report = audit_project(project)

            self.assertEqual([finding.code for finding in report.findings], ["SYMLINK"])
            self.assertEqual(report.files_scanned, 0)

    def test_signing_key_generation_and_archive_signature_verification(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "data.txt").write_text("release payload\n", encoding="utf-8")
            archive = pack_project(
                source,
                output_base=root / "release.pcat",
                key="archive-key",
                executable=False,
            )
            signing_key = generate_signing_key(root / "release.key")
            self.assertEqual(signing_key.stat().st_size, 32)
            if os.name != "nt":
                self.assertEqual(signing_key.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                generate_signing_key(signing_key)

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    cli.main(
                        [
                            "sign",
                            str(archive.index_path),
                            "--key-file",
                            str(signing_key),
                            "--archive-key",
                            "archive-key",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    cli.main(
                        [
                            "verify-signature",
                            str(archive.index_path),
                            "--key-file",
                            str(signing_key),
                            "--archive-key",
                            "archive-key",
                        ]
                    ),
                    0,
                )

            signature_path = Path(str(archive.index_path) + ".sig")
            self.assertTrue(signature_path.is_file())
            self.assertIn("[SIGNATURE VALID]", output.getvalue())
            self.assertTrue(
                verify_archive_signature(
                    archive.index_path,
                    key_file=signing_key,
                    archive_key="archive-key",
                )
            )

            module_bytes = bytearray(archive.chunk_paths[0].read_bytes())
            module_bytes[-1] ^= 1
            archive.chunk_paths[0].write_bytes(module_bytes)
            self.assertFalse(
                verify_archive_signature(
                    archive.index_path,
                    key_file=signing_key,
                    archive_key="archive-key",
                )
            )
            with self.assertRaisesRegex(ValueError, "invalid archive"):
                sign_archive(
                    archive.index_path,
                    key_file=signing_key,
                    archive_key="archive-key",
                )


if __name__ == "__main__":
    unittest.main()
