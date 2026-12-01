from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import struct
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pcat.modules import inspect_archive
from pcat.packer import _safe_child_path, read_manifest

DEFAULT_SIGNING_KEY_FILE = Path.home() / ".pcat" / "signing.key"
SIGNATURE_FORMAT = "pcat-hmac-sha256-v1"
SIGNATURE_SUFFIX = ".sig"
SIGNING_KEY_BYTES = 32


def generate_signing_key(
    output_path: str | Path = DEFAULT_SIGNING_KEY_FILE,
) -> Path:
    key_path = Path(output_path).expanduser().resolve()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(SIGNING_KEY_BYTES)
    descriptor = os.open(
        key_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "wb") as key_file:
            key_file.write(key)
            key_file.flush()
            os.fsync(key_file.fileno())
    except Exception:
        key_path.unlink(missing_ok=True)
        raise
    return key_path


def _read_signing_key(key_path: str | Path) -> bytes:
    path = Path(key_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(
            f"Signing key not found: {path}. Create one with 'pcat signing-keygen'."
        )
    key = path.read_bytes()
    if len(key) < SIGNING_KEY_BYTES:
        raise ValueError(
            f"Signing key must contain at least {SIGNING_KEY_BYTES} bytes: {path}"
        )
    return key


def _archive_members(
    index_file: str | Path,
    archive_key: str | None,
) -> tuple[Path, list[tuple[str, Path]]]:
    index_path, _, manifest = read_manifest(index_file, key=archive_key)
    if not isinstance(manifest.get("chunks"), list):
        raise ValueError("Invalid archive manifest: chunks must be a list")

    root = index_path.parent.resolve()
    members: list[tuple[str, Path]] = [(index_path.name, index_path)]
    for chunk in manifest["chunks"]:
        if not isinstance(chunk, dict) or not isinstance(chunk.get("file"), str):
            raise ValueError("Invalid archive manifest: each chunk needs a filename")
        name = chunk["file"].replace("\\", "/")
        module_path = _safe_child_path(root, name)
        lexical_path = root.joinpath(*name.split("/"))
        if any(
            parent.is_symlink()
            for parent in (lexical_path, *lexical_path.parents)
            if parent == root or parent.is_relative_to(root)
        ):
            raise ValueError(f"Refusing to sign an archive module through a symbolic link: {name}")
        if not module_path.is_file():
            raise FileNotFoundError(f"Archive module not found: {module_path}")
        members.append((name, module_path))
    return index_path, members


def _archive_mac(key: bytes, members: list[tuple[str, Path]]) -> str:
    mac = hmac.new(key, digestmod=hashlib.sha256)
    mac.update(b"ProjectCats archive signature\x00v1\x00")
    for name, path in members:
        encoded_name = name.encode("utf-8")
        mac.update(struct.pack(">I", len(encoded_name)))
        mac.update(encoded_name)
        mac.update(struct.pack(">Q", path.stat().st_size))
        with path.open("rb") as source:
            while True:
                block = source.read(1024 * 1024)
                if not block:
                    break
                mac.update(block)
    return mac.hexdigest()


def signature_path_for(index_file: str | Path) -> Path:
    path = Path(index_file).resolve()
    return path.with_name(path.name + SIGNATURE_SUFFIX)


def sign_archive(
    index_file: str | Path,
    key_file: str | Path = DEFAULT_SIGNING_KEY_FILE,
    signature_file: str | Path | None = None,
    archive_key: str | None = None,
) -> Path:
    inspection = inspect_archive(index_file, key=archive_key)
    if not inspection.ok:
        raise ValueError(
            "Refusing to sign an invalid archive: " + "; ".join(inspection.issues)
        )

    index_path, members = _archive_members(index_file, archive_key)
    signing_key = _read_signing_key(key_file)
    signature = {
        "format": SIGNATURE_FORMAT,
        "algorithm": "HMAC-SHA256",
        "signed_at": datetime.now(timezone.utc).isoformat(),
        "signature": _archive_mac(signing_key, members),
    }
    output = (
        Path(signature_file).expanduser().resolve()
        if signature_file is not None
        else signature_path_for(index_path)
    )
    protected_paths = {index_path.resolve(), Path(key_file).expanduser().resolve()}
    protected_paths.update(path.resolve() for _, path in members[1:])
    if output in protected_paths:
        raise ValueError("The signature output must not overwrite the archive or signing key.")
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.",
        suffix=".tmp",
        dir=output.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as target:
            json.dump(signature, target, ensure_ascii=False, indent=2)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, output)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return output


def verify_archive_signature(
    index_file: str | Path,
    key_file: str | Path = DEFAULT_SIGNING_KEY_FILE,
    signature_file: str | Path | None = None,
    archive_key: str | None = None,
) -> bool:
    index_path, members = _archive_members(index_file, archive_key)
    signature_path = (
        Path(signature_file).expanduser().resolve()
        if signature_file is not None
        else signature_path_for(index_path)
    )
    if signature_path == Path(key_file).expanduser().resolve():
        raise ValueError("The signature file and signing key must be different files.")
    try:
        metadata: Any = json.loads(signature_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read signature file {signature_path}: {exc}") from exc
    if (
        not isinstance(metadata, dict)
        or metadata.get("format") != SIGNATURE_FORMAT
        or metadata.get("algorithm") != "HMAC-SHA256"
    ):
        raise ValueError(f"Unsupported or malformed signature file: {signature_path}")

    expected = metadata.get("signature")
    if (
        not isinstance(expected, str)
        or len(expected) != hashlib.sha256().digest_size * 2
        or any(char not in "0123456789abcdef" for char in expected)
    ):
        raise ValueError(f"Invalid HMAC value in signature file: {signature_path}")

    signing_key = _read_signing_key(key_file)
    actual = _archive_mac(signing_key, members)
    return hmac.compare_digest(expected, actual)
