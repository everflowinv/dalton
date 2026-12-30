"""Pure capability enums, static metadata, env parsers, and control-key constants."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from src.dalton.profile import (
    FALSY_ENV_VALUES,
    DeploymentProfile,
    parse_env_bool,
    resolve_profile,
)

logger = logging.getLogger("src.dalton.capabilities")

# Sentinel marking core-universal tools, routes, and background loops that do
# not require any optional capability.
CORE_CAPABILITY: None = None


HOST_PLATFORM_MACOS = "macos"
HOST_PLATFORM_LINUX = "linux"
HOST_PLATFORM_UNKNOWN = "unknown"
VALID_HOST_PLATFORMS: frozenset[str] = frozenset({HOST_PLATFORM_MACOS, HOST_PLATFORM_LINUX})


def resolve_host_platform(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the deployment host platform (``macos`` | ``linux``) from ``DALTON_HOST_PLATFORM``.

    Container ``sys.platform`` has zero influence on the result:
    - Explicit ``DALTON_HOST_PLATFORM``: ``macos`` (or ``darwin``) -> ``"macos"``;
      ``linux`` -> ``"linux"``; any unrecognized non-empty value logs a warning
      and returns ``"unknown"`` (fail-closed for macOS-only capabilities).
    - When unset or blank: ``DeploymentProfile.EVERFLOW`` defaults to ``"macos"``
      and ``DeploymentProfile.CORE`` defaults to ``"linux"``.
    """
    env = os.environ if environ is None else environ
    raw = env.get("DALTON_HOST_PLATFORM")
    if raw is not None and raw.strip():
        cleaned = raw.strip().lower()
        if cleaned in (HOST_PLATFORM_MACOS, "darwin"):
            return HOST_PLATFORM_MACOS
        if cleaned == HOST_PLATFORM_LINUX:
            return HOST_PLATFORM_LINUX
        logger.warning(
            "Unrecognized DALTON_HOST_PLATFORM=%r; treating host platform as %r (fail-closed for macOS-only capabilities).",
            raw,
            HOST_PLATFORM_UNKNOWN,
        )
        return HOST_PLATFORM_UNKNOWN

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    return HOST_PLATFORM_MACOS if active_profile is DeploymentProfile.EVERFLOW else HOST_PLATFORM_LINUX


class CapabilityId(StrEnum):
    """Optional Dalton capabilities gated at deployment time."""

    ALPHAENGINE = "alphaengine"  # 卖方研报与纪要（独立研究连接器，需 macOS 宿主）
    GUIDEPOINT = "guidepoint"  # 专家访谈库（独立研究连接器）
    COMPANY_WIKI = "company_wiki"  # 内部 Wiki 读写（开源研究宿主连接器）
    SALES_NOTES = "sales_notes"  # 销售纪要检索与入库（独立研究连接器）
    TMTB = "tmtb"  # TMT 总结库（独立研究连接器）
    FUNDA_AI = "funda_ai"  # FUNDA AI 研究库（独立研究连接器）
    BBG = "bbg"  # 彭博终端导出只读数据序列（独立研究连接器）
    ESTIMATES = "estimates"  # 卖方一致预期与隐含估值快照（独立研究连接器）
    CN_HK = "cn_hk"  # 港 A 股公告、问答与备用行情（独立研究连接器）
    COMMUNITY_SOURCES = "community_sources"  # 社区来源：雪球、员工评论、last30days、X 时间线
    FEISHU_DOCS = "feishu_docs"  # 飞书文档/知识空间读写（依赖 channel_gateway）
    TRANSCRIPTION = "transcription"  # 语音转写（独立转写服务 + 转写专用存储）
    CHANNEL_GATEWAY = "channel_gateway"  # 多渠道网关总开关
    CHANNEL_FEISHU = "channel_feishu"  # 飞书卡片与群绑定（依赖 channel_gateway）
    CHANNEL_DISCORD = "channel_discord"  # Discord 频道与私信（依赖 channel_gateway）
    CHANNEL_WEIXIN = "channel_weixin"  # 微信扫码与机器人绑定（依赖 channel_gateway）
    CONVERSATION_ARCHIVE = "conversation_archive"  # 历史团队对话归档检索
    DATA_JOBS = "data_jobs"  # 确定性定时数据采集任务与看板源
    FUND_AUTOMATIONS = "fund_automations"  # 内部定时简报模板、市场摘要与播客周报工具
    PROBLEM_REPORTS = "problem_reports"  # 内部运行问题工单上报工具（report_issue）
    NATIVE_OAUTH_SYNC = "native_oauth_sync"  # 私有订阅 OAuth 模型目录与同步面板
    COLLEAGUE_SHARING = "colleague_sharing"  # 同事工作区共享与 Agent 跨区访问
    GOOGLE_CALENDAR = "google_calendar"  # 个人 Google 日历 OAuth 连接与对话工具（查看日程，确认后新建、修改、删除）
    FEISHU_CALENDAR = "feishu_calendar"  # 个人飞书日历 OAuth 连接与对话工具（查看日程，确认后新建、修改、删除）
    FEISHU_MAIL = "feishu_mail"  # 个人飞书邮箱 OAuth 连接与对话工具
    GOOGLE_GMAIL = "google_gmail"  # 个人 Gmail OAuth 连接与对话工具
    UPSTREAM_RESEARCH_SKILLS = "upstream_research_skills"  # 上游 langalpha-research 技能包与上游 onboarding（Core 默认开，Everflow 默认关）
    MCP_GATEWAY = "mcp_gateway"  # 远程 MCP 网关（OAuth 2.1 授权层与 /mcp 端点，默认关闭）
    COMPUTER_CLI = "computer_cli"  # 沙箱内 la 命令行（两种形态默认开启）
    OWN_COMPUTERS = "own_computers"  # 成员连接自己的电脑（两种形态默认关闭）


@dataclass(frozen=True)
class CapabilitySpec:
    """Static metadata describing one optional capability."""

    id: CapabilityId
    description: str
    depends_on: tuple[CapabilityId, ...] = ()
    everflow_default: bool = True
    core_default: bool = False
    # "<module>:<attribute>" of the channel's card sender (src/dalton/channels/card_sender.py).
    card_sender: str | None = None

    @property
    def env_var(self) -> str:
        """Canonical explicit override env var (``DALTON_CAP_<NAME>``)."""
        return f"DALTON_CAP_{self.id.value.upper()}"


_RAW_CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    CapabilitySpec(
        id=CapabilityId.ALPHAENGINE,
        description="卖方研报与纪要（独立研究连接器，需 macOS 宿主）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GUIDEPOINT,
        description="专家访谈库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COMPANY_WIKI,
        description="内部 Wiki 读写（开源研究宿主连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=True,
    ),
    CapabilitySpec(
        id=CapabilityId.SALES_NOTES,
        description="销售纪要检索与入库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.TMTB,
        description="TMT 总结库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FUNDA_AI,
        description="FUNDA AI 研究库（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.BBG,
        description="彭博终端导出只读数据序列（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.ESTIMATES,
        description="卖方一致预期与隐含估值快照（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CN_HK,
        description="港 A 股公告、财务问答与备用行情（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COMMUNITY_SOURCES,
        description="社区来源：雪球、员工评论、last30days、X 时间线（独立研究连接器）",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_DOCS,
        description="飞书文档/知识空间读写（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.TRANSCRIPTION,
        description="语音转写（独立转写服务 + 转写专用存储）",
        depends_on=(),
        everflow_default=False,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_GATEWAY,
        description="多渠道网关总开关",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_FEISHU,
        description="飞书卡片与群绑定（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
        card_sender="src.dalton.channels.feishu:SENDER",
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_DISCORD,
        description="Discord 频道与私信（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CHANNEL_WEIXIN,
        description="微信扫码与机器人绑定（依赖 channel_gateway）",
        depends_on=(CapabilityId.CHANNEL_GATEWAY,),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.CONVERSATION_ARCHIVE,
        description="历史团队对话归档检索",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.DATA_JOBS,
        description="确定性定时数据采集任务与看板源",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FUND_AUTOMATIONS,
        description="内部定时简报模板、市场摘要与播客周报工具",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.PROBLEM_REPORTS,
        description="内部运行问题工单上报工具（report_issue）",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.NATIVE_OAUTH_SYNC,
        description="私有订阅 OAuth 模型目录与同步面板",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COLLEAGUE_SHARING,
        description="同事工作区共享与 Agent 跨区访问",
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GOOGLE_CALENDAR,
        description="个人 Google 日历连接：查看日程，经本人确认后新建、修改或删除日程",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_CALENDAR,
        description="个人飞书日历连接：查看日程，经本人确认后新建、修改或删除日程",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.FEISHU_MAIL,
        description="个人飞书邮箱连接与邮件检索收发",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.GOOGLE_GMAIL,
        description="个人 Gmail 连接与读信建草稿",
        depends_on=(),
        everflow_default=True,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.UPSTREAM_RESEARCH_SKILLS,
        description="上游 langalpha-research 研究技能包与上游 onboarding（独立核心安装默认开启，Everflow 生产默认关闭）",
        depends_on=(),
        everflow_default=False,
        core_default=True,
    ),
    CapabilitySpec(
        id=CapabilityId.MCP_GATEWAY,
        description="远程 MCP 网关（OAuth 2.1 授权层、授权管理与 /mcp 端点，默认关闭）",
        depends_on=(),
        everflow_default=False,
        core_default=False,
    ),
    CapabilitySpec(
        id=CapabilityId.COMPUTER_CLI,
        description="沙箱内 la 命令行（两种形态默认开启；应急设为 DALTON_CAP_COMPUTER_CLI=false）",
        depends_on=(),
        everflow_default=True,
        core_default=True,
    ),
    CapabilitySpec(
        id=CapabilityId.OWN_COMPUTERS,
        description="成员连接自己的电脑来运行工作区（两种形态默认关闭，设 DALTON_CAP_OWN_COMPUTERS=true 打开）",
        depends_on=(),
        everflow_default=False,
        core_default=False,
    ),
)

CAPABILITY_SPECS: Mapping[CapabilityId, CapabilitySpec] = MappingProxyType(
    {spec.id: spec for spec in _RAW_CAPABILITY_SPECS}
)


def _parse_explicit_cap_env(name: str, raw: str | None) -> bool | None:
    """Parse ``DALTON_CAP_<NAME>``; returns ``None`` when unset or blank."""
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if parse_env_bool(cleaned):
        return True
    if cleaned in FALSY_ENV_VALUES:
        return False
    logger.warning(
        "Unrecognized boolean value for %s=%r; treating capability as disabled (fail-closed).",
        name,
        raw,
    )
    return False


def _is_concrete_url_env(raw: str | None) -> bool:
    """Return True when a URL env var holds a non-empty value (not an unexpanded ``${...}``)."""
    if raw is None:
        return False
    cleaned = raw.strip()
    if not cleaned:
        return False
    if cleaned.startswith("${") and cleaned.endswith("}"):
        return False
    return True


PERSONAL_INTEGRATION_CAPABILITIES: tuple[CapabilityId, ...] = (
    CapabilityId.GOOGLE_CALENDAR,
    CapabilityId.FEISHU_CALENDAR,
    CapabilityId.FEISHU_MAIL,
    CapabilityId.GOOGLE_GMAIL,
)

_PERSONAL_INTEGRATION_CAP_MAP: Mapping[tuple[str, str], CapabilityId] = MappingProxyType(
    {
        ("google", "calendar"): CapabilityId.GOOGLE_CALENDAR,
        ("feishu", "calendar"): CapabilityId.FEISHU_CALENDAR,
        ("feishu", "mail"): CapabilityId.FEISHU_MAIL,
        ("google", "mail"): CapabilityId.GOOGLE_GMAIL,
    }
)


def personal_integration_capability(provider: str, service: str) -> CapabilityId | None:
    """Map ``(provider, service)`` to its single personal integration ``CapabilityId`` (§6)."""
    return _PERSONAL_INTEGRATION_CAP_MAP.get(
        (str(provider or "").strip().lower(), str(service or "").strip().lower())
    )


# ---------------------------------------------------------------------------
# Built-in MCP server & data-map route capability bindings
# ---------------------------------------------------------------------------

CapabilityRequirement = CapabilityId | tuple[CapabilityId, ...] | None

# Internal research source capabilities that may power `dalton_research_all` (OR semantics).
INTERNAL_RESEARCH_CAPABILITIES: tuple[CapabilityId, ...] = (
    CapabilityId.COMPANY_WIKI,
    CapabilityId.SALES_NOTES,
    CapabilityId.TMTB,
    CapabilityId.FUNDA_AI,
    CapabilityId.GUIDEPOINT,
    CapabilityId.ALPHAENGINE,
)

def is_capability_requirement_satisfied(
    req: CapabilityRequirement,
    active: frozenset[CapabilityId],
) -> bool:
    """Evaluate a capability binding: ``None`` -> True; single -> AND; tuple -> OR (any enabled)."""
    if req is None:
        return True
    if isinstance(req, tuple):
        return any(cap in active for cap in req)
    return req in active


# Profile and capability control keys that MUST reside exclusively in
# the shared repository `.env` (never in host service credential files).
CAPABILITY_CONTROL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_HOST_PLATFORM",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
    }
)


def is_capability_control_env_key(key: str | None) -> bool:
    """Return True if ``key`` controls deployment profile or capabilities."""
    cleaned = str(key or "").strip()
    if not cleaned:
        return False
    return cleaned in CAPABILITY_CONTROL_ENV_KEYS or cleaned.startswith("DALTON_CAP_")


UPSTREAM_RESEARCH_BUNDLE_NAME: str = "langalpha-research"

