from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pcat.modules import inspect_archive
from pcat.packer import (
    MAGIC_CHUNK,
    MAGIC_INDEX,
    PACK_CACHE_ROOT,
    _collect_files,
    _safe_child_path,
    read_manifest,
)

PCAT_HOME = Path.home() / ".pcat"
SNAPSHOTS_ROOT = PCAT_HOME / "snapshots"
VAULT_ROOT = PCAT_HOME / "vault"


@dataclass
class SnapshotRecord:
    snapshot_id: str
    created_at: str
    file_count: int
    total_bytes: int


@dataclass
class SnapshotChanges:
    added: list[dict[str, Any]]
    modified: list[dict[str, Any]]
    deleted: list[dict[str, Any]]


def _project_root(path: str | Path) -> Path:
    root = Path(path).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Project directory not found: {root}")
    return root


def _project_store(root: Path, storage_root: Path) -> Path:
    digest = hashlib.sha256(os.fsencode(str(root))).hexdigest()
    return storage_root / digest


def _collect_project_state(root: Path) -> tuple[dict[str, dict[str, Any]], int]:
    records: dict[str, dict[str, Any]] = {}
    total = 0
    for relative, full_path in _collect_files(root):
        if full_path.is_symlink():
            raise ValueError(f"Snapshots do not follow symbolic links: {relative}")
        data = full_path.read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        records[relative] = {"size": len(data), "sha256": checksum}
        total += len(data)
    return records, total


def _load_snapshot(store: Path, snapshot_id: str) -> dict[str, Any]:
    if not snapshot_id or any(ch not in "0123456789abcdef" for ch in snapshot_id.lower()):
        raise ValueError(f"Invalid snapshot ID: {snapshot_id}")
    manifest_path = store / "snapshots" / f"{snapshot_id}.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Snapshot not found: {snapshot_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("snapshot_id") != snapshot_id:
        raise ValueError(f"Invalid snapshot manifest: {manifest_path}")
    if not isinstance(manifest.get("files"), dict):
        raise ValueError(f"Invalid file list in snapshot: {snapshot_id}")
    return manifest


def create_snapshot(
    project_dir: str | Path,
    storage_root: Path = SNAPSHOTS_ROOT,
) -> SnapshotRecord:
    root = _project_root(project_dir)
    state, total_bytes = _collect_project_state(root)
    store = _project_store(root, storage_root)
    objects_dir = store / "objects"
    snapshots_dir = store / "snapshots"
    objects_dir.mkdir(parents=True, exist_ok=True)
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    for relative in state:
        source = _safe_child_path(root, relative)
        checksum = str(state[relative]["sha256"])
        object_path = objects_dir / checksum
        if not object_path.is_file():
            temp_path = objects_dir / f".{checksum}.{uuid.uuid4().hex}.tmp"
            shutil.copyfile(source, temp_path)
            try:
                temp_path.replace(object_path)
            except FileExistsError:
                temp_path.unlink(missing_ok=True)

    snapshot_id = uuid.uuid4().hex[:12]
    created_at = datetime.now(timezone.utc).isoformat()
    manifest = {
        "snapshot_id": snapshot_id,
        "created_at": created_at,
        "project": str(root),
        "files": state,
    }
    manifest_path = snapshots_dir / f"{snapshot_id}.json"
    temp_manifest = snapshots_dir / f".{snapshot_id}.{uuid.uuid4().hex}.tmp"
    temp_manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    temp_manifest.replace(manifest_path)
    return SnapshotRecord(snapshot_id, created_at, len(state), total_bytes)


def list_snapshots(
    project_dir: str | Path,
    storage_root: Path = SNAPSHOTS_ROOT,
) -> list[SnapshotRecord]:
    root = _project_root(project_dir)
    snapshots_dir = _project_store(root, storage_root) / "snapshots"
    if not snapshots_dir.is_dir():
        return []
    records: list[SnapshotRecord] = []
    for manifest_path in sorted(snapshots_dir.glob("*.json")):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = manifest.get("files", {})
        records.append(
            SnapshotRecord(
                snapshot_id=str(manifest["snapshot_id"]),
                created_at=str(manifest["created_at"]),
                file_count=len(files),
                total_bytes=sum(int(item["size"]) for item in files.values()),
            )
        )
    return records


def compare_snapshot(
    project_dir: str | Path,
    snapshot_id: str,
    storage_root: Path = SNAPSHOTS_ROOT,
) -> SnapshotChanges:
    root = _project_root(project_dir)
    store = _project_store(root, storage_root)
    snapshot = _load_snapshot(store, snapshot_id)
    current, _ = _collect_project_state(root)
    saved = snapshot["files"]
    added = [
        {"path": path, **current[path]}
        for path in sorted(current.keys() - saved.keys())
    ]
    deleted = [
        {"path": path, **saved[path]}
        for path in sorted(saved.keys() - current.keys())
    ]
    modified = [
        {
            "path": path,
            "current_size": int(current[path]["size"]),
            "snapshot_size": int(saved[path]["size"]),
            "current_sha256": str(current[path]["sha256"]),
            "snapshot_sha256": str(saved[path]["sha256"]),
        }
        for path in sorted(current.keys() & saved.keys())
        if current[path]["sha256"] != saved[path]["sha256"]
    ]
    return SnapshotChanges(added, modified, deleted)


def restore_snapshot(
    project_dir: str | Path,
    snapshot_id: str,
    delete_extra: bool = False,
    preview: bool = False,
    storage_root: Path = SNAPSHOTS_ROOT,
) -> SnapshotChanges:
    root = _project_root(project_dir)
    store = _project_store(root, storage_root)
    snapshot = _load_snapshot(store, snapshot_id)
    changes = compare_snapshot(root, snapshot_id, storage_root)
    if preview:
        return changes

    objects_dir = store / "objects"
    for relative, metadata in snapshot["files"].items():
        destination = _safe_child_path(root, relative)
        lexical_destination = root.joinpath(*relative.split("/"))
        if destination != lexical_destination.resolve() or any(
            parent.is_symlink() for parent in (lexical_destination, *lexical_destination.parents)
            if parent != root.parent and parent != root
        ):
            raise ValueError(f"Refusing to restore through a symbolic link: {relative}")
        object_path = objects_dir / str(metadata["sha256"])
        if not object_path.is_file():
            raise FileNotFoundError(f"Snapshot data is missing for: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        shutil.copyfile(object_path, temp_path)
        temp_path.replace(destination)

    if delete_extra:
        for item in changes.added:
            path = _safe_child_path(root, str(item["path"]))
            path.unlink()
            parent = path.parent
            while parent != root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
    return changes


def _read_vault_index(vault_root: Path) -> list[dict[str, Any]]:
    index_path = vault_root / "index.json"
    if not index_path.is_file():
        return []
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Invalid vault index: {index_path}")
    return raw


def _write_vault_index(vault_root: Path, records: list[dict[str, Any]]) -> None:
    vault_root.mkdir(parents=True, exist_ok=True)
    index_path = vault_root / "index.json"
    temp_path = vault_root / f".index.{uuid.uuid4().hex}.tmp"
    temp_path.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(index_path)


def add_to_vault(
    archive_path: str | Path,
    key: str | None = None,
    vault_root: Path = VAULT_ROOT,
) -> dict[str, Any]:
    inspection = inspect_archive(archive_path, key=key)
    if not inspection.ok:
        raise ValueError(f"Cannot add invalid archive: {'; '.join(inspection.issues)}")
    index_path, _, manifest = read_manifest(inspection.index_path, key=key)
    record_id = uuid.uuid4().hex[:12]
    staging_dir = vault_root / f".{record_id}.tmp"
    target_dir = vault_root / record_id
    staging_dir.mkdir(parents=True, exist_ok=False)
    try:
        shutil.copy2(index_path, staging_dir / index_path.name)
        for item in manifest.get("chunks", []):
            source = _safe_child_path(index_path.parent, str(item["file"]))
            if not source.is_file():
                raise FileNotFoundError(f"Archive module not found: {source}")
            shutil.copy2(source, staging_dir / source.name)
        record = {
            "id": record_id,
            "project": str(manifest.get("project", index_path.stem)),
            "version": str(manifest.get("project_version", "")),
            "archive": index_path.name,
            "added_at": datetime.now(timezone.utc).isoformat(),
            "files": int(manifest.get("files") and len(manifest["files"]) or 0),
            "size": sum(path.stat().st_size for path in staging_dir.iterdir()),
        }
        staging_dir.replace(target_dir)
        records = _read_vault_index(vault_root)
        records.append(record)
        _write_vault_index(vault_root, records)
        return record
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(target_dir, ignore_errors=True)
        raise


def list_vault(
    query: str | None = None,
    vault_root: Path = VAULT_ROOT,
) -> list[dict[str, Any]]:
    records = _read_vault_index(vault_root)
    if query is None:
        return records
    needle = query.casefold()
    return [
        record
        for record in records
        if needle in str(record.get("project", "")).casefold()
        or needle in str(record.get("version", "")).casefold()
        or needle in str(record.get("id", "")).casefold()
    ]


def remove_from_vault(record_id: str, vault_root: Path = VAULT_ROOT) -> None:
    if not record_id or any(ch not in "0123456789abcdef" for ch in record_id.lower()):
        raise ValueError(f"Invalid vault entry ID: {record_id}")
    records = _read_vault_index(vault_root)
    matching = [record for record in records if record.get("id") == record_id]
    if not matching:
        raise KeyError(f"Vault entry not found: {record_id}")
    entry_dir = (vault_root / record_id).resolve()
    root_resolved = vault_root.resolve()
    if not entry_dir.is_relative_to(root_resolved):
        raise ValueError("Refusing to remove a vault entry outside the vault")
    shutil.rmtree(entry_dir)
    _write_vault_index(vault_root, [record for record in records if record.get("id") != record_id])


def find_duplicate_files(directory: str | Path) -> list[list[dict[str, Any]]]:
    root = _project_root(directory)
    groups: dict[str, list[dict[str, Any]]] = {}
    for relative, full_path in _collect_files(root):
        if full_path.is_symlink():
            continue
        checksum = hashlib.sha256(full_path.read_bytes()).hexdigest()
        groups.setdefault(checksum, []).append(
            {"path": relative, "size": full_path.stat().st_size, "sha256": checksum}
        )
    return [items for items in groups.values() if len(items) > 1]


def find_orphaned_chunks(
    directory: str | Path,
    key: str | None = None,
) -> list[Path]:
    root = Path(directory).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Directory not found: {root}")
    referenced: set[str] = set()
    chunks: list[Path] = []
    for path in root.glob("*.pcat"):
        with path.open("rb") as source:
            header = source.read(len(MAGIC_INDEX))
        if header == MAGIC_INDEX:
            _, _, manifest = read_manifest(path, key=key)
            referenced.update(str(item["file"]) for item in manifest.get("chunks", []))
        elif header == MAGIC_CHUNK:
            chunks.append(path)
    return sorted(path for path in chunks if path.name not in referenced)


def clear_pack_cache(cache_root: Path = PACK_CACHE_ROOT) -> tuple[int, int]:
    if not cache_root.exists():
        return 0, 0
    file_count, total_bytes = pack_cache_stats(cache_root)
    shutil.rmtree(cache_root)
    return file_count, total_bytes


def pack_cache_stats(cache_root: Path = PACK_CACHE_ROOT) -> tuple[int, int]:
    if not cache_root.exists():
        return 0, 0
    files = [path for path in cache_root.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)
