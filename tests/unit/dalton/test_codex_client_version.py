"""Codex client version reads upstream providers.json by default and supports env override."""

from src.dalton import settings
from src.dalton.llm import native_catalog
from src.llms.extension import codex
from src.llms.llm import LLM


def test_request_path_and_model_list_share_the_manifest_version(monkeypatch) -> None:
    monkeypatch.delenv("DALTON_CODEX_CLIENT_VERSION", raising=False)
    manifest_version = LLM.get_model_config().get_provider_info("codex-oauth")["client_version"]
    assert tuple(map(int, manifest_version.split("."))) >= (0, 177, 3)
    assert settings.get_codex_client_version() == manifest_version
    assert codex.codex_client_version() == manifest_version
    assert codex.codex_identity_headers()["User-Agent"] == f"codex_cli_rs/{manifest_version}"
    assert native_catalog.get_codex_client_version() == codex.codex_client_version()


def test_env_override(monkeypatch) -> None:
    monkeypatch.setenv("DALTON_CODEX_CLIENT_VERSION", "0.171.2")
    assert codex.codex_client_version() == "0.171.2"
    assert native_catalog.get_codex_client_version() == "0.171.2"
