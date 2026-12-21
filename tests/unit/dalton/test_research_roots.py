"""Unit tests for shared host research runtime root resolution (`research_roots.py`)."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

_RUNTIME_DIR = Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime"
if str(_RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_DIR))

from research_roots import resolve_research_roots  # noqa: E402


def test_resolve_research_roots_both_env_vars_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_code = tmp_path / "custom_code"
    custom_home = tmp_path / "custom_home"
    default_code = tmp_path / "default_code"
    monkeypatch.setenv("DALTON_RESEARCH_CODE", f"  {custom_code}  ")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", f"  {custom_home}  ")

    code_root, home_root = resolve_research_roots(default_code)
    assert code_root == custom_code.resolve()
    assert home_root == custom_home.resolve()


def test_resolve_research_roots_neither_env_var_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    default_code = tmp_path / "default_code"
    monkeypatch.delenv("DALTON_RESEARCH_CODE", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOME", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))

    code_root, home_root = resolve_research_roots(default_code)
    assert code_root == default_code.resolve()
    assert home_root == fake_home / "Library" / "Application Support" / "Everflow" / "research"


def test_resolve_research_roots_expands_tilde(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    default_code = tmp_path / "default_code"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", "~/my-code")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", "~/my-research")

    code_root, home_root = resolve_research_roots(default_code)
    assert code_root == (fake_home / "my-code").resolve()
    assert home_root == (fake_home / "my-research").resolve()


@pytest.mark.parametrize(
    "script_rel",
    [
        "scripts/data_gateway.py",
        "skills/guidepoint-transcript-search/scripts/gp_search.py",
    ],
)
def test_research_entrypoints_run_and_load_legacy_shared_from_temp_cwd(
    tmp_path: Path,
    script_rel: str,
) -> None:
    script = _RUNTIME_DIR / script_rel
    env = {"PATH": "", "HOME": str(tmp_path)}
    help_proc = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "usage:" in help_proc.stdout.lower()

    loader_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location('ep', {str(script)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "shared = mod._get_legacy_shared(); "
                "assert hasattr(shared, 'resolve_guidepoint_mcp_url')"
            ),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert loader_proc.returncode == 0, loader_proc.stderr
