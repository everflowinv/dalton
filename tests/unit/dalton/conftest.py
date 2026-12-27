"""Shared doubles for the dalton unit suite.

The publish audit routes its CPU phases through the killable subprocess runner
(``src.dalton/heavy_compute``). In unit tests that runner is replaced with an
off-loop executor: the phases' own logic (deadline checks included) still runs,
while the suite stays fast and hermetic. The runner itself has its own direct
tests in ``test_heavy_compute.py`` and one whole-audit test in
``test_audit_real_subprocess.py``, which DO NOT go through this fixture —
mark a test with ``@pytest.mark.real_heavy_subprocess`` to keep the real runner.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Literal
from unittest.mock import create_autospec

import pytest

from src.dalton.heavy_compute import run_in_heavy_subprocess


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--update-everflow-snapshots",
        action="store_true",
        default=False,
        help="Regenerate Everflow profile parity snapshot baselines under tests/unit/dalton/snapshots/everflow/.",
    )
    parser.addoption(
        "--update-m9-data-map-baseline",
        action="store_true",
        default=False,
        help="Regenerate M9 data-map and health-check baseline snapshots under tests/unit/dalton/snapshots/.",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_heavy_subprocess: keep the real killable-subprocess runner (no inline double)",
    )
    config.addinivalue_line(
        "markers",
        "real_external_access_db: keep the real Postgres external-access override loader & host DB pool",
    )
    config.addinivalue_line(
        "markers",
        "real_member_removal_ledger: keep the real dalton_member_removals DB query (no empty-ledger autouse stub)",
    )
    config.addinivalue_line(
        "markers",
        "real_member_transfer: keep the real transferring-row claim in the member removal worker",
    )


async def _run_off_loop(
    fn: Any,
    /,
    *args: Any,
    timeout_s: float | None = None,
    deadline: float | None = None,
    label: str = "",
    **kwargs: Any,
) -> Any:
    # In a thread, like the real runner's wait pool: the audit's hotspots must
    # stay off the event loop even under the double
    # (test_audit_config_and_offload asserts exactly that).
    return await asyncio.to_thread(fn, *args, **kwargs)


@pytest.fixture(autouse=True)
def inline_heavy_compute(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("real_heavy_subprocess"):
        # The real runner: spawn, pickle, and child imports are exactly what
        # the marked test means to exercise.
        yield
        return
    runner = create_autospec(run_in_heavy_subprocess, side_effect=_run_off_loop)
    from src.dalton.publish import audit as audit_mod
    from src.dalton.publish import service as service_mod

    monkeypatch.setattr(audit_mod, "run_in_heavy_subprocess", runner)
    monkeypatch.setattr(service_mod, "run_in_heavy_subprocess", runner)
    yield


def isolated_research_host_disk_env(root: Path) -> dict[str, str]:
    """Return isolated disk-path env vars so research-host tests never touch real host state."""
    return {
        "DALTON_BRIDGE_CACHE_DIR": str(root / "bridge_cache"),
        "DALTON_ALPHAENGINE_CACHE_DB": str(root / "ae_cache.sqlite3"),
        "DALTON_BRIDGE_USAGE_FILE": str(root / "bridge-usage.json"),
        "DALTON_ALPHAENGINE_USAGE_FILE": str(root / "ae_usage.jsonl"),
        "DALTON_ALPHAENGINE_QUERY_LOG_DIR": str(root / "ae_query_logs"),
        "GUIDEPOINT_TOKENS_FILE": str(root / "guidepoint_tokens.json"),
    }


@pytest.fixture(autouse=True)
def _isolated_alphaengine_ledger_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep AlphaEngine usage ledger and search cache inside per-test `tmp_path`."""
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_USAGE_FILE",
        str(tmp_path / "alphaengine_usage.jsonl"),
    )
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_CACHE_DB",
        str(tmp_path / "alphaengine_search_cache.sqlite3"),
    )
    monkeypatch.setenv(
        "DALTON_BRIDGE_CACHE_DIR",
        str(tmp_path / "bridge_cache"),
    )
    monkeypatch.setenv(
        "DALTON_PUBLIC_STDIO_METRICS_FILE",
        str(tmp_path / "public_stdio_metrics.json"),
    )
    monkeypatch.setenv("DALTON_INTEGRATION_LOCK_HTTP_GUARD", "1")


@pytest.fixture(autouse=True)
def _no_claimed_signals_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preflight now looks up the execution's own claimed signals first (restart
    recovery). Unit tests that drive preflight without a database get "none
    claimed" unless they patch ``list_signals_claimed_by`` themselves; tests of
    the real SQL call the saved function object directly."""
    from src.dalton.database import watch as watch_db

    monkeypatch.setattr(
        watch_db,
        "list_signals_claimed_by",
        create_autospec(watch_db.list_signals_claimed_by, return_value=[]),
    )


@pytest.fixture(autouse=True)
def _isolated_deployment_credential_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep setup_settings startup env snapshot and active credential snapshot hermetic per test.

    Tests that exercise endpoints or helpers calling ``setup_env._snapshot()`` /
    ``take_snapshot()`` would otherwise leave ``setup_env._at_start`` non-None for
    subsequent pre-boot tests in the same pytest worker.
    """
    from src.dalton.deployment_credentials import snapshot as dc_snapshot
    from src.server.services.setup_settings import environment as setup_env

    monkeypatch.setattr(setup_env, "_at_start", None)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


@pytest.fixture(autouse=True)
def _no_external_access_db_overrides_by_default(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stub Postgres external-access override loads to ``{}`` for hermetic unit tests.

    In production ``dalton-research-host`` reads saved
    overrides from Postgres (failing closed on cold start if Postgres is unreachable).
    Unit tests block TCP sockets via ``pytest-socket``, so tests that exercise
    unrelated routes receive a clean empty override map unless marked with
    ``@pytest.mark.real_external_access_db``.
    """
    if request.node.get_closest_marker("real_external_access_db"):
        return
    from src.dalton import research_source_access as rsa
    from src.dalton.research_host import app as rh_app

    monkeypatch.setattr(
        rsa,
        "_load_overrides_from_db",
        create_autospec(rsa._load_overrides_from_db, return_value={}),
    )
    monkeypatch.setattr(
        rh_app.ResearchHostRuntime,
        "open_db_pool",
        create_autospec(rh_app.ResearchHostRuntime.open_db_pool, return_value=None),
    )


@pytest.fixture(autouse=True)
def _empty_member_removal_ledger_by_default(
    request: pytest.FixtureRequest,
) -> Any:
    """Stub ``dalton_member_removals`` active-phase lookups to ``None`` for pool-less unit tests.

    Production auth gates fail closed (HTTP 503) when the ledger cannot be queried.
    Unit tests outside ``@pytest.mark.real_member_removal_ledger`` assume an empty
    removal ledger so unrelated auth tests stay hermetic without a Postgres pool.

    Uses an isolated ``pytest.MonkeyPatch.context()`` rather than the shared
    function-scoped ``monkeypatch`` fixture so tests calling ``monkeypatch.undo()``
    never inadvertently strip the empty-ledger stub.
    """
    from tests.unit.dalton.removal_ledger_test_helpers import empty_member_removal_ledger_scope

    with empty_member_removal_ledger_scope(request):
        yield


@pytest.fixture(autouse=True)
def _no_member_transfer_claim_by_default(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker tries the transferring-row claim after its other claims come up empty;
    the worker suites' in-memory databases model only those, so it answers "none" here."""
    if request.node.get_closest_marker("real_member_transfer"):
        return
    from src.dalton.services import member_transfer

    monkeypatch.setattr(
        member_transfer,
        "claim_next_member_transfer",
        create_autospec(member_transfer.claim_next_member_transfer, return_value=None),
    )


@pytest.fixture(autouse=True)
def _reset_tier_and_credential_caches(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep access-tier 5s fenced cache, primary-admin/holder LKG, and standalone LLM config hermetic per test."""
    from src.dalton import access_tiers as access_tiers_mod
    from src.dalton import invites as invites_mod
    from src.dalton.llm import complete as complete_mod

    access_tiers_mod.reset_access_tier_caches_for_test()
    invites_mod.invalidate_team_members_cache()
    monkeypatch.setattr(complete_mod, "_standalone_agent_config", None)
    yield
    access_tiers_mod.reset_access_tier_caches_for_test()
    invites_mod.invalidate_team_members_cache()


def _capture_roster_originals() -> dict[str, Any]:
    from src.dalton import access_tiers as at_mod
    from src.dalton import credentials as cred_mod
    from src.dalton.auth import roles as roles_mod
    from src.dalton.database import members as members_db

    return {
        "get_user_role": roles_mod.get_user_role,
        "get_owner_tier_row": roles_mod.get_owner_tier_row,
        "get_owner_tier_rows_batch": roles_mod.get_owner_tier_rows_batch,
        "list_admin_user_ids": roles_mod.list_admin_user_ids,
        "get_credential_holder_id": roles_mod.get_credential_holder_id,
        "_fetch_local_role_sync": at_mod._fetch_local_role_sync,
        "_fetch_owner_tier_sync_row": at_mod._fetch_owner_tier_sync_row,
        "_fetch_local_primary_admin_sync": at_mod._fetch_local_primary_admin_sync,
        "_fetch_local_is_admin_sync": cred_mod._fetch_local_is_admin_sync,
        "list_local_role_member_emails": members_db.list_local_role_member_emails,
        "list_roster_pending_emails": members_db.list_roster_pending_emails,
        "has_pending_role_by_uuid": members_db.has_pending_role_by_uuid,
        "get_member_by_email": members_db.get_member_by_email,
        "list_member_emails": members_db.list_member_emails,
    }


_ROSTER_ORIGINALS: dict[str, Any] = _capture_roster_originals()


def wire_db_roster_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    users_by_id: dict[str, dict[str, Any]] | None = None,
    roles_by_id: dict[str, str] | None = None,
    holder_user_id: str | None = None,
    member_emails: set[str] | None = None,
    pending_emails: set[str] | None = None,
    pending_role_user_ids: set[str] | None = None,
    patch_members_db: bool = True,
) -> None:
    """Install ``create_autospec`` DB doubles for Step 2 unified DB tier/credential lookups."""
    from src.dalton import access_tiers as at_mod
    from src.dalton import credentials as cred_mod
    from src.dalton.auth import roles as roles_mod
    from src.dalton.database import members as members_db

    users = dict(users_by_id or {})
    roles = {str(k).strip(): str(v).strip().lower() for k, v in (roles_by_id or {}).items()}
    members = {str(e).strip().lower() for e in (member_emails or set()) if str(e).strip()}
    pending = {str(e).strip().lower() for e in (pending_emails or set()) if str(e).strip()}
    pending_uuids = {str(u).strip() for u in (pending_role_user_ids or set()) if str(u).strip()}
    admins = [uid for uid, t in roles.items() if t == "admin"]
    if holder_user_id and holder_user_id in admins and admins[0] != holder_user_id:
        admins = [holder_user_id, *[u for u in admins if u != holder_user_id]]

    async def _get_user_role(uid: str, *, conn: Any = None) -> Any:
        return roles.get(str(uid or "").strip())

    async def _get_owner_tier_row(uid: str, *, conn: Any = None) -> tuple[Any, str, bool]:
        c = str(uid or "").strip()
        urow = users.get(c)
        if urow is None:
            if c in roles:
                return roles[c], "", True
            return None, "", False
        email = str(urow.get("email") or "").strip().lower()
        return roles.get(c), email, True

    async def _get_owner_tier_rows_batch(uids: Any, *, conn: Any = None) -> dict[str, tuple[Any, str]]:
        out: dict[str, tuple[Any, str]] = {}
        for raw in uids:
            c = str(raw or "").strip()
            if not c:
                continue
            urow = users.get(c)
            if urow is not None:
                out[c] = (roles.get(c), str(urow.get("email") or "").strip().lower())
            elif c in roles:
                out[c] = (roles[c], "")
        return out

    async def _list_admins(*, conn: Any = None) -> list[str]:
        return list(admins)

    async def _get_holder(*, conn: Any = None) -> str | None:
        return holder_user_id

    def _fetch_role_sync(uid: str) -> Any:
        return roles.get(str(uid or "").strip())

    def _fetch_owner_sync(uid: str) -> tuple[Any, str, bool]:
        c = str(uid or "").strip()
        urow = users.get(c)
        if urow is None:
            if c in roles:
                return roles[c], "", True
            return None, "", False
        return roles.get(c), str(urow.get("email") or "").strip().lower(), True

    def _fetch_is_admin_sync(uid: str) -> bool:
        return roles.get(str(uid or "").strip()) == "admin"

    def _fetch_primary_admin_sync() -> str | None:
        if holder_user_id and roles.get(holder_user_id) == "admin":
            return holder_user_id
        return admins[0] if admins else holder_user_id

    monkeypatch.setattr(roles_mod, "get_user_role", create_autospec(_ROSTER_ORIGINALS["get_user_role"], side_effect=_get_user_role))
    monkeypatch.setattr(roles_mod, "get_owner_tier_row", create_autospec(_ROSTER_ORIGINALS["get_owner_tier_row"], side_effect=_get_owner_tier_row))
    monkeypatch.setattr(roles_mod, "get_owner_tier_rows_batch", create_autospec(_ROSTER_ORIGINALS["get_owner_tier_rows_batch"], side_effect=_get_owner_tier_rows_batch))
    monkeypatch.setattr(roles_mod, "list_admin_user_ids", create_autospec(_ROSTER_ORIGINALS["list_admin_user_ids"], side_effect=_list_admins))
    monkeypatch.setattr(roles_mod, "get_credential_holder_id", create_autospec(_ROSTER_ORIGINALS["get_credential_holder_id"], side_effect=_get_holder))
    monkeypatch.setattr(at_mod, "_fetch_local_role_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_role_sync"], side_effect=_fetch_role_sync))
    monkeypatch.setattr(at_mod, "_fetch_owner_tier_sync_row", create_autospec(_ROSTER_ORIGINALS["_fetch_owner_tier_sync_row"], side_effect=_fetch_owner_sync))
    monkeypatch.setattr(at_mod, "_fetch_local_primary_admin_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_primary_admin_sync"], side_effect=_fetch_primary_admin_sync))
    monkeypatch.setattr(cred_mod, "_fetch_local_is_admin_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_is_admin_sync"], side_effect=_fetch_is_admin_sync))

    if patch_members_db:
        role_emails = {
            str(users[uid].get("email") or "").strip().lower()
            for uid in roles
            if uid in users and str(users[uid].get("email") or "").strip()
        }

        async def _list_role_emails(*, conn: Any = None) -> set[str]:
            return set(role_emails)

        async def _list_pending_emails(*, conn: Any = None) -> set[str]:
            return set(pending)

        async def _has_pending_uuid(user_id: str, *, conn: Any = None) -> bool:
            return str(user_id or "").strip() in pending_uuids

        async def _get_member(email: str, *, conn: Any = None) -> dict[str, Any] | None:
            norm = str(email or "").strip().lower()
            if norm in members:
                return {"email": norm, "username": norm.split("@", 1)[0], "source": "invite", "invited_by_user_id": holder_user_id}
            return None

        async def _list_member_emails(*, conn: Any = None) -> set[str]:
            return set(members)

        monkeypatch.setattr(members_db, "list_local_role_member_emails", create_autospec(_ROSTER_ORIGINALS["list_local_role_member_emails"], side_effect=_list_role_emails))
        monkeypatch.setattr(members_db, "list_roster_pending_emails", create_autospec(_ROSTER_ORIGINALS["list_roster_pending_emails"], side_effect=_list_pending_emails))
        monkeypatch.setattr(members_db, "has_pending_role_by_uuid", create_autospec(_ROSTER_ORIGINALS["has_pending_role_by_uuid"], side_effect=_has_pending_uuid))
        monkeypatch.setattr(members_db, "get_member_by_email", create_autospec(_ROSTER_ORIGINALS["get_member_by_email"], side_effect=_get_member))
        monkeypatch.setattr(members_db, "list_member_emails", create_autospec(_ROSTER_ORIGINALS["list_member_emails"], side_effect=_list_member_emails))

    at_mod.reset_access_tier_caches_for_test()


@pytest.fixture
def yaml_mandate_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thesis saves read the team odds hurdles from the database; use the dalton.yaml values instead."""
    from src.dalton import mandate as mandate_mod
    from src.dalton.settings import get_dalton_mandate_settings

    monkeypatch.setattr(
        mandate_mod,
        "get_effective_mandate",
        create_autospec(
            mandate_mod.get_effective_mandate, return_value=get_dalton_mandate_settings()
        ),
    )


@pytest.fixture
def stub_macro_health_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `dalton_macro_mcp_server` FRED/Treasury probes so data-map health checks stay offline."""
    from plugins.dalton_macro import dalton_macro_mcp_server as macro_mod

    fred_rows = [{"observation_date": "2026-12-01", "value": "4.2"}]
    treasury_rows = [
        {
            "observation_date": "2026-12-01",
            "value": "750000",
            "unit": "USD million",
            "account_type": "Treasury General Account (TGA) Closing Balance",
            "value_field": "open_today_bal",
        }
    ]
    monkeypatch.setattr(
        macro_mod,
        "get_fred_series",
        create_autospec(
            macro_mod.get_fred_series,
            return_value={
                "ok": True,
                "status": "ok",
                "source": "fred",
                "series": "DGS10",
                "count": len(fred_rows),
                "rows": fred_rows,
                "data": fred_rows,
            },
        ),
    )
    monkeypatch.setattr(
        macro_mod,
        "get_treasury_data",
        create_autospec(
            macro_mod.get_treasury_data,
            return_value={
                "ok": True,
                "status": "ok",
                "source": "us_treasury_fiscaldata",
                "dataset": "tga",
                "count": len(treasury_rows),
                "rows": treasury_rows,
                "data": treasury_rows,
            },
        ),
    )


def clear_profile_config_caches() -> None:
    """Forget config read under a test's APP_ENV / DALTON_PROFILE."""
    from src.config.core import clear_config_cache
    from src.dalton.settings import get_dalton_config

    clear_config_cache()
    get_dalton_config.cache_clear()


@pytest.fixture
def drop_profile_config_caches():
    """monkeypatch restores the env but not the config caches, so a later test in the
    same worker would read this test's overlay. Clear them on the way out."""
    yield
    clear_profile_config_caches()


@dataclass(frozen=True)
class CoreReleaseExport:
    export_dir: Path
    source_repo: Path
    proc: subprocess.CompletedProcess[str]


def _snapshot_working_tree_for_core_release(repo_root: Path, dest_dir: Path) -> Path:
    """Copy HEAD plus uncommitted working-tree changes into a temporary git repo."""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "archive", "--format=tar", "HEAD"],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
    )
    try:
        subprocess.run(["tar", "-xf", "-", "-C", str(dest_dir)], stdin=archive.stdout, check=True)
    finally:
        if archive.stdout is not None:
            archive.stdout.close()
        assert archive.wait() == 0

    for line in status.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        rel = line[3:].strip().strip('"')
        if " -> " in rel:
            old_rel, rel = rel.split(" -> ", 1)
            old_dst = dest_dir / old_rel
            if old_dst.exists() or old_dst.is_symlink():
                old_dst.unlink()
        src = repo_root / rel
        dst = dest_dir / rel
        if "D" in xy and not src.exists():
            if dst.exists() or dst.is_symlink():
                dst.unlink()
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    subprocess.run(["git", "init", "-q"], cwd=str(dest_dir), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(dest_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(dest_dir), check=True)
    subprocess.run(["git", "add", "-A", "-f"], cwd=str(dest_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "working-tree-snapshot"], cwd=str(dest_dir), check=True)
    return dest_dir


@pytest.fixture(scope="session")
def core_release_exporter(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[Literal["head", "working_tree"]], CoreReleaseExport]:
    """Run ``scripts/standalone/package_release.sh`` on demand, cached per session by input.

    ``"head"`` exports ``HEAD`` from the real repo directly. ``"working_tree"`` snapshots
    uncommitted changes into a temporary git repo first. When the working tree is clean,
    both resolve to the same ``HEAD`` input and share a single export.
    """
    repo_root = Path(__file__).resolve().parents[3]
    pkg_script = repo_root / "scripts" / "standalone" / "package_release.sh"
    cache_root = tmp_path_factory.mktemp("core_release_exports")
    cache: dict[str, CoreReleaseExport] = {}
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DALTON_", "APP_ENV"))
    }

    def _export(source: Literal["head", "working_tree"]) -> CoreReleaseExport:
        if source not in ("head", "working_tree"):
            raise ValueError(f"Unsupported core release export source: {source!r}")

        if source == "head":
            cache_key = "head"
            if cache_key in cache:
                return cache[cache_key]
            source_repo = repo_root
            cmd = ["bash", str(pkg_script), "--ref", "HEAD", "--output"]
        else:
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            if not status.strip():
                cache_key = "head"
                if cache_key in cache:
                    return cache[cache_key]
                source_repo = repo_root
            else:
                cache_key = "working_tree"
                if cache_key in cache:
                    return cache[cache_key]
                source_repo = _snapshot_working_tree_for_core_release(
                    repo_root, cache_root / "working-tree-repo"
                )
            cmd = ["bash", str(pkg_script), "--repo", str(source_repo), "--ref", "HEAD", "--output"]

        export_dir = cache_root / f"export_{cache_key}"
        cmd.append(str(export_dir))
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        result = CoreReleaseExport(
            export_dir=export_dir,
            source_repo=source_repo,
            proc=proc,
        )
        cache[cache_key] = result
        return result

    def _checked(source: Literal["head", "working_tree"]) -> CoreReleaseExport:
        # The leak scan names the file and rule on stdout, only its summary on stderr.
        result = _export(source)
        assert result.proc.returncode == 0, (
            f"package_release failed\nstdout:\n{result.proc.stdout}\nstderr:\n{result.proc.stderr}"
        )
        return result

    return _checked
