"""Plain-language reading guide and known data breaks for `dalton_dev_ecosystem`.

Each tool attaches only the entry relevant to its source under the top-level
``reading`` key so callers interpret numbers in context without extra skill text.
"""

from __future__ import annotations

from datetime import date
from typing import Any

_DOWNLOAD_REFLECTS = "开发者或自动化程序在安装这个包，比星标更接近实际使用。"
_DOWNLOAD_VALUE = (
    "最有用的是看同类包之间的此消彼长。把所查的包和增速最快的新对手放在一起看比值，往往比只看单个包的下载量更早发现份额在流失"
    "（例：langchain 与 Vercel ai 的比值，在后者反超前约一年就持续单向变化）。适合判断方向，不能换算成用户数或收入。"
)
_DOWNLOAD_LIMITS: tuple[str, ...] = (
    "包含自动构建和测试（CI）、机器人的重复安装。AI 写代码和自动化让多数包的绝对量一起上涨，走下坡的包也可能在涨，"
    "所以单看一个包的增速说明不了什么，要和同类包比；pytest、typescript 这类通用工具可以当大盘参照。",
    "返回的份额只是本次所查几个包之间的占比，不是市场份额。",
    "被别的包依赖或随产品捆绑时，下载来自上层产品。例：@anthropic-ai/claude-agent-sdk 依赖 @anthropic-ai/sdk。",
    "用独立安装包、Homebrew 等其他方式安装的不计入。安装方式切换会造成下降，不等于用的人变少。",
    "节假日下载量会明显下降。几天的突增会抬高 change_28d_pct；它明显高于 median_day_change_28d_pct（按每日中位数算的变化）时，可能是少数几天拉高了总量，看 series 走势和版本拆分可以核对。",
    "是否领先公司业绩没有经过回测，适合当线索，与产品、客户或公司披露互相印证。",
)

# A break day mixes both definitions, so any window that contains it is not comparable.
KNOWN_BREAKS: tuple[dict[str, str], ...] = (
    {
        "source": "pypi",
        "date": "2026-08-24",
        "warning": (
            "PyPI 从 2026-08-24 起不再把元数据请求计入下载（官方估计此前约占 40%），之后的数字更低也更准确。"
            "跨这一天比较会低估增长；各包受影响程度不同，份额也不可比。"
            "说明：https://blog.pypi.org/posts/2026-08-31-download-counts/"
        ),
    },
)

_PYPI_BREAK_DATES = "、".join(item["date"] for item in KNOWN_BREAKS if item["source"] == "pypi")

READING_GUIDE: dict[str, dict[str, Any]] = {
    "npm_downloads": {
        "reflects": _DOWNLOAD_REFLECTS,
        "value": _DOWNLOAD_VALUE,
        "limits": _DOWNLOAD_LIMITS,
    },
    "pypi_downloads": {
        "reflects": _DOWNLOAD_REFLECTS,
        "value": _DOWNLOAD_VALUE,
        "limits": (
            *_DOWNLOAD_LIMITS,
            "多数下载来自 Linux，通常是服务器和自动化程序，个人电脑占比小。",
        ),
    },
    "pypi_breakdown": {
        "reflects": "下载来自哪些版本、安装工具、系统或国家。",
        "value": "查突增来自哪里，也能帮助判断增长更像有人在用，还是自动化程序在重复安装。新版本占比上升，说明仍有人在跟进更新。",
        "limits": (
            "旧版本持续大量下载，多半是锁定了版本的自动化程序。",
            "国家按下载请求的来源地统计，常常是云服务器所在地，不等于用户所在地。",
            "只能提供线索，不能单凭拆分认定是真人使用。",
        ),
    },
    "npm_version_breakdown": {
        "reflects": "最近 7 天的下载来自哪些版本。",
        "value": "查突增来自哪里，并去掉重复计数。新版本占比上升，说明仍有人在跟进更新。",
        "limits": (
            "带平台后缀的版本通常是同一次安装附带下载的，比较时用去掉它们的 base_total。",
            "旧版本持续大量下载，多半是锁定了版本的自动化程序。",
        ),
    },
    "github_stars": {
        "reflects": "开发者的关注和收藏。",
        "value": "适合发现新工具和新方向，通常早于下载量放大。",
        "limits": (
            "点星几乎没有成本，容易受宣传和刷量影响，不适合按绝对数排优先级。",
            "关注不等于使用，是否真被采用要看下载、安装或客户案例。",
        ),
    },
    "homebrew": {
        "reflects": "主要在 Mac 上执行的安装操作，包含升级和重装，不是用户数。",
        "value": "自动化安装比 npm / PyPI 少，适合互相核对。三个互不重叠时段的月均次数能看出是否加速。",
        "limits": (
            "发布新版本会带来一波升级，抬高近期次数，看到加速时先核对同期有没有发布新版本。",
            "formula（多为命令行软件）的次数包含被其他软件连带安装的部分；cask（多为桌面应用）的升级次数在较早时期有漏报，会放大近期增速。",
            "用户可以关闭统计，Linux 用户少，没有 Windows。基数小的工具，几百次变化就显得很大。",
            "只有固定的 30 / 90 / 365 天窗口，没有逐日数据。",
        ),
    },
    "docker": {
        "reflects": "镜像被拉取（下载）的累计次数，多来自服务器和自动化程序。",
        "value": "看量级，适合本来就以服务或容器方式运行的软件。",
        "limits": (
            "只有累计数，单次查询看不出趋势，隔一段时间再查一次相减才有增量。",
            "同一台服务器会反复拉取。",
        ),
    },
    "conda": {
        "reflects": "所查频道里各文件的累计下载，多见于科学计算和数据分析。",
        "value": "看量级，也能看出科研和数据分析人群是否在用。",
        "limits": (
            "只有累计数，单次查询看不出趋势。",
            "旧版本累计时间更长，各版本下载量不能直接比较。",
        ),
    },
    "github_release": {
        "reflects": "发布页附件被直接下载的次数，附件里可能有校验文件等非安装包。",
        "value": "补上不经过包管理器的安装，适合直接下载使用的工具和桌面软件。",
        "limits": (
            "只统计 releases 里列出的最近发布。发布频繁的项目可能只覆盖几周，不能和发布少的项目直接比总数。",
            "旧版本累计时间更长，要用发布后天数相近的版本比。",
            "top_asset_share_pct 是下载最多的附件占所列全部发布下载量的比例。占比高可能是自动化程序在反复下载，也可能只是主力平台或文件很少，对比其他版本里同一平台的附件可以帮助分辨。",
        ),
    },
    "rankings_pypi": {
        "reflects": "第三方每月整理一次的 PyPI 上一自然月前 15,000 个包下载榜。",
        "value": "每月更新一次，看相对同类和连续几个月的变化，适合追踪名次变化和持续性。",
        "limits": (
            "榜单多为间接依赖，不能直接当成终端用户选型。",
            f"{_PYPI_BREAK_DATES} 起官方不再计入元数据请求，跨该日期的下载量不可直接比较。",
        ),
    },
    "rankings_npm": {
        "reflects": "npm 按查询词返回的相关包及周 / 月下载。",
        "value": "看相对同类和连续几周的变化。适合在给定主题下发现活跃候选包。",
        "limits": (
            "搜索结果按相关性和热度返回，不是全站榜。",
            "下载含自动化构建和测试，不能换算成用户数。",
        ),
    },
    "rankings_vscode": {
        "reflects": "VS Code 扩展市场始终按累计安装量排序的列表。",
        "value": "看相对同类和连续几周的变化。installs 为累计安装，update_count 为累计更新，download_count 为下载次数。",
        "limits": (
            "安装数是累计值，更新会影响近月增速。",
            "只反映 VS Code 这一个编辑器，不含其他编辑器。",
        ),
    },
    "rankings_homebrew": {
        "reflects": "Homebrew 官方按 30 天安装量排名的榜单。",
        "value": "看相对同类和连续几周的变化。90 天和 365 天数字包含 30 天，可对照近期是否加速。",
        "limits": (
            "安装次数含升级和重装，发版会推高；公式榜（formula）含作为依赖被连带安装的部分。",
            "只反映 Mac 和 Linux 上用 Homebrew 的人，不含 Windows。",
        ),
    },
    "rankings_huggingface": {
        "reflects": "Hugging Face 公开模型按热度分排序的列表，downloads_30d 为近 30 天下载量。",
        "value": "看相对同类和连续几周的变化。热度分反映近期关注，适合发现新升温的模型。",
        "limits": (
            "下载含自动化拉取，不能直接等同于真实部署量。",
            "接口不返回全站总数和统计截止日期，截断判断偏保守。",
        ),
    },
    "rankings_github": {
        "reflects": "GitHub 官方本周趋势榜（约 25 条，在其中按关键词筛）或近 90 天新建仓库按总星数排序的新仓库榜。",
        "value": "看相对同类和连续几周的变化。适合发现新出现的开源项目，增星的逐日历史用 github_repo_stats 查。",
        "limits": (
            "星标反映关注，与实际使用是两回事。",
            "短期猛增常来自单条新闻或推广，要看连续几周和同类对比。",
        ),
    },
}


def get_reading(key: str) -> dict[str, Any]:
    """Return a mutable copy of the reading entry for ``key``."""
    entry = READING_GUIDE[key]
    return {
        "reflects": entry["reflects"],
        "value": entry["value"],
        "limits": list(entry["limits"]),
    }


def known_break_warnings(source: str, start: date, end: date) -> list[str]:
    """Return a warning for each known break whose day falls inside ``[start, end]``."""
    return [
        item["warning"]
        for item in KNOWN_BREAKS
        if item["source"] == source and start <= date.fromisoformat(item["date"]) <= end
    ]
