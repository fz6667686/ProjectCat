from __future__ import annotations

import os
import re
from pathlib import Path

from pcat.config import load_config


def _sanitize_package_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip().lower()).strip("_")
    if not cleaned:
        cleaned = "pcat_project"
    if cleaned[0].isdigit():
        cleaned = f"pkg_{cleaned}"
    return cleaned


def _render_placeholders(text: str, project_name: str, pkg_name: str) -> str:
    return text.replace("{{name}}", project_name).replace("{{pkg_name}}", pkg_name)


def list_templates() -> list[tuple[str, str, str]]:
    cfg = load_config()
    items: list[tuple[str, str, str]] = [
        ("py-cli", "builtin", "Python CLI project with pyproject.toml, package layout, and CLI entrypoint"),
        ("script", "builtin", "Standalone Python script with main() and argument/input ready structure"),
        ("mod", "builtin", "Modular package structure (__init__.py, core.py, README.md)"),
        ("box", "builtin", "Isolated runner project template with main.py, requirements.txt, and pcatbox.json"),
        ("serv", "builtin", "Mini-server project template with pcatserv.json, server.py, and README.md"),
    ]
    for tpl_name, tpl_path in sorted(cfg.custom_templates.items()):
        items.append((tpl_name, "custom", tpl_path))
    return items


def create_from_template(
    project_name: str,
    template_name: str | None = None,
    output_dir: str | Path | None = None,
    force: bool = False,
) -> Path:
    cfg = load_config()
    tpl = (template_name or cfg.default_template or "py-cli").strip().lower()

    clean_name = project_name.strip()
    if not clean_name:
        raise ValueError("Project name cannot be empty")

    pkg_name = _sanitize_package_name(clean_name)
    base_root = Path(output_dir).resolve() if output_dir is not None else Path.cwd().resolve()

    if tpl in cfg.custom_templates:
        src_tpl_dir = Path(cfg.custom_templates[tpl]).resolve()
        if not src_tpl_dir.is_dir():
            raise FileNotFoundError(f"Custom template '{tpl}' directory missing: {src_tpl_dir}")

        target_dir = base_root / _render_placeholders(clean_name, clean_name, pkg_name)
        if target_dir.exists() and any(target_dir.iterdir()) and not force:
            raise FileExistsError(f"Target directory is not empty: {target_dir} (use --force)")
        target_dir.mkdir(parents=True, exist_ok=True)

        for root, dirs, files in os.walk(src_tpl_dir):
            rel_root = Path(root).relative_to(src_tpl_dir)
            rendered_rel_root = Path(
                *(_render_placeholders(part, clean_name, pkg_name) for part in rel_root.parts)
            )
            dest_subdir = target_dir / rendered_rel_root
            dest_subdir.mkdir(parents=True, exist_ok=True)

            for fname in files:
                src_file = Path(root) / fname
                rendered_fname = _render_placeholders(fname, clean_name, pkg_name)
                dest_file = dest_subdir / rendered_fname
                raw_bytes = src_file.read_bytes()
                try:
                    decoded = raw_bytes.decode("utf-8")
                    rendered_text = _render_placeholders(decoded, clean_name, pkg_name)
                    dest_file.write_text(rendered_text, encoding="utf-8", newline="\n")
                except UnicodeDecodeError:
                    dest_file.write_bytes(raw_bytes)
        return target_dir

    builtin_names = {"py-cli", "script", "mod", "box", "serv"}
    if tpl not in builtin_names:
        known = sorted(builtin_names | set(cfg.custom_templates.keys()))
        raise ValueError(f"Unknown template '{tpl}'. Available: {', '.join(known)}")

    if tpl == "script":
        target_file = base_root / f"{pkg_name}.py"
        if target_file.exists() and not force:
            raise FileExistsError(f"Target file already exists: {target_file} (use --force)")
        target_file.parent.mkdir(parents=True, exist_ok=True)
        content = (
            "from __future__ import annotations\n\n"
            "import sys\n\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    args = sys.argv[1:] if argv is None else argv\n"
            f'    print("{clean_name} started")\n'
            '    if "--interactive" in args:\n'
            '        val = input("Enter value: ").strip()\n'
            '        print(f"Received: {val}")\n'
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n"
        )
        target_file.write_text(content, encoding="utf-8", newline="\n")
        return target_file

    target_dir = base_root / clean_name
    if target_dir.exists() and any(target_dir.iterdir()) and not force:
        raise FileExistsError(f"Target directory is not empty: {target_dir} (use --force)")
    target_dir.mkdir(parents=True, exist_ok=True)

    if tpl == "py-cli":
        (target_dir / "src" / pkg_name).mkdir(parents=True, exist_ok=True)
        (target_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["setuptools>=61.0"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            f'name = "{pkg_name}"\n'
            'version = "0.1.0"\n'
            'description = "CLI project generated by pcat new"\n'
            'requires-python = ">=3.10"\n'
            "dependencies = []\n\n"
            "[project.scripts]\n"
            f'{pkg_name} = "{pkg_name}.cli:main"\n\n'
            "[tool.setuptools.packages.find]\n"
            'where = ["src"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "src" / pkg_name / "__init__.py").write_text(
            f'__version__ = "0.1.0"\n',
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "src" / pkg_name / "cli.py").write_text(
            "from __future__ import annotations\n\n"
            "import argparse\n"
            "import sys\n\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    parser = argparse.ArgumentParser("
            f'prog="{pkg_name}", description="{clean_name} CLI"'
            ")\n"
            '    parser.add_argument("--name", default="world", help="Target name")\n'
            "    ns = parser.parse_args(sys.argv[1:] if argv is None else argv)\n"
            '    print(f"Hello, {ns.name}!")\n'
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    if tpl == "mod":
        mod_dir = target_dir / pkg_name
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "__init__.py").write_text(
            f'from .core import run_module\n\n__all__ = ["run_module"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (mod_dir / "core.py").write_text(
            "from __future__ import annotations\n\n\n"
            'def run_module(payload: str = "") -> str:\n'
            f'    return f"[{pkg_name}] processed: {{payload}}"\n',
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\nModule package `{pkg_name}` created with `pcat new mod`.\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    if tpl == "serv":
        (target_dir / "pcatserv.json").write_text(
            "{\n"
            f'  "name": "{clean_name}",\n'
            '  "entry": "server.py"\n'
            "}\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "server.py").write_text(
            "from __future__ import annotations\n\n"
            "import os\n"
            "import time\n\n\n"
            "def main() -> int:\n"
            f'    srv_id = os.environ.get("PCAT_SERV_ID", "local")\n'
            f'    print(f"{clean_name} worker online (serv_id={{srv_id}})", flush=True)\n'
            "    while True:\n"
            "        time.sleep(30)\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\n"
            "Start server: `pcat serv start .`\n"
            "Connect from another terminal: `pcat serv connect <id_or_name>`\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    # tpl == "box"
    (target_dir / "pcatbox.json").write_text(
        "{\n"
        f'  "name": "{clean_name}",\n'
        '  "runtime": "python",\n'
        '  "entry": "main.py",\n'
        '  "env": {\n'
        '    "PCAT_BOX": "1"\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (target_dir / "requirements.txt").write_text("", encoding="utf-8", newline="\n")
    (target_dir / "main.py").write_text(
        "from __future__ import annotations\n\n"
        "import os\n\n\n"
        "def main() -> int:\n"
        '    box_flag = os.environ.get("PCAT_BOX", "0")\n'
        f'    print(f"Running {clean_name} (PCAT_BOX={{box_flag}})")\n'
        "    return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n",
        encoding="utf-8",
        newline="\n",
    )
    return target_dir


def create_many_from_template(
    names: list[str],
    template_name: str | None = None,
    output_dir: str | Path | None = None,
    force: bool = False,
) -> list[Path]:
    created: list[Path] = []
    for proj_name in names:
        path = create_from_template(
            project_name=proj_name,
            template_name=template_name,
            output_dir=output_dir,
            force=force,
        )
        created.append(path)
    return created