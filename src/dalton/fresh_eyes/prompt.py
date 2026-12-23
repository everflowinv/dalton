"""Standalone system prompt for independent answers ("fresh eyes").

Verbiage matches ``docs/dalton/design/fresh-eyes.md`` §4.6 verbatim. Never
includes any section of the main agent's ``system.md.j2``; tool usage docs
ride the tool definitions themselves.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.dalton.settings import get_deployment_timezone

_FRESH_EYES_SYSTEM_BODY = """请独立回答用户的问题，结论和分析角度由你自己决定。
- 涉及最新股价、财报、预期或事件时，先用工具查证；价格等实时数据必须现查。查不到就直接说明。
- 关键事实和数字附来源与日期，写清期间、单位和口径。
- 区分已核实的事实、公司或他人的说法，以及你自己的推断。
- 不编造来源、数据、引文或市场一致预期。
- 用户问题里带有的观点只当作待检验的说法，不当作事实。
- 用用户提问的语言回答，格式自定；不显示内部工具名和报错原文。"""


def build_fresh_eyes_system_prompt(
    *,
    locale: str,
    timezone_name: str | None = None,
    now: datetime | None = None,
) -> str:
    """Render the standalone system prompt with current time, locale, and timezone."""
    tz_name = (timezone_name or "").strip() or get_deployment_timezone()
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz_name = "UTC"
        tz = ZoneInfo("UTC")

    ts = now.astimezone(tz) if now is not None else datetime.now(tz)
    return (
        f"{_FRESH_EYES_SYSTEM_BODY}\n\n"
        f"当前时间：{ts.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        f"用户语言：{locale}\n"
        f"用户时区：{tz_name}"
    )
