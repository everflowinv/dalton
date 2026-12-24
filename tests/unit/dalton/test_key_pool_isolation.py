"""Unit tests for generic credential key pools and FMP/Firecrawl backup slot isolation."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from harness.agent.middleware.tool.leak_detection import LeakDetectionMiddleware
from harness.config.core import DaytonaConfig, PlatformSecretDefinition, SandboxConfig
from harness.core.sandbox.platform_secrets import resolve_platform_secrets
from scripts.dalton import bridge_subprocess_env as bse
from src.dalton import settings as dalton_settings
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.dalton.deployment_credentials import store as dc_store
from src.dalton.deployment_credentials.pool_slots import (
    is_pool_key,
    parse_pool_slot,
    pool_slot_key,
)
from src.server.services.setup_settings import catalog as setup_catalog
from src.server.services.setup_settings import environment as setup_env


@pytest.fixture(autouse=True)
def _clean_pool_env_and_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    saved_env = dict(os.environ)
    for k in list(os.environ):
        if dc_catalog.is_any_pool_key(k):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    setup_catalog.key_specs.cache_clear()
    dc_snapshot.reset_active_snapshot_for_test()
    try:
        yield
    finally:
        monkeypatch.undo()
        for k in list(os.environ):
            if k not in saved_env:
                os.environ.pop(k, None)
        for k, v in saved_env.items():
            if os.environ.get(k) != v:
                os.environ[k] = v
        setup_catalog.key_specs.cache_clear()
        dc_snapshot.reset_active_snapshot_for_test()


def _sandbox_cfg_with_secrets(defs: list[PlatformSecretDefinition]) -> Any:
    return SimpleNamespace(
        sandbox=SandboxConfig(
            provider="daytona",
            daytona=DaytonaConfig(secret_namespace="ns"),
            platform_secrets=defs,
        )
    )


def test_pool_slot_helpers_match_exact_slot_grammar() -> None:
    assert pool_slot_key("FMP_API_KEY", 1) == "FMP_API_KEY"
    assert pool_slot_key("FMP_API_KEY", 2) == "FMP_API_KEY_2"
    assert pool_slot_key("FMP_API_KEY", 18) == "FMP_API_KEY_18"
    assert parse_pool_slot("FMP_API_KEY", "FMP_API_KEY") == 1
    assert parse_pool_slot("FMP_API_KEY", "FMP_API_KEY_2") == 2
    assert parse_pool_slot("FMP_API_KEY", "FMP_API_KEY_18") == 18
    for bad in ("FMP_API_KEY_0", "FMP_API_KEY_1", "FMP_API_KEY_02", "FMP_API_KEY_X"):
        assert parse_pool_slot("FMP_API_KEY", bad) is None
        assert is_pool_key("FMP_API_KEY", bad) is False


@pytest.mark.parametrize("backup_key", ["FMP_API_KEY_2", "FMP_API_KEY_18"])
def test_fmp_backup_slots_env_blocked_from_sandbox_alias_platform_secret_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
    backup_key: str,
) -> None:
    primary_val = "fmp-primary-allowed-0001"
    backup_val = f"fmp-backup-secret-{backup_key.lower()}-9999"
    monkeypatch.setenv("FMP_API_KEY", primary_val)
    monkeypatch.setenv(backup_key, backup_val)

    assert dalton_settings.is_server_only_credential_env_name("FMP_API_KEY") is False
    assert dalton_settings.is_server_only_credential_env_name(backup_key) is True
    assert dalton_settings.is_server_only_credential_env_name(f" {backup_key} ") is True
    assert "FMP_API_KEY" not in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES
    assert "FMP_API_KEY" not in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES
    if backup_key == "FMP_API_KEY_2":
        assert backup_key in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES

    # Sandbox env strips backup key by name and by alias value, keeping primary FMP_API_KEY.
    assert backup_val in dalton_settings.managed_secret_token_values()
    assert primary_val not in dalton_settings.managed_secret_token_values()
    cleaned = dalton_settings.sanitize_sandbox_env_vars(
        {
            "FMP_API_KEY": primary_val,
            backup_key: backup_val,
            "CUSTOM_ALIAS_KEY": backup_val,
        }
    )
    assert cleaned == {"FMP_API_KEY": primary_val}

    # Platform secrets reject backup key as both source_env_var and sandbox_env_var.
    with pytest.raises(RuntimeError, match="Server-only"):
        resolve_platform_secrets(
            _sandbox_cfg_with_secrets(
                [
                    PlatformSecretDefinition(
                        source_env_var=backup_key,
                        sandbox_env_var="CUSTOM_MARKET_KEY",
                        name_suffix="fmp-bk-src",
                        description="FMP backup source test",
                        hosts=["financialmodelingprep.com"],
                    )
                ]
            )
        )
    with pytest.raises(RuntimeError, match="Server-only"):
        resolve_platform_secrets(
            _sandbox_cfg_with_secrets(
                [
                    PlatformSecretDefinition(
                        source_env_var="FMP_API_KEY",
                        sandbox_env_var=backup_key,
                        name_suffix="fmp-bk-dst",
                        description="FMP backup target test",
                        hosts=["financialmodelingprep.com"],
                    )
                ]
            )
        )

    # Primary FMP_API_KEY remains allowed for sandbox market data.
    resolved = resolve_platform_secrets(
        _sandbox_cfg_with_secrets(
            [
                PlatformSecretDefinition(
                    source_env_var="FMP_API_KEY",
                    sandbox_env_var="FMP_API_KEY",
                    name_suffix="platform-fmp",
                    description="Platform FMP API key",
                    hosts=["financialmodelingprep.com"],
                    header="apikey",
                )
            ]
        )
    )
    assert len(resolved) == 1
    assert resolved[0].definition.sandbox_env_var == "FMP_API_KEY"

    # Output redaction masks backup value while leaving primary untouched.
    scanned = LeakDetectionMiddleware()._scan(f"p={primary_val} b={backup_val}")
    assert backup_val not in scanned
    assert primary_val in scanned


@pytest.mark.parametrize("backup_key", ["FMP_API_KEY_2", "FMP_API_KEY_18"])
def test_fmp_backup_slots_saved_blocked_from_sandbox_alias_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
    backup_key: str,
) -> None:
    primary_val = "fmp-saved-primary-0001"
    backup_val = f"fmp-saved-backup-{backup_key.lower()}-8888"
    monkeypatch.setattr(setup_env, "_at_start", {})
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(
            5,
            {
                "FMP_API_KEY": primary_val,
                backup_key: backup_val,
            },
        )
    )

    assert backup_val in dalton_settings.managed_secret_token_values()
    assert primary_val not in dalton_settings.managed_secret_token_values()
    cleaned = dalton_settings.sanitize_sandbox_env_vars(
        {
            "FMP_API_KEY": primary_val,
            backup_key: backup_val,
            "ALIASED_SAVED_KEY": f"Bearer {backup_val}",
        }
    )
    assert cleaned == {"FMP_API_KEY": primary_val}

    scanned = LeakDetectionMiddleware()._scan(f"p={primary_val} b={backup_val}")
    assert backup_val not in scanned
    assert primary_val in scanned


@pytest.mark.parametrize("mode", ["env", "saved", "mixed"])
def test_fmp_backup_same_value_as_primary_never_masks_or_strips_primary(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    shared_val = "fmp-shared-primary-and-backup-1234"
    if mode == "env":
        monkeypatch.setenv("FMP_API_KEY", shared_val)
        monkeypatch.setenv("FMP_API_KEY_2", shared_val)
        monkeypatch.setenv("FMP_API_KEY_18", shared_val)
    elif mode == "saved":
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                2,
                {
                    "FMP_API_KEY": shared_val,
                    "FMP_API_KEY_2": shared_val,
                    "FMP_API_KEY_18": shared_val,
                },
            )
        )
    else:
        monkeypatch.setenv("FMP_API_KEY", shared_val)
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                2,
                {
                    "FMP_API_KEY_2": shared_val,
                    "FMP_API_KEY_18": shared_val,
                },
            )
        )

    assert shared_val not in dalton_settings.managed_secret_token_values()
    # Backup key names are still blocked, while primary FMP_API_KEY stays intact.
    cleaned = dalton_settings.sanitize_sandbox_env_vars(
        {
            "FMP_API_KEY": shared_val,
            "FMP_API_KEY_2": shared_val,
            "FMP_API_KEY_18": shared_val,
        }
    )
    assert cleaned == {"FMP_API_KEY": shared_val}
    assert LeakDetectionMiddleware()._scan(f"p={shared_val}") == f"p={shared_val}"


def test_host_subprocess_scrubbing_strips_fmp_and_firecrawl_backup_slots() -> None:
    base_env = {
        "PATH": "/usr/bin:/bin",
        "FMP_API_KEY": "fmp-1",
        "FMP_API_KEY_2": "fmp-2",
        "FMP_API_KEY_18": "fmp-18",
        "FIRECRAWL_API_KEY": "fc-1",
        "FIRECRAWL_API_KEY_2": "fc-2",
        "FIRECRAWL_API_KEY_18": "fc-18",
        "KEEP_ME": "ok",
    }
    cleaned = bse.build_nonarchive_subprocess_env(base_env)
    for forbidden in (
        "FMP_API_KEY",
        "FMP_API_KEY_2",
        "FMP_API_KEY_18",
        "FIRECRAWL_API_KEY",
        "FIRECRAWL_API_KEY_2",
        "FIRECRAWL_API_KEY_18",
    ):
        assert forbidden not in cleaned
    assert cleaned["KEEP_ME"] == "ok"

    # Allowing primary FIRECRAWL_API_KEY must still strip backup slots.
    cleaned_allow_fc1 = bse.build_nonarchive_subprocess_env(
        base_env, allow_keys=("FIRECRAWL_API_KEY",)
    )
    assert cleaned_allow_fc1["FIRECRAWL_API_KEY"] == "fc-1"
    assert "FIRECRAWL_API_KEY_2" not in cleaned_allow_fc1
    assert "FIRECRAWL_API_KEY_18" not in cleaned_allow_fc1
    assert "FMP_API_KEY_2" not in cleaned_allow_fc1
    assert "FMP_API_KEY_18" not in cleaned_allow_fc1

    # Host task plain_env cannot smuggle backup pool slots.
    host_env = bse.build_host_task_subprocess_env(
        {"PATH": "/usr/bin:/bin"},
        plain_env={
            "FMP_API_KEY_2": "fmp-2",
            "FMP_API_KEY_18": "fmp-18",
            "FIRECRAWL_API_KEY_2": "fc-2",
            "FIRECRAWL_API_KEY_18": "fc-18",
            "SAFE_FLAG": "1",
        },
    )
    assert "FMP_API_KEY_2" not in host_env
    assert "FMP_API_KEY_18" not in host_env
    assert "FIRECRAWL_API_KEY_2" not in host_env
    assert "FIRECRAWL_API_KEY_18" not in host_env
    assert host_env["SAFE_FLAG"] == "1"


def test_saved_fmp_backup_keys_never_export_to_environ_or_setup_wizard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_names = setup_catalog.key_names()
    assert "FMP_API_KEY" in setup_names
    assert "FMP_API_KEY_2" not in setup_names
    assert "FMP_API_KEY_16" not in setup_names
    assert "FIRECRAWL_API_KEY_2" in setup_names
    assert "FIRECRAWL_API_KEY_16" in setup_names

    saved_rows = {
        "FMP_API_KEY": "fmp-saved-slot1",
        "FMP_API_KEY_2": "fmp-saved-slot2",
        "FMP_API_KEY_16": "fmp-saved-slot16",
        "FIRECRAWL_API_KEY": "fc-saved-slot1",
        "FIRECRAWL_API_KEY_2": "fc-saved-slot2",
    }
    monkeypatch.setattr(setup_env, "_at_start", {})
    eff = setup_env.effective_values(saved_rows)
    assert eff["FMP_API_KEY"] == "fmp-saved-slot1"
    assert "FMP_API_KEY_2" not in eff
    assert "FMP_API_KEY_16" not in eff
    assert eff["FIRECRAWL_API_KEY"] == "fc-saved-slot1"
    assert eff["FIRECRAWL_API_KEY_2"] == "fc-saved-slot2"

    exported = setup_env.export(saved_rows)
    assert "FMP_API_KEY" in exported
    assert os.environ.get("FMP_API_KEY") == "fmp-saved-slot1"
    assert "FMP_API_KEY_2" not in exported
    assert "FMP_API_KEY_16" not in exported
    assert "FMP_API_KEY_2" not in os.environ
    assert "FMP_API_KEY_16" not in os.environ
    assert os.environ.get("FIRECRAWL_API_KEY_2") == "fc-saved-slot2"

    # Saved FMP backup keys are retained in allowed_db_setting_names for backend snapshot reads.
    allowed_db = dc_catalog.allowed_db_setting_names()
    assert "FMP_API_KEY_2" in allowed_db
    assert "FMP_API_KEY_16" in allowed_db

    # Round 3: FMP is a secret_list pool excluded from writable_field_names and accepted by key_pools.
    assert "FMP_API_KEY" not in dc_catalog.writable_field_names()
    assert "FMP_API_KEY_2" not in dc_catalog.writable_field_names()
    assert dc_store._validate_key_pools_shape({"fmp": [{"value": "fmp-x"}]}) == {
        "fmp": [{"value": "fmp-x"}]
    }

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, saved_rows))
    assert dc_snapshot.resolve_fmp_api_key() == "fmp-saved-slot1"
    fmp_pool = dc_snapshot.resolve_key_pool("fmp")
    assert fmp_pool.source == "saved"
    assert fmp_pool.keys == ("fmp-saved-slot1", "fmp-saved-slot2")


def test_saved_primary_shadowed_by_env_is_still_redacted_as_a_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The old saved key moved to slot 2 in the environment: it is a backup now, so it must be masked."""
    env = {"FMP_API_KEY": "fmp-new-primary-0001", "FMP_API_KEY_2": "fmp-old-key-0002"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(setup_env, "_at_start", env)
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": "fmp-old-key-0002"}))

    secrets = dalton_settings.managed_secret_token_values()
    assert "fmp-old-key-0002" in secrets
    assert "fmp-new-primary-0001" not in secrets


def test_env_backup_alone_locks_the_fmp_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_env, "_at_start", {"FMP_API_KEY_2": "fmp-env-backup"})
    saved = {"FMP_API_KEY": "fmp-saved-primary"}
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, saved))

    assert dc_snapshot.locked_env_key_for_group("fmp") == "FMP_API_KEY_2"
    assert dc_snapshot.resolve_key_pool("fmp").source == "env"
    assert dc_snapshot.resolve_fmp_api_key() == ""
    assert setup_env.effective_values(saved)["FMP_API_KEY"] is None
