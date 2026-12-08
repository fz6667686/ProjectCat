from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from pcat.backup import (
    attach_full_backup_to_chunks,
    create_chunk_backup,
    create_full_backup_envelope,
    write_full_backup_copies,
)
from pcat.config import load_config
from pcat.dictionary import (
    DICTIONARY_FORMAT,
    decode_words,
    decode_words_v1,
    dictionary_id,
    encode_words,
    load_dictionary,
    words_from_metadata,
)

MAGIC_INDEX = b"PCATIDX\x01"
MAGIC_CHUNK = b"PCATMOD\x01"

DEFAULT_IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "venv",
    ".venv",
    "env",
    "node_modules",
    "dist",
    "build",
    ".idea",
    ".vscode",
    "backup_pcat",
    "dist_pcat",
}

DEFAULT_IGNORE_EXTS = {".pyc", ".pyo", ".pyd"}
PACK_CACHE_ROOT = Path.home() / ".pcat" / "pack-cache"
DEFAULT_ENTRY_BASES = ("main", "app", "run", "cli", "server")
DEFAULT_ENTRY_EXTS = (
    ".py",
    ".pyw",
    ".pyz",
    ".exe",
    ".com",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".cmd",
    ".js",
    ".mjs",
    ".cjs",
    ".jar",
    ".rb",
    ".pl",
    ".php",
    ".dll",
    "",
)


def _find_default_entry(packed_rel_paths: set[str]) -> str | None:
    for base in DEFAULT_ENTRY_BASES:
        for extension in DEFAULT_ENTRY_EXTS:
            candidate = f"{base}{extension}"
            if candidate in packed_rel_paths:
                return candidate
    return None


@dataclass
class PackResult:
    index_path: Path
    chunk_paths: list[Path]
    file_count: int
    raw_bytes: int
    packed_bytes: int
    executable: bool
    entry_point: str | None
    dictionary_used: bool = False
    backup_path: Path | None = None
    full_backup_paths: list[Path] = field(default_factory=list)
    full_backup_warnings: list[str] = field(default_factory=list)


@dataclass
class PackPreview:
    project: str
    files: list[tuple[str, int]]
    raw_bytes: int
    compressed_bytes: int
    chunk_count: int
    estimated_packed_bytes: int
    executable: bool
    entry_point: str | None
    dictionary_used: bool = False


def _read_pack_file(item: tuple[str, Path]) -> tuple[str, bytes, str]:
    relative, path = item
    data = path.read_bytes()
    return relative, data, hashlib.sha256(data).hexdigest()


def _read_pack_files(
    files: list[tuple[str, Path]],
    workers: int | None,
) -> list[tuple[str, bytes, str]]:
    if workers is not None and workers < 1:
        raise ValueError("--workers must be a positive integer")
    worker_count = workers or min(32, os.cpu_count() or 1)
    if worker_count == 1 or len(files) < 2:
        return [_read_pack_file(item) for item in files]
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pcat-pack") as executor:
        return list(executor.map(_read_pack_file, files))


def _cached_compression(data: bytes, checksum: str, write_cache: bool) -> bytes:
    cache_path = PACK_CACHE_ROOT / checksum[:2] / f"{checksum}.z"
    if cache_path.is_file():
        try:
            cached = cache_path.read_bytes()
            if hashlib.sha256(zlib.decompress(cached)).hexdigest() == checksum:
                return cached
        except (OSError, zlib.error):
            if write_cache:
                cache_path.unlink(missing_ok=True)

    compressed = zlib.compress(data, level=9)
    if write_cache:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        temp_path.write_bytes(compressed)
        temp_path.replace(cache_path)
    return compressed


def _compress_file_item(
    item: tuple[str, bytes, str],
    write_cache: bool,
) -> tuple[str, bytes, str, bytes]:
    relative, data, checksum = item
    return relative, data, checksum, _cached_compression(data, checksum, write_cache)


def _compress_files(
    items: list[tuple[str, bytes, str]],
    workers: int | None,
    write_cache: bool,
) -> list[tuple[str, bytes, str, bytes]]:
    if workers is not None and workers < 1:
        raise ValueError("--workers must be a positive integer")
    worker_count = workers or min(32, os.cpu_count() or 1)
    if worker_count == 1 or len(items) < 2:
        return [_compress_file_item(item, write_cache) for item in items]
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pcat-compress") as executor:
        return list(executor.map(lambda item: _compress_file_item(item, write_cache), items))


def iter_file_payloads(
    compressed_payload: bytes,
    manifest: dict,
) -> list[tuple[dict, bytes]]:
    files = manifest.get("files", [])
    payload_format = manifest.get("payload_format")
    if payload_format in {
        "per-file-zlib-v1",
        "per-file-dictionary-zlib-v1",
        "per-file-dictionary-zlib-v2",
    }:
        words: list[bytes] | None = None
        if payload_format in {
            "per-file-dictionary-zlib-v1",
            "per-file-dictionary-zlib-v2",
        }:
            words, _ = words_from_metadata(manifest.get("dictionary"))
        results: list[tuple[dict, bytes]] = []
        for item in files:
            offset = int(item["compressed_offset"])
            size = int(item["compressed_size"])
            if offset < 0 or size < 0 or offset + size > len(compressed_payload):
                raise ValueError(f"Invalid compressed payload range for: {item.get('path', '')}")
            file_bytes = zlib.decompress(compressed_payload[offset : offset + size])
            if item.get("dictionary_encoded"):
                if words is None:
                    raise ValueError("File requires an unavailable .pcatlib dictionary")
                if payload_format == "per-file-dictionary-zlib-v1":
                    file_bytes = decode_words_v1(file_bytes, words)
                else:
                    file_bytes = decode_words(file_bytes, words)
            results.append((item, file_bytes))
        return results

    raw_payload = zlib.decompress(compressed_payload)
    results = []
    for item in files:
        offset = int(item["offset"])
        size = int(item["size"])
        if offset < 0 or size < 0 or offset + size > len(raw_payload):
            raise ValueError(f"Invalid payload range for: {item.get('path', '')}")
        results.append((item, raw_payload[offset : offset + size]))
    return results


def _dictionary_payload(
    items: list[tuple[str, bytes, str]],
    words: list[bytes],
) -> tuple[bytes, list[dict[str, object]], bool, list[bytes]]:
    preliminaries: list[tuple[str, bytes, str, bytes, bytes, bool, set[int]]] = []
    selected_global_ids: set[int] = set()
    for relative, raw, checksum in items:
        encoded, used_ids = encode_words(raw, words)
        raw_compressed = zlib.compress(raw, level=9)
        encoded_compressed = zlib.compress(encoded, level=9)
        use_dictionary = len(encoded_compressed) < len(raw_compressed)
        if use_dictionary:
            selected_global_ids.update(used_ids)
        preliminaries.append(
            (
                relative,
                raw,
                checksum,
                raw_compressed,
                encoded_compressed,
                use_dictionary,
                used_ids,
            )
        )

    embedded_words = [words[token_id - 1] for token_id in sorted(selected_global_ids)]
    local_id_map = {
        global_id: local_id
        for local_id, global_id in enumerate(sorted(selected_global_ids), start=1)
    }
    payload = bytearray()
    entries: list[dict[str, object]] = []
    raw_offset = 0
    used = False

    for (
        relative,
        raw,
        checksum,
        raw_compressed,
        _,
        use_dictionary,
        _,
    ) in preliminaries:
        if use_dictionary:
            encoded, _ = encode_words(raw, words, id_map=local_id_map)
            encoded_compressed = zlib.compress(encoded, level=9)
            if len(encoded_compressed) >= len(raw_compressed):
                use_dictionary = False
                compressed_file = raw_compressed
            else:
                compressed_file = encoded_compressed
        else:
            compressed_file = raw_compressed
        used = used or use_dictionary
        entries.append(
            {
                "path": relative,
                "offset": raw_offset,
                "size": len(raw),
                "sha256": checksum,
                "compressed_offset": len(payload),
                "compressed_size": len(compressed_file),
                "dictionary_encoded": use_dictionary,
            }
        )
        payload.extend(compressed_file)
        raw_offset += len(raw)

    return bytes(payload), entries, used, embedded_words


def _dictionary_is_smaller(
    candidate_payload: bytes,
    candidate_entries: list[dict[str, object]],
    baseline_payload: bytes,
    baseline_entries: list[dict[str, object]],
    dictionary_metadata: dict[str, object],
) -> bool:
    baseline_metadata = json.dumps(
        {"files": baseline_entries},
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    candidate_metadata = json.dumps(
        {
            "payload_format": "per-file-dictionary-zlib-v2",
            "files": candidate_entries,
            "dictionary": dictionary_metadata,
        },
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    baseline_size = len(baseline_payload) + len(zlib.compress(baseline_metadata, level=9))
    candidate_size = len(candidate_payload) + len(zlib.compress(candidate_metadata, level=9))
    return candidate_size < baseline_size


def _read_project_config(source: Path) -> dict[str, object]:
    config_path = source / "pcat.json" if source.is_dir() else None
    if config_path is None or not config_path.is_file():
        return {}
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read project config {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Project config must be a JSON object: {config_path}")

    raw_profiles = config.get("run_profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ValueError("'run_profiles' in pcat.json must be an object")
    run_profiles: dict[str, dict[str, object]] = {}
    for name, spec in raw_profiles.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(spec, dict):
            raise ValueError("Each run profile must have a non-empty name and object value")
        entry = spec.get("entry")
        extra_args = spec.get("args", [])
        if entry is not None and not isinstance(entry, str):
            raise ValueError(f"Entry for run profile '{name}' must be a string")
        if not isinstance(extra_args, list) or not all(isinstance(arg, str) for arg in extra_args):
            raise ValueError(f"Args for run profile '{name}' must be a list of strings")
        run_profiles[name] = {"entry": entry, "args": extra_args}
    return {"run_profiles": run_profiles} if run_profiles else {}


def _derive_keystream(key: str, salt: bytes, chunk_index: int, length: int) -> bytes:
    seed = hashlib.sha256(
        key.encode("utf-8") + b":" + salt + b":" + struct.pack("<I", chunk_index)
    ).digest()
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(seed + struct.pack("<I", counter)).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _xor_transform(data: bytes, key: str, salt: bytes, chunk_index: int) -> bytes:
    if not data:
        return b""
    ks = _derive_keystream(key=key, salt=salt, chunk_index=chunk_index, length=len(data))
    return bytes(a ^ b for a, b in zip(data, ks))


def _glob_matches(path_parts: list[str], pattern_parts: list[str]) -> bool:
    if not pattern_parts:
        return not path_parts
    pattern = pattern_parts[0]
    if pattern == "**":
        return _glob_matches(path_parts, pattern_parts[1:]) or (
            bool(path_parts) and _glob_matches(path_parts[1:], pattern_parts)
        )
    return bool(path_parts) and fnmatch.fnmatchcase(path_parts[0], pattern) and _glob_matches(
        path_parts[1:], pattern_parts[1:]
    )


def _is_excluded(rel_path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    prefixes = [parts[:index] for index in range(1, len(parts) + 1)]
    for raw_pattern in patterns:
        pattern = raw_pattern.strip().replace("\\", "/")
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.rstrip("/")
        if not pattern:
            raise ValueError("Exclude patterns cannot be empty")
        if pattern.startswith("/") or PureWindowsPath(pattern).drive:
            raise ValueError("Exclude patterns must be relative to the project root")
        if "/" not in pattern and any(
            fnmatch.fnmatchcase(part, pattern) for part in parts
        ):
            return True
        pattern_parts = pattern.split("/")
        if any(
            _glob_matches(prefix, pattern_parts) for prefix in prefixes
        ):
            return True
    return False


def _collect_files(
    source_dir: Path,
    exclude_patterns: list[str] | tuple[str, ...] = (),
) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.endswith(".egg-info")]
        dirs.sort()
        files.sort()
        for fname in files:
            full_path = Path(root) / fname
            if full_path.suffix.lower() in DEFAULT_IGNORE_EXTS:
                continue
            if full_path.suffix.lower() == ".pcat":
                continue
            rel_path = full_path.relative_to(source_dir).as_posix()
            if _is_excluded(rel_path, exclude_patterns):
                continue
            collected.append((rel_path, full_path))
    return collected


def _normalize_rel_path(raw_path: str) -> str:
    normalized = raw_path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _safe_child_path(root: Path, rel_path: str) -> Path:
    norm = _normalize_rel_path(rel_path)
    if not norm or norm.startswith("/"):
        raise ValueError(f"Unsafe path in archive: {rel_path}")
    root_resolved = root.resolve()
    dest = (root_resolved / norm).resolve()
    if not dest.is_relative_to(root_resolved) or dest == root_resolved:
        raise ValueError(f"Unsafe path traversal in archive: {rel_path}")
    return dest


def _prepare_pack(
    source_path: str | Path,
    entry_point: str | None,
    executable: bool | None,
    exclude_patterns: list[str] | tuple[str, ...],
) -> tuple[Path, list[tuple[str, Path]], str, bool, str | None]:
    src = Path(source_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source path not found: {src}")

    if src.is_file():
        files = (
            []
            if _is_excluded(src.name, exclude_patterns)
            else [(src.name, src)]
        )
        default_name = src.stem
    else:
        files = _collect_files(src, exclude_patterns)
        default_name = src.name

    if not files:
        raise ValueError(f"No packable files found in: {src}")

    packed_rel_paths = {rel for rel, _ in files}
    norm_entry: str | None = None

    if executable is None:
        if entry_point or src.is_file():
            executable = True
        else:
            norm_entry = _find_default_entry(packed_rel_paths)
            executable = norm_entry is not None

    if executable:
        if entry_point:
            norm_entry = _normalize_rel_path(entry_point)
            if norm_entry not in packed_rel_paths:
                raise ValueError(f"Entry point '{norm_entry}' not found in packed files")
        elif src.is_file():
            norm_entry = src.name
        else:
            norm_entry = _find_default_entry(packed_rel_paths)
            if norm_entry is None:
                raise ValueError(
                    "Executable project requires --entry <file> "
                    "(no recognized main/app/run/cli/server entry point found)"
                )
    else:
        norm_entry = _normalize_rel_path(entry_point) if entry_point else None

    return src, files, default_name, bool(executable), norm_entry


def preview_pack(
    source_path: str | Path,
    output_base: str | Path | None = None,
    chunk_size_kb: int | None = None,
    entry_point: str | None = None,
    executable: bool | None = None,
    exclude_patterns: list[str] | None = None,
    workers: int | None = None,
    project_version: str | None = None,
    note: str | None = None,
    incremental: bool = False,
    dictionary: bool | str | Path = False,
) -> PackPreview:
    if incremental and dictionary:
        raise ValueError("--dictionary cannot be combined with --incremental")
    cfg = load_config()
    effective_chunk_kb = cfg.chunk_kb if chunk_size_kb is None else chunk_size_kb
    _, files, project, is_executable, norm_entry = _prepare_pack(
        source_path,
        entry_point,
        executable,
        exclude_patterns or [],
    )
    project_metadata = _read_project_config(Path(source_path).resolve())

    raw_bytes = 0
    file_list: list[tuple[str, int]] = []
    manifest_files: list[dict[str, object]] = []
    read_items = _read_pack_files(files, workers)
    dictionary_used = False
    dictionary_metadata: dict[str, object] | None = None
    if incremental:
        compressed_items = _compress_files(read_items, workers, write_cache=False)
        compressed_parts: list[bytes] = []
        raw_offset = 0
        compressed_offset = 0
        for rel_path, file_bytes, checksum, compressed_file in compressed_items:
            raw_bytes += len(file_bytes)
            file_list.append((rel_path, len(file_bytes)))
            manifest_files.append(
                {
                    "path": rel_path,
                    "offset": raw_offset,
                    "size": len(file_bytes),
                    "sha256": checksum,
                    "compressed_offset": compressed_offset,
                    "compressed_size": len(compressed_file),
                }
            )
            raw_offset += len(file_bytes)
            compressed_offset += len(compressed_file)
            compressed_parts.append(compressed_file)
        compressed_bytes = compressed_offset
    else:
        compressor = zlib.compressobj(level=9)
        compressed_bytes = 0
        offset = 0
        for rel_path, file_bytes, checksum in read_items:
            raw_bytes += len(file_bytes)
            compressed_bytes += len(compressor.compress(file_bytes))
            file_list.append((rel_path, len(file_bytes)))
            manifest_files.append(
                {
                    "path": rel_path,
                    "offset": offset,
                    "size": len(file_bytes),
                    "sha256": checksum,
                }
            )
            offset += len(file_bytes)
        compressed_bytes += len(compressor.flush())

        if dictionary:
            dictionary_path = dictionary if isinstance(dictionary, (str, Path)) else None
            words, words_id = load_dictionary(dictionary_path)
            (
                candidate_payload,
                candidate_entries,
                used,
                embedded_words,
            ) = _dictionary_payload(read_items, words)
            metadata = {
                "format": DICTIONARY_FORMAT,
                "sha256": dictionary_id(embedded_words),
                "library_sha256": words_id,
                "words": [word.decode("ascii") for word in embedded_words],
            }
            if used and _dictionary_is_smaller(
                candidate_payload,
                candidate_entries,
                zlib.compress(b"".join(item[1] for item in read_items), level=9),
                manifest_files,
                metadata,
            ):
                compressed_bytes = len(candidate_payload)
                manifest_files = candidate_entries
                dictionary_used = True
                dictionary_metadata = metadata

    if effective_chunk_kb <= 0:
        chunk_count = 1
        chunk_bytes = max(1, compressed_bytes)
    else:
        chunk_bytes = max(1, effective_chunk_kb) * 1024
        chunk_count = max(1, (compressed_bytes + chunk_bytes - 1) // chunk_bytes)

    output_path = Path(output_base).resolve() if output_base is not None else None
    base_name = (
        output_path.stem
        if output_path is not None and output_path.suffix.lower() == ".pcat"
        else project
    )
    chunk_manifest = []
    for chunk_index in range(chunk_count):
        size = min(chunk_bytes, max(0, compressed_bytes - chunk_index * chunk_bytes))
        chunk_manifest.append(
            {
                "index": chunk_index,
                "file": f"{base_name}_{chunk_index:03d}.pcat",
                "size": size,
                "sha256": hashlib.sha256(f"chunk:{chunk_index}:{size}".encode()).hexdigest(),
            }
        )
    manifest = {
        "version": 2,
        "project": project,
        "executable": is_executable,
        "entry_point": norm_entry,
        "created_at": int(time.time()),
        "raw_size": raw_bytes,
        "compressed_size": compressed_bytes,
        "chunks": chunk_manifest,
        "files": manifest_files,
        **project_metadata,
    }
    if incremental:
        manifest["payload_format"] = "per-file-zlib-v1"
    elif dictionary_used:
        manifest["payload_format"] = "per-file-dictionary-zlib-v2"
        manifest["dictionary"] = dictionary_metadata
    if project_version is not None:
        manifest["project_version"] = project_version
    if note is not None:
        manifest["note"] = note
    manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    estimated_index_bytes = len(MAGIC_INDEX) + 16 + 4 + len(
        zlib.compress(manifest_bytes, level=9)
    )
    estimated_module_bytes = compressed_bytes + chunk_count * (len(MAGIC_CHUNK) + 8)

    return PackPreview(
        project=project,
        files=file_list,
        raw_bytes=raw_bytes,
        compressed_bytes=compressed_bytes,
        chunk_count=chunk_count,
        estimated_packed_bytes=estimated_index_bytes + estimated_module_bytes,
        executable=is_executable,
        entry_point=norm_entry,
        dictionary_used=dictionary_used,
    )


def pack_project(
    source_path: str | Path,
    output_base: str | Path | None = None,
    key: str | None = None,
    chunk_size_kb: int | None = None,
    entry_point: str | None = None,
    executable: bool | None = None,
    exclude_patterns: list[str] | None = None,
    workers: int | None = None,
    project_version: str | None = None,
    note: str | None = None,
    incremental: bool = False,
    dictionary: bool | str | Path = False,
    create_backup: bool = False,
    backup_directory: str | Path | None = None,
    full_backup: str | None = None,
    profile_name: str | None = None,
    profile_description: str | None = None,
) -> PackResult:
    if incremental and dictionary:
        raise ValueError("--dictionary cannot be combined with --incremental")
    if create_backup and full_backup is not None:
        raise ValueError("--backup and --backup-full cannot be combined")
    if full_backup not in {None, "embedded", "alt"}:
        raise ValueError("Full backup mode must be 'embedded' or 'alt'")
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key
    eff_chunk_kb = cfg.chunk_kb if chunk_size_kb is None else chunk_size_kb

    src, files, default_name, executable, norm_entry = _prepare_pack(
        source_path,
        entry_point,
        executable,
        exclude_patterns or [],
    )
    project_metadata = _read_project_config(src)

    if output_base is None:
        out_dir = Path.cwd() / "dist_pcat"
        base_name = default_name
    else:
        out_p = Path(output_base).resolve()
        if out_p.suffix.lower() == ".pcat":
            out_dir = out_p.parent
            base_name = out_p.stem
        else:
            out_dir = out_p
            base_name = default_name

    out_dir.mkdir(parents=True, exist_ok=True)

    payload_buf = bytearray()
    manifest_entries: list[dict] = []
    total_raw = 0
    read_items = _read_pack_files(files, workers)
    if incremental:
        compressed_offset = 0
        raw_offset = 0
        for rel_path, raw, sha256, compressed_file in _compress_files(
            read_items,
            workers,
            write_cache=True,
        ):
            size = len(raw)
            payload_buf.extend(compressed_file)
            total_raw += size
            manifest_entries.append(
                {
                    "path": rel_path,
                    "offset": raw_offset,
                    "size": size,
                    "sha256": sha256,
                    "compressed_offset": compressed_offset,
                    "compressed_size": len(compressed_file),
                }
            )
            compressed_offset += len(compressed_file)
            raw_offset += size
        compressed = bytes(payload_buf)
    else:
        for rel_path, raw, sha256 in read_items:
            offset = len(payload_buf)
            size = len(raw)
            payload_buf.extend(raw)
            total_raw += size
            manifest_entries.append(
                {
                    "path": rel_path,
                    "offset": offset,
                    "size": size,
                    "sha256": sha256,
                }
            )

    if not incremental:
        compressed = zlib.compress(bytes(payload_buf), level=9)
    dictionary_metadata: dict[str, object] | None = None
    dictionary_used = False
    if dictionary and not incremental:
        dictionary_path = dictionary if isinstance(dictionary, (str, Path)) else None
        words, words_id = load_dictionary(dictionary_path)
        (
            candidate_payload,
            candidate_entries,
            used,
            embedded_words,
        ) = _dictionary_payload(read_items, words)
        metadata = {
            "format": DICTIONARY_FORMAT,
            "sha256": dictionary_id(embedded_words),
            "library_sha256": words_id,
            "words": [word.decode("ascii") for word in embedded_words],
        }
        if used and _dictionary_is_smaller(
            candidate_payload,
            candidate_entries,
            compressed,
            manifest_entries,
            metadata,
        ):
            compressed = candidate_payload
            manifest_entries = candidate_entries
            dictionary_metadata = metadata
            dictionary_used = True
    salt = os.urandom(16)

    if eff_chunk_kb <= 0:
        slices = [compressed]
    else:
        chunk_bytes = max(1, eff_chunk_kb) * 1024
        slices = [compressed[i : i + chunk_bytes] for i in range(0, len(compressed), chunk_bytes)]
        if not slices:
            slices = [b""]

    chunk_paths: list[Path] = []
    chunk_meta: list[dict] = []
    total_packed = 0

    for chunk_idx, slice_data in enumerate(slices):
        obf_data = _xor_transform(slice_data, key=eff_key, salt=salt, chunk_index=chunk_idx)
        chunk_hash = hashlib.sha256(obf_data).hexdigest()

        chunk_filename = f"{base_name}_{chunk_idx:03d}.pcat"
        chunk_file = out_dir / chunk_filename
        header = MAGIC_CHUNK + struct.pack("<II", chunk_idx, len(obf_data))
        chunk_file.write_bytes(header + obf_data)

        chunk_paths.append(chunk_file)
        chunk_meta.append(
            {
                "index": chunk_idx,
                "file": chunk_filename,
                "size": len(obf_data),
                "sha256": chunk_hash,
            }
        )
        total_packed += len(header) + len(obf_data)

    index_payload = {
        "version": 2,
        "project": default_name,
        "executable": bool(executable),
        "entry_point": norm_entry,
        "created_at": int(time.time()),
        "raw_size": total_raw,
        "compressed_size": len(compressed),
        "chunks": chunk_meta,
        "files": manifest_entries,
        **project_metadata,
    }
    if incremental:
        index_payload["payload_format"] = "per-file-zlib-v1"
    elif dictionary_used:
        index_payload["payload_format"] = "per-file-dictionary-zlib-v2"
        index_payload["dictionary"] = dictionary_metadata
    if project_version is not None:
        index_payload["project_version"] = project_version
    if note is not None:
        index_payload["note"] = note
    if profile_name is not None:
        index_payload["profile"] = profile_name
        index_payload["profile_description"] = profile_description or ""
    raw_manifest = json.dumps(index_payload, ensure_ascii=False).encode("utf-8")
    comp_manifest = zlib.compress(raw_manifest, level=9)
    obf_manifest = _xor_transform(comp_manifest, key=eff_key, salt=salt, chunk_index=0xFFFFFFFF)

    index_path = out_dir / f"{base_name}.pcat"
    index_header = MAGIC_INDEX + salt + struct.pack("<I", len(obf_manifest))
    index_path.write_bytes(index_header + obf_manifest)
    total_packed += len(index_header) + len(obf_manifest)

    backup_path = None
    full_backup_paths: list[Path] = []
    full_backup_warnings: list[str] = []
    if create_backup:
        backup_path = create_chunk_backup(
            index_path=index_path,
            project=default_name,
            chunk_paths=chunk_paths,
            chunk_metadata=chunk_meta,
            key=eff_key,
            salt=salt,
            output_directory=backup_directory,
        )
    if full_backup is not None:
        full_backup_envelope = create_full_backup_envelope(
            index_path=index_path,
            chunk_paths=chunk_paths,
            key=eff_key,
            salt=salt,
        )
        total_packed += attach_full_backup_to_chunks(
            chunk_paths,
            full_backup_envelope,
        )
        if full_backup == "alt":
            full_backup_paths, full_backup_warnings = write_full_backup_copies(
                full_backup_envelope,
                default_name,
            )

    return PackResult(
        index_path=index_path,
        chunk_paths=chunk_paths,
        file_count=len(manifest_entries),
        raw_bytes=total_raw,
        packed_bytes=total_packed,
        executable=bool(executable),
        entry_point=norm_entry,
        dictionary_used=dictionary_used,
        backup_path=backup_path,
        full_backup_paths=full_backup_paths,
        full_backup_warnings=full_backup_warnings,
    )


def read_manifest(index_file: str | Path, key: str | None = None) -> tuple[Path, bytes, dict]:
    eff_key = load_config().default_key if key is None else key

    idx_path = Path(index_file).resolve()
    if not idx_path.is_file():
        raise FileNotFoundError(f"Index .pcat file not found: {idx_path}")

    blob = idx_path.read_bytes()
    header_len = len(MAGIC_INDEX) + 16 + 4
    if len(blob) < header_len or not blob.startswith(MAGIC_INDEX):
        raise ValueError("Invalid .pcat index file header")

    salt = blob[len(MAGIC_INDEX) : len(MAGIC_INDEX) + 16]
    (manifest_len,) = struct.unpack("<I", blob[len(MAGIC_INDEX) + 16 : header_len])
    obf_manifest = blob[header_len : header_len + manifest_len]

    try:
        comp_manifest = _xor_transform(obf_manifest, key=eff_key, salt=salt, chunk_index=0xFFFFFFFF)
        raw_manifest = zlib.decompress(comp_manifest)
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Failed to decode manifest (wrong key or corrupted .pcat file)") from exc

    manifest.setdefault("executable", True)
    manifest.setdefault("entry_point", None)
    return idx_path, salt, manifest


def unpack_project(
    index_file: str | Path,
    target_dir: str | Path | None = None,
    key: str | None = None,
    include_patterns: list[str] | None = None,
) -> tuple[Path, int]:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

    idx_path, salt, manifest = read_manifest(index_file, key=eff_key)
    base_dir = idx_path.parent

    compressed_buf = bytearray()
    chunk_header_len = len(MAGIC_CHUNK) + 8

    for c_meta in manifest["chunks"]:
        chunk_file = _safe_child_path(base_dir, str(c_meta["file"]))
        if not chunk_file.is_file():
            raise FileNotFoundError(f"Missing module chunk: {chunk_file}")

        c_blob = chunk_file.read_bytes()
        if len(c_blob) < chunk_header_len or not c_blob.startswith(MAGIC_CHUNK):
            raise ValueError(f"Invalid chunk header in {chunk_file.name}")

        chunk_idx, data_len = struct.unpack("<II", c_blob[len(MAGIC_CHUNK) : chunk_header_len])
        obf_data = c_blob[chunk_header_len : chunk_header_len + data_len]

        if hashlib.sha256(obf_data).hexdigest() != c_meta["sha256"]:
            raise ValueError(f"Checksum mismatch in module {chunk_file.name}")

        plain_slice = _xor_transform(obf_data, key=eff_key, salt=salt, chunk_index=chunk_idx)
        compressed_buf.extend(plain_slice)

    payload_items = iter_file_payloads(bytes(compressed_buf), manifest)

    out_root = (
        Path(target_dir).resolve()
        if target_dir is not None
        else (Path.cwd() / f"{manifest['project']}_unpacked").resolve()
    )
    out_root.mkdir(parents=True, exist_ok=True)

    selected_count = 0
    for f_meta, file_bytes in payload_items:
        rel_path = str(f_meta["path"])
        dest_file = _safe_child_path(out_root, rel_path)
        size = int(f_meta["size"])

        if len(file_bytes) != size or hashlib.sha256(file_bytes).hexdigest() != f_meta["sha256"]:
            raise ValueError(f"Integrity check failed for file: {rel_path}")

        if include_patterns and not _is_excluded(rel_path, include_patterns):
            continue
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_bytes(file_bytes)
        selected_count += 1

    return out_root, selected_count


def run_project(
    index_file: str | Path,
    key: str | None = None,
    entry_override: str | None = None,
    extra_args: list[str] | None = None,
    run_profile: str | None = None,
) -> int:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

    _, _, manifest = read_manifest(index_file, key=eff_key)
    if not manifest.get("executable", True):
        raise PermissionError(
            "This .pcat archive is marked as data-only (not executable). Use 'pcat unpack' instead."
        )

    profile_args: list[str] = []
    profile_entry: str | None = None
    if run_profile is not None:
        profiles = manifest.get("run_profiles", {})
        profile = profiles.get(run_profile) if isinstance(profiles, dict) else None
        if not isinstance(profile, dict):
            available = ", ".join(sorted(profiles)) if isinstance(profiles, dict) else ""
            raise KeyError(f"Unknown run profile '{run_profile}'. Available: {available}")
        candidate_entry = profile.get("entry")
        candidate_args = profile.get("args", [])
        if candidate_entry is not None and not isinstance(candidate_entry, str):
            raise ValueError(f"Invalid entry in run profile '{run_profile}'")
        if not isinstance(candidate_args, list) or not all(
            isinstance(arg, str) for arg in candidate_args
        ):
            raise ValueError(f"Invalid args in run profile '{run_profile}'")
        profile_entry = candidate_entry
        profile_args = candidate_args

    target_entry = (
        _normalize_rel_path(entry_override)
        if entry_override
        else _normalize_rel_path(profile_entry)
        if profile_entry
        else manifest.get("entry_point")
    )
    if not target_entry:
        raise ValueError("No entry point defined in .pcat archive")

    with tempfile.TemporaryDirectory(prefix="pcat_run_") as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()
        unpack_project(index_file=index_file, target_dir=tmp_root, key=eff_key)

        script_path = _safe_child_path(tmp_root, target_entry)
        if not script_path.is_file():
            raise FileNotFoundError(f"Entry point file not found in archive: {target_entry}")

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        cmd = _entry_command(script_path, [*profile_args, *(extra_args or [])])
        proc = subprocess.run(cmd, cwd=str(tmp_root), env=env)
        return proc.returncode


def _entry_command(entry_path: Path, extra_args: list[str]) -> list[str]:
    suffix = entry_path.suffix.lower()
    entry = str(entry_path)

    if suffix in (".py", ".pyw", ".pyc", ".pyz"):
        return [sys.executable or "python", entry, *extra_args]
    if suffix in (".sh", ".bash"):
        shell = shutil.which("bash") or shutil.which("sh")
        if not shell:
            raise RuntimeError("Running shell entry points requires bash or sh.")
        return [shell, entry, *extra_args]
    if suffix in (".ps1",):
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        if not powershell:
            raise RuntimeError("Running PowerShell entry points requires pwsh or powershell.")
        return [powershell, "-NoProfile", "-File", entry, *extra_args]
    if suffix in (".bat", ".cmd"):
        if os.name != "nt":
            raise RuntimeError(f"Cannot run {suffix} entry points outside Windows.")
        command = "call " + subprocess.list2cmdline([entry, *extra_args])
        return ["cmd.exe", "/d", "/c", command]
    if suffix in (".js", ".mjs", ".cjs"):
        runtime = shutil.which("node")
        if not runtime:
            raise RuntimeError("Running JavaScript entry points requires Node.js.")
        return [runtime, entry, *extra_args]
    if suffix == ".jar":
        runtime = shutil.which("java")
        if not runtime:
            raise RuntimeError("Running .jar entry points requires Java.")
        return [runtime, "-jar", entry, *extra_args]
    if suffix == ".rb":
        runtime = shutil.which("ruby")
        if not runtime:
            raise RuntimeError("Running Ruby entry points requires Ruby.")
        return [runtime, entry, *extra_args]
    if suffix == ".pl":
        runtime = shutil.which("perl")
        if not runtime:
            raise RuntimeError("Running Perl entry points requires Perl.")
        return [runtime, entry, *extra_args]
    if suffix == ".php":
        runtime = shutil.which("php")
        if not runtime:
            raise RuntimeError("Running PHP entry points requires PHP.")
        return [runtime, entry, *extra_args]
    if suffix == ".dll":
        runtime = shutil.which("dotnet")
        if not runtime:
            raise RuntimeError("Running .dll entry points requires the .NET runtime.")
        return [runtime, entry, *extra_args]
    if suffix in (".exe", ".com") and os.name != "nt":
        wine = shutil.which("wine")
        if wine:
            return [wine, entry, *extra_args]
        raise RuntimeError(f"Running {suffix} entry points on this OS requires Wine.")

    if os.name != "nt":
        entry_path.chmod(entry_path.stat().st_mode | 0o100)
    return [entry, *extra_args]