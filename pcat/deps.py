from __future__ import annotations

import ast
import hashlib
import importlib.metadata as importlib_metadata
import importlib.util as importlib_util
import json
import os
import platform
import subprocess
import sys
import sysconfig
import tempfile
import tokenize
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from pcat.packer import _collect_files

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

DEPENDENCY_LIBRARY_FORMAT = "pcatlib-deps-v1"
MAX_LIBRARY_MANIFEST_BYTES = 2 * 1024 * 1024


def _dependency_source(
    project_dir: Path,
    requirements_file: str | Path | None,
) -> tuple[str, Path | list[str]]:
    if requirements_file is not None:
        path = Path(requirements_file).expanduser()
        if not path.is_absolute():
            path = project_dir / path
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Requirements file not found: {path}")
        return "file", path

    requirements_path = project_dir / "requirements.txt"
    if requirements_path.is_file():
        try:
            requirements_text = requirements_path.read_text(encoding="utf-8")
            if any(
                line.strip() and not line.lstrip().startswith("#")
                for line in requirements_text.splitlines()
            ):
                return "file", requirements_path
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read requirements file {requirements_path}: {exc}") from exc

    pyproject_path = project_dir / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            document = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(
                f"Cannot read project dependencies from {pyproject_path}: {exc}"
            ) from exc

        project = document.get("project")
        dependencies = project.get("dependencies") if isinstance(project, dict) else None
        if dependencies is not None:
            if not isinstance(dependencies, list) or not all(
                isinstance(item, str) and item.strip() for item in dependencies
            ):
                raise ValueError(
                    f"Invalid [project].dependencies in {pyproject_path}"
                )
            if dependencies:
                return "specs", dependencies
    return "auto", []


def scan_python_dependencies(
    project_path: str | Path,
    exclude_patterns: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    project_dir = Path(project_path).expanduser().resolve()
    files = [
        (relative_path, path)
        for relative_path, path in _collect_files(project_dir, exclude_patterns)
        if path.suffix.lower() == ".py"
    ]
    local_modules: set[str] = set()
    for relative_path, _ in files:
        parts = PurePosixPath(relative_path).parts
        if not parts:
            continue
        if len(parts) == 1:
            local_modules.add(Path(parts[0]).stem.lower())
        elif parts[0].lower() == "src":
            local_modules.add(Path(parts[1]).stem.lower())
        else:
            local_modules.add(parts[0].lower())

    imports: set[str] = set()
    parse_warnings: list[str] = []
    for relative_path, path in files:
        try:
            with tokenize.open(path) as source_file:
                source = source_file.read()
        except (OSError, UnicodeError, SyntaxError) as exc:
            parse_warnings.append(f"Could not read {relative_path}: {exc}")
            continue
        try:
            tree = ast.parse(source, filename=relative_path)
        except SyntaxError as exc:
            parse_warnings.append(
                f"Could not parse {relative_path}:{exc.lineno or 0}: {exc.msg}"
            )
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.add(node.module)
            elif isinstance(node, ast.Call):
                is_dynamic_import = (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "__import__"
                ) or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "importlib"
                )
                if (
                    is_dynamic_import
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    imports.add(node.args[0].value)

    standard_library = {name.lower() for name in sys.stdlib_module_names}
    standard_library.update(name.lower() for name in sys.builtin_module_names)
    package_map = importlib_metadata.packages_distributions()
    requirements: dict[str, str] = {}
    missing_imports: set[str] = set()
    unmapped_imports: set[str] = set()
    for module_name in sorted(imports):
        root_name = module_name.split(".", 1)[0]
        normalized_root = root_name.lower()
        if normalized_root in standard_library or normalized_root in local_modules:
            continue
        try:
            module_spec = importlib_util.find_spec(root_name)
        except (ImportError, ValueError, ModuleNotFoundError):
            module_spec = None
        if module_spec is None:
            missing_imports.add(root_name)
            continue

        distribution_names = package_map.get(root_name)
        if distribution_names is None:
            distribution_names = package_map.get(normalized_root, [])
        if not distribution_names:
            unmapped_imports.add(root_name)
            continue
        for distribution_name in distribution_names:
            try:
                distribution = importlib_metadata.distribution(distribution_name)
            except importlib_metadata.PackageNotFoundError:
                unmapped_imports.add(root_name)
                continue
            name = distribution.metadata.get("Name") or distribution_name
            requirements[_normalized_package_name(name)] = (
                f"{name}=={distribution.version}"
            )

    warnings = [
        f"Import '{name}' is not installed in the current Python environment."
        for name in sorted(missing_imports)
    ]
    warnings.extend(
        f"Import '{name}' is installed but could not be mapped to a package."
        for name in sorted(unmapped_imports)
    )
    warnings.extend(parse_warnings)
    return {
        "files_scanned": len(files),
        "imports": sorted(imports),
        "requirements": [requirements[key] for key in sorted(requirements)],
        "missing_imports": sorted(missing_imports),
        "unmapped_imports": sorted(unmapped_imports),
        "parse_warnings": parse_warnings,
        "warnings": warnings,
    }


def _wheel_metadata(wheel_path: Path) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(wheel_path) as wheel:
            metadata_files = [
                name
                for name in wheel.namelist()
                if name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_files) != 1:
                raise ValueError(f"Invalid wheel metadata in {wheel_path.name}")
            metadata_info = wheel.getinfo(metadata_files[0])
            if metadata_info.file_size > MAX_LIBRARY_MANIFEST_BYTES:
                raise ValueError(f"Wheel metadata is too large: {wheel_path.name}")
            metadata = BytesParser(policy=policy.default).parsebytes(
                wheel.read(metadata_files[0])
            )
    except (OSError, zipfile.BadZipFile, KeyError) as exc:
        raise ValueError(f"Cannot read wheel metadata from {wheel_path}: {exc}") from exc

    name = metadata.get("Name")
    version = metadata.get("Version")
    if not name or not version:
        raise ValueError(f"Wheel has no package name or version: {wheel_path.name}")
    return name, version


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while True:
            block = source.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _normalized_package_name(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def bundle_dependencies(
    project_path: str | Path,
    output_path: str | Path,
    requirements_file: str | Path | None = None,
    force: bool = False,
    on_scan: Callable[[dict[str, Any]], None] | None = None,
    exclude_patterns: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    project_dir = Path(project_path).expanduser().resolve()
    if not project_dir.is_dir():
        raise ValueError(f"Dependency source must be a project directory: {project_dir}")
    target = Path(output_path).expanduser().resolve()
    if target.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite dependency library: {target}")

    source_kind, source = _dependency_source(project_dir, requirements_file)
    scan_report: dict[str, Any] | None = None
    if source_kind == "auto":
        scan_report = scan_python_dependencies(project_dir, exclude_patterns)
        if on_scan is not None:
            on_scan(scan_report)
        source = scan_report["requirements"]
        if not source:
            details = ""
            if scan_report["missing_imports"]:
                details = (
                    " Missing imports: "
                    + ", ".join(scan_report["missing_imports"])
                    + "."
                )
            elif scan_report["unmapped_imports"]:
                details = (
                    " Unmapped imports: "
                    + ", ".join(scan_report["unmapped_imports"])
                    + "."
                )
            raise ValueError(
                "No installed third-party dependencies were found in Python imports."
                + details
            )
        source_kind = "specs"

    source_paths = {
        (project_dir / "requirements.txt").resolve(),
        (project_dir / "pyproject.toml").resolve(),
    }
    if source_kind == "file":
        source_paths.add(Path(source).resolve())
    if target in source_paths:
        raise ValueError("Output dependency library must not overwrite its source manifest")
    target.parent.mkdir(parents=True, exist_ok=True)

    temporary_archive: Path | None = None
    try:
        with tempfile.TemporaryDirectory(
            prefix=".pcat-deps-",
            dir=target.parent,
        ) as temporary_dir:
            work_dir = Path(temporary_dir)
            wheel_dir = work_dir / "wheels"
            wheel_dir.mkdir()
            if source_kind == "file":
                requirement_path = Path(source)
            else:
                requirement_path = work_dir / "requirements.in"
                requirement_path.write_text(
                    "\n".join(source) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )

            download = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "download",
                    "--disable-pip-version-check",
                    "--only-binary=:all:",
                    "--dest",
                    str(wheel_dir),
                    "--requirement",
                    str(requirement_path),
                ],
                cwd=project_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            if download.returncode != 0:
                details = (download.stderr or download.stdout).strip()
                raise RuntimeError(
                    "Could not download dependency wheels. "
                    "Only binary wheels are accepted; check platform support and "
                    f"the project requirements.\n{details}"
                )

            wheel_paths = sorted(wheel_dir.glob("*.whl"), key=lambda path: path.name.lower())
            if not wheel_paths:
                raise ValueError(
                    "No dependency wheels were resolved for this project. "
                    "Check that the detected packages provide wheels for this platform."
                )

            wheels: list[dict[str, Any]] = []
            lock_entries: dict[tuple[str, str], str] = {}
            for wheel_path in wheel_paths:
                if Path(wheel_path.name).name != wheel_path.name:
                    raise ValueError(f"Invalid wheel filename: {wheel_path.name}")
                name, version = _wheel_metadata(wheel_path)
                checksum, size = _sha256_file(wheel_path)
                wheels.append(
                    {
                        "file": f"wheels/{wheel_path.name}",
                        "name": name,
                        "version": version,
                        "size": size,
                        "sha256": checksum,
                    }
                )
                lock_entries[(_normalized_package_name(name), version)] = name

            wheels.sort(
                key=lambda item: (
                    _normalized_package_name(item["name"]),
                    item["version"],
                    item["file"],
                )
            )
            lock_text = "".join(
                f"{lock_entries[key]}=={key[1]}\n"
                for key in sorted(lock_entries)
            )
            manifest = {
                "format": DEPENDENCY_LIBRARY_FORMAT,
                "ecosystem": "python",
                "python_version": platform.python_version(),
                "implementation": platform.python_implementation(),
                "platform": sysconfig.get_platform(),
                "complete": scan_report is None or not scan_report["warnings"],
                "wheels": wheels,
            }
            if scan_report is not None:
                manifest["dependency_scan"] = scan_report
            manifest_bytes = (
                json.dumps(manifest, ensure_ascii=True, indent=2) + "\n"
            ).encode("ascii")
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{target.name}.",
                suffix=".tmp",
                dir=target.parent,
            )
            os.close(descriptor)
            temporary_archive = Path(temporary_name)
            with zipfile.ZipFile(
                temporary_archive,
                mode="w",
                compression=zipfile.ZIP_STORED,
                allowZip64=True,
            ) as library:
                library.writestr("manifest.json", manifest_bytes)
                library.writestr("requirements.lock", lock_text.encode("utf-8"))
                for wheel_path in wheel_paths:
                    library.write(
                        wheel_path,
                        f"wheels/{wheel_path.name}",
                        compress_type=zipfile.ZIP_STORED,
                    )

        if target.exists() and not force:
            raise FileExistsError(f"Refusing to overwrite dependency library: {target}")
        os.replace(temporary_archive, target)
        temporary_archive = None
    finally:
        if temporary_archive is not None:
            temporary_archive.unlink(missing_ok=True)

    return inspect_dependency_library(target)


def inspect_dependency_library(library_path: str | Path) -> dict[str, Any]:
    path = Path(library_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Dependency library not found: {path}")

    try:
        with zipfile.ZipFile(path, "r") as library:
            infos = library.infolist()
            names = [item.filename for item in infos]
            if len(names) != len(set(names)):
                raise ValueError(f"Duplicate entries in dependency library: {path}")
            for item in infos:
                item_path = PurePosixPath(item.filename)
                if (
                    item_path.is_absolute()
                    or ".." in item_path.parts
                    or any(part in {"", "."} for part in item.filename.split("/"))
                    or "\\" in item.filename
                    or item.flag_bits & 0x1
                ):
                    raise ValueError(f"Unsafe dependency library entry: {item.filename}")

            manifest_info = library.getinfo("manifest.json")
            if manifest_info.file_size > MAX_LIBRARY_MANIFEST_BYTES:
                raise ValueError(f"Dependency library manifest is too large: {path}")
            manifest = json.loads(library.read("manifest.json").decode("utf-8"))
            lock_info = library.getinfo("requirements.lock")
            if lock_info.file_size > MAX_LIBRARY_MANIFEST_BYTES:
                raise ValueError(f"Dependency lock is too large: {path}")
            lock_bytes = library.read("requirements.lock")
            if (
                not isinstance(manifest, dict)
                or manifest.get("format") != DEPENDENCY_LIBRARY_FORMAT
                or manifest.get("ecosystem") != "python"
            ):
                raise ValueError(f"Unsupported dependency library format: {path}")
            for field in ("python_version", "implementation", "platform"):
                if not isinstance(manifest.get(field), str) or not manifest[field]:
                    raise ValueError(
                        f"Invalid {field} in dependency library manifest: {path}"
                    )
            if "complete" in manifest and not isinstance(manifest["complete"], bool):
                raise ValueError(f"Invalid completeness status in dependency library: {path}")
            scan = manifest.get("dependency_scan")
            if scan is not None and (
                not isinstance(scan, dict)
                or not isinstance(scan.get("warnings"), list)
                or not all(isinstance(item, str) for item in scan["warnings"])
            ):
                raise ValueError(f"Invalid dependency scan report in library: {path}")
            wheels = manifest.get("wheels")
            if not isinstance(wheels, list) or not wheels:
                raise ValueError(f"Dependency library has no wheels: {path}")

            wheel_manifest_paths: set[str] = set()
            packages: dict[tuple[str, str], str] = {}
            total_bytes = 0
            for wheel in wheels:
                if not isinstance(wheel, dict):
                    raise ValueError(f"Invalid wheel record in dependency library: {path}")
                wheel_file = wheel.get("file")
                name = wheel.get("name")
                version = wheel.get("version")
                size = wheel.get("size")
                checksum = wheel.get("sha256")
                if (
                    not isinstance(wheel_file, str)
                    or not isinstance(name, str)
                    or not name.strip()
                    or not isinstance(version, str)
                    or not version.strip()
                    or not isinstance(size, int)
                    or isinstance(size, bool)
                    or size < 0
                    or not isinstance(checksum, str)
                    or len(checksum) != 64
                    or any(char not in "0123456789abcdef" for char in checksum)
                ):
                    raise ValueError(f"Malformed wheel record in dependency library: {path}")
                wheel_parts = wheel_file.split("/")
                if (
                    len(wheel_parts) != 2
                    or wheel_parts[0] != "wheels"
                    or wheel_parts[1] in {"", ".", ".."}
                    or "\\" in wheel_file
                    or not wheel_parts[1].endswith(".whl")
                    or wheel_file in wheel_manifest_paths
                ):
                    raise ValueError(f"Invalid wheel path in dependency library: {wheel_file}")
                wheel_manifest_paths.add(wheel_file)
                info = library.getinfo(wheel_file)
                digest = hashlib.sha256()
                actual_size = 0
                with library.open(info, "r") as source:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                        actual_size += len(block)
                if actual_size != size or digest.hexdigest() != checksum:
                    raise ValueError(f"Dependency wheel failed checksum: {wheel_file}")
                total_bytes += size
                packages[(_normalized_package_name(name), version)] = name

            expected_names = {
                "manifest.json",
                "requirements.lock",
                *wheel_manifest_paths,
            }
            if set(names) != expected_names:
                raise ValueError(f"Unexpected files in dependency library: {path}")
            expected_lock = "".join(
                f"{packages[key]}=={key[1]}\n"
                for key in sorted(packages)
            ).encode("utf-8")
            if lock_bytes != expected_lock:
                raise ValueError(f"Dependency lock does not match wheel list: {path}")
    except (OSError, UnicodeError, zipfile.BadZipFile, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read dependency library {path}: {exc}") from exc

    return {
        "path": path,
        "manifest": manifest,
        "packages": [
            {"name": name, "version": version}
            for (normalized_name, version), name in sorted(packages.items())
        ],
        "wheel_count": len(wheels),
        "wheel_bytes": total_bytes,
    }
