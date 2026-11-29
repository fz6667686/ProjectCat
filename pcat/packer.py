from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from pcat.config import load_config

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
}

DEFAULT_IGNORE_EXTS = {".pyc", ".pyo", ".pyd"}


@dataclass
class PackResult:
    index_path: Path
    chunk_paths: list[Path]
    file_count: int
    raw_bytes: int
    packed_bytes: int
    executable: bool
    entry_point: str | None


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


def _collect_files(source_dir: Path) -> list[tuple[str, Path]]:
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
            collected.append((rel_path, full_path))
    return collected


def _normalize_rel_path(raw_path: str) -> str:
    return raw_path.strip().replace("\\", "/").lstrip("./")


def _safe_child_path(root: Path, rel_path: str) -> Path:
    norm = _normalize_rel_path(rel_path)
    if not norm or norm.startswith("/"):
        raise ValueError(f"Unsafe path in archive: {rel_path}")
    root_resolved = root.resolve()
    dest = (root_resolved / norm).resolve()
    if not dest.is_relative_to(root_resolved) or dest == root_resolved:
        raise ValueError(f"Unsafe path traversal in archive: {rel_path}")
    return dest


def pack_project(
    source_path: str | Path,
    output_base: str | Path | None = None,
    key: str | None = None,
    chunk_size_kb: int | None = None,
    entry_point: str | None = None,
    executable: bool = True,
) -> PackResult:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key
    eff_chunk_kb = cfg.chunk_kb if chunk_size_kb is None else chunk_size_kb

    src = Path(source_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source path not found: {src}")

    if src.is_file():
        files = [(src.name, src)]
        default_name = src.stem
    else:
        files = _collect_files(src)
        default_name = src.name

    if not files:
        raise ValueError(f"No packable files found in: {src}")

    packed_rel_paths = {rel for rel, _ in files}
    norm_entry: str | None = None

    if executable:
        if entry_point:
            norm_entry = _normalize_rel_path(entry_point)
            if norm_entry not in packed_rel_paths:
                raise ValueError(f"Entry point '{norm_entry}' not found in packed files")
        elif src.is_file():
            norm_entry = src.name
        else:
            for candidate in ("main.py", "app.py", "run.py", "cli.py", "server.py"):
                if candidate in packed_rel_paths:
                    norm_entry = candidate
                    break
            if norm_entry is None:
                raise ValueError(
                    "Executable project requires --entry <file.py> (no main.py/app.py/run.py/cli.py/server.py found)"
                )
    else:
        norm_entry = _normalize_rel_path(entry_point) if entry_point else None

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

    for rel_path, full_path in files:
        raw = full_path.read_bytes()
        sha256 = hashlib.sha256(raw).hexdigest()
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

    compressed = zlib.compress(bytes(payload_buf), level=9)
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
    }
    raw_manifest = json.dumps(index_payload, ensure_ascii=False).encode("utf-8")
    comp_manifest = zlib.compress(raw_manifest, level=9)
    obf_manifest = _xor_transform(comp_manifest, key=eff_key, salt=salt, chunk_index=0xFFFFFFFF)

    index_path = out_dir / f"{base_name}.pcat"
    index_header = MAGIC_INDEX + salt + struct.pack("<I", len(obf_manifest))
    index_path.write_bytes(index_header + obf_manifest)
    total_packed += len(index_header) + len(obf_manifest)

    return PackResult(
        index_path=index_path,
        chunk_paths=chunk_paths,
        file_count=len(manifest_entries),
        raw_bytes=total_raw,
        packed_bytes=total_packed,
        executable=bool(executable),
        entry_point=norm_entry,
    )


def read_manifest(index_file: str | Path, key: str | None = None) -> tuple[Path, bytes, dict]:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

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

    raw_payload = zlib.decompress(bytes(compressed_buf))

    out_root = (
        Path(target_dir).resolve()
        if target_dir is not None
        else (Path.cwd() / f"{manifest['project']}_unpacked").resolve()
    )
    out_root.mkdir(parents=True, exist_ok=True)

    for f_meta in manifest["files"]:
        rel_path = str(f_meta["path"])
        offset = int(f_meta["offset"])
        size = int(f_meta["size"])
        file_bytes = raw_payload[offset : offset + size]

        if len(file_bytes) != size or hashlib.sha256(file_bytes).hexdigest() != f_meta["sha256"]:
            raise ValueError(f"Integrity check failed for file: {rel_path}")

        dest_file = _safe_child_path(out_root, rel_path)
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_bytes(file_bytes)

    return out_root, len(manifest["files"])


def run_project(
    index_file: str | Path,
    key: str | None = None,
    entry_override: str | None = None,
    extra_args: list[str] | None = None,
) -> int:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

    _, _, manifest = read_manifest(index_file, key=eff_key)
    if not manifest.get("executable", True):
        raise PermissionError(
            "This .pcat archive is marked as data-only (not executable). Use 'pcat unpack' instead."
        )

    target_entry = _normalize_rel_path(entry_override) if entry_override else manifest.get("entry_point")
    if not target_entry:
        raise ValueError("No entry point defined in .pcat archive")

    with tempfile.TemporaryDirectory(prefix="pcat_run_") as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()
        unpack_project(index_file=index_file, target_dir=tmp_root, key=eff_key)

        script_path = _safe_child_path(tmp_root, target_entry)
        if not script_path.is_file():
            raise FileNotFoundError(f"Entry point file not found in archive: {target_entry}")

        python_exe = sys.executable or "python"
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        cmd = [python_exe, str(script_path), *(extra_args or [])]
        proc = subprocess.run(cmd, cwd=str(tmp_root), env=env)
        return proc.returncode