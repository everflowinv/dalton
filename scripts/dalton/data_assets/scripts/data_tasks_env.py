"""Shared ``data_tasks.env`` discovery and parsing for container data-task scripts.

Task containers do not mount the backend ``src/`` tree, so scripts in this
directory import this stdlib-only sibling module instead of duplicating the
config lookup and ``KEY=VALUE`` parser. Parsing rules match
``src.dalton.data_jobs.task_config.parse_data_tasks_env_file``.
"""

from __future__ import annotations

import os
from pathlib import Path


def resolve_workspace() -> Path:
    for var in (
        "DALTON_DATA_TASK_WORKSPACE",
        "DALTON_WORKSPACE",
        "OPENCLAW_WORKSPACE",
        "WORKDIR",
    ):
        env_ws = (os.environ.get(var) or "").strip()
        if env_ws:
            return Path(env_ws)
    return Path.cwd()


def resolve_data_tasks_config_path(workspace: Path | str | None = None) -> Path:
    cfg_override = (os.environ.get("DALTON_DATA_TASKS_CONFIG") or "").strip()
    if cfg_override:
        return Path(cfg_override)
    base = Path(workspace) if workspace is not None else resolve_workspace()
    return base / "config" / "data_tasks.env"


def parse_data_tasks_env_file(config_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE entries from a ``data_tasks.env`` file without touching ``os.environ``."""
    if not config_path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def get_data_task_config_value(*keys: str, workspace: Path | str | None = None) -> str:
    """Resolve the first non-empty key from ``os.environ``, falling back to ``data_tasks.env``."""
    for key in keys:
        env_val = (os.environ.get(key) or "").strip()
        if env_val:
            return env_val
    cfg = parse_data_tasks_env_file(resolve_data_tasks_config_path(workspace=workspace))
    for key in keys:
        val = cfg.get(key, "").strip()
        if val:
            return val
    return ""
