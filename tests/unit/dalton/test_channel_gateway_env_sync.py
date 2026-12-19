"""Upstream messaging reads ``env.CHANNEL_GATEWAY_URL``; boot copies the Dalton-resolved gateway into it."""

from __future__ import annotations

import os
from unittest.mock import create_autospec

import pytest

from src.config import env
from src.dalton.settings import sync_upstream_channel_gateway_env


def test_boot_sync_fills_upstream_value_with_default_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.dalton.settings as settings_mod

    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.delenv("CHANNEL_GATEWAY_URL", raising=False)
    monkeypatch.delenv("GATEWAY_PORT", raising=False)
    monkeypatch.setattr(settings_mod, "HOST_IP", "host.docker.internal")
    monkeypatch.setattr(
        settings_mod.os.path, "exists", create_autospec(os.path.exists, side_effect=lambda p: p == "/.dockerenv")
    )
    monkeypatch.setattr(env, "CHANNEL_GATEWAY_URL", "")

    sync_upstream_channel_gateway_env()

    assert env.CHANNEL_GATEWAY_URL == "http://host.docker.internal:8962"


def test_boot_sync_rewrites_loopback_for_container(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.dalton.settings as settings_mod

    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
    monkeypatch.setattr(settings_mod, "HOST_IP", "host.docker.internal")
    monkeypatch.setattr(
        settings_mod.os.path, "exists", create_autospec(os.path.exists, side_effect=lambda p: p == "/.dockerenv")
    )
    monkeypatch.setattr(env, "CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")

    sync_upstream_channel_gateway_env()

    assert env.CHANNEL_GATEWAY_URL == "http://host.docker.internal:8962"


def test_boot_sync_leaves_upstream_value_when_capability_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "false")
    monkeypatch.delenv("CHANNEL_GATEWAY_URL", raising=False)
    monkeypatch.setattr(env, "CHANNEL_GATEWAY_URL", "")

    sync_upstream_channel_gateway_env()

    assert env.CHANNEL_GATEWAY_URL == ""


def test_boot_sync_keeps_upstream_value_on_malformed_url(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.dalton.settings as settings_mod

    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:abc")
    monkeypatch.setattr(settings_mod, "HOST_IP", "host.docker.internal")
    monkeypatch.setattr(
        settings_mod.os.path, "exists", create_autospec(os.path.exists, side_effect=lambda p: p == "/.dockerenv")
    )
    monkeypatch.setattr(env, "CHANNEL_GATEWAY_URL", "http://127.0.0.1:abc")

    sync_upstream_channel_gateway_env()

    assert env.CHANNEL_GATEWAY_URL == "http://127.0.0.1:abc"
