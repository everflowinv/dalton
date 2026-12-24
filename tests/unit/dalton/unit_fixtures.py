"""Dalton-owned unit-test fixtures and helpers, imported by ``tests/unit/conftest.py``."""

from __future__ import annotations

import difflib
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from tests.unit.packs.deployment import runs


# Loopback research-host URL shared by the snapshot captures that load research-host connectors.
LOOPBACK_RESEARCH_HOST_URL = "http://127.0.0.1:8951"


def offline_data_map_token_estimate(markdown: str) -> int:
    """Deterministic offline token estimate matching ``builder.py`` fallback."""
    return max(1, len(markdown) // 2)


def assert_or_update_text(
    path: Path,
    actual: str,
    *,
    update: bool,
    update_flag: str = "--update-snapshots",
    snapshot_root: Path | None = None,
    repo_root: Path | None = None,
    label: str = "Snapshot",
    max_diff_chars: int = 8000,
) -> None:
    """Compare ``actual`` as UTF-8 bytes against snapshot ``path`` (or write when ``update``)."""
    actual_bytes = actual.encode("utf-8")
    if update:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(actual_bytes)
        return

    display_path = str(path.relative_to(repo_root)) if repo_root is not None else path.name
    if not path.is_file():
        pytest.fail(
            f"Missing {label}: {display_path}. "
            f"Run pytest with {update_flag} to generate it."
        )

    expected_bytes = path.read_bytes()
    if actual_bytes != expected_bytes:
        expected_text = expected_bytes.decode("utf-8", errors="replace")
        rel_name = str(path.relative_to(snapshot_root)) if snapshot_root is not None else path.name
        diff = "".join(
            difflib.unified_diff(
                expected_text.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=f"baseline/{rel_name}",
                tofile=f"actual/{rel_name}",
                n=3,
            )
        )
        if len(diff) > max_diff_chars:
            diff = diff[:max_diff_chars] + f"\n... (diff truncated, total {len(diff)} chars)"
        pytest.fail(f"{label} mismatch in {display_path}:\n{diff}")


def assert_or_update_json(
    path: Path,
    actual_obj: dict[str, Any],
    *,
    update: bool,
    update_flag: str = "--update-snapshots",
    snapshot_root: Path | None = None,
    repo_root: Path | None = None,
    label: str = "Snapshot",
    max_diff_chars: int = 8000,
) -> None:
    actual = json.dumps(actual_obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert_or_update_text(
        path,
        actual,
        update=update,
        update_flag=update_flag,
        snapshot_root=snapshot_root,
        repo_root=repo_root,
        label=label,
        max_diff_chars=max_diff_chars,
    )


def _clear_yahoo_cooldown() -> None:
    yc = sys.modules.get("src.dalton.yahoo_cooldown")
    if yc is not None:
        with yc._yahoo_rate_limit_lock:
            yc._yahoo_rate_limited_until = 0.0


@pytest.fixture(autouse=True)
def _dalton_reset_yahoo_cooldown():
    """A Yahoo 429 cooldown left by one unit test makes later FMP snapshot tests in the worker return []."""
    _clear_yahoo_cooldown()
    yield
    _clear_yahoo_cooldown()


@pytest.fixture(autouse=True)
def _dalton_forget_fmp_no_data():
    """An empty FMP answer or exhausted key remembered by one test would affect the next."""
    yield
    module = sys.modules.get("src.dalton.fmp_no_data")
    if module is not None:
        module._answers._entries.clear()
    pool = sys.modules.get("src.dalton.fmp_key_pool")
    if pool is not None:
        pool._exhausted.clear()


@pytest.fixture
def clean_search_env(monkeypatch: pytest.MonkeyPatch):
    """Clear every registered web provider's key so search_api autodetect ignores the host shell."""
    from src.tools.web.manifest import get_web_providers

    for spec in get_web_providers().values():
        if spec.env_key:
            monkeypatch.delenv(spec.env_key, raising=False)


_UPSTREAM_DRIVE_MOUNT_TEST_FILES = frozenset(
    {
        "tests/unit/server/services/test_drive_mount_handle.py",
        "tests/unit/server/app/test_drive_mount_moves.py",
        "tests/unit/server/services/drive/test_upload_answers.py",
    }
)


@pytest.fixture(autouse=True)
def _enable_native_drive_mount_for_upstream_tests(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upstream Drive mount tests exercise the native mount handle and HTTP routes
    that Dalton turns off via ``DRIVE_COMPUTER_MOUNT_ENABLED = False``."""
    repo_root = Path(__file__).resolve().parents[3]
    try:
        rel = request.path.resolve().relative_to(repo_root).as_posix()
    except ValueError:
        return
    if rel not in _UPSTREAM_DRIVE_MOUNT_TEST_FILES:
        return
    from src.dalton import drive_support

    monkeypatch.setattr(drive_support, "DRIVE_COMPUTER_MOUNT_ENABLED", True)


def assert_brokerage_pending_refused(resp) -> None:
    """With finance the brokerage refusal answers first; without it the unserved-connector refusal does."""
    assert resp.status_code == 403
    if runs("finance"):
        assert "disabled in Dalton" in resp.json()["detail"]
    else:
        assert resp.json()["detail"]["type"] == "connector_unavailable"
