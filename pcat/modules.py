from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pcat.config import DEFAULT_CONFIG_PATH, load_config
from pcat.packer import (
    MAGIC_CHUNK,
    MAGIC_INDEX,
    PackResult,
    _normalize_rel_path,
    _safe_child_path,
    _xor_transform,
    _collect_files,
    PackPreview,
    iter_file_payloads,
    pack_project,
    preview_pack,
    read_manifest,
    unpack_project,
)

DEFAULT_BUILD_PROFILES: dict[str, dict[str, Any]] = {
    "dev": {
        "description": "Development build profile with smaller chunks and default key for fast iteration.",
        "chunk_kb": 32,
        "executable": True,
    },
    "release": {
        "description": "Release build profile packed into a single module chunk for compact distribution.",
        "chunk_kb": 0,
        "executable": True,
    },
    "data": {
        "description": "Data-only archive profile disabled for direct execution via 'pcat run'.",
        "chunk_kb": 64,
        "executable": False,
    },
}


@dataclass
class ModuleInspection:
    index_path: Path
    project: str
    project_version: str | None
    note: str | None
    created_at: int | float | str | None
    executable: bool
    entry_point: str | None
    profile: str | None
    raw_bytes: int
    compressed_bytes: int
    index_bytes: int
    chunks_total_bytes: int
    chunks: list[dict[str, Any]]
    files: list[dict[str, Any]]
    ok: bool
    issues: list[str]

    @property
    def archive_bytes(self) -> int:
        return self.index_bytes + self.chunks_total_bytes

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_path": str(self.index_path),
            "project": self.project,
            "project_version": self.project_version,
            "note": self.note,
            "created_at": self.created_at,
            "executable": self.executable,
            "entry_point": self.entry_point,
            "profile": self.profile,
            "raw_bytes": self.raw_bytes,
            "compressed_bytes": self.compressed_bytes,
            "index_bytes": self.index_bytes,
            "chunks_total_bytes": self.chunks_total_bytes,
            "archive_bytes": self.archive_bytes,
            "chunks": self.chunks,
            "files": self.files,
            "ok": self.ok,
            "issues": self.issues,
        }


@dataclass
class ArchiveDiff:
    left_archive: Path
    right_archive: Path
    only_left: list[dict[str, Any]]
    only_right: list[dict[str, Any]]
    changed: list[dict[str, Any]]
    unchanged_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_archive": str(self.left_archive),
            "right_archive": str(self.right_archive),
            "only_left": self.only_left,
            "only_right": self.only_right,
            "changed": self.changed,
            "unchanged_count": self.unchanged_count,
        }


@dataclass
class ArchiveDirectoryDiff:
    archive: Path
    directory: Path
    only_archive: list[dict[str, Any]]
    only_directory: list[dict[str, Any]]
    changed: list[dict[str, Any]]
    unchanged_count: int


def get_build_profiles(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in DEFAULT_BUILD_PROFILES.items()
    }
    if config_path.is_file():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("build_profiles"), dict):
                for name, spec in raw["build_profiles"].items():
                    if isinstance(name, str) and isinstance(spec, dict):
                        base = dict(profiles.get(name, {}))
                        base.update(spec)
                        if "description" not in base:
                            base["description"] = f"Custom build profile '{name}'."
                        profiles[name] = base
        except Exception:
            pass
    return profiles


def _resolve_profile_options(
    profile_name: str | None,
    output_base: str | Path | None,
    key: str | None,
    chunk_size_kb: int | None,
    entry_point: str | None,
    executable: bool | None,
) -> tuple[str | None, int | None, str | None, bool | None, str | Path | None, str | None]:
    profiles = get_build_profiles()
    eff_key = key
    eff_chunk = chunk_size_kb
    eff_entry = entry_point
    eff_exec = executable
    eff_out = output_base
    applied_profile: str | None = None

    if profile_name is not None:
        p_key = profile_name.strip().lower()
        if p_key not in profiles:
            available = ", ".join(sorted(profiles.keys()))
            raise KeyError(f"Unknown build profile '{profile_name}'. Available: {available}")
        spec = profiles[p_key]
        applied_profile = p_key
        if eff_key is None and isinstance(spec.get("key"), str):
            eff_key = spec["key"]
        if eff_chunk is None and isinstance(spec.get("chunk_kb"), int):
            eff_chunk = spec["chunk_kb"]
        if eff_entry is None and isinstance(spec.get("entry"), str):
            eff_entry = spec["entry"]
        if executable is None and isinstance(spec.get("executable"), bool):
            eff_exec = spec["executable"]
        if eff_out is None and isinstance(spec.get("output"), str):
            eff_out = spec["output"]

    return eff_key, eff_chunk, eff_entry, eff_exec, eff_out, applied_profile


def pack_with_profile(
    source_path: str | Path,
    profile_name: str | None = None,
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
) -> tuple[PackResult, str | None]:
    profiles = get_build_profiles()
    eff_key, eff_chunk, eff_entry, eff_exec, eff_out, applied_profile = _resolve_profile_options(
        profile_name,
        output_base,
        key,
        chunk_size_kb,
        entry_point,
        executable,
    )

    res = pack_project(
        source_path=source_path,
        output_base=eff_out,
        key=eff_key,
        chunk_size_kb=eff_chunk,
        entry_point=eff_entry,
        executable=eff_exec,
        exclude_patterns=exclude_patterns,
        workers=workers,
        project_version=project_version,
        note=note,
        incremental=incremental,
        dictionary=dictionary,
        create_backup=create_backup,
        backup_directory=backup_directory,
        full_backup=full_backup,
        profile_name=applied_profile,
        profile_description=(
            profiles[applied_profile].get("description", "")
            if applied_profile is not None
            else None
        ),
    )

    return res, applied_profile


def preview_with_profile(
    source_path: str | Path,
    profile_name: str | None = None,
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
) -> tuple[PackPreview, str | None, str | Path | None]:
    _, eff_chunk, eff_entry, eff_exec, eff_out, applied_profile = _resolve_profile_options(
        profile_name,
        output_base,
        key,
        chunk_size_kb,
        entry_point,
        executable,
    )
    preview = preview_pack(
        source_path=source_path,
        output_base=eff_out,
        chunk_size_kb=eff_chunk,
        entry_point=eff_entry,
        executable=eff_exec,
        exclude_patterns=exclude_patterns,
        workers=workers,
        project_version=project_version,
        note=note,
        incremental=incremental,
        dictionary=dictionary,
    )
    return preview, applied_profile, eff_out


def inspect_archive(index_file: str | Path, key: str | None = None) -> ModuleInspection:
    eff_key = load_config().default_key if key is None else key

    idx_path, salt, manifest = read_manifest(index_file, key=eff_key)
    base_dir = idx_path.parent.resolve()
    issues: list[str] = []

    chunk_header_len = len(MAGIC_CHUNK) + 8
    chunks_info: list[dict[str, Any]] = []
    chunks_total_bytes = 0
    rebuilt_compressed = bytearray()

    for c_meta in manifest.get("chunks", []):
        c_name = str(c_meta.get("file", ""))
        c_idx = int(c_meta.get("index", 0))
        expected_hash = str(c_meta.get("sha256", ""))
        try:
            chunk_file = _safe_child_path(base_dir, c_name)
        except ValueError as exc:
            issues.append(str(exc))
            chunks_info.append(
                {
                    "index": c_idx,
                    "file": c_name,
                    "manifest_size": int(c_meta.get("size", 0)),
                    "disk_size": 0,
                    "sha256": expected_hash,
                    "actual_sha256": "",
                    "status": "UNSAFE_PATH",
                }
            )
            continue

        status = "OK"
        actual_size = 0
        actual_hash = ""

        if not chunk_file.is_file():
            status = "MISSING"
            issues.append(f"Missing chunk module: {c_name}")
        else:
            c_blob = chunk_file.read_bytes()
            actual_size = len(c_blob)
            chunks_total_bytes += actual_size
            if len(c_blob) < chunk_header_len or not c_blob.startswith(MAGIC_CHUNK):
                status = "CORRUPT_HEADER"
                issues.append(f"Invalid header in chunk: {c_name}")
            else:
                parsed_idx, data_len = struct.unpack("<II", c_blob[len(MAGIC_CHUNK) : chunk_header_len])
                obf_data = c_blob[chunk_header_len : chunk_header_len + data_len]
                actual_hash = hashlib.sha256(obf_data).hexdigest()
                if parsed_idx != c_idx or len(obf_data) != data_len or actual_hash != expected_hash:
                    status = "CORRUPT_HASH"
                    issues.append(f"Checksum or index mismatch in chunk: {c_name}")
                else:
                    plain_slice = _xor_transform(obf_data, key=eff_key, salt=salt, chunk_index=parsed_idx)
                    rebuilt_compressed.extend(plain_slice)

        chunks_info.append(
            {
                "index": c_idx,
                "file": c_name,
                "manifest_size": int(c_meta.get("size", 0)),
                "disk_size": actual_size,
                "sha256": expected_hash,
                "actual_sha256": actual_hash,
                "status": status,
            }
        )

    files_info: list[dict[str, Any]] = []
    if not issues:
        try:
            payload_items = iter_file_payloads(bytes(rebuilt_compressed), manifest)
            for f_meta, f_bytes in payload_items:
                rel = str(f_meta.get("path", ""))
                sz = int(f_meta.get("size", 0))
                exp_h = str(f_meta.get("sha256", ""))
                try:
                    _safe_child_path(base_dir, rel)
                    path_safe = True
                except ValueError as exc:
                    issues.append(str(exc))
                    path_safe = False

                f_hash = hashlib.sha256(f_bytes).hexdigest()
                f_ok = path_safe and len(f_bytes) == sz and f_hash == exp_h
                if not f_ok and path_safe:
                    issues.append(f"Payload checksum mismatch for entry: {rel}")
                stored_compressed_size = f_meta.get("compressed_size")
                has_stored_size = (
                    manifest.get("payload_format")
                    in {
                        "per-file-zlib-v1",
                        "per-file-dictionary-zlib-v1",
                        "per-file-dictionary-zlib-v2",
                    }
                    and isinstance(stored_compressed_size, int)
                    and stored_compressed_size >= 0
                )
                compressed_size = (
                    stored_compressed_size
                    if has_stored_size
                    else len(zlib.compress(f_bytes, level=9))
                )
                files_info.append(
                    {
                        "path": rel,
                        "size": sz,
                        "actual_size": len(f_bytes),
                        "compressed_size": compressed_size,
                        "compression_percent": (
                            round(compressed_size * 100 / len(f_bytes), 1)
                            if f_bytes
                            else None
                        ),
                        "compressed_size_is_estimate": not has_stored_size,
                        "sha256": exp_h,
                        "actual_sha256": f_hash,
                        "status": "OK" if f_ok else "CORRUPT",
                    }
                )
        except Exception as exc:
            issues.append(f"Decompression error: {exc}")
    else:
        for f_meta in manifest.get("files", []):
            stored_compressed_size = f_meta.get("compressed_size")
            if not (
                manifest.get("payload_format")
                in {
                    "per-file-zlib-v1",
                    "per-file-dictionary-zlib-v1",
                    "per-file-dictionary-zlib-v2",
                }
                and isinstance(stored_compressed_size, int)
                and stored_compressed_size >= 0
            ):
                stored_compressed_size = None
            files_info.append(
                {
                    "path": str(f_meta.get("path", "")),
                    "size": int(f_meta.get("size", 0)),
                    "actual_size": None,
                    "compressed_size": stored_compressed_size,
                    "compression_percent": None,
                    "compressed_size_is_estimate": False,
                    "sha256": str(f_meta.get("sha256", "")),
                    "actual_sha256": None,
                    "status": "UNVERIFIED",
                }
            )

    created_at = manifest.get("created_at")
    if not isinstance(created_at, (int, float, str)):
        created_at = None

    return ModuleInspection(
        index_path=idx_path,
        project=str(manifest.get("project", idx_path.stem)),
        project_version=manifest.get("project_version"),
        note=manifest.get("note"),
        created_at=created_at,
        executable=bool(manifest.get("executable", True)),
        entry_point=manifest.get("entry_point"),
        profile=manifest.get("profile"),
        raw_bytes=int(manifest.get("raw_size", 0)),
        compressed_bytes=int(manifest.get("compressed_size", 0)),
        index_bytes=idx_path.stat().st_size,
        chunks_total_bytes=chunks_total_bytes,
        chunks=chunks_info,
        files=files_info,
        ok=len(issues) == 0,
        issues=issues,
    )


def diff_archives(
    left_archive: str | Path,
    right_archive: str | Path,
    key: str | None = None,
) -> ArchiveDiff:
    left = inspect_archive(left_archive, key=key)
    if not left.ok:
        raise ValueError(
            f"Cannot compare invalid archive '{left.index_path}': {'; '.join(left.issues)}"
        )
    right = inspect_archive(right_archive, key=key)
    if not right.ok:
        raise ValueError(
            f"Cannot compare invalid archive '{right.index_path}': {'; '.join(right.issues)}"
        )

    left_files = {str(item["path"]): item for item in left.files}
    right_files = {str(item["path"]): item for item in right.files}
    left_paths = set(left_files)
    right_paths = set(right_files)
    only_left = [left_files[path] for path in sorted(left_paths - right_paths)]
    only_right = [right_files[path] for path in sorted(right_paths - left_paths)]
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for path in sorted(left_paths & right_paths):
        left_item = left_files[path]
        right_item = right_files[path]
        if (
            int(left_item["size"]) != int(right_item["size"])
            or str(left_item["sha256"]) != str(right_item["sha256"])
        ):
            changed.append(
                {
                    "path": path,
                    "left_size": int(left_item["size"]),
                    "right_size": int(right_item["size"]),
                    "left_sha256": str(left_item["sha256"]),
                    "right_sha256": str(right_item["sha256"]),
                }
            )
        else:
            unchanged_count += 1

    return ArchiveDiff(
        left_archive=left.index_path,
        right_archive=right.index_path,
        only_left=only_left,
        only_right=only_right,
        changed=changed,
        unchanged_count=unchanged_count,
    )


def compare_archive_to_directory(
    archive_path: str | Path,
    directory: str | Path,
    key: str | None = None,
) -> ArchiveDirectoryDiff:
    inspection = inspect_archive(archive_path, key=key)
    if not inspection.ok:
        raise ValueError(
            f"Cannot compare invalid archive '{inspection.index_path}': {'; '.join(inspection.issues)}"
        )
    root = Path(directory).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Project directory not found: {root}")

    archive_files = {str(item["path"]): item for item in inspection.files}
    directory_files: dict[str, dict[str, Any]] = {}
    for relative, full_path in _collect_files(root):
        data = full_path.read_bytes()
        directory_files[relative] = {
            "path": relative,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    archive_paths = set(archive_files)
    directory_paths = set(directory_files)
    only_archive = [archive_files[path] for path in sorted(archive_paths - directory_paths)]
    only_directory = [directory_files[path] for path in sorted(directory_paths - archive_paths)]
    changed: list[dict[str, Any]] = []
    unchanged_count = 0
    for path in sorted(archive_paths & directory_paths):
        archived = archive_files[path]
        current = directory_files[path]
        if int(archived["size"]) != int(current["size"]) or archived["sha256"] != current["sha256"]:
            changed.append(
                {
                    "path": path,
                    "archive_size": int(archived["size"]),
                    "directory_size": int(current["size"]),
                    "archive_sha256": str(archived["sha256"]),
                    "directory_sha256": str(current["sha256"]),
                }
            )
        else:
            unchanged_count += 1
    return ArchiveDirectoryDiff(
        archive=inspection.index_path,
        directory=root,
        only_archive=only_archive,
        only_directory=only_directory,
        changed=changed,
        unchanged_count=unchanged_count,
    )


def merge_archives(
    archive_paths: list[str | Path],
    output_base: str | Path,
    key: str | None = None,
    chunk_size_kb: int | None = None,
    on_conflict: str = "error",
) -> PackResult:
    if len(archive_paths) < 2:
        raise ValueError("Provide at least two .pcat archives to merge")
    conflict_mode = on_conflict.strip().lower()
    if conflict_mode not in ("error", "overwrite", "prefix"):
        raise ValueError("on_conflict must be one of: error, overwrite, prefix")

    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

    merged_files: dict[str, bytes] = {}
    first_entry: str | None = None
    any_executable = False
    merged_names: list[str] = []

    with tempfile.TemporaryDirectory(prefix="pcat_merge_") as tmp_root_str:
        tmp_root = Path(tmp_root_str).resolve()
        for idx, arch in enumerate(archive_paths):
            idx_path, _, manifest = read_manifest(arch, key=eff_key)
            stage_dir = (tmp_root / f"part_{idx}_{idx_path.stem}").resolve()
            unpack_project(index_file=idx_path, target_dir=stage_dir, key=eff_key)
            part_label = str(manifest.get("project") or idx_path.stem)
            merged_names.append(part_label)

            part_exec = bool(manifest.get("executable", True))
            if part_exec:
                any_executable = True

            for f_meta in manifest.get("files", []):
                rel = _normalize_rel_path(str(f_meta["path"]))
                src_file = _safe_child_path(stage_dir, rel)
                data = src_file.read_bytes()

                target_rel = rel
                if target_rel in merged_files:
                    if conflict_mode == "error":
                        raise ValueError(f"Conflicting file '{target_rel}' while merging '{idx_path.name}'")
                    if conflict_mode == "prefix":
                        prefix = part_label
                        prefix_num = 1
                        target_rel = _normalize_rel_path(f"{prefix}/{rel}")
                        while target_rel in merged_files:
                            prefix = f"{part_label}_{prefix_num}"
                            target_rel = _normalize_rel_path(f"{prefix}/{rel}")
                            prefix_num += 1

                merged_files[target_rel] = data
                if part_exec and first_entry is None and manifest.get("entry_point"):
                    if rel == _normalize_rel_path(str(manifest["entry_point"])):
                        first_entry = target_rel

        bundle_dir = (tmp_root / "merged_bundle").resolve()
        bundle_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in merged_files.items():
            out_f = _safe_child_path(bundle_dir, rel)
            out_f.parent.mkdir(parents=True, exist_ok=True)
            out_f.write_bytes(data)

        entry_to_use = first_entry if (first_entry and first_entry in merged_files) else None
        if any_executable and entry_to_use is None:
            for py_candidate in sorted(merged_files.keys()):
                if py_candidate.endswith(".py"):
                    entry_to_use = py_candidate
                    break

        effective_exec = bool(any_executable and entry_to_use is not None)

        out_p = Path(output_base).resolve()
        out_dir = out_p.parent if out_p.suffix.lower() == ".pcat" else out_p
        bundle_name = out_p.stem if out_p.suffix.lower() == ".pcat" else ("_".join(merged_names) or "merged")
        out_dir.mkdir(parents=True, exist_ok=True)

        pack_tmp = (tmp_root / "pack_out").resolve()
        res = pack_project(
            source_path=bundle_dir,
            output_base=pack_tmp,
            key=eff_key,
            chunk_size_kb=chunk_size_kb,
            entry_point=entry_to_use if effective_exec else None,
            executable=effective_exec,
        )

        final_index = out_dir / f"{bundle_name}.pcat"
        final_chunks: list[Path] = []
        _, salt, man = read_manifest(res.index_path, key=eff_key)
        man["project"] = bundle_name
        man["executable"] = effective_exec
        man["entry_point"] = entry_to_use if effective_exec else None
        man["merged_from"] = merged_names
        man["created_at"] = int(time.time())

        for c_meta in man["chunks"]:
            old_chunk = _safe_child_path(res.index_path.parent, str(c_meta["file"]))
            new_c_name = f"{bundle_name}_{int(c_meta['index']):03d}.pcat"
            new_chunk = out_dir / new_c_name
            new_chunk.write_bytes(old_chunk.read_bytes())
            c_meta["file"] = new_c_name
            final_chunks.append(new_chunk)

        raw_man = json.dumps(man, ensure_ascii=False).encode("utf-8")
        comp_man = zlib.compress(raw_man, level=9)
        obf_man = _xor_transform(comp_man, key=eff_key, salt=salt, chunk_index=0xFFFFFFFF)
        final_index.write_bytes(MAGIC_INDEX + salt + struct.pack("<I", len(obf_man)) + obf_man)

        return PackResult(
            index_path=final_index,
            chunk_paths=final_chunks,
            file_count=res.file_count,
            raw_bytes=res.raw_bytes,
            packed_bytes=final_index.stat().st_size + sum(p.stat().st_size for p in final_chunks),
            executable=effective_exec,
            entry_point=entry_to_use if effective_exec else None,
        )


def split_archive(
    index_file: str | Path,
    output_dir: str | Path | None = None,
    key: str | None = None,
    per_file: bool = False,
    num_parts: int | None = None,
) -> list[PackResult]:
    if per_file and num_parts is not None:
        raise ValueError("--per-file cannot be used together with --parts")
    if num_parts is not None and num_parts <= 0:
        raise ValueError("--parts must be a positive integer")

    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

    idx_path, _, manifest = read_manifest(index_file, key=eff_key)
    out_root = (
        Path(output_dir).resolve()
        if output_dir is not None
        else (Path.cwd() / f"{manifest['project']}_split").resolve()
    )
    out_root.mkdir(parents=True, exist_ok=True)

    results: list[PackResult] = []
    with tempfile.TemporaryDirectory(prefix="pcat_split_") as tmp_str:
        tmp_root = Path(tmp_str).resolve()
        unpacked_dir = (tmp_root / "unpacked").resolve()
        unpack_project(index_file=idx_path, target_dir=unpacked_dir, key=eff_key)

        file_items = list(manifest.get("files", []))
        if not file_items:
            raise ValueError("Archive contains no files to split")

        if per_file:
            groups = [[f] for f in file_items]
        else:
            parts = num_parts or max(2, len(manifest.get("chunks", [])) or 2)
            parts = min(parts, len(file_items))
            groups = [[] for _ in range(parts)]
            for idx_f, f_meta in enumerate(file_items):
                groups[idx_f % parts].append(f_meta)

        for g_idx, group in enumerate(groups):
            sub_dir = (tmp_root / f"group_{g_idx:03d}").resolve()
            sub_dir.mkdir(parents=True, exist_ok=True)
            group_py_entry: str | None = None

            for f_meta in group:
                rel = _normalize_rel_path(str(f_meta["path"]))
                src_f = _safe_child_path(unpacked_dir, rel)
                dst_f = _safe_child_path(sub_dir, rel)
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                dst_f.write_bytes(src_f.read_bytes())
                if group_py_entry is None and rel.endswith(".py"):
                    group_py_entry = rel

            part_base = out_root / f"{manifest['project']}_part{g_idx:03d}"
            is_exec = bool(manifest.get("executable", True)) and group_py_entry is not None
            pack_res = pack_project(
                source_path=sub_dir,
                output_base=part_base,
                key=eff_key,
                chunk_size_kb=0,
                entry_point=group_py_entry if is_exec else None,
                executable=is_exec,
            )
            results.append(pack_res)

    return results