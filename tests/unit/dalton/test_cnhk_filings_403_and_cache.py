"""Targeted unit tests for lane 651: CN/HK filings 403 classification, zero-page failure, stock-list cache & retry."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys
import types
from typing import Any
from unittest.mock import create_autospec

import pytest
import requests

from src.dalton.capabilities import CapabilityId

REPO_ROOT = Path(__file__).resolve().parents[3]
RESEARCH_RUNTIME = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
CNHK_SKILL_DIR = RESEARCH_RUNTIME / "skills" / "cn-hk-findata"
FETCH_ANN_PATH = CNHK_SKILL_DIR / "fetch_announcements.py"
ADAPTER_PATH = CNHK_SKILL_DIR / "scripts" / "financemcp_adapter.py"

if str(RESEARCH_RUNTIME) not in sys.path:
    sys.path.insert(0, str(RESEARCH_RUNTIME))

import legacy_shared  # noqa: E402
from host_connectors.cnhk import CnHkConnector  # noqa: E402
from host_connectors.estimates import EstimatesConnector  # noqa: E402


def _load_fetch_announcements(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    for mod_name in ("fitz", "pytesseract"):
        if mod_name not in sys.modules and importlib.util.find_spec(mod_name) is None:
            monkeypatch.setitem(
                sys.modules,
                mod_name,
                create_autospec(types.ModuleType, instance=True),
            )
    spec = importlib.util.spec_from_file_location("test_651_fetch_announcements", FETCH_ANN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_adapter() -> Any:
    scripts_dir = str(CNHK_SKILL_DIR / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec = importlib.util.spec_from_file_location("test_651_financemcp_adapter", ADAPTER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_response(
    *,
    json_value: Any = None,
    status_code: int = 200,
    raise_exc: Exception | None = None,
) -> Any:
    resp = create_autospec(requests.Response, instance=True)
    resp.status_code = status_code
    if raise_exc is not None:
        resp.raise_for_status.side_effect = raise_exc
    else:
        resp.raise_for_status.return_value = None
    resp.json.return_value = json_value
    return resp


def _http_error(status_code: int, reason: str) -> requests.HTTPError:
    resp = _make_response(status_code=status_code)
    return requests.HTTPError(f"{status_code} Client Error: {reason}", response=resp)


# ---------------------------------------------------------------------------
# Item 1: 403 -> rate_limited ONLY for cninfo filings pagination;
#         other routes (estimates, cn-hk ask) keep 403 as upstream_auth_error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_403_stays_auth_error_for_shared_routes_and_rate_limited_only_for_cninfo_filings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    adapter_mod = _load_adapter()

    # Shared classifier keeps 403 / forbidden / 401 as upstream_auth_error.
    assert legacy_shared.classify_financial_error("HTTPError: 403 Client Error: Forbidden") == (
        "upstream_auth_error",
        "upstream_error",
    )
    assert legacy_shared.classify_financial_error("request forbidden by upstream") == (
        "upstream_auth_error",
        "upstream_error",
    )
    assert legacy_shared.classify_financial_error("HTTPError: 401 Client Error: Unauthorized") == (
        "upstream_auth_error",
        "upstream_error",
    )
    # Consolidated single rule: adapter imports legacy_shared.classify_financial_error directly.
    assert not hasattr(adapter_mod, "_classify_intent_error_code")
    assert adapter_mod.classify_financial_error is legacy_shared.classify_financial_error

    # Cninfo filings pagination translates HTTP 403 via single _is_http_403 helper into
    # a rate-limited page_error that naturally classifies as upstream_rate_limited.
    exc_403 = _http_error(403, "Forbidden")
    assert fa_mod._is_http_403(exc_403) is True
    assert fa_mod._is_http_403(_http_error(401, "Unauthorized")) is False
    page_err = fa_mod._summarize_page_error(exc_403)
    assert page_err.lower().startswith("rate limited")
    assert legacy_shared.classify_financial_error(page_err) == (
        "upstream_rate_limited",
        "rate_limited",
    )
    assert fa_mod.error_hint(page_err) == legacy_shared.CNINFO_RATE_LIMITED_HINT
    assert fa_mod.error_hint("HTTPError: 403 Client Error: Forbidden") != (
        legacy_shared.CNINFO_RATE_LIMITED_HINT
    )

    async def _runner_proto(cmd: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    # Estimates route: 403 remains upstream_auth_error and never gets cninfo hint.
    est_payload = {"ok": False, "error": "403 Forbidden: insufficient permissions"}
    est_runner = create_autospec(
        _runner_proto,
        return_value=(1, json.dumps(est_payload).encode("utf-8"), b""),
    )
    est_conn = EstimatesConnector(code_root=RESEARCH_RUNTIME, runner=est_runner)
    est_res = await est_conn.call_tool(
        "consensus",
        {"ticker": "AAPL"},
        active_caps=frozenset({CapabilityId.ESTIMATES}),
    )
    assert est_res["ok"] is False
    assert est_res["error_code"] == "upstream_auth_error"
    assert est_res["status"] == "upstream_error"
    assert "hint" not in est_res

    # Estimates partial section error dict with 403 also stays upstream_auth_error.
    est_section_payload = {
        "ok": True,
        "ticker": "AAPL",
        "price_targets": {"error": "HTTP Error 403: Forbidden"},
    }
    est_sec_runner = create_autospec(
        _runner_proto,
        return_value=(0, json.dumps(est_section_payload).encode("utf-8"), b""),
    )
    est_sec_conn = EstimatesConnector(code_root=RESEARCH_RUNTIME, runner=est_sec_runner)
    est_sec_res = await est_sec_conn.call_tool(
        "consensus",
        {"ticker": "AAPL"},
        active_caps=frozenset({CapabilityId.ESTIMATES}),
    )
    assert est_sec_res["ok"] is True
    assert est_sec_res["data"]["price_targets"]["error_code"] == "upstream_auth_error"

    # cn-hk/ask route: 403 stays upstream_auth_error; 429 is rate_limited without cninfo hint.
    for raw_err, expected_code, expected_status in (
        ("HTTP Error 403: Forbidden", "upstream_auth_error", "upstream_error"),
        ("HTTP Error 429: Too Many Requests", "upstream_rate_limited", "rate_limited"),
    ):
        ask_runner = create_autospec(
            _runner_proto,
            return_value=(1, json.dumps({"ok": False, "error": raw_err}).encode("utf-8"), b""),
        )
        ask_conn = CnHkConnector(code_root=RESEARCH_RUNTIME, runner=ask_runner)
        ask_res = await ask_conn.call_tool(
            "ask",
            {"ticker": "600519", "query": "600519 营收"},
            active_caps=frozenset({CapabilityId.CN_HK}),
        )
        assert ask_res["ok"] is False
        assert ask_res["error_code"] == expected_code
        assert ask_res["status"] == expected_status
        assert ask_res.get("hint") != legacy_shared.CNINFO_RATE_LIMITED_HINT


# ---------------------------------------------------------------------------
# Item 2: zero pages fetched with page_error -> ok=False & safe status
#         (rate_limited) with error_code=upstream_rate_limited;
#         partial pages fetched keeps ok=True & status="partial"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_page_403_returns_ok_false_with_rate_limited_status_and_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    sleep_mock = create_autospec(fa_mod.time.sleep, return_value=None)
    monkeypatch.setattr(fa_mod.time, "sleep", sleep_mock)

    def _fake_get(url: str, headers: Any = None, timeout: float = 15.0) -> Any:
        assert url.endswith("/new/data/szse_stock.json")
        return _make_response(json_value={"stockList": [{"code": "600519", "orgId": "gssh0600519"}]})

    post_calls: list[dict[str, Any]] = []

    def _fake_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        post_calls.append({"url": url, "data": dict(data or {})})
        return _make_response(status_code=403, raise_exc=_http_error(403, "Forbidden"))

    monkeypatch.setattr(fa_mod.requests, "get", create_autospec(requests.get, side_effect=_fake_get))
    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_fake_post))

    script_out = fa_mod.fetch_announcements(
        "600519",
        limit=10,
        max_pages=2,
        date_from="2026-12-15",
        date_to="2026-12-15",
    )
    assert script_out["ok"] is False
    assert script_out["pages_fetched"] == 0
    assert script_out["status"] == "rate_limited"
    assert script_out["error_code"] == "upstream_rate_limited"
    assert script_out["page_error"].lower().startswith("rate limited")
    assert script_out["hint"] == "请求过多被巨潮暂时拦截，降低频率稍后重试"
    # Retried exactly once after waiting on 403.
    assert sleep_mock.call_count == 1
    assert sleep_mock.call_args.args == (fa_mod.CNINFO_403_RETRY_DELAY_S,)
    assert len(post_calls) == 2

    async def _runner_proto(cmd: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    runner = create_autospec(
        _runner_proto,
        return_value=(0, json.dumps(script_out, ensure_ascii=False).encode("utf-8"), b""),
    )
    conn = CnHkConnector(code_root=RESEARCH_RUNTIME, runner=runner)
    res = await conn.call_tool(
        "filings",
        {"ticker": "600519", "start": "2026-12-15", "end": "2026-12-15", "limit": 10},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )
    assert res["ok"] is False
    assert res["status"] == "rate_limited"
    assert res["error_code"] == "upstream_rate_limited"
    assert res["hint"] == "请求过多被巨潮暂时拦截，降低频率稍后重试"
    assert res["pages_fetched"] == 0
    assert res["page_error"] == "upstream_rate_limited"


@pytest.mark.asyncio
async def test_partial_pages_on_page2_403_keeps_partial_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    sleep_mock = create_autospec(fa_mod.time.sleep, return_value=None)
    monkeypatch.setattr(fa_mod.time, "sleep", sleep_mock)

    monkeypatch.setattr(
        fa_mod.requests,
        "get",
        create_autospec(
            requests.get,
            return_value=_make_response(
                json_value={"stockList": [{"code": "600519", "orgId": "gssh0600519"}]}
            ),
        ),
    )
    ts_ms = int(dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp() * 1000)

    def _fake_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        page_num = int((data or {}).get("pageNum", 1))
        if page_num == 1:
            return _make_response(
                json_value={
                    "announcements": [
                        {
                            "announcementTitle": f"公告-{i}",
                            "announcementTime": ts_ms,
                            "adjunctUrl": f"finalpage/2026-12-15/{i}.PDF",
                            "announcementId": str(1000 + i),
                        }
                        for i in range(30)
                    ],
                    "hasMore": True,
                    "totalAnnouncement": 45,
                }
            )
        return _make_response(status_code=403, raise_exc=_http_error(403, "Forbidden"))

    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_fake_post))

    script_out = fa_mod.fetch_announcements(
        "600519",
        limit=50,
        max_pages=2,
        date_from="2026-12-15",
        date_to="2026-12-15",
    )
    assert script_out["ok"] is True
    assert script_out["pages_fetched"] == 1
    assert script_out["count"] == 30
    assert script_out["has_more"] is True
    assert script_out["next_page"] == 2
    assert sleep_mock.call_count == 1

    async def _runner_proto(cmd: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    runner = create_autospec(
        _runner_proto,
        return_value=(0, json.dumps(script_out, ensure_ascii=False).encode("utf-8"), b""),
    )
    conn = CnHkConnector(code_root=RESEARCH_RUNTIME, runner=runner)
    res = await conn.call_tool(
        "filings",
        {"ticker": "600519", "start": "2026-12-15", "end": "2026-12-15", "limit": 50},
        active_caps=frozenset({CapabilityId.CN_HK}),
    )
    assert res["ok"] is True
    assert res["status"] == "partial"
    assert res["pages_fetched"] == 1
    assert res["page_error"] == "upstream_rate_limited"
    assert len(res["rows"]) == 30


# ---------------------------------------------------------------------------
# Item 3: stock-list cache hit, stale refresh, topSearch fallback & 403 retry recovery
# ---------------------------------------------------------------------------


def test_org_id_stock_list_cache_hit_and_fallback_to_top_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    get_urls: list[str] = []
    post_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_get(url: str, headers: Any = None, timeout: float = 15.0) -> Any:
        get_urls.append(url)
        if url.endswith("szse_stock.json"):
            return _make_response(
                json_value={
                    "stockList": [
                        {"code": "600519", "orgId": "gssh0600519"},
                        {"code": "000001", "orgId": "gssz0000001"},
                    ]
                }
            )
        if url.endswith("hke_stock.json"):
            return _make_response(
                json_value={"stockList": [{"code": "00700", "orgId": "9900000700"}]}
            )
        raise AssertionError(f"unexpected URL: {url}")

    def _fake_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 15.0,
    ) -> Any:
        post_calls.append((url, dict(data or {})))
        return _make_response(json_value=[{"orgId": "gssh0688999"}])

    monkeypatch.setattr(fa_mod.requests, "get", create_autospec(requests.get, side_effect=_fake_get))
    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_fake_post))

    hdrs = {"User-Agent": "Mozilla/5.0"}
    # 1. First A-share call downloads szse_stock.json and writes local cache; zero topSearch calls.
    assert fa_mod.get_org_id("600519", hdrs) == "gssh0600519"
    assert len(get_urls) == 1 and get_urls[0].endswith("/new/data/szse_stock.json")
    assert post_calls == []

    # 2. Second A-share call hits local cache directly; zero additional GET or topSearch calls.
    fa_mod._ORG_ID_MEM_CACHE.clear()
    assert fa_mod.get_org_id("000001", hdrs) == "gssz0000001"
    assert len(get_urls) == 1
    assert post_calls == []

    # 3. HK stock reads hke_stock.json and caches it separately.
    assert fa_mod.get_org_id("00700", hdrs) == "9900000700"
    assert len(get_urls) == 2 and get_urls[1].endswith("/new/data/hke_stock.json")
    assert post_calls == []

    # 4. Ticker missing from stock list falls back to single topSearch query.
    assert fa_mod.get_org_id("688999", hdrs) == "gssh0688999"
    assert len(post_calls) == 1
    assert post_calls[0][0] == fa_mod.SEARCH_URL
    assert post_calls[0][1]["keyWord"] == "688999"

    # 5. Yesterday's stale cache file triggers a refresh.
    cache_file = fa_mod._org_id_cache_path("a")
    cache_file.write_text(
        json.dumps({"date": "2020-01-01", "stocks": {"600519": "stale_org"}}),
        encoding="utf-8",
    )
    fa_mod._ORG_ID_MEM_CACHE.clear()
    assert fa_mod.get_org_id("600519", hdrs) == "gssh0600519"
    assert len(get_urls) == 3


def test_org_id_cache_reuses_data_fallback_state_dir_without_mkdir_on_resolve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fresh_home = tmp_path / "fresh_home"
    fa_mod = _load_fetch_announcements(monkeypatch, fresh_home)
    import data_fallback

    expected_dir = data_fallback.resolve_state_dir()
    assert expected_dir == fresh_home.resolve() / "state" / "cn-hk-findata"
    assert data_fallback._resolve_state_file() == expected_dir / "source_health.json"
    assert fa_mod._org_id_cache_path("a") == expected_dir / "cninfo_a_stock.json"
    assert not expected_dir.exists()


def test_cold_cache_slow_stock_list_download_uses_short_timeout_and_preserves_page_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    fake_now = [1000.0]

    def _clock() -> float:
        return fake_now[0]

    get_timeouts: list[float] = []
    post_records: list[tuple[str, float]] = []
    ts_ms = int(dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp() * 1000)

    def _slow_stock_list_get(url: str, headers: Any = None, timeout: float = 15.0) -> Any:
        del url, headers
        get_timeouts.append(float(timeout))
        fake_now[0] += float(timeout)
        raise requests.Timeout("stock list download timed out")

    def _fake_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        del data, headers
        post_records.append((url, float(timeout)))
        if url == fa_mod.SEARCH_URL:
            fake_now[0] += 6.0
            return _make_response(json_value=[{"orgId": "gssh0600519"}])
        fake_now[0] += 1.0
        return _make_response(
            json_value={
                "announcements": [
                    {
                        "announcementTitle": "2026年半年度报告",
                        "announcementTime": ts_ms,
                        "adjunctUrl": "finalpage/2026-12-15/ir.PDF",
                        "announcementId": "9002",
                    }
                ],
                "hasMore": False,
                "totalAnnouncement": 1,
            }
        )

    monkeypatch.setattr(fa_mod.requests, "get", create_autospec(requests.get, side_effect=_slow_stock_list_get))
    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_fake_post))

    out = fa_mod.fetch_announcements(
        "600519",
        limit=10,
        max_pages=1,
        date_from="2026-12-15",
        date_to="2026-12-15",
        clock=_clock,
    )
    assert out["ok"] is True
    assert out["pages_fetched"] == 1
    assert out["count"] == 1
    # Stock list download is capped at the short dedicated timeout (5s), not 15s.
    assert get_timeouts == [fa_mod.CNINFO_STOCK_LIST_TIMEOUT_S]
    assert fa_mod.CNINFO_STOCK_LIST_TIMEOUT_S < fa_mod.CNINFO_ORG_ID_TIMEOUT_S
    # Fallback topSearch runs with remaining org_id budget and page 1 finishes well within 20s.
    assert post_records[0][0] == fa_mod.SEARCH_URL
    assert post_records[0][1] == pytest.approx(
        fa_mod.CNINFO_ORG_ID_TIMEOUT_S - fa_mod.CNINFO_STOCK_LIST_TIMEOUT_S
    )
    assert post_records[1][0] == fa_mod.ANN_URL
    assert fake_now[0] - 1000.0 == pytest.approx(12.0)


def test_page_403_retries_once_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    sleep_mock = create_autospec(fa_mod.time.sleep, return_value=None)
    monkeypatch.setattr(fa_mod.time, "sleep", sleep_mock)
    monkeypatch.setattr(
        fa_mod.requests,
        "get",
        create_autospec(
            requests.get,
            return_value=_make_response(
                json_value={"stockList": [{"code": "600519", "orgId": "gssh0600519"}]}
            ),
        ),
    )

    attempts = {"n": 0}
    ts_ms = int(dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))).timestamp() * 1000)

    def _flaky_403_post(
        url: str,
        data: dict[str, Any] | None = None,
        headers: Any = None,
        timeout: float = 20.0,
    ) -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _make_response(status_code=403, raise_exc=_http_error(403, "Forbidden"))
        return _make_response(
            json_value={
                "announcements": [
                    {
                        "announcementTitle": "2026年年度报告",
                        "announcementTime": ts_ms,
                        "adjunctUrl": "finalpage/2026-12-15/ar.PDF",
                        "announcementId": "9001",
                    }
                ],
                "hasMore": False,
                "totalAnnouncement": 1,
            }
        )

    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_flaky_403_post))

    out = fa_mod.fetch_announcements(
        "600519",
        limit=10,
        max_pages=1,
        date_from="2026-12-15",
        date_to="2026-12-15",
    )
    assert out["ok"] is True
    assert out["pages_fetched"] == 1
    assert out["count"] == 1
    assert "page_error" not in out
    assert attempts["n"] == 2
    assert sleep_mock.call_count == 1


def test_short_org_id_budget_still_falls_back_to_top_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    fake_now = [1000.0]
    get_timeouts: list[float] = []
    post_timeouts: list[float] = []

    def _slow_stock_list_get(url: str, headers: Any = None, timeout: float = 15.0) -> Any:
        del url, headers
        get_timeouts.append(float(timeout))
        fake_now[0] += float(timeout)
        raise requests.Timeout("stock list download timed out")

    def _fake_post(url: str, data: dict[str, Any] | None = None, headers: Any = None, timeout: float = 20.0) -> Any:
        del url, data, headers
        post_timeouts.append(float(timeout))
        return _make_response(json_value=[{"orgId": "gssh0600519"}])

    monkeypatch.setattr(fa_mod.requests, "get", create_autospec(requests.get, side_effect=_slow_stock_list_get))
    monkeypatch.setattr(fa_mod.requests, "post", create_autospec(requests.post, side_effect=_fake_post))

    org_id = fa_mod.get_org_id("600519", {}, timeout=5.0, clock=lambda: fake_now[0])
    assert org_id == "gssh0600519"
    assert get_timeouts == [pytest.approx(2.5)]
    assert post_timeouts == [pytest.approx(2.5)]


def test_error_hint_only_uses_cninfo_rate_limit_hint_for_page_403(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fa_mod = _load_fetch_announcements(monkeypatch, tmp_path)
    assert fa_mod.error_hint(fa_mod.CNINFO_403_PAGE_ERROR) == fa_mod.CNINFO_RATE_LIMITED_HINT
    pdf_hint = fa_mod.error_hint("403 Client Error: Forbidden for url: https://static.cninfo.com.cn/x.PDF")
    assert pdf_hint != fa_mod.CNINFO_RATE_LIMITED_HINT
    assert "请求被拒绝" in pdf_hint
