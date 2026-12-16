"""Parity tests between container data_tasks_env.py and backend task_config.py."""

from __future__ import annotations

import importlib.util
import os
import shlex
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from src.dalton.data_jobs.task_config import parse_data_tasks_env_file as backend_parse

REPO_ROOT = Path(__file__).resolve().parents[3]
HELPER_PATH = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "data_tasks_env.py"
SHELL_HELPER_PATH = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "data_tasks_env.sh"
SEED_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "seed_openclaw_data.sh"


def _load_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_test_data_tasks_env", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_data_tasks_env_file_matches_backend(tmp_path: Path) -> None:
    """Shared container helper parses sample data_tasks.env identically to backend task_config."""
    helper = _load_helper()
    sample = tmp_path / "data_tasks.env"
    sample.write_text(
        "\n".join(
            [
                "# Leading comment",
                "   # Indented comment",
                "",
                "PLAIN_KEY=plain_value",
                "  SPACED_KEY =  spaced_value  ",
                "export EXPORTED_KEY=exported_value",
                "export   EXPORTED_QUOTED = \"quoted value with = sign\"",
                "SINGLE_QUOTED='single quoted value'",
                "DOUBLE_QUOTED=\"double quoted value\"",
                "MISMATCHED_QUOTES=\"not stripped'",
                "EMPTY_QUOTED=\"\"",
                "EMPTY_UNQUOTED=",
                "NO_EQUALS_LINE",
                "=missing_key",
                "DUP_KEY=first",
                "export DUP_KEY='second'",
                "URL_WITH_QUERY=https://example.com/a?b=1&c=2",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert helper.parse_data_tasks_env_file(sample) == backend_parse(sample)
    assert helper.parse_data_tasks_env_file(tmp_path / "missing.env") == backend_parse(
        tmp_path / "missing.env"
    ) == {}


def test_get_data_task_config_value_priority_and_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lookup prioritizes os.environ, then DALTON_DATA_TASKS_CONFIG, then <workspace>/config/data_tasks.env."""
    helper = _load_helper()
    for var in (
        "DALTON_DATA_TASK_WORKSPACE",
        "DALTON_WORKSPACE",
        "OPENCLAW_WORKSPACE",
        "WORKDIR",
        "DALTON_DATA_TASKS_CONFIG",
        "TEST_PRIMARY_KEY",
        "TEST_ALIAS_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    ws = tmp_path / "ws"
    (ws / "config").mkdir(parents=True)
    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(ws))

    # Missing file returns ""
    assert helper.get_data_task_config_value("TEST_PRIMARY_KEY", "TEST_ALIAS_KEY") == ""

    # Default <workspace>/config/data_tasks.env fallback & alias order
    (ws / "config" / "data_tasks.env").write_text(
        "TEST_ALIAS_KEY=from_ws_alias\n",
        encoding="utf-8",
    )
    assert helper.get_data_task_config_value("TEST_PRIMARY_KEY", "TEST_ALIAS_KEY") == "from_ws_alias"

    # Explicit workspace override
    other_ws = tmp_path / "other_ws"
    (other_ws / "config").mkdir(parents=True)
    (other_ws / "config" / "data_tasks.env").write_text(
        "TEST_PRIMARY_KEY=from_explicit_ws\n",
        encoding="utf-8",
    )
    assert (
        helper.get_data_task_config_value("TEST_PRIMARY_KEY", workspace=other_ws)
        == "from_explicit_ws"
    )

    # DALTON_DATA_TASKS_CONFIG overrides workspace config
    custom = tmp_path / "custom.env"
    custom.write_text('export TEST_PRIMARY_KEY="from_custom"\n', encoding="utf-8")
    monkeypatch.setenv("DALTON_DATA_TASKS_CONFIG", str(custom))
    assert helper.get_data_task_config_value("TEST_PRIMARY_KEY", "TEST_ALIAS_KEY") == "from_custom"

    # Environment variable takes highest priority
    monkeypatch.setenv("TEST_ALIAS_KEY", "from_env_alias")
    assert helper.get_data_task_config_value("TEST_PRIMARY_KEY", "TEST_ALIAS_KEY") == "from_env_alias"
    monkeypatch.setenv("TEST_PRIMARY_KEY", "from_env_primary")
    assert helper.get_data_task_config_value("TEST_PRIMARY_KEY", "TEST_ALIAS_KEY") == "from_env_primary"


def test_seed_openclaw_data_includes_data_tasks_env(tmp_path: Path) -> None:
    """seed_openclaw_data.sh syncs scripts/data_tasks_env.{py,sh} into the runtime data directory."""
    proc = subprocess.run(
        ["bash", str(SEED_SCRIPT), "--dry-run", "--target", str(tmp_path / "target")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "scripts/data_tasks_env.py" in proc.stdout
    assert "scripts/data_tasks_env.sh" in proc.stdout


def _run_shell_helper(cwd: Path, body: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DALTON_", "OPENCLAW_", "WORKDIR"))
    }
    env.update(extra_env)
    script = f"set -euo pipefail; source {shlex.quote(str(SHELL_HELPER_PATH))}; {body}"
    return subprocess.run(
        ["bash", "-c", script],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_data_tasks_env_sh_workspace_and_config_resolution(tmp_path: Path) -> None:
    """data_tasks_env.sh resolves env-only, bootstrap-only, and workspace-config two-stage cases."""
    launch_dir = tmp_path / "launch"
    launch_dir.mkdir()
    ws_env = tmp_path / "ws_env"
    ws_boot = tmp_path / "ws_boot"
    (ws_boot / "config").mkdir(parents=True)

    # 1. 只有环境变量：优先按 DALTON_DATA_TASK_WORKSPACE -> DALTON_WORKSPACE -> OPENCLAW_WORKSPACE -> WORKDIR
    proc_env = _run_shell_helper(
        launch_dir,
        'resolve_data_task_env; printf "%s\\n%s\\n" "$WORKSPACE" "$CFG_FILE"',
        DALTON_WORKSPACE=str(ws_env),
        OPENCLAW_WORKSPACE=str(tmp_path / "ws_openclaw"),
        WORKDIR=str(tmp_path / "ws_workdir"),
    )
    assert proc_env.returncode == 0, proc_env.stderr
    assert proc_env.stdout.splitlines() == [
        str(ws_env),
        str(ws_env / "config" / "data_tasks.env"),
    ]

    # 2. 只有引导配置（launch_dir/config/data_tasks.env 指定工作区，无工作区环境变量）
    (launch_dir / "config").mkdir()
    (launch_dir / "config" / "data_tasks.env").write_text(
        "\n".join(
            [
                "# bootstrap comment",
                f'export DALTON_WORKSPACE="{ws_boot}"',
                'TEST_KEY="from_boot_stale"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc_boot = _run_shell_helper(
        launch_dir,
        'resolve_data_task_env; printf "%s\\n%s\\n" "$WORKSPACE" "$CFG_FILE"',
    )
    assert proc_boot.returncode == 0, proc_boot.stderr
    assert proc_boot.stdout.splitlines() == [
        str(ws_boot),
        str(ws_boot / "config" / "data_tasks.env"),
    ]

    # 3. 正式配置在工作区下：引导配置指向 ws_boot，其余配置从 ws_boot/config/data_tasks.env 读取（去引号、忽略注释、后值覆盖）
    (ws_boot / "config" / "data_tasks.env").write_text(
        "\n".join(
            [
                "# workspace config",
                "TEST_ALIAS='first_val'",
                'export TEST_ALIAS = "final_ws_val"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc_ws_cfg = _run_shell_helper(
        launch_dir,
        'resolve_data_task_env; val="$(_read_first_cfg_key "$CFG_FILE" TEST_KEY TEST_ALIAS)"; printf "%s\\n%s\\n%s\\n" "$WORKSPACE" "$CFG_FILE" "$val"',
    )
    assert proc_ws_cfg.returncode == 0, proc_ws_cfg.stderr
    assert proc_ws_cfg.stdout.splitlines() == [
        str(ws_boot),
        str(ws_boot / "config" / "data_tasks.env"),
        "final_ws_val",
    ]
