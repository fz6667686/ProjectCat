from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".pcat" / "config.json"


@dataclass
class PcatConfig:
    default_key: str = "projectcats-default"
    chunk_kb: int = 64
    layout_mode: str = "grid"  # "grid" or "tabs"
    default_template: str = "py-cli"
    custom_templates: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> PcatConfig:
    cfg = PcatConfig()
    if not config_path.is_file():
        save_config(cfg, config_path)
        return cfg
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if isinstance(data.get("default_key"), str):
                cfg.default_key = data["default_key"]
            if isinstance(data.get("chunk_kb"), int):
                cfg.chunk_kb = data["chunk_kb"]
            if data.get("layout_mode") in ("grid", "tabs"):
                cfg.layout_mode = data["layout_mode"]
            if isinstance(data.get("default_template"), str) and data["default_template"].strip():
                cfg.default_template = data["default_template"].strip()
            if isinstance(data.get("custom_templates"), dict):
                cfg.custom_templates = {
                    str(k).strip().lower(): str(v)
                    for k, v in data["custom_templates"].items()
                    if str(k).strip() and isinstance(v, str)
                }
    except Exception:
        save_config(cfg, config_path)
    return cfg


def save_config(cfg: PcatConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return config_path


def set_config_value(key: str, raw_value: str, config_path: Path = DEFAULT_CONFIG_PATH) -> PcatConfig:
    cfg = load_config(config_path)
    norm_key = key.strip().lower()
    if norm_key in ("default_key", "key"):
        cfg.default_key = raw_value
    elif norm_key in ("chunk_kb", "chunk"):
        cfg.chunk_kb = int(raw_value)
    elif norm_key in ("layout_mode", "mode", "layout"):
        val = raw_value.strip().lower()
        if val not in ("grid", "tabs"):
            raise ValueError("layout_mode must be 'grid' or 'tabs'")
        cfg.layout_mode = val
    elif norm_key in ("default_template", "template", "tpl"):
        val = raw_value.strip().lower()
        if not val:
            raise ValueError("default_template cannot be empty")
        cfg.default_template = val
    else:
        raise ValueError(
            "Unknown config key "
            f"'{key}'. Allowed: default_key, chunk_kb, layout_mode, default_template"
        )
    save_config(cfg, config_path)
    return cfg


def add_custom_template(
    name: str,
    template_dir: str | Path,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> PcatConfig:
    tpl_name = name.strip().lower()
    if not tpl_name:
        raise ValueError("Template name cannot be empty")
    src_dir = Path(template_dir).resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Template directory not found: {src_dir}")

    cfg = load_config(config_path)
    cfg.custom_templates[tpl_name] = str(src_dir)
    save_config(cfg, config_path)
    return cfg


def remove_custom_template(
    name: str,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> PcatConfig:
    tpl_name = name.strip().lower()
    cfg = load_config(config_path)
    if tpl_name not in cfg.custom_templates:
        raise KeyError(f"Custom template '{name}' not found in config")
    del cfg.custom_templates[tpl_name]
    save_config(cfg, config_path)
    return cfg


def reset_config(config_path: Path = DEFAULT_CONFIG_PATH) -> PcatConfig:
    cfg = PcatConfig()
    save_config(cfg, config_path)
    return cfg