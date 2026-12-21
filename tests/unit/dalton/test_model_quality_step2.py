"""Unit tests for modeling quality checks Step 2:
- Bounded <=8,000-char manual `review-bundle` with SHA checks and audit slimming
- `_render_audit_md` slimming (keeps POSSIBLE_MISMATCH + <=30 MATCH samples, omits MISSING_EVIDENCE rows)
- `## 1.5` trend comparison table in `model-review-pack.md` (incl. non-'Model*' sheets)
- C11 across all period-axis target sheets with non-round-caused historical mismatches as baseline_legacy + summary_notices
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import openpyxl
import pytest

from src.dalton.report_skills import load_skill_module
from src.dalton.tools.model_audit_tools import _render_audit_md
from src.dalton.workflows import modeling_probe

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"


def _load_mod(name: str, path: Path):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mfp = _load_mod("model_fingerprint", SCRIPTS_DIR / "model_fingerprint.py")
mchk = _load_mod("model_check", SCRIPTS_DIR / "model_check.py")


def _make_is_workbook(
    path: Path,
    *,
    sheet_name: str = "IS",
    annual_only: bool = False,
    hist_op_mismatch_cols: set[str] | None = None,
    fc_op_mismatch_cols: set[str] | None = None,
    hist_rev_mismatch_cols: set[str] | None = None,
) -> Path:
    """Create a synthetic workbook with quarterly or annual P&L + Segment Reporting."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    ws["A1"] = "Unit: USD mn (FY ends Dec)"

    if annual_only:
        periods = ["FY2022A", "FY2023A", "FY2024A", "FY2025A", "FY2026E", "FY2027E", "FY2028E", "FY2029E"]
    else:
        periods = [
            "1Q24", "2Q24", "3Q24", "4Q24",
            "1Q25", "2Q25", "3Q25", "4Q25",
            "1Q26E", "2Q26E", "3Q26E", "4Q26E", "1Q27E",
        ]

    ws["A2"] = "Line Item"
    for idx, p in enumerate(periods, start=2):
        ws.cell(row=2, column=idx, value=p)

    # Core P&L rows
    ws["A3"] = "Total Revenue"
    ws["A4"] = "Gross Profit"
    ws["A5"] = "Operating Income"
    ws["A6"] = "Net Income"
    ws["A7"] = "Diluted EPS"

    # Segment Reporting section
    ws["A9"] = "Segment Reporting"
    ws["A10"] = "Cloud Revenue"
    ws["A11"] = "Ads Revenue"
    ws["A12"] = "Cloud Operating Profit"
    ws["A13"] = "Ads Operating Profit"
    ws["A14"] = "Unallocated"

    hist_op_mm = hist_op_mismatch_cols or set()
    fc_op_mm = fc_op_mismatch_cols or set()
    hist_rev_mm = hist_rev_mismatch_cols or set()

    for idx, p in enumerate(periods, start=2):
        col_l = openpyxl.utils.get_column_letter(idx)
        base_rev = 100.0 + idx * 10.0
        cloud_rev = base_rev * 0.6
        ads_rev = base_rev * 0.4
        gp = base_rev * 0.55
        cloud_op = base_rev * 0.15
        ads_op = base_rev * 0.10
        unalloc = -5.0
        op = cloud_op + ads_op + unalloc
        ni = op * 0.8
        eps = round(ni / 10.0, 2)

        is_fc = p.endswith("E")
        if not is_fc and col_l in hist_op_mm:
            op = op + 25.0
        if is_fc and col_l in fc_op_mm:
            op = op + 30.0
        if not is_fc and col_l in hist_rev_mm:
            base_rev = base_rev + 15.0

        ws.cell(row=3, column=idx, value=base_rev)
        ws.cell(row=4, column=idx, value=gp)
        ws.cell(row=5, column=idx, value=op)
        ws.cell(row=6, column=idx, value=ni)
        ws.cell(row=7, column=idx, value=eps)
        ws.cell(row=10, column=idx, value=cloud_rev)
        ws.cell(row=11, column=idx, value=ads_rev)
        ws.cell(row=12, column=idx, value=cloud_op)
        ws.cell(row=13, column=idx, value=ads_op)
        ws.cell(row=14, column=idx, value=unalloc)

    rm = wb.create_sheet("README & Changelog")
    rm["A1"] = "Version"
    rm["B1"] = "Summary"
    rm["A2"] = "v01"
    rm["B2"] = "Initial"

    wb.save(path)
    return path


def test_review_bundle_normal_and_audit_slimming(tmp_path: Path):
    cand = _make_is_workbook(tmp_path / "ACME-model-v01.xlsx")
    sha = mfp.file_sha256(cand).lower()
    rdir = tmp_path / "research"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True)

    (dump / "model-review-pack.md").write_text(
        f"# 模型只读审查摘录（ACME）\n\n- **model_sha256**: `{sha}`\n\n"
        "## 1. 关键数字变更摘要\n摘要内容\n\n"
        "## 1.5 近 4 季实际 / 预测对照\n| 指标 | 4Q25 | 1Q26E |\n|---|---:|---:|\n| 总收入 | 190.0 | 200.0 |\n",
        encoding="utf-8",
    )
    (dump / "model-check.md").write_text(
        f'<!-- model-check-meta: {{"candidate_sha256": "{sha}", "counts": {{"actionable": 0}}}} -->\n'
        f"# 检查报告\n- **候选文件**：`ACME-model-v01.xlsx`（`sha256: {sha}`）\n- actionable: 0\n",
        encoding="utf-8",
    )
    (dump / "consensus-diff.md").write_text(
        f"# Consensus Diff (ACME)\n- **model_sha256**: `{sha}`\n| Metric | Diff |\n|---|---:|\n| Rev | +1.2% |\n",
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# 财务模型历史数字核验报告（ACME）\n- **model_sha256**：`{sha}`\n"
        "- **核验汇总**：MATCH = `12` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `500`\n\n"
        "## 待核对差异明细（POSSIBLE_MISMATCH）\n- `IS!B3`（1Q24 总收入）| 模型值：120 | 原文折算值：115\n\n"
        "## 完整核验明细\n| 单元格 | 结论 |\n|---|---|\n"
        + "\n".join(f"| `IS!B{i}` | MISSING_EVIDENCE |" for i in range(500)),
        encoding="utf-8",
    )

    res = mchk.build_review_bundle(research_dir=rdir, candidate_path=cand)
    bundle = Path(res["bundle_path"]).read_text(encoding="utf-8")

    assert res["total_chars"] == len(bundle)
    assert len(bundle) <= 8000
    assert "## 1.5 近 4 季实际 / 预测对照" in bundle
    assert "POSSIBLE_MISMATCH" in bundle
    assert "IS!B3" in bundle
    assert "## 完整核验明细" not in bundle
    assert "MISSING_EVIDENCE = `500`" in bundle
    assert all(f["status"] == "ok" for f in res["files"])


def test_review_bundle_caps_8000_preserves_trend_and_marks_stale_or_missing(tmp_path: Path):
    cand = _make_is_workbook(tmp_path / "ACME-model-v02.xlsx")
    sha = mfp.file_sha256(cand).lower()
    stale_sha = "0" * 64
    rdir = tmp_path / "research"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True)

    trend_marker = "| 总收入 | 190.0 (+20.0%) | 200.0 (+25.0%) |"
    summary_body_lines = [f"- 摘要要点第 {i} 行：收入与利润率变动说明" for i in range(1, 9)]
    (dump / "model-review-pack.md").write_text(
        f"# 模型只读审查摘录（ACME）\n\n- **model_sha256**: `{sha}`\n\n"
        "## 1. 关键数字变更摘要\n"
        + "\n".join(summary_body_lines)
        + "\n"
        + ("长摘要 " * 400)
        + "\n\n"
        f"## 1.5 近 4 季实际 / 预测对照\n| 指标 | 4Q25 | 1Q26E |\n|---|---:|---:|\n{trend_marker}\n\n"
        "## 2. 本轮新增/修改的驱动假设、管理层指引与变更记录\n" + ("驱动行 " * 2000),
        encoding="utf-8",
    )
    (dump / "model-check.md").write_text(
        f'<!-- model-check-meta: {{"candidate_sha256": "{sha}"}} -->\n'
        + "# 检查报告\n"
        + ("- `[C08 | actionable]` detail line\n" * 300),
        encoding="utf-8",
    )
    (dump / "consensus-diff.md").write_text(
        f"# Consensus Diff\n- **model_sha256**: `{stale_sha}`\nSTALE_BODY_SHOULD_NOT_APPEAR\n",
        encoding="utf-8",
    )
    # model-audit.md intentionally omitted

    out_path = dump / "custom-bundle.md"
    rc = mchk.main([
        "review-bundle",
        "--research-dir", str(rdir),
        "--candidate", str(cand),
        "--out", str(out_path),
    ])
    assert rc == 0
    bundle = out_path.read_text(encoding="utf-8")

    assert len(bundle) <= 8000
    assert trend_marker in bundle
    # Preserves first 5 summary body lines (not just the heading)
    for i in range(1, 6):
        assert f"摘要要点第 {i} 行" in bundle
    assert "已截断，全文见 model-review-pack.md" in bundle
    assert "已截断，全文见 model-check.md" in bundle
    assert "STALE_BODY_SHOULD_NOT_APPEAR" not in bundle
    assert "consensus-diff.md 哈希与当前候选模型不匹配" in bundle
    assert "缺证据：未生成 model-audit.md" in bundle

    # max_total_chars cannot exceed 8,000
    with pytest.raises(ValueError, match="8000"):
        mchk.build_review_bundle(research_dir=rdir, candidate_path=cand, max_total_chars=8001)


def test_render_audit_md_slims_missing_evidence_and_caps_match_samples():
    sha = "a" * 64
    items = [
        {
            "sheet": "IS", "cell": "B3", "period": "1Q25", "label": "Revenue",
            "model_value": 100.0, "expected_value": 95.0, "verdict": "POSSIBLE_MISMATCH",
            "citation_note": "10-Q", "quote": "Revenue was 95", "reason": "mismatch",
        },
        *[
            {
                "sheet": "IS", "cell": f"C{i}", "period": "2Q25", "label": f"Row{i}",
                "model_value": float(i), "expected_value": float(i), "verdict": "MATCH",
                "citation_note": "10-Q", "quote": f"val {i}", "reason": "matched",
            }
            for i in range(1, 46)
        ],
        *[
            {
                "sheet": "IS", "cell": f"D{i}", "period": "3Q25", "label": f"Miss{i}",
                "model_value": float(i), "expected_value": None, "verdict": "MISSING_EVIDENCE",
                "citation_note": "", "quote": "", "reason": "no citation",
            }
            for i in range(1, 201)
        ],
    ]
    report = {
        "ticker": "ACME",
        "model_path": "model/ACME-model-v01.xlsx",
        "model_sha256": sha,
        "profile": "full",
        "sources_enabled": ["dalton_sec"],
        "sources_used": ["dalton_sec"],
        "counts": {"MATCH": 45, "POSSIBLE_MISMATCH": 1, "MISSING_EVIDENCE": 200},
        "items": items,
    }
    md = _render_audit_md(report)

    assert "MATCH = `45` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `200`" in md
    assert "`IS!B3`" in md
    assert "| `IS!C30` |" in md
    assert "| `IS!C31` |" not in md
    assert "| `IS!D1` |" not in md
    assert "MISSING_EVIDENCE 共 200 项已省略逐行明细" in md
    assert "model-audit.json" in md

    # Must still pass validate_audit_report_payload counts consistency
    val = mchk.validate_audit_report_payload(report, md, expected_sha=sha)
    assert val["ok"], val["errors"]

    # All-MISSING_EVIDENCE report stays compact
    all_miss = {
        **report,
        "counts": {"MATCH": 0, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 50},
        "items": items[-50:],
    }
    md_miss = _render_audit_md(all_miss)
    assert "全部为 MISSING_EVIDENCE" in md_miss
    assert "| `IS!D" not in md_miss


def test_trend_table_on_non_model_is_sheet(tmp_path: Path):
    cand = _make_is_workbook(tmp_path / "TCEHY-model-v01.xlsx", sheet_name="IS")
    sha = mfp.file_sha256(cand)
    res_stub = {"candidate_sha256": sha, "dynamic_refs": [], "optional_notices": []}
    md = mchk._render_review_pack_md(res_stub, "TCEHY", "摘要", candidate_path=cand, coord_map={})

    assert "## 1.5 近 4 季实际 / 预测对照" in md
    # Last 4 actual quarters (1Q25-4Q25) and next 4 forecast quarters (1Q26E-4Q26E), NOT 1Q24 or 1Q27E
    table_sec = md.split("## 1.5 近 4 季实际 / 预测对照\n", 1)[1].split("\n## 2.", 1)[0]
    header_line = table_sec.splitlines()[0]
    for q in ("1Q25", "2Q25", "3Q25", "4Q25", "1Q26E", "2Q26E", "3Q26E", "4Q26E"):
        assert q in header_line, header_line
    assert "下季指引" not in header_line
    assert "未检测到独立指引表" not in table_sec
    assert "1Q24" not in header_line
    assert "1Q27E" not in header_line
    assert "总收入" in table_sec
    assert "分部:Cloud Revenue" in table_sec
    assert "营业利润" in table_sec
    assert "集团-分部OP差" in table_sec
    assert "稀释EPS" in table_sec

    table_lines = [ln for ln in table_sec.splitlines() if ln.strip()]
    data_rows = [ln for ln in table_lines if ln.startswith("|") and not ln.startswith("| 指标") and not ln.startswith("|---")]
    assert len(data_rows) <= 12
    assert len(table_lines) <= 15
    assert len(table_sec) <= 2500

    # Key forecast formulas also resolved on non-'Model*' sheet 'IS'
    assert "**IS 行 3（总收入）**" in md


def test_trend_table_annual_fallback_and_anchorless(tmp_path: Path):
    # 1. Annual-only -> <=3 actual + <=3 forecast annual cols
    cand_ann = _make_is_workbook(tmp_path / "ANN-v01.xlsx", sheet_name="IS", annual_only=True)
    fp_ann = mfp.build_fingerprint(cand_ann, ticker="ANN")
    t_ann = "\n".join(mchk._extract_trend_table(fp_ann, "ANN"))
    header = t_ann.splitlines()[0]
    assert "FY2023A" in header and "FY2025A" in header and "FY2026E" in header and "FY2028E" in header
    assert "FY2022A" not in header and "FY2029E" not in header
    assert "下季指引" not in t_ann
    assert "未检测到独立指引表" not in t_ann

    # 2. Anchorless workbook degrades gracefully
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Notes"
    ws["A1"] = "Just text"
    p_empty = tmp_path / "EMPTY-v01.xlsx"
    wb.save(p_empty)
    fp_empty = mfp.build_fingerprint(p_empty, ticker="EMPTY")
    t_empty = "\n".join(mchk._extract_trend_table(fp_empty, "EMPTY"))
    assert "未定位到标准收入/利润/EPS 锚点" in t_empty


def test_c11_all_period_sheets_and_historical_baseline_legacy_notice(tmp_path: Path):
    # Baseline IS sheet has untouched historical OP mismatch at col B (1Q24) and col C (2Q24)
    base_p = _make_is_workbook(
        tmp_path / "TCEHY-model-v01.xlsx",
        sheet_name="IS",
        hist_op_mismatch_cols={"B", "C"},
    )
    # Candidate keeps untouched B, C mismatches, introduces NEW historical mismatch at col D (3Q24, touched),
    # and introduces NEW forecast mismatch at col J (1Q26E, touched)
    cand_p = _make_is_workbook(
        tmp_path / "TCEHY-model-v02.xlsx",
        sheet_name="IS",
        hist_op_mismatch_cols={"B", "C", "D"},
        fc_op_mismatch_cols={"J"},
    )
    # Also append a changelog row on candidate so C01 stays clean
    wb_c = openpyxl.load_workbook(cand_p)
    wb_c["README & Changelog"]["A3"] = "v02"
    wb_c["README & Changelog"]["B3"] = "Update"
    wb_c.save(cand_p)

    res = mchk.run_checks(
        candidate_path=cand_p,
        ticker="TCEHY",
        baseline_path=base_p,
        mode="update",
    )
    c11 = [f for f in res["findings"] if f["check_id"] == "C11"]
    by_cell = {f.get("cell"): f["severity_class"] for f in c11}

    # Untouched historical cols on non-'Model*' sheet 'IS' -> baseline_legacy (NOT actionable)
    assert by_cell.get("B5") == "baseline_legacy"
    assert by_cell.get("C5") == "baseline_legacy"
    # Touched historical col introducing new mismatch -> actionable
    assert by_cell.get("D5") == "actionable"
    # Touched forecast col introducing new mismatch -> actionable
    assert by_cell.get("J5") == "actionable"

    # Aggregated 1 notice per sheet in summary_notices
    c11_notices = [n for n in res["summary_notices"] if "分部合计不一致" in n]
    assert len(c11_notices) == 1
    assert "`IS`" in c11_notices[0]
    assert "2 处" in c11_notices[0]


def test_c11_untouched_forecast_and_renamed_sheet_are_baseline_legacy(tmp_path: Path):
    # 1. Forecast column J has OP disconnect in BOTH baseline and candidate, and no participating cell is touched
    base_p = _make_is_workbook(
        tmp_path / "TCEHY-fc-v01.xlsx",
        sheet_name="IS",
        fc_op_mismatch_cols={"J"},
    )
    cand_p = _make_is_workbook(
        tmp_path / "TCEHY-fc-v02.xlsx",
        sheet_name="IS",
        fc_op_mismatch_cols={"J"},
    )
    wb_c = openpyxl.load_workbook(cand_p)
    wb_c["README & Changelog"]["A3"] = "v02"
    wb_c["README & Changelog"]["B3"] = "Unrelated note"
    wb_c.save(cand_p)

    res_fc = mchk.run_checks(candidate_path=cand_p, ticker="TCEHY", baseline_path=base_p, mode="update")
    c11_fc = [f for f in res_fc["findings"] if f["check_id"] == "C11" and f.get("cell") == "J5"]
    assert len(c11_fc) == 1
    assert c11_fc[0]["severity_class"] == "baseline_legacy"
    assert any("`IS`" in n and "分部合计不一致" in n for n in res_fc["summary_notices"])

    # 2. Sheet renamed from 'IS' -> 'Income Statement' with identical data -> NO actionable C11
    cand_ren = _make_is_workbook(
        tmp_path / "TCEHY-ren-v02.xlsx",
        sheet_name="Income Statement",
        fc_op_mismatch_cols={"J"},
        hist_op_mismatch_cols={"B"},
    )
    wb_r = openpyxl.load_workbook(cand_ren)
    wb_r["README & Changelog"]["A3"] = "v02"
    wb_r["README & Changelog"]["B3"] = "Sheet renamed"
    wb_r.save(cand_ren)

    res_ren = mchk.run_checks(candidate_path=cand_ren, ticker="TCEHY", baseline_path=base_p, mode="update")
    c11_ren = [f for f in res_ren["findings"] if f["check_id"] == "C11"]
    assert not any(f["severity_class"] == "actionable" for f in c11_ren), c11_ren
    assert any(f["severity_class"] == "baseline_legacy" for f in c11_ren), c11_ren
    assert any("`Income Statement`" in n and "分部合计不一致" in n for n in res_ren["summary_notices"])


def test_c11_and_trend_table_skip_when_group_anchor_overlaps_segment_rows(tmp_path: Path):
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Segments"
    ws["A1"] = "Unit: USD mn (FY ends Dec)"
    ws["A2"] = "Line Item"
    for idx, p in enumerate(["1Q25", "2Q25", "3Q25", "4Q25", "1Q26E", "2Q26E"], start=2):
        ws.cell(row=2, column=idx, value=p)
    # Section header puts Operating Profit inside segment_reporting, so row 4 is BOTH operating_income_row AND in segment_op_rows
    ws["A3"] = "Segment Reporting"
    ws["A4"] = "Operating Profit"
    ws["A5"] = "Cloud Operating Profit"
    ws["A6"] = "Total Revenue"
    for idx in range(2, 8):
        ws.cell(row=4, column=idx, value=100.0)
        ws.cell(row=5, column=idx, value=60.0)
        ws.cell(row=6, column=idx, value=400.0)
    rm = wb.create_sheet("README & Changelog")
    rm["A1"] = "Version"
    rm["A2"] = "v01"
    p_seg = tmp_path / "SEG-v01.xlsx"
    wb.save(p_seg)

    res = mchk.run_checks(candidate_path=p_seg, ticker="SEG", mode="build")
    c11 = [f for f in res["findings"] if f["check_id"] == "C11"]
    assert not any(f["severity_class"] == "actionable" for f in c11), c11
    assert any(f["severity_class"] == "not_applicable" and "overlaps" in f["message"] for f in c11), c11

    fp = mfp.build_fingerprint(p_seg, ticker="SEG")
    table = "\n".join(mchk._extract_trend_table(fp, "SEG"))
    assert "集团-分部OP差" not in table


def test_primary_pl_sheet_stays_within_target_company_in_multi_company_workbook(tmp_path: Path):
    cand = _make_is_workbook(tmp_path / "MULTI-v01.xlsx", sheet_name="IS")
    wb = openpyxl.load_workbook(cand)
    # Add a peer company's 'Model - BABA' sheet BEFORE 'IS'
    baba_ws = wb.create_sheet("Model - BABA", index=0)
    baba_ws["A1"] = "Unit: CNY mn (FY ends Mar)"
    baba_ws["A2"] = "Line Item"
    for idx, p in enumerate(["1Q25", "2Q25", "1Q26E", "2Q26E"], start=2):
        baba_ws.cell(row=2, column=idx, value=p)
    baba_ws["A3"] = "Total Revenue"
    for idx in range(2, 6):
        baba_ws.cell(row=3, column=idx, value=9999.0)
    wb.save(cand)

    fp = mfp.build_fingerprint(cand, ticker="TCEHY")
    assert mchk.model_basis._select_target_model_sheet(fp, "TCEHY") == "IS"

    sha = mfp.file_sha256(cand)
    md = mchk._render_review_pack_md(
        {"candidate_sha256": sha, "dynamic_refs": [], "optional_notices": []},
        "TCEHY",
        "摘要",
        candidate_path=cand,
        coord_map={},
    )
    assert "**IS 行 3（总收入）**" in md
    assert "Model - BABA" not in md


def test_c11_and_trend_table_skip_when_unallocated_overlaps_operating_profit(tmp_path: Path):
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "IS"
    ws["A1"] = "Unit: USD mn (FY ends Dec)"
    ws["A2"] = "Group"
    ws["B2"] = "Line Item"
    for idx, p in enumerate(["1Q25", "2Q25", "3Q25", "4Q25", "1Q26E", "2Q26E"], start=3):
        ws.cell(row=2, column=idx, value=p)
    ws["A3"] = "Segment Reporting"
    # Col A='Unallocated' + Col B='Operating Profit' -> row label 'Unallocated | Operating Profit':
    # matches BOTH operating_income_row AND segment_unalloc_row on the same row (row 4).
    ws["A4"] = "Unallocated"
    ws["B4"] = "Operating Profit"
    ws["A5"] = "Cloud Operating Profit"
    ws["A6"] = "Total Revenue"
    for idx in range(3, 9):
        ws.cell(row=4, column=idx, value=100.0)
        ws.cell(row=5, column=idx, value=60.0)
        ws.cell(row=6, column=idx, value=400.0)
    rm = wb.create_sheet("README & Changelog")
    rm["A1"] = "Version"
    rm["A2"] = "v01"
    p_unalloc = tmp_path / "UNALLOC-v01.xlsx"
    wb.save(p_unalloc)

    res = mchk.run_checks(candidate_path=p_unalloc, ticker="UNALLOC", mode="build")
    c11 = [f for f in res["findings"] if f["check_id"] == "C11"]
    assert not any(f["severity_class"] == "actionable" for f in c11), c11
    assert any(f["severity_class"] == "not_applicable" and "overlaps" in f["message"] for f in c11), c11

    fp = mfp.build_fingerprint(p_unalloc, ticker="UNALLOC")
    table = "\n".join(mchk._extract_trend_table(fp, "UNALLOC"))
    assert "集团-分部OP差" not in table


def test_primary_pl_sheet_and_c02_never_pick_guidance_sheet_before_is(tmp_path: Path):
    cand = _make_is_workbook(tmp_path / "GORDER-v01.xlsx", sheet_name="IS")
    wb = openpyxl.load_workbook(cand)
    # Place Guidance sheet (only 4Q25 + 1Q26E) BEFORE IS, with no 'Model*' sheet
    gws = wb.create_sheet("Guidance", index=0)
    gws["A1"] = "Unit: USD mn (FY ends Dec)"
    gws["A2"] = "Metric"
    gws["B2"] = "4Q25"
    gws["C2"] = "1Q26E"
    gws["A3"] = "Total Revenue"
    gws["B3"] = 185.0
    gws["C3"] = 200.0
    gws["A4"] = "Operating Income"
    gws["B4"] = 40.0
    gws["C4"] = 45.0
    # Helper sheet without P&L anchors, also before IS, also short of forecast quarters
    dws = wb.create_sheet("Drivers", index=1)
    dws["A1"] = "Metric"
    dws["B1"] = "4Q25"
    dws["C1"] = "1Q26E"
    dws["A2"] = "Unit growth"
    dws["B2"] = 0.05
    dws["C2"] = 0.06
    wb.save(cand)

    fp = mfp.build_fingerprint(cand, ticker="GORDER")
    assert mchk.model_basis._select_target_model_sheet(fp, "GORDER") == "IS"

    # C02 must NOT flag Guidance for missing forecast quarters when Guidance sits before IS
    res = mchk.run_checks(candidate_path=cand, ticker="GORDER", mode="build")
    c02_guidance = [
        f for f in res["findings"]
        if f["check_id"] == "C02" and f.get("sheet") == "Guidance"
    ]
    assert not c02_guidance, c02_guidance
    c02_drivers = [
        f for f in res["findings"]
        if f["check_id"] == "C02" and f.get("sheet") == "Drivers"
        and f["severity_class"] == "actionable"
    ]
    assert not c02_drivers, c02_drivers


def test_report_meta_single_source_shared_with_modeling_probe():
    model_skill_dir = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model"
    loaded_meta = load_skill_module("scripts/report_meta.py", skill_dir=model_skill_dir)
    sha = "b" * 64
    txt = f"# Report\n- **model_sha256**: `{sha}`\n"
    assert not hasattr(modeling_probe, "extract_report_candidate_sha")
    assert loaded_meta.extract_report_candidate_sha("model-review-pack.md", txt) == sha
    assert mchk.report_meta.extract_report_candidate_sha("model-review-pack.md", txt) == sha
    assert modeling_probe.report_matches_candidate_sha("model-review-pack.md", txt, sha)
    assert loaded_meta.report_matches_candidate_sha("model-review-pack.md", txt, sha)


def test_parse_check_md_meta_and_report_meta_agree_on_candidate_sha(tmp_path: Path):
    sha_cand = "c" * 64
    sha_base = "d" * 64
    comment_text = (
        f'<!-- model-check-meta: {{"candidate_sha256": "{sha_cand}", "baseline_sha256": "{sha_base}", '
        '"run_id": "r1", "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0}} -->\n'
        f"# Check\n- **基线文件**：`v01.xlsx`（`sha256: {sha_base}`）\n"
    )
    fallback_text = (
        "<!-- model-check-meta: {not-json} -->\n"
        f"# Check\n- **基线文件**：`v01.xlsx`（`sha256: {sha_base}`）\n"
        f"- **候选文件**：`v02.xlsx`（`sha256: {sha_cand}`）\n"
        "- **运行 ID**：`r2`\n"
    )
    for label, text, expected_rid in (
        ("comment", comment_text, "r1"),
        ("fallback", fallback_text, "r2"),
    ):
        md_path = tmp_path / f"{label}.md"
        md_path.write_text(text, encoding="utf-8")
        parsed = mchk._parse_check_md_meta(md_path)
        assert parsed is not None, label
        assert parsed["candidate_sha256"] == sha_cand, label
        assert parsed["run_id"] == expected_rid, label
        assert mchk.report_meta.extract_report_candidate_sha("model-check.md", text) == sha_cand, label


def test_parse_check_md_meta_body_fallback_matches_base_behavior(tmp_path: Path):
    sha_cand = "a" * 64
    sha_base = "b" * 64

    # 1. Comment missing, backticked baseline hash before non-list 候选文件 line -> returns candidate A
    no_prefix_md = tmp_path / "no_prefix.md"
    no_prefix_md.write_text(
        f"# Check\n基线文件：`v01.xlsx`（`sha256: {sha_base}`）\n"
        f"候选文件：`v02.xlsx`（`sha256: {sha_cand}`）\n",
        encoding="utf-8",
    )
    parsed = mchk._parse_check_md_meta(no_prefix_md)
    assert parsed is not None
    assert parsed["candidate_sha256"] == sha_cand

    # 2. Comment missing candidate_sha256, body hash without backticks -> returns None
    no_backtick_md = tmp_path / "no_backtick.md"
    no_backtick_md.write_text(
        f'<!-- model-check-meta: {{"baseline_sha256": "{sha_base}"}} -->\n'
        f"# Check\n- **候选文件**：`v02.xlsx`（sha256: {sha_cand}）\n",
        encoding="utf-8",
    )
    assert mchk._parse_check_md_meta(no_backtick_md) is None
