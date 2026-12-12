"""Lane-B round-3 fixes: the previous-close daily-rows memo (#1), the wiki
`allow_similar` override (#2), the sales-notes canonical duplicate field
(#3), and the pinned-dial image fetch (#4, rebinding).

All doubles use `unittest.mock.create_autospec`; no network, no real
Feishu/FMP/yfinance/OpenClaw calls.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pandas as pd
import pytest
import yfinance as yf

from src.dalton.tools import ingest_tools

REPO_ROOT = Path(__file__).resolve().parents[3]
BRIDGE_DIR = REPO_ROOT / "scripts" / "dalton"
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))


USER_ID = "u-1"
WS_ID = "ws-1"


def _run_config(**overrides: Any) -> dict[str, Any]:
    configurable = {
        "user_id": USER_ID,
        "workspace_id": WS_ID,
        "thread_id": "th-1",
        "run_id": "r-1",
    }
    configurable.update(overrides)
    return {"configurable": configurable, "metadata": {}, "tags": [], "callbacks": None}


@pytest.fixture(autouse=True)
def _isolated_prev_close_daily_cache():
    from src.data_client.yfinance import yahoo as _ds

    _ds._clear_prev_close_daily_cache()
    yield
    _ds._clear_prev_close_daily_cache()


# ---------------------------------------------------------------------------
# #1: the (symbol, trading date) daily-rows memo
# ---------------------------------------------------------------------------


def _daily_ticker(frame: pd.DataFrame | None) -> Any:
    ticker = create_autospec(yf.Ticker, instance=True)
    ticker.history.side_effect = (
        lambda *a, **kw: frame if kw.get("period") == "1mo" else pd.DataFrame()
    )
    return ticker


def _frame(closes: list[float]) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(f"2026-10-{20 + i}") for i in range(len(closes))])
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes,
         "Volume": [1_000_000] * len(closes)},
        index=idx,
    )


class TestDailyRowsMemo:
    def test_second_snapshot_within_ttl_skips_the_history_request(self) -> None:
        from src.data_client.yfinance.yahoo import _recent_daily_rows_cached

        frame = _frame([10.0, 10.5, 11.0])
        ticker = _daily_ticker(frame)
        first = _recent_daily_rows_cached("AAA", "2026-10-22", ticker)
        second = _recent_daily_rows_cached("AAA", "2026-10-22", ticker)

        assert first == second == [
            ("2026-10-20", 10.0, 1_000_000),
            ("2026-10-21", 10.5, 1_000_000),
            ("2026-10-22", 11.0, 1_000_000),
        ]
        # One history request served both snapshots.
        assert ticker.history.call_count == 1

    def test_a_new_trading_date_refetches(self) -> None:
        from src.data_client.yfinance.yahoo import _recent_daily_rows_cached

        ticker = _daily_ticker(_frame([10.0, 10.5]))
        _recent_daily_rows_cached("AAA", "2026-10-21", ticker)
        _recent_daily_rows_cached("AAA", "2026-10-22", ticker)
        assert ticker.history.call_count == 2

    def test_expired_entry_refetches(self) -> None:
        import time

        from src.data_client.yfinance import yahoo as yf_ds

        stale_rows = [("2026-10-20", 10.0, 1_000_000)]
        yf_ds._daily_rows_cache[("AAA", "2026-10-21")] = (
            time.monotonic() - yf_ds._DAILY_ROWS_CACHE_TTL_S - 1.0,
            stale_rows,
        )
        ticker = _daily_ticker(_frame([10.0, 10.5]))
        rows = yf_ds._recent_daily_rows_cached("AAA", "2026-10-21", ticker)
        assert ticker.history.call_count == 1  # the stale entry was not served
        assert rows == [
            ("2026-10-20", 10.0, 1_000_000),
            ("2026-10-21", 10.5, 1_000_000),
        ]

    def test_a_failed_fetch_is_never_memoized(self) -> None:
        from src.data_client.yfinance.yahoo import _recent_daily_rows_cached

        ticker = _daily_ticker(None)  # unreadable frame — None rows
        assert _recent_daily_rows_cached("AAA", "2026-10-21", ticker) is None
        assert _recent_daily_rows_cached("AAA", "2026-10-21", ticker) is None
        # An unverifiable quote stays retryable: both calls hit the history API.
        assert ticker.history.call_count == 2


# ---------------------------------------------------------------------------
# #2: allow_similar — a confirmed revision of a similar memo can land
# ---------------------------------------------------------------------------


_BASE_MEMO = "专家表示公司三季度收入增长稳健，资本开支节奏放缓，AI 服务器订单能见度延伸到 2027 年。"
_REVISED_MEMO = _BASE_MEMO + "毛利率环比改善约 1.2 个百分点。"






class TestIngestResearchAllowSimilar:
    @pytest.fixture(autouse=True)
    def _internal_manual_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            ingest_tools,
            "get_user_tier",
            create_autospec(ingest_tools.get_user_tier, return_value="internal"),
        )
        monkeypatch.setattr(
            ingest_tools,
            "verify_workspace_access",
            create_autospec(ingest_tools.verify_workspace_access, return_value={"workspace_id": WS_ID}),
        )
        monkeypatch.setattr(
            ingest_tools,
            "get_workspace_auto_ingest",
            create_autospec(ingest_tools.get_workspace_auto_ingest, return_value=False),
        )
        monkeypatch.setattr(
            ingest_tools,
            "check_and_increment_wiki_ingest_rate_limit",
            create_autospec(
                ingest_tools.check_and_increment_wiki_ingest_rate_limit,
                return_value=(True, 1),
            ),
        )

    @pytest.mark.asyncio
    async def test_confirmed_override_rides_only_the_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.tools import wiki_tools

        bridge = create_autospec(
            wiki_tools.call_bridge_wiki_ingest,
            return_value=(200, {"ok": True, "status": "ingested", "doc_id": 2049}),
        )
        monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", bridge)
        tool = ingest_tools.build_ingest_research_tool(None, allow_home_workspace=False)
        args = {
            "speaker": "expert_or_company",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "content": _REVISED_MEMO,
        }

        # Preview after the duplicate question: the flag never rides a preview.
        await tool.ainvoke({**args, "allow_similar": True}, config=_run_config())
        assert bridge.call_args.args[0].get("allow_similar") is None
        assert bridge.call_args.args[0]["dry_run"] is True

        # The confirmed "ingest anyway" write carries it.
        await tool.ainvoke(
            {**args, "allow_similar": True, "confirm": True}, config=_run_config()
        )
        write_payload = bridge.call_args.args[0]
        assert write_payload["dry_run"] is False
        assert write_payload["allow_similar"] is True

    @pytest.mark.asyncio
    async def test_manual_similar_preview_asks_and_names_the_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Auto-ingest off: a similar-content preview turns into the same
        duplicate_suspected question, so the confirmed retry carries the flag;
        an exact duplicate stays the bridge's plain answer."""
        from src.dalton.tools import wiki_tools

        similar = {"ok": False, "status": "duplicate", "duplicate": True,
                   "duplicate_reason": "similar_content", "existing_filepath": "wiki/a.md"}
        exact = {"ok": False, "status": "duplicate", "duplicate": True,
                 "duplicate_reason": "sha256", "existing_filepath": "wiki/a.md"}
        bridge = create_autospec(wiki_tools.call_bridge_wiki_ingest, return_value=(400, similar))
        monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", bridge)
        tool = ingest_tools.build_ingest_research_tool(None, allow_home_workspace=False)
        args = {
            "speaker": "expert_or_company",
            "target_type": "company",
            "target": "NVDA",
            "content_type": "专家访谈",
            "date": "2026-10-25",
            "content": _REVISED_MEMO,
        }

        out = json.loads(await tool.ainvoke(args, config=_run_config()))
        assert out["status"] == "duplicate_suspected"
        assert "allow_similar=True" in out["question"]

        bridge.return_value = (400, exact)
        out = json.loads(await tool.ainvoke(args, config=_run_config()))
        assert out["status"] == "duplicate"

    @pytest.mark.asyncio
    async def test_auto_ingest_alone_never_carries_the_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Auto-ingest writes without confirm; a model passing allow_similar on
        that path must still get the similarity check (preview and write)."""
        from src.dalton.tools import wiki_tools

        # The class fixture already installed an autospec; flip it to on.
        ingest_tools.get_workspace_auto_ingest.return_value = True
        bridge = create_autospec(
            wiki_tools.call_bridge_wiki_ingest,
            return_value=(200, {"ok": True, "status": "ingested", "doc_id": 2050}),
        )
        monkeypatch.setattr(wiki_tools, "call_bridge_wiki_ingest", bridge)
        tool = ingest_tools.build_ingest_research_tool(None, allow_home_workspace=False)

        await tool.ainvoke(
            {
                "speaker": "expert_or_company",
                "target_type": "company",
                "target": "NVDA",
                "content_type": "专家访谈",
                "date": "2026-10-25",
                "content": _REVISED_MEMO,
                "allow_similar": True,
            },
            config=_run_config(),
        )
        assert bridge.call_count >= 1
        for call in bridge.call_args_list:
            assert "allow_similar" not in call.args[0]

    @pytest.mark.asyncio
    async def test_sales_notes_leg_ignores_the_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "test-admin-token")
        captured: list[httpx.Request] = []
        responses = [
            httpx.Response(200, json={"ok": True, "status": "ingested", "doc_key": "k1"}),
        ]
        real_cls = httpx.AsyncClient

        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return responses.pop(0)

        def _factory(**kwargs: Any):
            return real_cls(transport=httpx.MockTransport(_handler), timeout=kwargs.get("timeout"))

        monkeypatch.setattr(
            ingest_tools.httpx, "AsyncClient", create_autospec(real_cls, side_effect=_factory)
        )
        tool = ingest_tools.build_ingest_research_tool(None, allow_home_workspace=False)
        result = json.loads(
            await tool.ainvoke(
                {
                    "speaker": "sell_side",
                    "institution": "MS",
                    "title": "T",
                    "content": "color",
                    "allow_similar": True,
                    "confirm": True,
                },
                config=_run_config(),
            )
        )
        assert result["ok"] is True
        sent = json.loads(captured[-1].content.decode("utf-8"))
        assert "allow_similar" not in sent


class TestDuplicateQuestionMentionsOverride:
    def test_question_names_the_confirm_and_override_args(self) -> None:
        question = json.loads(
            ingest_tools._duplicate_question(
                "company-wiki",
                {"status": "duplicate", "duplicate": True,
                 "duplicate_reason": "similar_content", "existing_doc_id": 2048},
            )
        )
        assert "confirm=True" in question["question"]
        assert "allow_similar=True" in question["question"]


# ---------------------------------------------------------------------------
# #3: the sales-notes preview's canonical duplicate verdict
# ---------------------------------------------------------------------------








class TestSuspectedDuplicateField:
    def test_tool_reads_only_the_canonical_field(self) -> None:
        assert ingest_tools._suspected_duplicate(
            {"ok": True, "status": "dry_run", "duplicate": True}
        )
        assert ingest_tools._suspected_duplicate({"ok": False, "status": "duplicate"})
        assert not ingest_tools._suspected_duplicate(
            {"ok": True, "status": "dry_run", "duplicate": False}
        )
        # The old un-normalized shape is no longer honored: the bridge owns
        # the normalization, and the tool must not replay it.
        assert not ingest_tools._suspected_duplicate(
            {"ok": True, "status": "dry_run", "cli_preview": {"status": "duplicate"}}
        )


# ---------------------------------------------------------------------------
# #4: the pinned dial keeps Host/SNI on the URL's name
# ---------------------------------------------------------------------------


