"""DALTON_PREVIEW_SAME_SITE_ACCEPTED exempts one named preview host from the same-site rule."""

from __future__ import annotations

import pytest

from src.config import env
from src.dalton import preview_same_site
from src.server.services.preview_base import (
    PreviewProxyConfigurationError,
    check_preview_proxy_config,
)

_APP_URLS = ("https://dalton.example.com:8443", "https://dalton.example.com:8443")


def _check() -> None:
    check_preview_proxy_config(proxy_required_by=(), app_urls=_APP_URLS)


def test_a_same_site_base_still_refuses_without_the_acceptance(monkeypatch):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://preview.example.com")
    monkeypatch.delenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", raising=False)
    with pytest.raises(PreviewProxyConfigurationError, match="same site"):
        _check()


def test_the_named_preview_host_boots_beside_the_app_with_one_warning(monkeypatch, caplog):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://preview.example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", "Preview.Example.com.")
    monkeypatch.setattr(preview_same_site, "_warned", set())
    _check()
    _check()
    assert caplog.text.count("share a site with the app") == 1


@pytest.mark.parametrize("accepted", ["example.com", "preview.example.com.extra", "mypreview.example.com"])
def test_only_the_exact_host_is_exempt(monkeypatch, accepted):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://preview.example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", accepted)
    with pytest.raises(PreviewProxyConfigurationError, match="same site"):
        _check()


def test_a_base_equal_to_the_app_host_still_refuses(monkeypatch):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://dalton.example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", "dalton.example.com")
    with pytest.raises(PreviewProxyConfigurationError, match="contains the app's host"):
        _check()


def test_a_later_app_url_inside_the_preview_domain_still_refuses(monkeypatch):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://preview.example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", "preview.example.com")
    with pytest.raises(PreviewProxyConfigurationError, match="contains the app's host"):
        check_preview_proxy_config(
            proxy_required_by=(),
            app_urls=("https://dalton.example.com", "https://a.preview.example.com"),
        )


def test_another_host_is_not_exempt(monkeypatch):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://preview.example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", "other.example.com")
    with pytest.raises(PreviewProxyConfigurationError, match="same site"):
        _check()


def test_a_base_holding_the_app_host_still_refuses(monkeypatch):
    monkeypatch.setattr(env, "PREVIEW_PROXY_BASE_URL", "https://example.com")
    monkeypatch.setenv("DALTON_PREVIEW_SAME_SITE_ACCEPTED", "example.com")
    with pytest.raises(PreviewProxyConfigurationError, match="contains the app's host"):
        _check()
