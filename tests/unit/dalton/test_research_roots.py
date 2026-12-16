"""Unit tests for shared host research runtime root resolution (`research_roots.py`)."""

from __future__ import annotations

from pathlib import Path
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
