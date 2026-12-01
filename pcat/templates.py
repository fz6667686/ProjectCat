from __future__ import annotations

import json
import os
import re
from pathlib import Path

from pcat.config import load_config

BUILTIN_TEMPLATES = {
    "py-cli": "Python CLI project with pyproject.toml, package layout, and CLI entrypoint",
    "script": "Standalone Python script with main() and argument/input ready structure",
    "mod": "Modular package structure (__init__.py, core.py, README.md)",
    "box": "Isolated runner project template with main.py, requirements.txt, and pcatbox.json",
    "serv": "Mini-server project template with pcatserv.json, server.py, and README.md",
    "fastapi": "FastAPI application with a health endpoint and Uvicorn runner",
    "py-lib": "Python library with a src layout, pytest tests, and pyproject.toml",
    "async-worker": "Minimal asyncio worker with a queue and graceful shutdown",
    "data": "CSV data-processing project with sample data and a runnable processor",
}
BUILTIN_TEMPLATE_NAMES = frozenset(BUILTIN_TEMPLATES)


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
        (name, "builtin", description)
        for name, description in BUILTIN_TEMPLATES.items()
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

    if tpl not in BUILTIN_TEMPLATE_NAMES:
        known = sorted(BUILTIN_TEMPLATE_NAMES | set(cfg.custom_templates.keys()))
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

    if tpl == "fastapi":
        (target_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["setuptools>=61.0"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            f'name = "{pkg_name}"\n'
            'version = "0.1.0"\n'
            'description = "FastAPI application generated by pcat new"\n'
            'requires-python = ">=3.10"\n'
            'dependencies = ["fastapi", "uvicorn[standard]"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "requirements.txt").write_text(
            "fastapi\nuvicorn[standard]\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "main.py").write_text(
            "from __future__ import annotations\n\n"
            "import uvicorn\n"
            "from fastapi import FastAPI\n\n"
            f"app = FastAPI(title={json.dumps(clean_name)})\n\n\n"
            '@app.get("/health")\n'
            "async def health() -> dict[str, str]:\n"
            '    return {"status": "ok"}\n\n\n'
            "def main() -> int:\n"
            '    uvicorn.run(app, host="127.0.0.1", port=8000)\n'
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\n"
            "FastAPI application generated by `pcat new fastapi`.\n\n"
            "Install dependencies with `python -m pip install -r requirements.txt`, "
            "then run `python main.py` or `uvicorn main:app --reload`.\n\n"
            "Health check: `GET /health`.\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    if tpl == "py-lib":
        package_dir = target_dir / "src" / pkg_name
        package_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "tests").mkdir(parents=True, exist_ok=True)
        (target_dir / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["setuptools>=61.0"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            f'name = "{pkg_name}"\n'
            'version = "0.1.0"\n'
            'description = "Python library generated by pcat new"\n'
            'requires-python = ">=3.10"\n'
            "dependencies = []\n\n"
            "[project.optional-dependencies]\n"
            'test = ["pytest"]\n\n'
            "[tool.setuptools.packages.find]\n"
            'where = ["src"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (package_dir / "__init__.py").write_text(
            "from .core import greet\n\n__all__ = [\"greet\"]\n",
            encoding="utf-8",
            newline="\n",
        )
        (package_dir / "core.py").write_text(
            "def greet(name: str = \"world\") -> str:\n"
            "    return f\"Hello, {name}!\"\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "tests" / "test_core.py").write_text(
            f"from {pkg_name} import greet\n\n\n"
            "def test_greet_uses_name() -> None:\n"
            '    assert greet("ProjectCats") == "Hello, ProjectCats!"\n',
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\n"
            "Python library generated by `pcat new py-lib`.\n\n"
            "Install the package and test dependencies with "
            "`python -m pip install -e \".[test]\"`, then run `pytest`.\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    if tpl == "async-worker":
        (target_dir / "main.py").write_text(
            "from __future__ import annotations\n\n"
            "import asyncio\n\n"
            "async def worker(queue: asyncio.Queue[str | None]) -> None:\n"
            "    while True:\n"
            "        item = await queue.get()\n"
            "        try:\n"
            "            if item is None:\n"
            "                return\n"
            "            print(f\"Processed: {item}\", flush=True)\n"
            "            await asyncio.sleep(0)\n"
            "        finally:\n"
            "            queue.task_done()\n\n\n"
            "async def main() -> int:\n"
            "    queue: asyncio.Queue[str | None] = asyncio.Queue()\n"
            "    task = asyncio.create_task(worker(queue))\n"
            '    for item in ("first", "second", "third"):\n'
            "        await queue.put(item)\n"
            "    await queue.put(None)\n"
            "    await queue.join()\n"
            "    await task\n"
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(asyncio.run(main()))\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\n"
            "Minimal asyncio worker generated by `pcat new async-worker`.\n\n"
            "Run it with `python main.py`. The example drains its queue and shuts "
            "down cleanly; replace the sample items with your own work source.\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

    if tpl == "data":
        (target_dir / "data").mkdir(parents=True, exist_ok=True)
        (target_dir / "data" / "input.csv").write_text(
            "id,value\n1,10\n2,20\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "process.py").write_text(
            "from __future__ import annotations\n\n"
            "import argparse\n"
            "import csv\n"
            "from pathlib import Path\n\n\n"
            "def main(argv: list[str] | None = None) -> int:\n"
            "    parser = argparse.ArgumentParser(description=\"Process a CSV file\")\n"
            '    parser.add_argument("--input", default="data/input.csv")\n'
            '    parser.add_argument("--output", default="data/output.csv")\n'
            "    args = parser.parse_args(argv)\n"
            "    input_path = Path(args.input)\n"
            "    output_path = Path(args.output)\n"
            "    output_path.parent.mkdir(parents=True, exist_ok=True)\n"
            "    with input_path.open(newline=\"\", encoding=\"utf-8\") as source:\n"
            "        rows = list(csv.DictReader(source))\n"
            "    with output_path.open(\"w\", newline=\"\", encoding=\"utf-8\") as target:\n"
            "        writer = csv.DictWriter(target, fieldnames=rows[0].keys() if rows else [])\n"
            "        if rows:\n"
            "            writer.writeheader()\n"
            "            writer.writerows(rows)\n"
            "    print(f\"Processed {len(rows)} row(s) into {output_path}\")\n"
            "    return 0\n\n\n"
            'if __name__ == "__main__":\n'
            "    raise SystemExit(main())\n",
            encoding="utf-8",
            newline="\n",
        )
        (target_dir / "README.md").write_text(
            f"# {clean_name}\n\n"
            "CSV data-processing project generated by `pcat new data`.\n\n"
            "Run `python process.py` to copy the sample CSV to `data/output.csv`. "
            "To package the data as a non-executable archive, use "
            "`pcat pack . --profile data`. To run the processor from an archive, "
            "pack it with `pcat pack . --entry process.py`.\n",
            encoding="utf-8",
            newline="\n",
        )
        return target_dir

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