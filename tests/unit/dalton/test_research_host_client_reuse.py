"""Unit tests proving research-host external clients and executors are reused (not leaked)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import plistlib
import sys
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

from google import genai
from google.genai import models as genai_models
import pytest
import yfinance as yf
from yfinance.data import YfData

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_RUNTIME = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
WECHAT_CONNECTOR_PATH = RESEARCH_RUNTIME / "extra_plugins" / "dalton-wechat-mp" / "connector.py"
LEGACY_SHARED_PATH = RESEARCH_RUNTIME / "legacy_shared.py"
RESEARCH_LIBRARY_PATH = RESEARCH_RUNTIME / "scripts" / "research_library.py"
RESEARCH_IMAGES_PATH = RESEARCH_RUNTIME / "scripts" / "research_images.py"
MARKET_DIGEST_CLI_PATH = RESEARCH_RUNTIME / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"
COMPANY_WIKI_CLI_PATH = RESEARCH_RUNTIME / "skills" / "company-wiki" / "scripts" / "company_wiki_cli.py"
PLIST_TEMPLATE_PATH = REPO_ROOT / "scripts" / "dalton" / "launchd" / "com.dalton.research-host.plist.template"


@pytest.fixture(autouse=True)
def _reset_shared_genai_clients() -> Any:
    """Keep shared research_images._GENAI_CLIENTS isolated across tests."""
    ri = sys.modules.get("research_images")
    if ri is not None and hasattr(ri, "_GENAI_CLIENTS"):
        ri._GENAI_CLIENTS.clear()
    yield
    ri = sys.modules.get("research_images")
    if ri is not None and hasattr(ri, "_GENAI_CLIENTS"):
        ri._GENAI_CLIENTS.clear()


def _load_fresh_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_genai_client_factory() -> tuple[Any, list[Any]]:
    real_client_cls = genai.Client
    real_models_cls = genai_models.Models
    created: list[Any] = []

    def _build(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        client = create_autospec(real_client_cls, instance=True)
        models = create_autospec(real_models_cls, instance=True)
        models.embed_content.return_value = SimpleNamespace(
            embeddings=[SimpleNamespace(values=[0.1, 0.2, 0.3])]
        )
        client.models = models
        created.append(client)
        return client

    factory = create_autospec(real_client_cls, side_effect=_build)
    return factory, created


def test_wechat_mp_connector_reuses_single_genai_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_fresh_module("_test_wechat_mp_connector_reuse", WECHAT_CONNECTOR_PATH)
    factory, created = _make_genai_client_factory()
    monkeypatch.setattr(genai, "Client", factory)
    monkeypatch.setenv("GEMINI_API_KEY", "key-alpha")

    conn1 = mod.WechatMpConnector(tmp_path)
    conn2 = mod.WechatMpConnector(tmp_path)

    assert conn1._embed_query("first query") == [0.1, 0.2, 0.3]
    assert conn1._embed_query("second query") == [0.1, 0.2, 0.3]
    assert conn2._embed_query("third query") == [0.1, 0.2, 0.3]
    assert factory.call_count == 1
    assert len(created) == 1
    assert created[0].models.embed_content.call_count == 3


def test_legacy_shared_yfinance_reuses_same_executor_across_calls_including_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_fresh_module("_test_legacy_shared_yf_reuse", LEGACY_SHARED_PATH)
    real_ticker_cls = yf.Ticker
    seen_thread_ids: list[int] = []
    seen_sessions: list[Any] = []
    shared_session = YfData()._session
    slow_started = threading.Event()
    release_slow = threading.Event()

    def _build_ticker(ticker: Any, session: Any = None) -> Any:
        seen_thread_ids.append(threading.get_ident())
        seen_sessions.append(session)
        inst = create_autospec(real_ticker_cls, instance=True)

        def _get_info() -> dict[str, str]:
            if ticker == "SLOW":
                slow_started.set()
                release_slow.wait(timeout=5.0)
                return {"longName": "Slow Corp"}
            return {"longName": f"Company {ticker}"}

        inst.get_info.side_effect = _get_info
        return inst

    ticker_factory = create_autospec(real_ticker_cls, side_effect=_build_ticker)
    monkeypatch.setattr(yf, "Ticker", ticker_factory)

    try:
        assert mod._default_yfinance_company_name("AAPL") == "Company AAPL"
        first_executor = mod._YFINANCE_EXECUTOR
        assert first_executor is not None

        # A timed-out call returns None and keeps the same single-worker executor intact.
        assert mod._default_yfinance_company_name("SLOW", timeout_s=0.1) is None
        assert slow_started.is_set()
        assert mod._YFINANCE_EXECUTOR is first_executor

        # Once the slow request finishes (as yfinance's own timeout does), later calls reuse the same executor & thread.
        release_slow.set()
        assert mod._default_yfinance_company_name("MSFT", timeout_s=2.0) == "Company MSFT"
        names = mod.resolve_company_names_and_aliases(
            "ZZZZX",
            code_root=tmp_path,
            allow_yfinance=True,
        )
        assert "Company ZZZZX" in names
        assert mod._YFINANCE_EXECUTOR is first_executor
        assert ticker_factory.call_count == 4
        assert len(set(seen_thread_ids)) == 1
        assert all(sess is shared_session for sess in seen_sessions)
    finally:
        release_slow.set()
        executor = mod._YFINANCE_EXECUTOR
        if executor is not None:
            executor.shutdown(wait=True)
            mod._YFINANCE_EXECUTOR = None


def test_research_library_caches_loaded_cli_module_so_genai_client_is_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rl_mod = _load_fresh_module("_test_research_library_reuse", RESEARCH_LIBRARY_PATH)
    factory, created = _make_genai_client_factory()
    monkeypatch.setattr(genai, "Client", factory)
    monkeypatch.setenv("GEMINI_API_KEY", "lib-key-1")

    lib1 = rl_mod.Library(data_root=tmp_path, code_root=RESEARCH_RUNTIME)
    lib2 = rl_mod.Library(data_root=tmp_path, code_root=RESEARCH_RUNTIME)

    mod1 = lib1.module("sales-notes")
    mod2 = lib2.module("tmtb")
    assert mod1 is mod2

    c1 = mod1.get_genai_client()
    c2 = mod2.get_genai_client()
    assert c1 is c2
    assert factory.call_count == 1
    assert len(created) == 1


def test_research_images_reuses_single_genai_client_across_store_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ri_mod = _load_fresh_module("_test_research_images_reuse", RESEARCH_IMAGES_PATH)
    factory, created = _make_genai_client_factory()
    monkeypatch.setattr(genai, "Client", factory)
    monkeypatch.setenv("GEMINI_API_KEY", "img-key-1")

    store1 = ri_mod.ImageStore(tmp_path)
    store2 = ri_mod.ImageStore(tmp_path)

    c1 = store1.client()
    c2 = store2.client()
    assert c1 is c2
    assert factory.call_count == 1
    assert len(created) == 1


def test_market_digest_cli_reuses_single_genai_client_in_concurrent_and_self_test_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    md_mod = _load_fresh_module("_test_market_digest_cli_reuse", MARKET_DIGEST_CLI_PATH)
    factory, created = _make_genai_client_factory()
    monkeypatch.setattr(genai, "Client", factory)
    monkeypatch.setenv("GEMINI_API_KEY", "md-key-1")

    with ThreadPoolExecutor(max_workers=4) as pool:
        clients = list(pool.map(lambda _: md_mod.get_genai_client(), range(8)))

    assert len({id(c) for c in clients}) == 1
    assert factory.call_count == 1

    # Also verify cmd_self_test reuses get_genai_client() instead of constructing a second client.
    monkeypatch.setattr(md_mod, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(md_mod, "DB_PATH", tmp_path / "vectors.db")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")
    output_stub = create_autospec(md_mod.output)
    monkeypatch.setattr(md_mod, "output", output_stub)

    try:
        md_mod.cmd_self_test(
            SimpleNamespace(mail_proxy_stdin=False),
            config={
                "email_sources": {"domains": [], "priority_senders": []},
                "embedding": {"model": "gemini-embedding-2", "dimensions": 3072},
                "sections": [],
            },
        )
    except SystemExit:
        pass
    assert factory.call_count == 1
    assert created[0].models.embed_content.call_count == 1


def test_company_wiki_and_market_digest_share_single_genai_client_and_keep_missing_key_fail(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cw_mod = _load_fresh_module("_test_company_wiki_cli_reuse", COMPANY_WIKI_CLI_PATH)
    md_mod = _load_fresh_module("_test_market_digest_cli_shared", MARKET_DIGEST_CLI_PATH)
    factory, created = _make_genai_client_factory()
    monkeypatch.setattr(genai, "Client", factory)

    # Missing GEMINI_API_KEY preserves each skill's fail(...) JSON output.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    cw_mod.JSON_MODE = True
    with pytest.raises(SystemExit) as exc_cw:
        cw_mod.get_genai_client()
    assert exc_cw.value.code == 1
    cw_payload = json.loads(capsys.readouterr().out)
    assert cw_payload["ok"] is False
    assert cw_payload["error"] == "GEMINI_API_KEY not set"

    md_mod.JSON_MODE = True
    with pytest.raises(SystemExit) as exc_md:
        md_mod.get_genai_client()
    assert exc_md.value.code == 1
    md_payload = json.loads(capsys.readouterr().out)
    assert md_payload["ok"] is False
    assert md_payload["error"] == "GEMINI_API_KEY not set"

    # With GEMINI_API_KEY set, both skills share one single genai.Client via research_images.get_genai_client.
    monkeypatch.setenv("GEMINI_API_KEY", "shared-key-1")
    with ThreadPoolExecutor(max_workers=4) as pool:
        cw_clients = list(pool.map(lambda _: cw_mod.get_genai_client(), range(4)))
        md_clients = list(pool.map(lambda _: md_mod.get_genai_client(), range(4)))

    all_clients = cw_clients + md_clients
    assert len({id(c) for c in all_clients}) == 1
    assert factory.call_count == 1
    assert len(created) == 1


def test_research_host_plist_template_sets_number_of_files_4096() -> None:
    data = plistlib.loads(PLIST_TEMPLATE_PATH.read_bytes())
    assert data["SoftResourceLimits"]["NumberOfFiles"] == 4096
    assert data["HardResourceLimits"]["NumberOfFiles"] == 4096
