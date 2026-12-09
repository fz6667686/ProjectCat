from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from pcat import cli
from pcat.modules import inspect_archive
from pcat.packer import pack_project
from pcat.remote import RemoteAsset, _parse_source, fetch_archive


class RemoteArchiveTests(unittest.TestCase):
    def _create_archive(self, root: Path):
        source = root / "source"
        source.mkdir()
        (source / "data.bin").write_bytes(os.urandom(12 * 1024))
        return pack_project(
            source,
            output_base=root / "release" / "sample.pcat",
            key="remote-test-key",
            chunk_size_kb=1,
            executable=False,
        )

    def test_fetch_github_release_downloads_index_and_all_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packed = self._create_archive(root)
            files = [packed.index_path, *packed.chunk_paths]
            assets = [
                RemoteAsset(path.name, f"https://assets.example/{path.name}")
                for path in files
            ]

            def download(url, destination, provider, token_env):
                source_path = next(path for path in files if path.name == Path(urlsplit(url).path).name)
                destination.write_bytes(source_path.read_bytes())

            output = root / "downloads"
            with (
                patch(
                    "pcat.remote._get_release_assets",
                    return_value=(assets, "v1"),
                ),
                patch("pcat.remote._download_file", side_effect=download),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                index_path = fetch_archive(
                    "owner/project",
                    output_dir=output,
                    key="remote-test-key",
                )

            self.assertEqual(index_path, output / packed.index_path.name)
            self.assertTrue(inspect_archive(index_path, key="remote-test-key").ok)
            self.assertTrue(
                all((output / path.name).is_file() for path in packed.chunk_paths)
            )

    def test_fetch_direct_https_index_downloads_sibling_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packed = self._create_archive(root)
            files = [packed.index_path, *packed.chunk_paths]
            by_name = {path.name: path for path in files}

            def download(url, destination, provider, token_env):
                asset_name = Path(urlsplit(url).path).name
                destination.write_bytes(by_name[asset_name].read_bytes())

            output = root / "downloads"
            with (
                patch("pcat.remote._download_file", side_effect=download),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                index_path = fetch_archive(
                    "https://assets.example/releases/sample.pcat",
                    output_dir=output,
                    key="remote-test-key",
                )

            self.assertTrue(inspect_archive(index_path, key="remote-test-key").ok)

    def test_fetch_refuses_to_overwrite_existing_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            packed = self._create_archive(root)
            assets = [
                RemoteAsset(packed.index_path.name, "https://assets.example/sample.pcat"),
                *[
                    RemoteAsset(path.name, f"https://assets.example/{path.name}")
                    for path in packed.chunk_paths
                ],
            ]
            output = root / "downloads"
            output.mkdir()
            existing = output / packed.index_path.name
            existing.write_bytes(b"keep")

            def download(url, destination, provider, token_env):
                source_path = next(
                    path
                    for path in [packed.index_path, *packed.chunk_paths]
                    if path.name == Path(urlsplit(url).path).name
                )
                destination.write_bytes(source_path.read_bytes())

            with (
                patch(
                    "pcat.remote._get_release_assets",
                    return_value=(assets, "v1"),
                ),
                patch("pcat.remote._download_file", side_effect=download),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(FileExistsError),
            ):
                fetch_archive(
                    "owner/project",
                    output_dir=output,
                    key="remote-test-key",
                )
            self.assertEqual(existing.read_bytes(), b"keep")

    def test_run_remote_confirms_and_forwards_entry_arguments(self) -> None:
        output = io.StringIO()
        completed_run = 9
        with (
            patch(
                "pcat.cli.get_plugin_manager",
                return_value=SimpleNamespace(commands={}),
            ),
            patch("pcat.cli.fetch_archive", return_value=Path("downloaded.pcat")) as fetch,
            patch("pcat.cli.run_project", return_value=completed_run) as run,
            patch("pcat.cli._confirm_project_launch", return_value=True) as confirm,
            contextlib.redirect_stdout(output),
        ):
            result = cli.main(
                [
                    "run-remote",
                    "owner/project",
                    "--tag",
                    "v1",
                    "--",
                    "--verbose",
                ]
            )

        self.assertEqual(result, completed_run)
        confirm.assert_called_once()
        fetch.assert_called_once()
        self.assertEqual(run.call_args.kwargs["extra_args"], ["--verbose"])

    def test_run_remote_cancel_does_not_download(self) -> None:
        with (
            patch(
                "pcat.cli.get_plugin_manager",
                return_value=SimpleNamespace(commands={}),
            ),
            patch("pcat.cli.fetch_archive") as fetch,
            patch("pcat.cli._confirm_project_launch", return_value=False),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = cli.main(["run-remote", "owner/project"])

        self.assertEqual(result, 1)
        fetch.assert_not_called()

    def test_sources_accept_github_gitlab_and_direct_https_only(self) -> None:
        self.assertEqual(
            _parse_source("https://github.com/owner/project"),
            ("github", "owner/project", None),
        )
        self.assertEqual(
            _parse_source("https://gitlab.com/group/subgroup/project.git"),
            ("gitlab", "group/subgroup/project", None),
        )
        self.assertEqual(
            _parse_source("https://downloads.example/releases/app.pcat"),
            (None, None, "https://downloads.example/releases/app.pcat"),
        )
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            _parse_source("http://downloads.example/releases/app.pcat")


if __name__ == "__main__":
    unittest.main()
