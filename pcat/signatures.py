from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import struct
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from pcat.backup import FULL_BACKUP_MAGIC
from pcat.config import load_config
from pcat.modules import inspect_archive
from pcat.packer import (
    MAGIC_CHUNK,
    MAGIC_INDEX,
    _safe_child_path,
    _xor_transform,
    read_manifest,
)

DEFAULT_SIGNING_KEY_FILE = Path.home() / ".pcat" / "signing.key"
DEFAULT_PUBLISHER_KEY_FILE = Path.home() / ".pcat" / "publisher.key"
TRUSTED_PUBLISHER_KEY_FILE = Path(__file__).with_name("publisher.pub")
SIGNATURE_FORMAT = "pcat-hmac-sha256-v1"
SIGNATURE_SUFFIX = ".sig"
SIGNING_KEY_BYTES = 32
STAMP_FORMAT = "pcat-ed25519-offset-v1"
STAMP_FIELD = "publisher_signature"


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


def _write_new_key(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
    except Exception:
        path.unlink(missing_ok=True)
        raise


def generate_publisher_keypair(
    private_key_file: str | Path = DEFAULT_PUBLISHER_KEY_FILE,
    public_key_file: str | Path | None = None,
) -> tuple[Path, Path]:
    private_path = Path(private_key_file).expanduser().resolve()
    public_path = (
        Path(public_key_file).expanduser().resolve()
        if public_key_file is not None
        else Path.cwd() / "publisher.pub"
    )
    if private_path == public_path:
        raise ValueError("Private and public key paths must be different.")

    private_key = Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    _write_new_key(private_path, private_bytes, 0o600)
    try:
        _write_new_key(public_path, public_bytes, 0o644)
    except Exception:
        private_path.unlink(missing_ok=True)
        raise
    return private_path, public_path


def _load_publisher_private_key(path: str | Path) -> Ed25519PrivateKey:
    key_path = Path(path).expanduser()
    try:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except OSError as exc:
        raise FileNotFoundError(f"Cannot read publisher private key {key_path}: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid publisher private key: {key_path}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"Publisher private key must use Ed25519: {key_path}")
    return key


def _load_trusted_publisher_key() -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(
            TRUSTED_PUBLISHER_KEY_FILE.read_bytes()
        )
    except OSError as exc:
        raise ValueError(
            f"Trusted publisher key is unavailable: {TRUSTED_PUBLISHER_KEY_FILE}"
        ) from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid trusted publisher key: {TRUSTED_PUBLISHER_KEY_FILE}"
        ) from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("Trusted publisher key must use Ed25519")
    return key


def _public_key_id(key: Ed25519PublicKey) -> str:
    public_bytes = key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(public_bytes).hexdigest()


def _stamp_payload(
    index_path: Path,
    manifest: dict[str, Any],
    offset: str,
    signed_at: str,
    key_id: str,
    archive_key: str | None,
) -> bytes:
    _, members = _archive_members(index_path, archive_key)
    signed_manifest = {
        key: value for key, value in manifest.items() if key != STAMP_FIELD
    }
    module_metadata = []
    for name, path in members[1:]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            while True:
                block = source.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
                size += len(block)
        module_metadata.append(
            {"file": name, "size": size, "sha256": digest.hexdigest()}
        )

    payload = {
        "format": STAMP_FORMAT,
        "archive": index_path.name,
        "offset": offset,
        "signed_at": signed_at,
        "key_id": key_id,
        "manifest": signed_manifest,
        "modules": module_metadata,
    }
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")


def _write_embedded_manifest(
    index_path: Path,
    salt: bytes,
    manifest: dict[str, Any],
    archive_key: str | None,
) -> None:
    effective_key = load_config().default_key if archive_key is None else archive_key
    raw_manifest = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    compressed_manifest = zlib.compress(raw_manifest, level=9)
    obfuscated_manifest = _xor_transform(
        compressed_manifest,
        key=effective_key,
        salt=salt,
        chunk_index=0xFFFFFFFF,
    )
    header = MAGIC_INDEX + salt + struct.pack("<I", len(obfuscated_manifest))
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{index_path.name}.",
            suffix=".tmp",
            dir=index_path.parent,
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as target:
            target.write(header)
            target.write(obfuscated_manifest)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, index_path)
    except OSError:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def stamp_archive(
    index_file: str | Path,
    private_key_file: str | Path = DEFAULT_PUBLISHER_KEY_FILE,
    archive_key: str | None = None,
) -> Path:
    inspection = inspect_archive(index_file, key=archive_key)
    if not inspection.ok:
        raise ValueError(
            "Refusing to stamp an invalid archive: " + "; ".join(inspection.issues)
        )

    index_path, salt, manifest = read_manifest(index_file, key=archive_key)
    _, members = _archive_members(index_path, archive_key)
    chunk_header_size = len(MAGIC_CHUNK) + 8
    for _, chunk_path in members[1:]:
        chunk_blob = chunk_path.read_bytes()
        if len(chunk_blob) < chunk_header_size or not chunk_blob.startswith(MAGIC_CHUNK):
            raise ValueError(f"Cannot stamp invalid archive module: {chunk_path}")
        _, payload_size = struct.unpack_from("<II", chunk_blob, len(MAGIC_CHUNK))
        payload_end = chunk_header_size + payload_size
        if payload_end > len(chunk_blob):
            raise ValueError(f"Cannot stamp truncated archive module: {chunk_path}")
        if chunk_blob[payload_end:].startswith(FULL_BACKUP_MAGIC):
            raise ValueError(
                "Cannot stamp an archive with --backup-full after packing; "
                "its embedded recovery copy would remain unsigned."
            )

    private_key = _load_publisher_private_key(private_key_file)
    public_key = private_key.public_key()
    key_id = _public_key_id(public_key)
    if key_id != _public_key_id(_load_trusted_publisher_key()):
        raise ValueError(
            "The signing key does not match the publisher key trusted by this pcat build."
        )

    offset = secrets.token_hex(16)
    signed_at = datetime.now(timezone.utc).isoformat()
    signature = private_key.sign(
        _stamp_payload(
            index_path,
            manifest,
            offset,
            signed_at,
            key_id,
            archive_key,
        )
    )
    manifest[STAMP_FIELD] = {
        "format": STAMP_FORMAT,
        "algorithm": "Ed25519",
        "offset": offset,
        "signed_at": signed_at,
        "key_id": key_id,
        "signature": base64.b64encode(signature).decode("ascii"),
    }
    _write_embedded_manifest(index_path, salt, manifest, archive_key)
    return index_path


def verify_archive_stamp(
    index_file: str | Path,
    archive_key: str | None = None,
) -> bool:
    index_path, _, manifest = read_manifest(index_file, key=archive_key)
    stamp = manifest.get(STAMP_FIELD)
    if not isinstance(stamp, dict) or stamp.get("format") != STAMP_FORMAT:
        raise ValueError("Archive does not contain a supported publisher stamp")
    if stamp.get("algorithm") != "Ed25519":
        raise ValueError("Unsupported publisher stamp algorithm")

    offset = stamp.get("offset")
    signed_at = stamp.get("signed_at")
    key_id = stamp.get("key_id")
    encoded_signature = stamp.get("signature")
    if (
        not isinstance(offset, str)
        or len(offset) != 32
        or any(char not in "0123456789abcdef" for char in offset)
        or not isinstance(signed_at, str)
        or not isinstance(key_id, str)
        or not isinstance(encoded_signature, str)
    ):
        raise ValueError("Malformed publisher stamp")

    trusted_key = _load_trusted_publisher_key()
    if key_id != _public_key_id(trusted_key):
        return False
    try:
        signature = base64.b64decode(
            encoded_signature,
            validate=True,
        )
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Malformed publisher stamp signature") from exc

    try:
        trusted_key.verify(
            signature,
            _stamp_payload(
                index_path,
                manifest,
                offset,
                signed_at,
                key_id,
                archive_key,
            ),
        )
    except InvalidSignature:
        return False
    return True
