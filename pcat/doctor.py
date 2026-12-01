from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path

from pcat import __version__
from pcat.config import DEFAULT_CONFIG_PATH, PcatConfig
from pcat.modules import inspect_archive
from pcat.templates import BUILTIN_TEMPLATE_NAMES


@dataclass
class DoctorCheck:
    status: str
    name: str
    message: str


@dataclass
class DoctorReport:
    checks: list[DoctorCheck]

    @property
    def ok(self) -> bool:
        return all(check.status != "ERROR" for check in self.checks)


def _check_config(config_path: Path) -> DoctorCheck:
    if not config_path.exists():
        return DoctorCheck("INFO", "Configuration", f"Not found; defaults will be used ({config_path})")

    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return DoctorCheck(
            "ERROR",
            "Configuration",
            f"Cannot read {config_path}: {exc}. Fix the JSON syntax or file permissions.",
        )

    if not isinstance(data, dict):
        return DoctorCheck(
            "ERROR",
            "Configuration",
            "The config file must contain a JSON object. Replace its contents with a valid configuration object.",
        )

    problems: list[str] = []
    custom_templates = data.get("custom_templates", {})
    if not isinstance(custom_templates, dict):
        problems.append("'custom_templates' must be an object")
        custom_templates = {}
    custom_template_names = {str(name).strip().lower() for name in custom_templates}

    if "default_key" in data and not isinstance(data["default_key"], str):
        problems.append("'default_key' must be a string")
    if "chunk_kb" in data and (
        not isinstance(data["chunk_kb"], int) or isinstance(data["chunk_kb"], bool)
    ):
        problems.append("'chunk_kb' must be an integer")
    if "layout_mode" in data and data["layout_mode"] not in ("grid", "tabs"):
        problems.append("'layout_mode' must be 'grid' or 'tabs'")
    if "default_template" in data:
        template = data["default_template"]
        if not isinstance(template, str) or not template.strip():
            problems.append("'default_template' must be a non-empty string")
        elif (
            template.strip().lower() not in BUILTIN_TEMPLATE_NAMES
            and template.strip().lower() not in custom_template_names
        ):
            problems.append(
                f"Default template '{template}' is not registered; choose a built-in template "
                "or register it with 'pcat config template add'"
            )

    for name, template_path in custom_templates.items():
        if not isinstance(template_path, str) or not Path(template_path).is_dir():
            problems.append(
                f"Custom template '{name}' directory is missing: {template_path}; "
                "restore the directory or remove the registration"
            )

    if problems:
        return DoctorCheck("ERROR", "Configuration", "; ".join(problems))
    return DoctorCheck("OK", "Configuration", f"Valid ({config_path})")


def _configured_key(config_path: Path) -> str:
    default_key = PcatConfig().default_key
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return default_key
    if isinstance(data, dict) and isinstance(data.get("default_key"), str):
        return data["default_key"]
    return default_key


def run_doctor(
    archive: str | Path | None = None,
    key: str | None = None,
    config_path: Path | None = None,
) -> DoctorReport:
    checks: list[DoctorCheck] = []
    python_version = sys.version_info
    if python_version >= (3, 10):
        checks.append(
            DoctorCheck(
                "OK",
                "Python",
                f"{python_version.major}.{python_version.minor}.{python_version.micro}",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                "ERROR",
                "Python",
                f"{python_version.major}.{python_version.minor} detected; Python 3.10 or later is required. "
                "Install a supported Python version and reinstall projectcats-cli.",
            )
        )

    try:
        installed_version = package_version("projectcats-cli")
    except PackageNotFoundError:
        checks.append(
            DoctorCheck("INFO", "Package", f"Distribution metadata not found; imported pcat {__version__}")
        )
    else:
        status = "OK" if installed_version == __version__ else "WARN"
        version_message = (
            f"projectcats-cli {installed_version} (imported pcat {__version__})"
            if status == "OK"
            else f"projectcats-cli {installed_version} does not match imported pcat {__version__}; "
            "reinstall with 'python -m pip install --upgrade projectcats-cli'"
        )
        checks.append(
            DoctorCheck(
                status,
                "Package",
                version_message,
            )
        )

    executable = Path(sys.argv[0])
    executable_candidates = [executable]
    if sys.platform == "win32" and executable.suffix.lower() != ".exe":
        executable_candidates.append(executable.with_suffix(".exe"))
    found_executable = next((path for path in executable_candidates if path.is_file()), None)
    if found_executable is not None:
        checks.append(DoctorCheck("OK", "CLI", str(found_executable.resolve())))
    else:
        checks.append(
            DoctorCheck(
                "WARN",
                "CLI",
                f"Entry point was not found: {sys.argv[0]}; reinstall the package or add "
                "Python's scripts directory to PATH",
            )
        )

    effective_config_path = config_path or DEFAULT_CONFIG_PATH
    checks.append(_check_config(effective_config_path))

    runtimes = (
        ("Node.js", ("node",)),
        ("Java", ("java",)),
        ("Ruby", ("ruby",)),
        ("Perl", ("perl",)),
        ("PHP", ("php",)),
        (".NET", ("dotnet",)),
        ("Shell", ("bash", "sh")),
        ("PowerShell", ("pwsh", "powershell")),
        ("Wine", ("wine",)),
    )
    for name, candidates in runtimes:
        runtime_path = None
        for candidate in candidates:
            runtime_path = shutil.which(candidate)
            if runtime_path:
                break
        if runtime_path:
            checks.append(DoctorCheck("OK", name, runtime_path))
        elif name == "Wine" and sys.platform == "win32":
            checks.append(DoctorCheck("INFO", name, "Not needed on Windows"))
        else:
            checks.append(
                DoctorCheck("INFO", name, "Not installed (optional; install it if a project needs it)")
            )

    if archive is not None:
        try:
            archive_key = key if key is not None else _configured_key(effective_config_path)
            inspection = inspect_archive(archive, key=archive_key)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checks.append(
                DoctorCheck(
                    "ERROR",
                    "Archive",
                    f"{exc}. Check the archive key and make sure all archive modules are present.",
                )
            )
        else:
            if inspection.ok:
                checks.append(
                    DoctorCheck(
                        "OK",
                        "Archive",
                        f"{inspection.index_path}: {len(inspection.files)} file(s), "
                        f"{len(inspection.chunks)} chunk(s), integrity verified",
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        "ERROR",
                        "Archive",
                        f"{inspection.index_path}: {'; '.join(inspection.issues)}. "
                        "Restore missing or corrupted modules, then run 'pcat verify' again.",
                    )
                )

    return DoctorReport(checks)
