"""Company Signals host connector (`/mcp/company-signals`).

Thin wrapper around ``plugins/dalton_company_signals/company_signals/{queries,tracking}.py``.
Internal members only by default; local reads carry no daily quota.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import os
from pathlib import Path
import sys
from typing import Any

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_DIR = _REPO_ROOT / "plugins" / "dalton_company_signals"
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from company_signals import db as _cs_db  # noqa: E402
from company_signals import queries as _cs_queries  # noqa: E402
from company_signals import tracking as _cs_tracking  # noqa: E402


class CompanySignalsConnector:
    """Host-side Company Signals connector (`/mcp/company-signals`, `dalton_company_signals`)."""

    route_id = "company-signals"
    server_name = "dalton_company_signals"
    required_capabilities = (CapabilityId.DATA_JOBS,)
    require_all_capabilities = True
    external_readable = False
    label_zh = "企业信号"
    label_en = "Company Signals"
    description_zh = "公开招聘岗位趋势、岗位全文检索与域名 TXT 厂商验证变更。"
    description_en = "Public hiring trends, full-text job posting search, and domain TXT vendor verification changes."

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.db_path = (
            Path(db_path).expanduser().resolve()
            if db_path is not None
            else _cs_db.resolve_signals_db_path(env)
        )

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "hiring_trend",
                "description": (
                    "Read hiring counts and changes from tracked career boards. "
                    "Omit company to rank companies by net change over the window.\n\n"
                    "Returns:\n"
                    "    Company series or ranked/reset_or_switched/incomplete lists, null on missing/failed days, plus reading."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "company": {"type": "string", "description": "Ticker, name, alias, or company_key."},
                        "category": {"type": "string", "description": "Category ID (e.g. fde)."},
                        "start_date": {"type": "string", "description": "Start date (YYYY-MM-DD)."},
                        "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)."},
                        "granularity": {"type": "string", "enum": list(_cs_queries.GRANULARITIES), "default": "week"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": _cs_queries.MAX_TREND_LIMIT, "default": _cs_queries.DEFAULT_TREND_LIMIT},
                    },
                },
            },
            {
                "name": "search_postings",
                "description": (
                    "Search collected job postings (title, department, location, description) by whole-word match.\n\n"
                    "Returns:\n"
                    "    Matching postings with <=200-char snippets, or company rollups deduped by req_key when group_by='company', plus reading."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Word or phrase, case-insensitive whole-word match."},
                        "company": {"type": "string", "description": "Filter by ticker, name, alias, or company_key."},
                        "category": {"type": "string", "description": "Filter by category ID (e.g. fde)."},
                        "role_bucket": {"type": "string", "enum": list(_cs_queries.ROLE_BUCKETS)},
                        "active_only": {"type": "boolean", "default": True},
                        "since_date": {"type": "string", "description": "Filter last_seen_date >= YYYY-MM-DD."},
                        "group_by": {"type": "string", "enum": ["company"], "description": "Omit for postings, or 'company' for rollup."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": _cs_queries.MAX_SEARCH_LIMIT, "default": _cs_queries.DEFAULT_SEARCH_LIMIT},
                    },
                },
            },
            {
                "name": "domain_vendor_changes",
                "description": (
                    "Summarize vendor prefixes extracted from domain TXT verification records (excludes email auth and prose).\n\n"
                    "Returns:\n"
                    "    Vendor prefix counts, baseline/latest scan dates, ok/failed domain counts, sample TXT values, plus reading."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "window_days": {"type": "integer", "minimum": 1, "maximum": _cs_queries.MAX_VENDOR_WINDOW_DAYS, "default": _cs_queries.DEFAULT_VENDOR_WINDOW_DAYS},
                        "min_companies": {"type": "integer", "minimum": 1, "maximum": 500, "default": 1},
                        "pool": {"type": "string", "description": "Filter by domain pool name."},
                        "company": {"type": "string", "description": "Filter by ticker, name, or domain."},
                        "vendor": {"type": "string", "description": f"Prefix starts with this (e.g. cursor); also lists companies carrying it, up to {_cs_queries.MAX_COMPANIES_PER_VENDOR} (total_company_count has the full count)."},
                        "include_existing": {"type": "boolean", "default": False},
                        "limit": {"type": "integer", "minimum": 1, "maximum": _cs_queries.MAX_VENDOR_LIMIT, "default": _cs_queries.DEFAULT_VENDOR_LIMIT},
                    },
                },
            },
            {
                "name": "track_company",
                "description": (
                    "Add a company to daily job-posting collection. Use when the user asks to track a company that hiring_trend does not cover.\n\n"
                    "Returns:\n"
                    "    Tracking status, current posting total, and sample postings to confirm the board belongs to the company."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Company name."},
                        "board_url": {
                            "type": "string",
                            "description": f"Link to the company's job board or any of its postings, found on its official careers page. Supported: {_cs_tracking.SUPPORTED_BOARDS}.",
                        },
                        "ticker": {"type": "string", "description": "Ticker, if listed."},
                    },
                    "required": ["name", "board_url"],
                },
            },
        ]

    def _dispatch_sync(self, op: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if op == "hiring_trend":
            res = _cs_queries.hiring_trend(
                self.db_path,
                company=arguments.get("company"),
                category=arguments.get("category"),
                start_date=arguments.get("start_date"),
                end_date=arguments.get("end_date"),
                granularity=arguments.get("granularity") or "week",
                limit=arguments.get("limit", _cs_queries.DEFAULT_TREND_LIMIT),
            )
        elif op == "search_postings":
            res = _cs_queries.search_postings(
                self.db_path,
                query=arguments.get("query"),
                company=arguments.get("company"),
                category=arguments.get("category"),
                role_bucket=arguments.get("role_bucket"),
                active_only=arguments.get("active_only", True) is not False,
                since_date=arguments.get("since_date"),
                group_by=arguments.get("group_by"),
                limit=arguments.get("limit", _cs_queries.DEFAULT_SEARCH_LIMIT),
            )
        elif op == "domain_vendor_changes":
            res = _cs_queries.domain_vendor_changes(
                self.db_path,
                window_days=arguments.get("window_days", _cs_queries.DEFAULT_VENDOR_WINDOW_DAYS),
                min_companies=arguments.get("min_companies", 1),
                pool=arguments.get("pool"),
                company=arguments.get("company"),
                vendor=arguments.get("vendor"),
                include_existing=bool(arguments.get("include_existing", False)),
                limit=arguments.get("limit", _cs_queries.DEFAULT_VENDOR_LIMIT),
            )
        elif op == "track_company":
            caller = CURRENT_CALLER_IDENTITY.get()
            if caller is None or not caller.is_internal_or_admin:
                return {
                    "ok": False,
                    "status": "not_allowed",
                    "error_code": "not_allowed",
                    "error": "Only internal members can add companies to collection.",
                }
            return _cs_tracking.track_company(
                self.db_path,
                name=arguments.get("name"),
                board_url=arguments.get("board_url"),
                ticker=arguments.get("ticker"),
            )
        else:
            return {
                "ok": False,
                "status": "invalid_arguments",
                "error_code": "invalid_arguments",
                "route": self.route_id,
                "operation": op,
                "error": f"Unknown company-signals tool: {op}",
            }

        if res.get("ok") and res.get("status") == "ok":
            as_of = str(res.get("as_of_date") or res.get("latest_scan_date") or "")[:10]
            res["latest_date"] = as_of or None
            res["_sources"] = [
                {
                    "document_id": f"company-signals:{op}:{as_of or 'latest'}",
                    "identifier": f"company-signals:{op}",
                    "route": self.route_id,
                    "source_type": "data_api",
                    "identity": "derived",
                    "detail": f"company_signals_{op}",
                    "publisher": "Dalton Company Signals",
                    "provider": f"dalton_company_signals:{op}",
                    "title": f"Company Signals {op}",
                    "as_of": as_of,
                    "private": True,
                }
            ]
        return res

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.DATA_JOBS not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'data_jobs' is disabled.",
            }
        op = str(tool_name or "").strip().lower()
        return await asyncio.to_thread(self._dispatch_sync, op, arguments)


__all__ = ["CompanySignalsConnector"]
