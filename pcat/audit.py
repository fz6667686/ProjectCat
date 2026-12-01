from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pcat.packer import (
    DEFAULT_ENTRY_BASES,
    DEFAULT_ENTRY_EXTS,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_EXTS,
    _is_excluded,
    _normalize_rel_path,
)

DEFAULT_MAX_FILE_BYTES = 100 * 1024 * 1024
_SCAN_BLOCK_BYTES = 64 * 1024
_SCAN_OVERLAP_BYTES = 1024
_EXECUTABLE_SUFFIXES = {
    ".bat",
    ".bash",
    ".bin",
    ".cmd",
    ".com",
    ".dll",
    ".dylib",
    ".exe",
    ".ps1",
    ".sh",
    ".so",
}
_SECRET_ASSIGNMENT = re.compile(
    rb"(?i)\b(?:api[_-]?(?:key|token)|secret(?:[_-]?(?:key|token))?|"
    rb"password|passwd|token|access[_-]?token|private[_-]?key)\b\s*[:=]\s*[\"']?"
    rb"([A-Za-z0-9_./+=:-]{8,512})"
)
_AWS_ACCESS_KEY = re.compile(rb"\bAKIA[0-9A-Z]{16}\b")
_GITHUB_TOKEN = re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{20,}\b")
_PRIVATE_KEY_MARKER = re.compile(
    rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
)
_PLACEHOLDER_VALUES = {
    "changeme",
    "change_me",
    "example",
    "none",
    "null",
    "os.getenv",
    "os.environ",
    "placeholder",
    "replace_me",
    "your_api_key",
    "your_secret",
}


@dataclass(frozen=True)
class AuditFinding:
    code: str
    severity: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "message": self.message,
        }


@dataclass
class AuditReport:
    root: Path
    files_scanned: int
    max_file_bytes: int
    findings: list[AuditFinding]

    @property
    def has_secret_findings(self) -> bool:
        return any(item.code == "POSSIBLE_SECRET" for item in self.findings)

    @property
    def has_errors(self) -> bool:
        return any(item.severity in {"HIGH", "ERROR"} for item in self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "files_scanned": self.files_scanned,
            "max_file_bytes": self.max_file_bytes,
            "findings": [item.to_dict() for item in self.findings],
            "has_secret_findings": self.has_secret_findings,
            "has_errors": self.has_errors,
        }


def _secret_finding(path: Path) -> str | None:
    tail = b""
    with path.open("rb") as source:
        first_block = source.read(_SCAN_BLOCK_BYTES)
        if b"\x00" in first_block:
            return None

        block = first_block
        while block:
            data = tail + block
            if _PRIVATE_KEY_MARKER.search(data):
                return "Private-key marker found; content is not included in this report."
            if _AWS_ACCESS_KEY.search(data):
                return "AWS access-key pattern found; value is redacted."
            if _GITHUB_TOKEN.search(data):
                return "GitHub token pattern found; value is redacted."
            for match in _SECRET_ASSIGNMENT.finditer(data):
                value = match.group(1).decode("ascii", errors="ignore").casefold()
                if value not in _PLACEHOLDER_VALUES and not value.startswith("your_"):
                    return "Credential-like assignment found; value is redacted."
            tail = data[-_SCAN_OVERLAP_BYTES:]
            block = source.read(_SCAN_BLOCK_BYTES)
    return None


def _is_expected_entry(relative_path: str, entry_point: str | None) -> bool:
    normalized_entry = _normalize_rel_path(entry_point) if entry_point else None
    if normalized_entry and relative_path == normalized_entry:
        return True
    path = Path(relative_path)
    return (
        path.stem.lower() in DEFAULT_ENTRY_BASES
        and path.suffix.lower() in DEFAULT_ENTRY_EXTS
    )


def audit_project(
    directory: str | Path,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    exclude_patterns: list[str] | None = None,
    entry_point: str | None = None,
) -> AuditReport:
    root = Path(directory).resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Project directory not found: {root}")
    if max_file_bytes < 1:
        raise ValueError("The maximum file size must be a positive number of bytes")

    excludes = exclude_patterns or []
    findings: list[AuditFinding] = []
    files_scanned = 0

    def raise_walk_error(error: OSError) -> None:
        raise error

    for current, dirs, filenames in os.walk(
        root,
        topdown=True,
        onerror=raise_walk_error,
        followlinks=False,
    ):
        current_path = Path(current)
        dirs_to_visit: list[str] = []
        for directory_name in sorted(dirs):
            if directory_name in DEFAULT_IGNORE_DIRS or directory_name.endswith(".egg-info"):
                continue
            child_path = current_path / directory_name
            relative = child_path.relative_to(root).as_posix()
            if _is_excluded(relative, excludes):
                continue
            if child_path.is_symlink():
                findings.append(
                    AuditFinding(
                        code="SYMLINK",
                        severity="WARNING",
                        path=relative,
                        message="Symbolic-link directory is not traversed; review before packaging.",
                    )
                )
                continue
            dirs_to_visit.append(directory_name)
        dirs[:] = dirs_to_visit

        for filename in sorted(filenames):
            path = current_path / filename
            suffix = path.suffix.lower()
            if suffix in DEFAULT_IGNORE_EXTS or suffix == ".pcat":
                continue
            relative = path.relative_to(root).as_posix()
            if _is_excluded(relative, excludes):
                continue
            if path.is_symlink():
                findings.append(
                    AuditFinding(
                        code="SYMLINK",
                        severity="WARNING",
                        path=relative,
                        message="Symbolic-link file may reference content outside the project.",
                    )
                )
                continue
            if not path.is_file():
                continue

            try:
                size = path.stat().st_size
                files_scanned += 1
                if size > max_file_bytes:
                    findings.append(
                        AuditFinding(
                            code="LARGE_FILE",
                            severity="WARNING",
                            path=relative,
                            message=f"File is {size} bytes, above the {max_file_bytes}-byte limit.",
                        )
                    )

                is_executable = suffix in _EXECUTABLE_SUFFIXES or (
                    os.name != "nt" and os.access(path, os.X_OK)
                )
                if is_executable and not _is_expected_entry(relative, entry_point):
                    findings.append(
                        AuditFinding(
                            code="EXECUTABLE_REVIEW",
                            severity="INFO",
                            path=relative,
                            message="Executable candidate is not a conventional or declared entry point.",
                        )
                    )

                secret_message = _secret_finding(path)
                if secret_message:
                    findings.append(
                        AuditFinding(
                            code="POSSIBLE_SECRET",
                            severity="HIGH",
                            path=relative,
                            message=secret_message,
                        )
                    )
            except OSError as exc:
                findings.append(
                    AuditFinding(
                        code="UNREADABLE",
                        severity="ERROR",
                        path=relative,
                        message=f"Could not inspect file: {exc}",
                    )
                )

    findings.sort(key=lambda item: (item.path.casefold(), item.code))
    return AuditReport(
        root=root,
        files_scanned=files_scanned,
        max_file_bytes=max_file_bytes,
        findings=findings,
    )
