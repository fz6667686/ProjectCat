from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pcat.modules import inspect_archive
from pcat.packer import _safe_child_path, read_manifest

_CHUNK_NAME = re.compile(r".+_[0-9]{3,}\.pcat\Z", re.IGNORECASE)
_REPOSITORY_PART = re.compile(r"[A-Za-z0-9_.-]+\Z")
_USER_AGENT = "ProjectCats-CLI"
_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class RemoteAsset:
    name: str
    url: str


def fetch_archive(
    source: str,
    output_dir: str | Path | None = None,
    key: str | None = None,
    asset_name: str | None = None,
    tag: str | None = None,
    token_env: str | None = None,
    announce: bool = True,
) -> Path:
    provider, repository, direct_url = _parse_source(source)
    if direct_url is not None:
        if asset_name or tag:
            raise ValueError("--asset and --tag apply only to GitHub/GitLab repositories")
        assets = []
        release_name = None
        index_asset = RemoteAsset(
            name=Path(urllib.parse.urlsplit(direct_url).path).name,
            url=direct_url,
        )
    else:
        assets, release_name = _get_release_assets(
            provider,
            repository,
            tag,
            token_env,
        )
        index_asset = _select_index_asset(assets, asset_name)

    index_name = _safe_asset_name(index_asset.name)
    destination = Path(output_dir).expanduser().resolve() if output_dir else Path.cwd()
    destination.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".pcat-fetch-", dir=destination) as temporary:
        stage = Path(temporary)
        index_path = _safe_child_path(stage, index_name)
        _download_file(index_asset.url, index_path, provider, token_env)

        _, _, manifest = read_manifest(index_path, key=key)
        chunks = manifest.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            raise ValueError("Invalid archive manifest: chunks must be a non-empty list")

        downloaded: list[Path] = [index_path]
        seen_paths = {index_path.resolve()}
        available_assets: dict[str, list[RemoteAsset]] = {}
        for item in assets:
            available_assets.setdefault(item.name, []).append(item)

        for chunk in chunks:
            if not isinstance(chunk, dict) or not isinstance(chunk.get("file"), str):
                raise ValueError("Invalid archive manifest: each chunk needs a filename")
            relative_name = chunk["file"].replace("\\", "/")
            chunk_path = _safe_child_path(stage, relative_name)
            if chunk_path.resolve() in seen_paths:
                raise ValueError("Invalid archive manifest: duplicate module filename")
            seen_paths.add(chunk_path.resolve())

            if direct_url is not None:
                chunk_url = _sibling_url(direct_url, relative_name)
            else:
                matches = available_assets.get(Path(relative_name).name, [])
                if len(matches) != 1:
                    raise ValueError(
                        f"Expected exactly one release asset for module "
                        f"'{Path(relative_name).name}', found {len(matches)}"
                    )
                chunk_url = matches[0].url
            _download_file(chunk_url, chunk_path, provider, token_env)
            downloaded.append(chunk_path)

        inspection = inspect_archive(index_path, key=key)
        if not inspection.ok:
            raise ValueError(
                "Downloaded archive failed integrity verification: "
                + "; ".join(inspection.issues)
            )

        targets = [
            (path, _safe_child_path(destination, path.relative_to(stage).as_posix()))
            for path in downloaded
        ]
        collisions = [target for _, target in targets if target.exists()]
        if collisions:
            listed = ", ".join(str(path) for path in collisions)
            raise FileExistsError(
                f"Refusing to overwrite existing archive file(s): {listed}"
            )

        published: list[Path] = []
        try:
            for staged_path, target_path in targets:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged_path, target_path)
                published.append(target_path)
        except Exception:
            for path in published:
                path.unlink(missing_ok=True)
            raise

    result = destination / index_name
    if announce:
        label = f" ({release_name})" if release_name else ""
        print(f"[DOWNLOADED] {result}{label}")
        print(f"[DOWNLOADED] Modules: {len(downloaded) - 1}")
    return result


def _parse_source(source: str) -> tuple[str | None, str | None, str | None]:
    raw = source.strip()
    if not raw:
        raise ValueError("Repository or HTTPS archive URL cannot be empty")

    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme:
        parts = [part for part in raw.strip("/").split("/") if part]
        if len(parts) != 2 or not all(_REPOSITORY_PART.fullmatch(part) for part in parts):
            raise ValueError(
                "Use owner/repo, a GitHub/GitLab repository URL, or a direct HTTPS .pcat URL"
            )
        return "github", "/".join(parts), None

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Remote sources must use HTTPS and must not include URL credentials")

    host = parsed.hostname.lower()
    path = parsed.path.strip("/")
    if host in {"github.com", "www.github.com"}:
        parts = path.split("/")
        if len(parts) == 2 and parts[1].endswith(".git"):
            parts[1] = parts[1][:-4]
        if len(parts) == 2 and all(
            _REPOSITORY_PART.fullmatch(part) and part not in {".", ".."}
            for part in parts
        ):
            return "github", "/".join(parts), None
    elif host in {"gitlab.com", "www.gitlab.com"}:
        parts = path.split("/")
        if len(parts) >= 2 and parts[-1].endswith(".git"):
            parts[-1] = parts[-1][:-4]
        if len(parts) >= 2 and not parts[-1].lower().endswith(".pcat") and all(
            _REPOSITORY_PART.fullmatch(part) and part not in {".", ".."}
            for part in parts
        ):
            return "gitlab", "/".join(parts), None

    if Path(parsed.path).suffix.lower() != ".pcat":
        raise ValueError(
            "Direct sources must be HTTPS URLs to a .pcat index file"
        )
    return None, None, raw


def _get_release_assets(
    provider: str | None,
    repository: str | None,
    tag: str | None,
    token_env: str | None,
) -> tuple[list[RemoteAsset], str]:
    if provider not in {"github", "gitlab"} or repository is None:
        raise ValueError("Unsupported repository provider")

    token_name = token_env or ("GITHUB_TOKEN" if provider == "github" else "GITLAB_TOKEN")
    token = os.environ.get(token_name)
    headers = {"Accept": "application/vnd.github+json"} if provider == "github" else {}
    if token:
        if provider == "github":
            headers["Authorization"] = f"Bearer {token}"
        else:
            headers["PRIVATE-TOKEN"] = token

    if provider == "github":
        endpoint = (
            f"https://api.github.com/repos/{repository}/releases/"
            f"tags/{urllib.parse.quote(tag, safe='')}"
            if tag
            else f"https://api.github.com/repos/{repository}/releases/latest"
        )
    else:
        encoded_repo = urllib.parse.quote(repository, safe="")
        endpoint = (
            f"https://gitlab.com/api/v4/projects/{encoded_repo}/releases/"
            f"{urllib.parse.quote(tag, safe='')}"
            if tag
            else f"https://gitlab.com/api/v4/projects/{encoded_repo}/releases/permalink/latest"
        )

    release = _read_json(endpoint, headers)
    if provider == "github":
        raw_assets = release.get("assets", [])
        release_name = str(release.get("tag_name", "release"))
        raw_items = [
            (item.get("name"), item.get("browser_download_url"))
            for item in raw_assets
            if isinstance(item, dict)
        ] if isinstance(raw_assets, list) else []
    else:
        assets_block = release.get("assets", {})
        raw_assets = assets_block.get("links", []) if isinstance(assets_block, dict) else []
        release_name = str(release.get("tag_name", tag or "latest"))
        raw_items = [
            (
                item.get("name"),
                item.get("direct_asset_url") or item.get("url"),
            )
            for item in raw_assets
            if isinstance(item, dict)
        ] if isinstance(raw_assets, list) else []

    assets = [
        RemoteAsset(str(name), str(url))
        for name, url in raw_items
        if isinstance(name, str) and isinstance(url, str)
    ]
    if not assets:
        raise ValueError(f"No downloadable assets found in {provider} release {release_name}")
    return assets, release_name


def _select_index_asset(assets: list[RemoteAsset], requested_name: str | None) -> RemoteAsset:
    archive_assets = [
        asset
        for asset in assets
        if asset.name.lower().endswith(".pcat")
    ]
    if requested_name:
        matches = [asset for asset in archive_assets if asset.name == requested_name]
        if len(matches) != 1:
            available = ", ".join(asset.name for asset in archive_assets) or "(none)"
            raise ValueError(
                f"Index asset '{requested_name}' not found. Candidate indexes: {available}"
            )
        return matches[0]
    candidates = [
        asset for asset in archive_assets if not _CHUNK_NAME.fullmatch(asset.name)
    ]
    if len(candidates) != 1:
        available = ", ".join(asset.name for asset in candidates) or "(none)"
        raise ValueError(
            "Could not uniquely select the archive index. "
            f"Use --asset <name>. Candidate indexes: {available}"
        )
    return candidates[0]


def _read_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    request_headers = {"User-Agent": _USER_AGENT, **headers}
    request = urllib.request.Request(url, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            _require_https_response(response)
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(
                f"Release not found at {url}. Specify a published release tag with --tag."
            ) from exc
        raise RuntimeError(f"Release request failed with HTTP {exc.code}: {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not connect to release service: {exc.reason}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Release service returned invalid JSON: {url}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Release service returned an unexpected response: {url}")
    return payload


def _download_file(
    url: str,
    destination: Path,
    provider: str | None,
    token_env: str | None,
) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"Refusing non-HTTPS asset URL: {url}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": _USER_AGENT}
    token_name = token_env or ("GITHUB_TOKEN" if provider == "github" else "GITLAB_TOKEN")
    token = os.environ.get(token_name) if provider else None
    if token:
        if provider == "github" and parsed.hostname.lower() in {
            "api.github.com",
            "github.com",
        }:
            headers["Authorization"] = f"Bearer {token}"
        elif provider == "gitlab" and parsed.hostname.lower() == "gitlab.com":
            headers["PRIVATE-TOKEN"] = token

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            _require_https_response(response)
            with destination.open("wb") as target:
                shutil.copyfileobj(response, target, length=1024 * 1024)
    except urllib.error.HTTPError as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Asset download failed with HTTP {exc.code}: {url}") from exc
    except urllib.error.URLError as exc:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"Could not download archive asset: {exc.reason}") from exc
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def _safe_asset_name(name: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or Path(name).name != name
    ):
        raise ValueError(f"Invalid release asset filename: {name!r}")
    if not name.lower().endswith(".pcat"):
        raise ValueError(f"Archive index asset must end in .pcat: {name}")
    return name


def _sibling_url(index_url: str, relative_name: str) -> str:
    parsed = urllib.parse.urlsplit(index_url)
    path = parsed.path.rsplit("/", 1)[0]
    module_path = "/".join(
        urllib.parse.quote(part, safe="") for part in relative_name.split("/")
    )
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, f"{path}/{module_path}", parsed.query, "")
    )


def _require_https_response(response: Any) -> None:
    final_url = urllib.parse.urlsplit(response.geturl())
    if final_url.scheme.lower() != "https" or not final_url.hostname:
        raise ValueError("Refusing an HTTP redirect while downloading a remote archive")
