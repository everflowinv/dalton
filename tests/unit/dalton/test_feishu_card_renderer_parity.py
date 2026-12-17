"""Parity and unified-rule tests for the single-source Feishu Card Schema 2.0 renderer.

Verifies that ``src.dalton.channels.feishu.cards`` is a thin facade over
``plugins/dalton/skills/dalton-conventions/scripts/render_card.py`` and pins the
four unified rendering/splitting rules decided in
``docs/dalton/design/feishu-card-render-single-source.md`` §1.2:

1. Non-empty preamble before the first ``##`` heading is preserved.
2. Oversized collapsible sections stay collapsed across continuation cards.
3. Continued notation sections keep grey ``text_size="notation"`` styling.
4. Oversized (>30 KB) single table rows split losslessly across cards with repeated headers.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from src.dalton.channels.feishu import cards as feishu_cards
from src.dalton.channels.feishu.cards import (
    FEISHU_CARD_MAX_BYTES,
    FeishuCardError,
    RenderError,
    card_markdown,
    extract_feishu_cards_body_fingerprint,
    feishu_card_serialized_utf8_bytes,
    is_feishu_card_within_envelope,
    markdown_to_card_chunks,
    markdown_to_card_elements,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_RENDER_CARD_SCRIPT = (
    _REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "render_card.py"
)
_FEISHU_SEND_CARD_SCRIPT = (
    _REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "feishu_send_card.py"
)
_AI_FINANCE_REPORTS_SCRIPT = _REPO_ROOT / "scripts" / "dalton" / "ai_finance_reports.py"
_SEMI_SCRIPT = (
    _REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "semi_rescue_alert.py"
)


def _load_skill_renderer() -> Any:
    spec = importlib.util.spec_from_file_location("parity_single_source_render_card", _RENDER_CARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SKILL_RENDERER = _load_skill_renderer()


def _card_markdown_text(card: dict[str, Any]) -> str:
    parts: list[str] = []

    def _walk(elements: list[dict[str, Any]]) -> None:
        for el in elements:
            if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
                parts.append(el["content"])
            elif el.get("tag") == "collapsible_panel" and isinstance(el.get("elements"), list):
                _walk(el["elements"])

    _walk(card["body"]["elements"])
    return "\n".join(parts)


_TABLE = "| 代码 | 收盘 | 涨跌 |\n|---|---:|---:|\n" + "\n".join(
    f"| T{i:03d} | {100 + i}.00 | {i % 7 - 3:+d}% |" for i in range(60)
)

_CASES: list[tuple[str, dict[str, Any]]] = [
    (
        "正文一行\nIMG:charts/am.png\n",
        {
            "title": "半导体环境追踪早报｜🟢 观望",
            "subtitle": "11/11 08:00 香港｜美股截至 11/10 收盘",
            "header_template": "green",
            "tag": "半导体",
            "tag_color": "indigo",
        },
    ),
    ("", {"title": "空白"}),
    ("   \n\n  ", {"title": "只有空白"}),
    ("# 文档标题\n> 自动副标题\n\n## 要点\n- 一\n- 二\n", {"title": "晨报"}),
    ("# 文档标题\n> 不采用的副标题\n\n## 要点\n正文", {"title": "晨报", "subtitle": "调用方副标题"}),
    ("## 晨报\n\n## 市场\n涨了\n\n## 来源\nA\n\nB", {"title": "晨报 12/09"}),
    (
        "## 市场\n涨了\n## 📝 口径说明\n口径一\n## 例行披露 · 3 家\n| a | b |\n|---|---|\n| 1 | 2 |\n"
        "## 长尾公司\n内容\n## 明细（折叠）\n折叠内容\n## 其他（点击展开）\nIMG:/tmp/x.png\n尾行",
        {"title": "周度 Tracking"},
    ),
    ("### 三级标题\n内容\n#### 四级标题\n更多\n##### 五级不算标题\n", {"title": "盘前提醒"}),
    ("没有任何标题的正文\n\n第二段\nIMG:/abs/chart.png\n第三段", {"title": "市场晨报"}),
    ("## 大表\n" + _TABLE + "\n\n## 长段\n" + ("很长的一段文字。" * 400), {"title": "数据看板", "tag": "数据"}),
    (
        "## 代码块\n```python\nprint('## 不是标题')\n```\n\n> 引用\n> | x | y |\n> |---|---|\n> | 1 | 2 |",
        {"title": "备忘", "header_template": "", "tag": "", "tag_color": "orange"},
    ),
    ("## 说明\n\n\n## 免责声明\n仅供参考", {"title": "说明"}),
]


def test_backend_facade_reexports_single_source_render_card() -> None:
    assert Path(feishu_cards._render_card.__file__).resolve() == _RENDER_CARD_SCRIPT.resolve()
    assert feishu_cards.__all__ == list(_SKILL_RENDERER.__all__)
    for name in feishu_cards.__all__:
        assert getattr(feishu_cards, name) is getattr(feishu_cards._render_card, name)

    # Error hierarchy & signature contracts
    assert issubclass(RenderError, FeishuCardError)
    assert issubclass(FeishuCardError, ValueError)
    err_base = FeishuCardError("limit hit", code="custom_code")
    assert err_base.code == "custom_code"
    err_unfit = RenderError("table_unfit", "too narrow", width=500)
    assert err_unfit.status == "table_unfit"
    assert err_unfit.code == "card_limit_exceeded"
    assert err_unfit.message == "too narrow"
    assert err_unfit.extra == {"width": 500}

    # _build_feishu_card_header accepts positional and keyword arguments
    hdr_pos = _SKILL_RENDERER._build_feishu_card_header("市场晨报", "副标题", "blue", "标签", "green")
    hdr_kw = _SKILL_RENDERER._build_feishu_card_header(
        title="市场晨报",
        subtitle="副标题",
        header_template="blue",
        tag="标签",
        tag_color="green",
    )
    assert hdr_pos == hdr_kw

    # card_markdown is NOT called implicitly by markdown_to_card_elements / markdown_to_card_chunks
    raw_md = "## 区间\n预期增速 1 ~ 2%，参考 <https://example.com/a>"
    card_raw = markdown_to_card_elements(raw_md, title="测试")
    chunks_raw = markdown_to_card_chunks(raw_md, title="测试")
    assert "1 ~ 2%" in _card_markdown_text(card_raw)
    assert "1 ~ 2%" in _card_markdown_text(chunks_raw[0])
    assert "1至2%" in card_markdown(raw_md)
    assert "<https://example.com/a>" not in card_markdown(raw_md)


@pytest.mark.parametrize(("markdown", "kwargs"), _CASES)
def test_backend_facade_matches_skill_renderer_across_cases(
    markdown: str, kwargs: dict[str, Any]
) -> None:
    assert markdown_to_card_elements(markdown, **kwargs) == _SKILL_RENDERER.markdown_to_card_elements(
        markdown, **kwargs
    )
    assert markdown_to_card_chunks(markdown, **kwargs) == _SKILL_RENDERER.markdown_to_card_chunks(
        markdown, **kwargs
    )


def test_preamble_before_first_heading_is_preserved() -> None:
    """Expected unified change #1: non-empty preamble before first ``##`` is preserved."""
    preamble = "导语首句：宏观流动性延续改善，重点跟踪龙头财报。"
    single_md = f"# 市场晨报\n> 2026-12-17\n\n{preamble}\n\n## 核心结论\n维持偏多视角。"
    card = markdown_to_card_elements(single_md, title="市场晨报")
    elements = card["body"]["elements"]
    assert elements[0]["tag"] == "markdown"
    assert preamble in elements[0]["content"]
    assert elements[1] == {"tag": "hr"}
    assert "核心结论" in elements[2]["content"]

    multi_md = (
        f"# 市场晨报\n> 2026-12-17\n\n{preamble}\n\n"
        + "\n\n".join(f"## 章节 {i}\n\n" + ("长段分析数据记录。" * 250) for i in range(1, 8))
    )
    chunks = markdown_to_card_chunks(multi_md, title="市场晨报")
    assert len(chunks) >= 2
    assert preamble in _card_markdown_text(chunks[0])
    assert all(is_feishu_card_within_envelope(c) for c in chunks)


def test_collapsible_section_continuation_stays_collapsed() -> None:
    """Expected unified change #2: split continuation of a collapsible section stays collapsed."""
    long_lines = "\n".join(
        f"- 风险条目 {i:03d}：行业资本开支节奏、供应链交期与下游库存变动跟踪细节说明。"
        for i in range(1, 450)
    )
    md = f"## 长期风险（折叠）\n\n{long_lines}"
    unsplit = markdown_to_card_elements(md, title="周度 Tracking")
    assert feishu_card_serialized_utf8_bytes(unsplit) > FEISHU_CARD_MAX_BYTES

    chunks = markdown_to_card_chunks(md, title="周度 Tracking")
    assert len(chunks) >= 2
    for idx, card in enumerate(chunks):
        assert is_feishu_card_within_envelope(card)
        panels = [el for el in card["body"]["elements"] if el.get("tag") == "collapsible_panel"]
        assert len(panels) == 1
        assert panels[0]["expanded"] is False
        expected_title = "**长期风险**" if idx == 0 else "**长期风险（续）**"
        assert panels[0]["header"]["title"]["content"] == expected_title

    assert extract_feishu_cards_body_fingerprint(chunks) == extract_feishu_cards_body_fingerprint(
        [unsplit]
    )


def test_notation_section_continuation_keeps_grey_notation_style() -> None:
    """Expected unified change #3: continued notation sections keep grey notation styling."""
    direct = markdown_to_card_elements("## 市场\n涨了\n## 来源（续）\n某数据库", title="晨报")
    last_el = direct["body"]["elements"][-1]
    assert last_el["tag"] == "markdown"
    assert last_el["text_size"] == "notation"
    assert "<font color='grey'>**来源（续）**</font>" in last_el["content"]

    long_sources = "\n".join(
        f"- 信源 {i:03d}：公开公告、Wind 与交易所披露交叉核验明细记录补充。"
        for i in range(1, 450)
    )
    chunks = markdown_to_card_chunks(f"## 来源\n\n{long_sources}", title="市场晚报")
    assert len(chunks) >= 2
    for idx, card in enumerate(chunks):
        assert is_feishu_card_within_envelope(card)
        md_elems = [el for el in card["body"]["elements"] if el.get("tag") == "markdown"]
        assert md_elems
        assert all(el.get("text_size") == "notation" for el in md_elems)
        assert all("<font color='grey'>" in el["content"] for el in md_elems)
        if idx > 0:
            assert "**来源（续）**" in md_elems[0]["content"]


def test_oversized_table_row_splits_losslessly_across_cards_with_headers() -> None:
    """Expected unified change #4: >30 KB single table row splits across cards with repeated headers."""
    hdr = "| 代码 | 详细分析 | 止损位 |"
    sep = "| --- | --- | --- |"
    head_tok = "ROW_START_ALPHA"
    tail_tok = "ROW_END_OMEGA"
    stop_tok = "STOP_123.45"
    huge_row = f"| NVDA | {head_tok}" + ("长单元格分析明细_" * 1600) + f"{tail_tok} | {stop_tok} |"
    assert len(huge_row.encode("utf-8")) > FEISHU_CARD_MAX_BYTES

    chunks = markdown_to_card_chunks(f"## 候选明细\n\n{hdr}\n{sep}\n{huge_row}", title="超长表格行")
    assert len(chunks) >= 2
    combined = "\n".join(_card_markdown_text(c) for c in chunks)
    assert "（本行过长已截断）" not in combined
    assert "NVDA" in combined
    assert head_tok in combined
    assert tail_tok in combined
    assert stop_tok in combined
    for card in chunks:
        assert is_feishu_card_within_envelope(card)
        assert feishu_card_serialized_utf8_bytes(card) <= FEISHU_CARD_MAX_BYTES
        text = _card_markdown_text(card)
        assert hdr in text and sep in text

    # Tiny byte ceiling that cannot even fit header + 1 char raises RenderError(table_unfit)
    with pytest.raises(RenderError) as exc_info:
        markdown_to_card_chunks(
            f"## 明细\n\n| {'很长的表头名称' * 20} | 列二 |\n| --- | --- |\n| A | B |",
            title="极小上限",
            max_bytes=500,
        )
    assert isinstance(exc_info.value, FeishuCardError)
    assert exc_info.value.status == "table_unfit"
    assert exc_info.value.code == "card_limit_exceeded"


def test_list_indented_oversized_table_row_preserves_indent_across_continuation_cards() -> None:
    """List-indented tables keep their leading indent on split rows so every chunk parses as a table."""
    hdr = "- | 代码 | 分析 |"
    sep = "  | --- | --- |"
    head_tok = "LIST_CELL_HEAD"
    tail_tok = "LIST_CELL_TAIL"
    analysis_cell = head_tok + ("列表内超长分析说明_" * 1600) + tail_tok
    assert len(analysis_cell.encode("utf-8")) > FEISHU_CARD_MAX_BYTES
    huge_row = f"  | NVDA | {analysis_cell} |"

    chunks = markdown_to_card_chunks(f"## 列表内明细\n\n{hdr}\n{sep}\n{huge_row}", title="列表续表")
    assert len(chunks) >= 2
    recognized_rows: list[str] = []
    for card in chunks:
        assert is_feishu_card_within_envelope(card)
        text = _card_markdown_text(card)
        table_segs = [
            seg for seg in _SKILL_RENDERER._extract_markdown_segments(text) if seg[0] == "table"
        ]
        assert len(table_segs) == 1
        _, parsed_hdr, parsed_sep, rows = table_segs[0]
        assert parsed_hdr == hdr
        assert parsed_sep == sep
        assert rows
        assert all(r.startswith("  | ") for r in rows)
        recognized_rows.extend(rows)

    joined = "\n".join(recognized_rows)
    assert "NVDA" in joined
    assert head_tok in joined
    assert tail_tok in joined


def _semi_markdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str, slot: str) -> str:
    """Card Markdown from the real semi-rescue generator, fed synthetic indicator data."""
    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(tmp_path))
    spec = importlib.util.spec_from_file_location(f"semi_rescue_alert_parity_{layout}_{slot}", _SEMI_SCRIPT)
    assert spec is not None and spec.loader is not None
    semi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(semi)
    inds = [
        semi.ind("arr_anthropic", "基本面", "Anthropic ARR", "G", "US$80B", "≥75B", "<60B",
                 raw={"short": "80B", "next": "12 月中旬"}),
        semi.ind("arr_openai", "基本面", "OpenAI ARR", "Y", "US$30B", "≥35B", "<25B",
                 raw={"short": "30B", "next": "12 月底"}),
        semi.ind("smh_ma", "价格", "SMH 50 日线", "R", "-2.0%", "站上", "跌破"),
        semi.ind("hy", "融资", "高收益利差", "G", "3.1%", "<3.2%", ">3.5%"),
        semi.ind("tnx", "宏观", "十年期收益率", "NA", "—", "<4%", ">4.5%"),
        semi.ind("pb", "仓位", "PB 杠杆", "Y", "68%", "<60%", ">75%"),
        semi.ind("hbm", "基本面", "HBM 价格", "G", "+5%", "上调", "下调", note="11/05 渠道调研", manual=True),
    ]
    vd = {"emoji": "🟡", "text": "观望", "g": 2, "y": 2, "r": 1, "na": 1, "score": 1, "met": 2,
          "n_cond": 4, "n_root": 2, "root_met": 1, "conf_met": 1, "conf_missing": 1,
          "short_term": "短线反弹", "market_moves": {"smh": 2.1, "sox": 1.5}, "state_text": "仍需确认"}
    conds = [("Anthropic ARR", True, "80B"), ("OpenAI ARR", False, "30B"),
             ("SMH 站上 50 日线", None, "缺数据"), ("信用利差收窄", True, "3.1%")]
    flips = [{"from": "R", "to": "G", "name": f"指标{i}", "better": i % 2 == 0, "pv": "1", "nv": "2"}
             for i in range(6)]
    extra = {
        "smh": {"close": 250.3, "floor": 230.0, "to_floor": 8.8},
        "key_events": [
            {"dd": 3, "tbd": False, "when": "11/19", "short": "英伟达财报", "tag": "财报",
             "head": "英伟达财报 11/19", "rescue": "指引上调", "bad": "指引下调", "result": ""},
            {"dd": -2, "tbd": False, "when": "11/05", "short": "AMD 财报", "tag": "财报",
             "head": "AMD 财报 11/05", "rescue": "数据中心超预期", "bad": "低于预期", "result": "结果：超预期"},
        ],
        "reactions": [{"ticker": "NVDA", "ex": 3.2, "day": "2026-11-01"}, {"ticker": "AMD", "ex": -1.4, "day": "2026-11-05"}],
        "last_day": "2026-11-10",
        "news": None,
    }
    builder = semi.build_markdown_compact if layout == "compact" else semi.build_markdown
    return builder(
        {"anchors": {"smh_floor_label": "4 月低点"}}, slot, inds, vd, conds, flips, "11/10 20:00",
        ["亚洲收盘：台积电 +1%｜三星 -2%（今天财报）｜日经 休市"],
        ["11/19 英伟达财报", "11/13 CPI", "11/20 美光财报"],
        [{"name": "NVDA", "form": "10-Q", "date": "2026-11-01", "meaning": "季报"}, {"name": "AMD", "meaning": "暂无新文件"}],
        extra, [f"charts/{slot}_{i}.png" for i in range(6)], ["FRED 超时"], "11/11 08:00",
    )


@pytest.mark.parametrize(("layout", "slot"), [("compact", "am"), ("compact", "pm"), ("full", "am")])
def test_semi_rescue_generator_card_matches_skill_renderer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str, slot: str
) -> None:
    markdown = _semi_markdown(monkeypatch, tmp_path, layout, slot)
    kwargs = {
        "title": "半导体环境追踪早报｜🟡 观望",
        "subtitle": "11/11 08:00 香港｜美股截至 11/10 收盘",
        "header_template": "yellow",
        "tag": "半导体",
        "tag_color": "indigo",
    }
    new = markdown_to_card_elements(markdown, **kwargs)
    assert new == _SKILL_RENDERER.markdown_to_card_elements(markdown, **kwargs)
    tags = [el.get("tag") for el in new["body"]["elements"]]
    assert "markdown" in tags
    if slot == "am":  # the generator puts charts in the morning card only
        assert "__img__" in json.dumps(new)
    if layout == "compact":
        assert "collapsible_panel" in tags


def _load_module_from_path(mod_name: str, script_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_host_feishu_send_card_repo_and_workspace_entries_match_single_source(
    tmp_path: Path,
) -> None:
    """Host feishu_send_card.py loads repo render_card.py in-repo and sibling render_card.py in workspace."""
    repo_send_mod = _load_module_from_path("parity_repo_feishu_send_card", _FEISHU_SEND_CARD_SCRIPT)
    assert Path(repo_send_mod._render_card.__file__).resolve() == _RENDER_CARD_SCRIPT.resolve()

    ws_scripts = tmp_path / "openclaw-data" / "scripts"
    ws_scripts.mkdir(parents=True)
    ws_render = ws_scripts / "render_card.py"
    ws_send = ws_scripts / "feishu_send_card.py"
    shutil.copy2(_RENDER_CARD_SCRIPT, ws_render)
    shutil.copy2(_FEISHU_SEND_CARD_SCRIPT, ws_send)

    ws_send_mod = _load_module_from_path("parity_ws_feishu_send_card", ws_send)
    assert Path(ws_send_mod._render_card.__file__).resolve() == ws_render.resolve()

    hdr = "| 代码 | 详细分析 | 止损位 |"
    sep = "| --- | --- | --- |"
    huge_row = "| NVDA | HEAD_TOK_" + ("跨环境一致验证数据_" * 1500) + "_TAIL_TOK | 120.5 |"
    sample_md = "\n\n".join(
        [
            "# 市场晨报验收",
            "> 窗口与口径副标题",
            "导语段：首节前无标题正文必须三端完整保留。",
            f"## 候选明细\n\n{hdr}\n{sep}\n{huge_row}",
            "## 长尾明细（折叠）\n\n" + "\n".join(f"- 折叠项 {i}：详情说明。" for i in range(1, 30)),
            "## 📝 来源\n\n公开披露与行情快照。",
        ]
    )
    kwargs = {"title": "市场晨报验收", "subtitle": "窗口与口径副标题", "header_template": "indigo"}

    backend_cards = markdown_to_card_chunks(sample_md, **kwargs)
    skill_cards = _SKILL_RENDERER.markdown_to_card_chunks(sample_md, **kwargs)
    repo_host_cards = repo_send_mod.markdown_to_card_chunks(sample_md, **kwargs)
    ws_host_cards = ws_send_mod.markdown_to_card_chunks(sample_md, **kwargs)

    assert len(backend_cards) >= 2
    assert backend_cards == skill_cards == repo_host_cards == ws_host_cards

    md_file = tmp_path / "sample.md"
    md_file.write_text(sample_md, encoding="utf-8")
    dry_proc = subprocess.run(
        [
            sys.executable,
            str(ws_send),
            "--title",
            "市场晨报验收",
            "--subtitle",
            "窗口与口径副标题",
            "--header-template",
            "indigo",
            "--file",
            str(md_file),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    assert json.loads(dry_proc.stdout) == backend_cards

    # Schema 1.0 --card-json still upgrades smoothly via shared split_feishu_card_to_chunks
    legacy_card = {
        "header": {"title": {"tag": "plain_text", "content": "旧版卡片"}},
        "elements": [{"tag": "markdown", "content": "正文内容"}],
    }
    legacy_proc = subprocess.run(
        [sys.executable, str(ws_send), "--card-json", json.dumps(legacy_card, ensure_ascii=False), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert legacy_proc.returncode == 0, legacy_proc.stderr
    upgraded = json.loads(legacy_proc.stdout)
    assert upgraded["schema"] == "2.0"
    assert upgraded["body"]["elements"] == legacy_card["elements"]


def test_host_feishu_send_card_workspace_missing_renderer_fails_without_fallback(
    tmp_path: Path,
) -> None:
    """Outside the fixed repo path, missing sibling render_card.py fails immediately with no fallback."""
    ws_scripts = tmp_path / "missing-renderer" / "scripts"
    ws_scripts.mkdir(parents=True)
    ws_send = ws_scripts / "feishu_send_card.py"
    shutil.copy2(_FEISHU_SEND_CARD_SCRIPT, ws_send)

    with pytest.raises(FileNotFoundError, match=r"render_card\.py"):
        _load_module_from_path("parity_ws_missing_renderer", ws_send)

    proc = subprocess.run(
        [
            sys.executable,
            str(ws_send),
            "--title",
            "缺渲染器",
            "--content",
            "正文",
            "--dry-run",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "render_card.py" in proc.stderr


def test_ai_finance_reports_uses_single_source_render_card() -> None:
    """scripts/dalton/ai_finance_reports.py loads plugins/dalton/skills/dalton-conventions/scripts/render_card.py."""
    ai_mod = _load_module_from_path("parity_ai_finance_reports", _AI_FINANCE_REPORTS_SCRIPT)
    assert Path(ai_mod._OVERLAY_CARD).resolve() == _RENDER_CARD_SCRIPT.resolve()

    batch_date = "2026-12-17"
    title = ai_mod.CARD_TITLE.format(date=batch_date)
    md = "# AI 金融日报\n> 2026-12-17\n\n导语保留验证。\n\n## 核心动态\n- 条目一\n\n## 来源\n公开资料"
    assert ai_mod.render_daily_card(md, batch_date) == markdown_to_card_elements(md, title)
    assert ai_mod.render_daily_cards(md, batch_date) == markdown_to_card_chunks(md, title)
