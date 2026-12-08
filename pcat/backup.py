from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import secrets
import struct
import tempfile
import zipfile
import zlib
from pathlib import Path

BACKUP_FORMAT = "pcat-chunk-parity-v2"
LEGACY_BACKUP_FORMAT = "pcat-chunk-parity-v1"
BACKUP_MANIFEST = "manifest.json"
BACKUP_PARITIES = ("parity_0.bin", "parity_1.bin")
BACKUP_STREAM_INDICES = (0xFFFFFFFE, 0xFFFFFFFD)
BACKUP_SIZE_WARNING_RATIO = 0.25
FULL_BACKUP_MAGIC = b"PCATFULL\x01"
FULL_BACKUP_STREAM_INDEX = 0xFFFFFFFC
FULL_BACKUP_HMAC_PREFIX = b"pcat-full-backup-v1\x00"


def create_chunk_backup(
    index_path: str | Path,
    project: str,
    chunk_paths: list[Path],
    chunk_metadata: list[dict],
    key: str,
    salt: bytes,
    output_directory: str | Path | None = None,
) -> Path:
    from pcat.packer import MAGIC_CHUNK, _xor_transform

    if len(chunk_paths) != len(chunk_metadata) or not chunk_paths:
        raise ValueError("Cannot create chunk backup from an invalid chunk list")

    chunk_descriptors = []
    payloads = []
    for path, metadata in zip(chunk_paths, chunk_metadata):
        blob = path.read_bytes()
        header_size = len(MAGIC_CHUNK) + 8
        if len(blob) < header_size or not blob.startswith(MAGIC_CHUNK):
            raise ValueError(f"Cannot back up invalid module chunk: {path}")
        chunk_index, data_length = struct.unpack(
            "<II",
            blob[len(MAGIC_CHUNK) : header_size],
        )
        payload = blob[header_size:]
        if (
            chunk_index != metadata["index"]
            or data_length != metadata["size"]
            or len(payload) != data_length
            or hashlib.sha256(payload).hexdigest() != metadata["sha256"]
        ):
            raise ValueError(f"Cannot back up damaged module chunk: {path}")
        payloads.append(payload)
        chunk_descriptors.append(
            {
                "index": metadata["index"],
                "file": metadata["file"],
                "size": metadata["size"],
                "sha256": metadata["sha256"],
            }
        )

    parity_size = max(len(payload) for payload in payloads)
    parity_count = min(2, len(payloads))
    parity_blocks = [bytearray(parity_size) for _ in range(parity_count)]
    for metadata, payload in zip(chunk_descriptors, payloads):
        coefficient = metadata["index"] % 256
        for offset, value in enumerate(payload):
            parity_blocks[0][offset] ^= value
            if len(parity_blocks) > 1:
                parity_blocks[1][offset] ^= _gf_mul(coefficient, value)

    encrypted_parities = [
        _xor_transform(
            bytes(parity),
            key=key,
            salt=salt,
            chunk_index=stream_index,
        )
        for parity, stream_index in zip(
            parity_blocks,
            BACKUP_STREAM_INDICES[:parity_count],
        )
    ]
    manifest = {
        "format": BACKUP_FORMAT,
        "archive": Path(index_path).name,
        "project": project,
        "salt": salt.hex(),
        "chunks": chunk_descriptors,
        "parities": [
            {
                "member": member,
                "size": len(parity),
                "sha256": hashlib.sha256(parity).hexdigest(),
                "encrypted_sha256": hashlib.sha256(encrypted).hexdigest(),
            }
            for member, parity, encrypted in zip(
                BACKUP_PARITIES[:parity_count],
                parity_blocks,
                encrypted_parities,
            )
        ],
    }
    manifest_bytes = _canonical_json(manifest)
    manifest["hmac_sha256"] = _backup_hmac(
        key,
        manifest_bytes,
        b"".join(encrypted_parities),
    )
    encoded_manifest = _canonical_json(manifest)

    backup_directory = (
        Path(output_directory).expanduser().resolve()
        if output_directory is not None
        else (Path.cwd() / "backup_pcat").resolve()
    )
    backup_directory.mkdir(parents=True, exist_ok=True)
    target = backup_directory / f"{project}.backup"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=backup_directory,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(BACKUP_MANIFEST, encoded_manifest)
            for member, encrypted in zip(BACKUP_PARITIES, encrypted_parities):
                archive.writestr(member, encrypted)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def create_full_backup_envelope(
    index_path: str | Path,
    chunk_paths: list[Path],
    key: str,
    salt: bytes,
) -> bytes:
    if not chunk_paths:
        raise ValueError("Cannot create full backup from an empty chunk list")

    package_buffer = io.BytesIO()
    with zipfile.ZipFile(
        package_buffer,
        "w",
        compression=zipfile.ZIP_DEFLATED,
    ) as package:
        package.write(index_path, Path(index_path).name)
        for chunk_path in chunk_paths:
            package.write(chunk_path, chunk_path.name)

    from pcat.packer import _xor_transform

    encrypted_package = _xor_transform(
        package_buffer.getvalue(),
        key=key,
        salt=salt,
        chunk_index=FULL_BACKUP_STREAM_INDEX,
    )
    checksum = hashlib.sha256(encrypted_package).digest()
    authenticated_data = FULL_BACKUP_HMAC_PREFIX + salt + encrypted_package
    authentication = hmac.new(
        key.encode("utf-8"),
        authenticated_data,
        hashlib.sha256,
    ).digest()
    return (
        FULL_BACKUP_MAGIC
        + salt
        + struct.pack("<Q", len(encrypted_package))
        + checksum
        + authentication
        + encrypted_package
    )


def attach_full_backup_to_chunks(
    chunk_paths: list[Path],
    envelope: bytes,
) -> int:
    from pcat.packer import MAGIC_CHUNK

    header_size = len(MAGIC_CHUNK) + 8
    for chunk_path in chunk_paths:
        blob = chunk_path.read_bytes()
        if len(blob) < header_size or not blob.startswith(MAGIC_CHUNK):
            raise ValueError(f"Cannot attach full backup to invalid module: {chunk_path}")
        _, payload_size = struct.unpack(
            "<II",
            blob[len(MAGIC_CHUNK) : header_size],
        )
        payload_end = header_size + payload_size
        if len(blob) < payload_end:
            raise ValueError(f"Cannot attach full backup to truncated module: {chunk_path}")
        _atomic_replace(chunk_path, blob[:payload_end] + envelope)
    return len(envelope) * len(chunk_paths)


def write_full_backup_copies(
    envelope: bytes,
    project: str,
) -> tuple[list[Path], list[str]]:
    backup_id = secrets.token_hex(4)
    filename = f"{project}{backup_id}.backup"
    written: list[Path] = []
    failures: list[str] = []
    for volume_root in _volume_roots():
        backup_directory = volume_root / "pcat" / "backups"
        target = backup_directory / filename
        try:
            backup_directory.mkdir(parents=True, exist_ok=True)
            _atomic_replace(target, envelope)
        except OSError as exc:
            failures.append(f"{volume_root}: {exc}")
        else:
            written.append(target)
    if not written:
        details = "; ".join(failures) or "No writable volumes were found"
        raise OSError(f"Could not write a full backup to any volume: {details}")
    return written, failures


def restore_full_backup(
    backup_file: str | Path,
    target_directory: str | Path | None = None,
    key: str | None = None,
) -> tuple[Path, list[Path]]:
    from pcat.config import load_config
    from pcat.packer import (
        MAGIC_CHUNK,
        MAGIC_INDEX,
        _safe_child_path,
        _xor_transform,
    )

    effective_key = load_config().default_key if key is None else key
    source_path = Path(backup_file).expanduser().resolve()
    blob = source_path.read_bytes()
    if blob.startswith(MAGIC_CHUNK):
        header_size = len(MAGIC_CHUNK) + 8
        if len(blob) < header_size:
            raise ValueError(f"Invalid module header: {source_path}")
        _, module_size = struct.unpack(
            "<II",
            blob[len(MAGIC_CHUNK) : header_size],
        )
        envelope_start = header_size + module_size
        if envelope_start > len(blob):
            raise ValueError(f"Truncated module file: {source_path}")
        envelope = blob[envelope_start:]
    else:
        envelope = blob

    header_size = len(FULL_BACKUP_MAGIC) + 16 + 8 + 32 + 32
    if len(envelope) < header_size or not envelope.startswith(FULL_BACKUP_MAGIC):
        raise ValueError("No embedded full backup was found in the selected file")
    offset = len(FULL_BACKUP_MAGIC)
    salt = envelope[offset : offset + 16]
    offset += 16
    (payload_size,) = struct.unpack("<Q", envelope[offset : offset + 8])
    offset += 8
    expected_checksum = envelope[offset : offset + 32]
    offset += 32
    stored_authentication = envelope[offset : offset + 32]
    offset += 32
    encrypted_package = envelope[offset:]
    if len(encrypted_package) != payload_size:
        raise ValueError("Full backup has an invalid payload size")
    if not hmac.compare_digest(
        hashlib.sha256(encrypted_package).digest(),
        expected_checksum,
    ):
        raise ValueError("Full backup payload checksum is invalid")
    expected_authentication = hmac.new(
        effective_key.encode("utf-8"),
        FULL_BACKUP_HMAC_PREFIX + salt + encrypted_package,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(stored_authentication, expected_authentication):
        raise ValueError("Wrong key or invalid full backup authentication")

    package_bytes = _xor_transform(
        encrypted_package,
        key=effective_key,
        salt=salt,
        chunk_index=FULL_BACKUP_STREAM_INDEX,
    )
    try:
        with zipfile.ZipFile(io.BytesIO(package_bytes), "r") as package:
            members = package.infolist()
            names = [member.filename for member in members]
            if not names or len(names) != len(set(names)):
                raise ValueError("Full backup contains duplicate or missing files")
            if any(
                member.is_dir()
                or "/" in member.filename
                or "\\" in member.filename
                or Path(member.filename).name != member.filename
                or member.filename in {"", ".", ".."}
                for member in members
            ):
                raise ValueError("Full backup contains an unsafe file path")
            components = {
                member.filename: package.read(member)
                for member in members
            }
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError(f"Full backup archive is invalid: {exc}") from exc

    index_matches = [
        (name, contents)
        for name, contents in components.items()
        if contents.startswith(MAGIC_INDEX)
    ]
    if len(index_matches) != 1:
        raise ValueError("Full backup must contain exactly one .pcat index")
    index_name, index_blob = index_matches[0]
    index_header_size = len(MAGIC_INDEX) + 16 + 4
    if len(index_blob) < index_header_size:
        raise ValueError("Full backup index header is invalid")
    index_salt = index_blob[len(MAGIC_INDEX) : len(MAGIC_INDEX) + 16]
    if index_salt != salt:
        raise ValueError("Full backup salt does not match its index")
    (manifest_size,) = struct.unpack(
        "<I",
        index_blob[len(MAGIC_INDEX) + 16 : index_header_size],
    )
    encrypted_manifest = index_blob[index_header_size:]
    if len(encrypted_manifest) != manifest_size:
        raise ValueError("Full backup index manifest has an invalid size")
    try:
        raw_manifest = zlib.decompress(
            _xor_transform(
                encrypted_manifest,
                key=effective_key,
                salt=salt,
                chunk_index=0xFFFFFFFF,
            )
        )
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, zlib.error) as exc:
        raise ValueError("Full backup index cannot be decoded with this key") from exc
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("chunks"), list)
        or not manifest["chunks"]
    ):
        raise ValueError("Full backup index manifest is invalid")

    expected_names = {index_name}
    for chunk_metadata in manifest["chunks"]:
        descriptor = _chunk_descriptor(chunk_metadata)
        chunk_name = descriptor["file"]
        if (
            "/" in chunk_name
            or "\\" in chunk_name
            or Path(chunk_name).name != chunk_name
            or chunk_name in {"", ".", ".."}
        ):
            raise ValueError("Full backup index contains an unsafe module filename")
        expected_names.add(chunk_name)
        chunk_blob = components.get(chunk_name)
        if chunk_blob is None or not _valid_chunk_bytes(
            chunk_blob,
            descriptor,
            MAGIC_CHUNK,
        ):
            raise ValueError(f"Full backup module is missing or damaged: {chunk_name}")
    if expected_names != set(components):
        raise ValueError("Full backup contains unexpected files")

    project = manifest.get("project")
    if not isinstance(project, str) or not project or Path(project).name != project:
        raise ValueError("Full backup project name is invalid")
    output_directory = (
        Path(target_directory).expanduser().resolve()
        if target_directory is not None
        else (Path.cwd() / f"{project}_restored").resolve()
    )
    output_directory.mkdir(parents=True, exist_ok=True)
    restored_paths: list[Path] = []
    for name, contents in components.items():
        target = _safe_child_path(output_directory, name)
        _atomic_replace(target, contents)
        restored_paths.append(target)
    restored_index = _safe_child_path(output_directory, index_name)
    return restored_index, restored_paths


def repair_archive_chunk(
    index_file: str | Path,
    key: str | None = None,
    backup_file: str | Path | None = None,
) -> list[Path]:
    from pcat.config import load_config
    from pcat.packer import (
        MAGIC_CHUNK,
        _safe_child_path,
        read_manifest,
    )

    effective_key = load_config().default_key if key is None else key
    index_path, salt, archive_manifest = read_manifest(index_file, key=effective_key)
    chunks = archive_manifest.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("Archive manifest has no module chunks")

    healthy_chunks: list[tuple[dict, bytes]] = []
    broken: list[tuple[dict, Path]] = []
    for metadata in chunks:
        descriptor = _chunk_descriptor(metadata)
        chunk_path = _safe_child_path(index_path.parent, descriptor["file"])
        payload = _read_valid_chunk(chunk_path, descriptor, MAGIC_CHUNK)
        if payload is None:
            broken.append((descriptor, chunk_path))
        else:
            healthy_chunks.append((descriptor, payload))

    if not broken:
        return []
    if len(broken) > 2:
        raise ValueError(
            f"Chunk backup can repair at most two damaged modules; found {len(broken)}"
        )

    if backup_file is None:
        backup_path = _locate_backup(index_path, str(archive_manifest.get("project", "")))
    else:
        backup_path = Path(backup_file).expanduser().resolve()
    if not backup_path.is_file():
        raise FileNotFoundError(f"Chunk backup not found: {backup_path}")

    descriptors = [_chunk_descriptor(item) for item in chunks]
    parity_blocks, backup_manifest = _read_and_verify_backup(
        backup_path,
        index_path,
        str(archive_manifest.get("project", "")),
        salt,
        descriptors,
        effective_key,
    )
    missing_descriptors = [metadata for metadata, _ in broken]
    recovered_payloads = _recover_missing_payloads(
        missing_descriptors,
        healthy_chunks,
        parity_blocks,
    )

    repaired_paths = []
    for (metadata, chunk_path), recovered_payload in zip(broken, recovered_payloads):
        header = MAGIC_CHUNK + struct.pack(
            "<II",
            metadata["index"],
            len(recovered_payload),
        )
        _atomic_replace(chunk_path, header + recovered_payload)
        repaired_paths.append(chunk_path)
    return repaired_paths


def _read_and_verify_backup(
    backup_path: Path,
    index_path: Path,
    project: str,
    salt: bytes,
    chunk_descriptors: list[dict],
    key: str,
) -> tuple[list[bytes], dict]:
    from pcat.packer import _xor_transform

    try:
        archive = zipfile.ZipFile(backup_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError(f"Invalid chunk backup {backup_path}: {exc}") from exc

    with archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if archive.getinfo(BACKUP_MANIFEST).file_size > 4 * 1024 * 1024:
            raise ValueError("Chunk backup manifest is too large")
        try:
            with archive.open(BACKUP_MANIFEST) as manifest_stream:
                manifest_bytes = manifest_stream.read(4 * 1024 * 1024 + 1)
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            raise ValueError(f"Chunk backup manifest is invalid: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("format") not in {
            BACKUP_FORMAT,
            LEGACY_BACKUP_FORMAT,
        }:
            raise ValueError("Unsupported chunk backup format")
        if (
            manifest.get("archive") != index_path.name
            or manifest.get("project") != project
            or manifest.get("salt") != salt.hex()
            or manifest.get("chunks") != chunk_descriptors
        ):
            raise ValueError("Chunk backup does not match this archive")

        expected_parity_size = max(item["size"] for item in chunk_descriptors)
        backup_format = manifest["format"]
        if backup_format == LEGACY_BACKUP_FORMAT:
            if len(names) != 2 or set(names) != {BACKUP_MANIFEST, "parity.bin"}:
                raise ValueError("Legacy chunk backup has unexpected files")
            encrypted_parities = [
                _read_zip_member(archive, "parity.bin", expected_parity_size)
            ]
            parity_metadata = [
                {
                    "size": manifest.get("parity_size"),
                    "sha256": manifest.get("parity_sha256"),
                    "encrypted_sha256": manifest.get("encrypted_parity_sha256"),
                }
            ]
            stream_indices = (BACKUP_STREAM_INDICES[0],)
        else:
            parity_count = min(2, len(chunk_descriptors))
            expected_members = BACKUP_PARITIES[:parity_count]
            if len(names) != 1 + parity_count or set(names) != {
                BACKUP_MANIFEST,
                *expected_members,
            }:
                raise ValueError("Chunk backup contains unexpected files")
            parity_metadata = manifest.get("parities")
            if not isinstance(parity_metadata, list) or len(parity_metadata) != parity_count:
                raise ValueError("Chunk backup parity records are invalid")
            if [
                item.get("member")
                for item in parity_metadata
                if isinstance(item, dict)
            ] != list(expected_members):
                raise ValueError("Chunk backup parity records are invalid")
            encrypted_parities = [
                _read_zip_member(archive, member, expected_parity_size)
                for member in expected_members
            ]
            stream_indices = BACKUP_STREAM_INDICES[:parity_count]

        for metadata, encrypted in zip(parity_metadata, encrypted_parities):
            if (
                not isinstance(metadata, dict)
                or metadata.get("size") != expected_parity_size
                or hashlib.sha256(encrypted).hexdigest()
                != metadata.get("encrypted_sha256")
            ):
                raise ValueError("Chunk backup parity checksum or size is invalid")

        stored_hmac = manifest.get("hmac_sha256")
        authenticated_manifest = dict(manifest)
        authenticated_manifest.pop("hmac_sha256", None)
        encrypted_parity_data = b"".join(encrypted_parities)
        expected_hmac = _backup_hmac(
            key,
            _canonical_json(authenticated_manifest),
            encrypted_parity_data,
        )
        if not isinstance(stored_hmac, str) or not hmac.compare_digest(
            stored_hmac,
            expected_hmac,
        ):
            raise ValueError("Wrong key or invalid chunk backup authentication")

        parity_blocks = []
        for metadata, encrypted, stream_index in zip(
            parity_metadata,
            encrypted_parities,
            stream_indices,
        ):
            parity = _xor_transform(
                encrypted,
                key=key,
                salt=salt,
                chunk_index=stream_index,
            )
            if hashlib.sha256(parity).hexdigest() != metadata.get("sha256"):
                raise ValueError("Chunk backup parity cannot be decrypted with this key")
            parity_blocks.append(parity)
        return parity_blocks, manifest


def _read_zip_member(
    archive: zipfile.ZipFile,
    member: str,
    expected_size: int,
) -> bytes:
    if archive.getinfo(member).file_size != expected_size:
        raise ValueError("Chunk backup parity has an invalid declared size")
    with archive.open(member) as stream:
        contents = stream.read(expected_size + 1)
    if len(contents) != expected_size:
        raise ValueError("Chunk backup parity has an invalid size")
    return contents


def _recover_missing_payloads(
    missing: list[dict],
    healthy: list[tuple[dict, bytes]],
    parity_blocks: list[bytes],
) -> list[bytes]:
    parity0 = bytearray(parity_blocks[0])
    for metadata, payload in healthy:
        for offset, value in enumerate(payload):
            parity0[offset] ^= value

    if len(missing) == 1:
        recovered = bytes(parity0[: missing[0]["size"]])
        _verify_recovered_payload(recovered, missing[0])
        return [recovered]

    if len(parity_blocks) < 2:
        raise ValueError(
            "This backup can repair only one missing module; create a new backup "
            "with the current pcat version to repair two"
        )

    coefficient_a = missing[0]["index"] % 256
    coefficient_b = missing[1]["index"] % 256
    coefficient_delta = coefficient_a ^ coefficient_b
    if coefficient_delta == 0:
        raise ValueError("These missing chunks cannot be recovered from this parity backup")

    parity1 = bytearray(parity_blocks[1])
    for metadata, payload in healthy:
        coefficient = metadata["index"] % 256
        for offset, value in enumerate(payload):
            parity1[offset] ^= _gf_mul(coefficient, value)

    inverse_delta = _gf_pow(coefficient_delta, 254)
    recovered_a = bytearray(len(parity0))
    recovered_b = bytearray(len(parity0))
    for offset, value0 in enumerate(parity0):
        value1 = parity1[offset] ^ _gf_mul(coefficient_a, value0)
        recovered_b[offset] = _gf_mul(value1, inverse_delta)
        recovered_a[offset] = value0 ^ recovered_b[offset]

    payload_a = bytes(recovered_a[: missing[0]["size"]])
    payload_b = bytes(recovered_b[: missing[1]["size"]])
    _verify_recovered_payload(payload_a, missing[0])
    _verify_recovered_payload(payload_b, missing[1])
    return [payload_a, payload_b]


def _verify_recovered_payload(payload: bytes, metadata: dict) -> None:
    if hashlib.sha256(payload).hexdigest() != metadata["sha256"]:
        raise ValueError(
            "Recovered chunk checksum does not match; the backup or another chunk is damaged"
        )


def _gf_mul(left: int, right: int) -> int:
    product = 0
    while right:
        if right & 1:
            product ^= left
        right >>= 1
        left <<= 1
        if left & 0x100:
            left ^= 0x11D
    return product


def _gf_pow(value: int, exponent: int) -> int:
    result = 1
    while exponent:
        if exponent & 1:
            result = _gf_mul(result, value)
        value = _gf_mul(value, value)
        exponent >>= 1
    return result


def _read_valid_chunk(
    chunk_path: Path,
    metadata: dict,
    magic_chunk: bytes,
) -> bytes | None:
    header_size = len(magic_chunk) + 8
    try:
        blob = chunk_path.read_bytes()
    except OSError:
        return None
    if not _valid_chunk_bytes(blob, metadata, magic_chunk):
        return None
    return blob[header_size : header_size + metadata["size"]]


def _valid_chunk_bytes(
    blob: bytes,
    metadata: dict,
    magic_chunk: bytes,
) -> bool:
    header_size = len(magic_chunk) + 8
    if len(blob) < header_size + metadata["size"]:
        return False
    if len(blob) < header_size or not blob.startswith(magic_chunk):
        return False
    index, length = struct.unpack("<II", blob[len(magic_chunk) : header_size])
    payload = blob[header_size : header_size + metadata["size"]]
    if (
        index != metadata["index"]
        or length != metadata["size"]
        or len(payload) != length
        or hashlib.sha256(payload).hexdigest() != metadata["sha256"]
    ):
        return False
    return True


def _chunk_descriptor(metadata: object) -> dict:
    if not isinstance(metadata, dict):
        raise ValueError("Archive manifest contains an invalid chunk record")
    index = metadata.get("index")
    filename = metadata.get("file")
    size = metadata.get("size")
    checksum = metadata.get("sha256")
    if (
        type(index) is not int
        or index < 0
        or not isinstance(filename, str)
        or not filename
        or type(size) is not int
        or size < 0
        or not isinstance(checksum, str)
        or len(checksum) != 64
        or any(char not in "0123456789abcdef" for char in checksum)
    ):
        raise ValueError("Archive manifest contains invalid chunk metadata")
    return {
        "index": index,
        "file": filename,
        "size": size,
        "sha256": checksum,
    }


def _locate_backup(index_path: Path, project: str) -> Path:
    if not project or project in {".", ".."} or "/" in project or "\\" in project:
        raise ValueError("Archive has an invalid project name for backup lookup")
    candidates = [
        Path.cwd() / "backup_pcat" / f"{project}.backup",
        index_path.parent / "backup_pcat" / f"{project}.backup",
        index_path.parent.parent / "backup_pcat" / f"{project}.backup",
    ]
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_file():
            return resolved
    return candidates[0].resolve()


def _backup_hmac(key: str, manifest: bytes, encrypted_parity: bytes) -> str:
    key_bytes = key.encode("utf-8")
    message = b"pcat-chunk-backup-v1\x00" + manifest + encrypted_parity
    return hmac.new(key_bytes, message, hashlib.sha256).hexdigest()


def _canonical_json(value: dict) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _atomic_replace(target: Path, contents: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.repair-",
        suffix=".tmp",
        dir=target.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _volume_roots() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        import ctypes

        drives = ctypes.windll.kernel32.GetLogicalDrives()
        for index in range(26):
            if drives & (1 << index):
                root = Path(f"{chr(ord('A') + index)}:\\")
                if root.is_dir():
                    roots.append(root)
    else:
        roots.append(Path("/"))
        for mount_table in (Path("/proc/mounts"), Path("/etc/mtab")):
            if not mount_table.is_file():
                continue
            try:
                lines = mount_table.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                fields = line.split()
                if len(fields) < 3 or fields[2] in {
                    "proc",
                    "sysfs",
                    "devtmpfs",
                    "devpts",
                    "cgroup",
                    "cgroup2",
                    "securityfs",
                    "pstore",
                    "debugfs",
                    "tracefs",
                }:
                    continue
                mountpoint = fields[1].replace("\\040", " ").replace("\\011", "\t")
                root = Path(mountpoint)
                if root.is_dir() and os.path.ismount(root):
                    roots.append(root)
            break
    unique_roots = []
    seen = set()
    for root in roots:
        resolved = root.resolve()
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            unique_roots.append(resolved)
    return unique_roots
