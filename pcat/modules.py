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
    pack_project,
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_path": str(self.index_path),
            "project": self.project,
            "executable": self.executable,
            "entry_point": self.entry_point,
            "profile": self.profile,
            "raw_bytes": self.raw_bytes,
            "compressed_bytes": self.compressed_bytes,
            "index_bytes": self.index_bytes,
            "chunks_total_bytes": self.chunks_total_bytes,
            "chunks": self.chunks,
            "files": self.files,
            "ok": self.ok,
            "issues": self.issues,
        }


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


def pack_with_profile(
    source_path: str | Path,
    profile_name: str | None = None,
    output_base: str | Path | None = None,
    key: str | None = None,
    chunk_size_kb: int | None = None,
    entry_point: str | None = None,
    executable: bool | None = None,
) -> tuple[PackResult, str | None]:
    profiles = get_build_profiles()
    eff_key = key
    eff_chunk = chunk_size_kb
    eff_entry = entry_point
    eff_exec = True if executable is None else executable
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

    res = pack_project(
        source_path=source_path,
        output_base=eff_out,
        key=eff_key,
        chunk_size_kb=eff_chunk,
        entry_point=eff_entry,
        executable=eff_exec,
    )

    cfg = load_config()
    actual_key = cfg.default_key if eff_key is None else eff_key
    idx_path, salt, manifest = read_manifest(res.index_path, key=actual_key)
    if applied_profile is not None:
        manifest["profile"] = applied_profile
        manifest["profile_description"] = profiles[applied_profile].get("description", "")
    raw_manifest = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    comp_manifest = zlib.compress(raw_manifest, level=9)
    obf_manifest = _xor_transform(comp_manifest, key=actual_key, salt=salt, chunk_index=0xFFFFFFFF)
    index_header = MAGIC_INDEX + salt + struct.pack("<I", len(obf_manifest))
    idx_path.write_bytes(index_header + obf_manifest)

    return res, applied_profile


def inspect_archive(index_file: str | Path, key: str | None = None) -> ModuleInspection:
    cfg = load_config()
    eff_key = cfg.default_key if key is None else key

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
            raw_payload = zlib.decompress(bytes(rebuilt_compressed))
            for f_meta in manifest.get("files", []):
                rel = str(f_meta.get("path", ""))
                off = int(f_meta.get("offset", 0))
                sz = int(f_meta.get("size", 0))
                exp_h = str(f_meta.get("sha256", ""))
                try:
                    _safe_child_path(base_dir, rel)
                    path_safe = True
                except ValueError as exc:
                    issues.append(str(exc))
                    path_safe = False

                f_bytes = raw_payload[off : off + sz]
                f_hash = hashlib.sha256(f_bytes).hexdigest()
                f_ok = path_safe and len(f_bytes) == sz and f_hash == exp_h
                if not f_ok and path_safe:
                    issues.append(f"Payload checksum mismatch for entry: {rel}")
                files_info.append(
                    {
                        "path": rel,
                        "size": sz,
                        "sha256": exp_h,
                        "status": "OK" if f_ok else "CORRUPT",
                    }
                )
        except Exception as exc:
            issues.append(f"Decompression error: {exc}")
    else:
        for f_meta in manifest.get("files", []):
            files_info.append(
                {
                    "path": str(f_meta.get("path", "")),
                    "size": int(f_meta.get("size", 0)),
                    "sha256": str(f_meta.get("sha256", "")),
                    "status": "UNVERIFIED",
                }
            )

    return ModuleInspection(
        index_path=idx_path,
        project=str(manifest.get("project", idx_path.stem)),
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
                        target_rel = _normalize_rel_path(f"{part_label}/{rel}")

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
            parts = max(2, num_parts or len(manifest.get("chunks", [])) or 2)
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