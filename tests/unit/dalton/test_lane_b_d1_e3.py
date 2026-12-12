"""Lane-B batch tests: FMP quota surfacing on sector performance (B2), the
sales-notes ingest endpoint's validation (D1), the ingest router's receipt
and auto-ingest flag (D1), and `report_issue` (E3)."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest

SCRIPTS_DALTON = Path(__file__).resolve().parents[3] / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))


_MKT_MOD = "src.tools.market_data.market_overview"


# ---------------------------------------------------------------------- B2

def _spdr_bars(closes_by_day: list[tuple[str, float]]) -> list[dict[str, float | int]]:
    return [
        {
            "time": int(datetime.fromisoformat(f"{day}T16:00:00-04:00").timestamp() * 1000),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1_000,
        }
        for day, close in closes_by_day
    ]


class TestSectorPerformanceQuota:
    @pytest.mark.asyncio
    async def test_dated_call_reports_quota_exhausted_explicitly(self):
        """A dated request answers from daily bars when yfinance has them, and
        surfaces FmpQuotaExhausted when no fallback source can answer."""
        from src.data_client.base import MarketDataSource
        from src.data_client.fmp.fmp_client import FmpQuotaExhausted
        from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
        from src.tools.market_data import market_overview
        from src.tools.market_data.market_overview import fetch_sector_performance

        fmp_src = create_autospec(MarketDataSource, instance=True)
        fmp_src.get_daily.side_effect = FmpQuotaExhausted(datetime(2026, 10, 28, 3, 0))
        yf_src = create_autospec(MarketDataSource, instance=True)

        async def _yf_dated(symbol: str, **kwargs):
            if symbol == "XLK":
                return _spdr_bars([("2026-10-26", 100.0), ("2026-10-27", 101.5)])
            return []

        yf_src.get_daily.side_effect = _yf_dated
        provider = MarketDataProvider(
            [
                ProviderEntry("fmp", fmp_src, {"all"}),
                ProviderEntry("yfinance", yf_src, {"all"}),
            ]
        )
        with patch(
            f"{_MKT_MOD}.get_market_data_provider",
            new=create_autospec(
                market_overview.get_market_data_provider, return_value=provider
            ),
        ):
            content, artifact = await fetch_sector_performance(date="2026-10-27")

        assert artifact["date"] == "2026-10-27"
        assert artifact["sectors"] == [
            {"sector": "Information Technology", "changePercentage": 1.5}
        ]
        assert "| Information Technology | XLK | +1.50% |" in content
        assert {
            call.kwargs["to_date"] for call in yf_src.get_daily.await_args_list
        } == {"2026-10-27"}

        yf_src.get_daily.side_effect = None
        yf_src.get_daily.return_value = []
        with patch(
            f"{_MKT_MOD}.get_market_data_provider",
            new=create_autospec(
                market_overview.get_market_data_provider, return_value=provider
            ),
        ):
            empty_content, empty_artifact = await fetch_sector_performance(
                date="2026-10-27"
            )

        assert "quota is exhausted" in empty_content.lower()
        assert "quota is exhausted" in empty_artifact.get("error", "").lower()
        assert empty_artifact["sectors"] == []

    @pytest.mark.asyncio
    async def test_dateless_call_still_falls_back_to_yfinance_snapshot(self):
        from src.data_client.base import MarketDataSource
        from src.data_client.fmp.fmp_client import FmpQuotaExhausted
        from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry
        from src.tools.market_data import market_overview
        from src.tools.market_data.market_overview import fetch_sector_performance

        fmp_src = create_autospec(MarketDataSource, instance=True)
        fmp_src.get_daily.side_effect = FmpQuotaExhausted(datetime(2026, 10, 28, 3, 0))
        yf_src = create_autospec(MarketDataSource, instance=True)

        async def _yf_daily(symbol: str, **kwargs):
            if symbol == "XLK":
                return _spdr_bars([("2026-10-26", 100.0), ("2026-10-27", 101.5)])
            return []

        yf_src.get_daily.side_effect = _yf_daily
        for entries in (
            [
                ProviderEntry("fmp", fmp_src, {"all"}),
                ProviderEntry("yfinance", yf_src, {"all"}),
            ],
            [ProviderEntry("yfinance", yf_src, {"all"})],
        ):
            provider = MarketDataProvider(entries)
            with patch(
                f"{_MKT_MOD}.get_market_data_provider",
                new=create_autospec(
                    market_overview.get_market_data_provider, return_value=provider
                ),
            ):
                content, artifact = await fetch_sector_performance()

            assert "Information Technology" in content
            assert artifact["sectors"] == [
                {"sector": "Information Technology", "changePercentage": 1.5}
            ]


# ---------------------------------------------------------------------- D1











class TestIngestRouter:
    @pytest.mark.asyncio
    async def test_missing_speaker_asks_the_user_instead_of_guessing(self):
        from src.dalton import access_tiers
        from src.dalton.tools.ingest_tools import build_ingest_research_tool

        tool = build_ingest_research_tool(filesystem_backend=None)
        with patch(
            "src.dalton.tools.ingest_tools.get_user_tier",
            new=create_autospec(access_tiers.get_user_tier, return_value="internal"),
        ):
            result = json.loads(
                await tool.ainvoke({"content": "正文"}, config=_run_config())
            )
        assert result["status"] == "speaker_unknown"
        assert "谁在说" in result["question"]

    @pytest.mark.asyncio
    async def test_receipt_for_auto_ingest_write(self):
        from src.dalton.tools.ingest_tools import _render_ingest_receipt

        receipt = json.loads(
            _render_ingest_receipt(
                "sales-notes",
                {"ok": True, "status": "ingested", "document_id": "manual:abc", "title": "ORCL 3Q26"},
                auto_ingest=True,
                effective_confirm=True,
            )
        )
        assert receipt["auto_ingest"] is True
        assert "sales-notes" in receipt["receipt"]
        assert "manual:abc" in receipt["receipt"]
        assert "ORCL 3Q26" in receipt["receipt"]

    @pytest.mark.asyncio
    async def test_auto_ingest_flag_reads_workspaces_config(self):
        from src.dalton.tools.ingest_tools import get_workspace_auto_ingest
        from src.server.database import workspace as ws_db

        async def fake_get_workspace(ws_id):
            return {"config": {"dalton_auto_ingest": True}} if ws_id == "on" else {"config": {}}

        with patch(
            "src.server.database.workspace.get_workspace",
            new=create_autospec(ws_db.get_workspace, side_effect=fake_get_workspace),
        ):
            assert await get_workspace_auto_ingest("on") is True
            assert await get_workspace_auto_ingest("off") is False


def _run_config(**overrides):
    configurable = {
        "user_id": "u-1",
        "workspace_id": "ws-1",
        "thread_id": "th-1",
        "run_id": "r-1",
    }
    configurable.update(overrides)
    return {"configurable": configurable, "metadata": {}, "tags": [], "callbacks": None}


# ---------------------------------------------------------------------- E3

class TestReportIssue:
    @pytest.mark.asyncio
    async def test_files_the_report_and_returns_a_trackable_ref(self):
        from src.dalton.database import issues as issues_db
        from src.dalton.tools.issue_tools import create_issue_tools

        tool = create_issue_tools()[0]
        with patch(
            "src.dalton.tools.issue_tools.create_report_issue",
            new=create_autospec(
                issues_db.create_report_issue,
                return_value={"ref": "DALTON-20261027-a1b2c3", "issue_id": 7},
            ),
        ):
            payload = json.loads(
                await tool.ainvoke(
                    {"title": "图表标注丢失", "body": "发布后 chart 标注不见了", "severity": "normal"},
                    config=_run_config(),
                )
            )
        assert payload["ok"] is True
        assert payload["ref"] == "DALTON-20261027-a1b2c3"
        assert payload["issue_id"] == 7

    @pytest.mark.asyncio
    async def test_requires_an_authenticated_user(self):
        from src.dalton.tools.issue_tools import create_issue_tools

        tool = create_issue_tools()[0]
        payload = json.loads(
            await tool.ainvoke(
                {"title": "t", "body": "b"}, config=_run_config(user_id="")
            )
        )
        assert payload["ok"] is False

    @pytest.mark.asyncio
    async def test_empty_title_or_body_is_refused(self):
        from src.dalton.tools.issue_tools import create_issue_tools

        tool = create_issue_tools()[0]
        payload = json.loads(
            await tool.ainvoke({"title": "  ", "body": "b"}, config=_run_config())
        )
        assert payload["ok"] is False
