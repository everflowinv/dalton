"""Unit tests for modeling formatting, view repair, advisory checks, and C04 comparison role.

All tests use small synthetic workbooks constructed in-memory.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from datetime import date
from pathlib import Path

import openpyxl
import pytest
from lxml import etree
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.views import Pane, Selection

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
_SML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _load_mod(name: str, path: Path):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ms = _load_mod("model_style", SCRIPTS_DIR / "model_style.py")
mfp = _load_mod("model_fingerprint", SCRIPTS_DIR / "model_fingerprint.py")
medit = _load_mod("model_edit", SCRIPTS_DIR / "model_edit.py")
mchk = _load_mod("model_check", SCRIPTS_DIR / "model_check.py")
extract_tpl = _load_mod("extract_default_template", SCRIPTS_DIR / "extract_default_template.py")


def _build_small_model_sheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    label_cols: int = 3,
    section_full: bool = True,
    partial_cols_by_row: dict[int, int] | None = None,
) -> int:
    """Populate a small synthetic model sheet with configurable label column count."""
    ws.views.sheetView[0].showGridLines = False
    base_font = Font(name="Arial", size=8)
    ws["A1"] = "($ MM)"
    ws["A1"].font = base_font
    periods_ann = ["2025", "2026E"]
    periods_q = ["1Q25", "2Q25", "3Q25", "4Q25", "1Q26E", "2Q26E", "3Q26E", "4Q26E"]
    c_start = label_cols + 1
    for offset, label in enumerate(periods_ann):
        c = ws.cell(1, c_start + offset, label)
        c.font = base_font
    q_start = c_start + len(periods_ann) + 1  # 1 spacer col
    for offset, label in enumerate(periods_q):
        c = ws.cell(1, q_start + offset, label)
        c.font = base_font
    note_col = q_start + len(periods_q)
    ws.cell(1, note_col, "Notes").font = base_font

    data_cols = (*range(c_start, c_start + len(periods_ann)), *range(q_start, note_col))
    fc_q_start = q_start + 4  # 1Q26E

    # Section A (row 3)
    ws.cell(3, 1, "Income Statement")
    ws.cell(3, 1).font = Font(name="Arial", size=8, bold=True, color="000000")
    ws.cell(3, 1).fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)

    ws.cell(4, label_cols, "Total Revenue").font = base_font
    for c in data_cols:
        if c < fc_q_start:
            cell = ws.cell(4, c, 100 + c)
        else:
            prev_l = openpyxl.utils.get_column_letter(c - 1)
            cell = ws.cell(4, c, f"={prev_l}4*1.05")
        cell.font = base_font

    # Section B (row 6)
    ws.cell(6, 1, "Segment A")
    ws.cell(6, 1).font = Font(name="Arial", size=8, bold=True, color="FFFFFF")
    ws.cell(6, 1).fill = PatternFill(fill_type="solid", fgColor=ms.SEC_SEGMENT_FILL)

    ws.cell(7, label_cols, "Segment A Revenue").font = base_font
    for c in data_cols:
        cell = ws.cell(7, c, 50 + c)
        cell.font = base_font

    partial = partial_cols_by_row or {}
    for sec_row, sec_fill in ((3, ms.SEC_REPORT_FILL), (6, ms.SEC_SEGMENT_FILL)):
        if sec_row in partial:
            limit = partial[sec_row]
        elif section_full:
            limit = note_col
        else:
            limit = 1
        for c in range(2, limit + 1):
            ws.cell(sec_row, c).fill = PatternFill(fill_type="solid", fgColor=sec_fill)

    return note_col


def _inject_cached_v(
    xlsx_path: Path,
    sheet_xml_path: str,
    cell_values: dict[str, str],
    *,
    str_cells: set[str] | None = None,
) -> None:
    """Inject cached <v> values into formula cells to verify preservation across edits/repairs."""
    str_set = str_cells or set()
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {zi.filename: zin.read(zi.filename) for zi in infos}
    root = etree.fromstring(payload[sheet_xml_path])
    for c_el in root.iter(f"{{{_SML}}}c"):
        ref = c_el.get("r")
        if ref in cell_values:
            if ref in str_set:
                c_el.set("t", "str")
            v_el = c_el.find(f"{{{_SML}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{_SML}}}v")
            v_el.text = cell_values[ref]
    payload[sheet_xml_path] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for zi in infos:
            zout.writestr(zi, payload[zi.filename])


def test_read_freeze_panes_uses_pane_splits_not_scrolled_top_left_cell(tmp_path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    _build_small_model_sheet(ws, label_cols=3)
    # Frozen at xSplit=3, ySplit=1 (D2) while viewport is scrolled far down-right
    ws.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="Z25",
        activePane="bottomRight",
        state="frozen",
    )
    ws.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="Z25", sqref="Z25")
    ]

    # Non-frozen split window must report (0, 0) / None
    ws_split = wb.create_sheet("SplitOnly")
    ws_split["A1"] = "Header"
    ws_split.views.sheetView[0].pane = Pane(xSplit=2400, ySplit=1800, state="split")

    xlsx = tmp_path / "scrolled_base.xlsx"
    wb.save(xlsx)

    wb_re = openpyxl.load_workbook(xlsx, data_only=False)
    try:
        ws_re = wb_re["Model - ACME"]
        assert ws_re.freeze_panes == "Z25"
        assert ms.read_freeze_splits(ws_re) == (3, 1)
        assert ms.read_freeze_panes(ws_re) == "D2"
        assert ms.read_freeze_splits(wb_re["SplitOnly"]) == (0, 0)
        assert ms.read_freeze_panes(wb_re["SplitOnly"]) is None
    finally:
        wb_re.close()

    prof = ms.profile_workbook_style(xlsx)
    assert prof["sheet_overrides"]["Model - ACME"]["freeze_panes"] == "D2"
    assert prof["sheet_overrides"]["SplitOnly"]["freeze_panes"] is None

    tpl_prof = extract_tpl._clone_style_profile(xlsx, company_tag="ACME")
    assert tpl_prof["freeze_panes"] == "D2"

    fp = mfp.build_fingerprint(xlsx, ticker="ACME")
    assert fp["sheets"]["Model - ACME"]["freeze_panes"]["x_split"] == 3
    assert fp["sheets"]["Model - ACME"]["freeze_panes"]["y_split"] == 1
    assert fp["sheets"]["SplitOnly"]["freeze_panes"]["x_split"] == 0
    assert fp["sheets"]["SplitOnly"]["freeze_panes"]["y_split"] == 0


def test_apply_section_row_style_and_apply_cell_style_fill_entire_row() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=False)

    ms.apply_cell_style(ws["A3"], "sec_report")
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(3, c)) == ms.SEC_REPORT_FILL

    end_c = ms.apply_section_row_style(ws, 6, "sec_segment")
    assert end_c == note_col
    assert ws["A6"].font.bold is True
    assert ms.get_cell_font_rgb(ws["A6"]) == ms.SEC_SEGMENT_FONT
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(6, c)) == ms.SEC_SEGMENT_FILL

    ws.cell(9, 1, "Custom Block")
    ms.apply_section_row_style(ws, 9, fill_color="D9E1F2", font_color="1F4E79")
    assert ms.get_cell_font_rgb(ws["A9"]) == "1F4E79"
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(9, c)) == "D9E1F2"


def test_model_check_emits_advisory_notices_only_for_freeze_bounds_and_partial_sections(tmp_path: Path) -> None:
    """Freeze-bounds and partial section-fill checks are advisory optional_notices, never actionable."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, partial_cols_by_row={3: 1, 6: 5})
    # Oversized freeze line exceeding detected label columns (3) and header row (1)
    ws.views.sheetView[0].pane = Pane(
        xSplit=8,
        ySplit=6,
        topLeftCell="I7",
        activePane="bottomRight",
        state="frozen",
    )
    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"
    ms.set_freeze_panes(ws_rm, freeze_cell="A2")

    base_path = tmp_path / "base.xlsx"
    cand_path = tmp_path / "cand.xlsx"
    wb.save(base_path)
    _inject_cached_v(base_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    extract_tpl._strip_calc_full_on_load(base_path)
    ws_rm["A3"] = "v02"
    wb.save(cand_path)
    _inject_cached_v(cand_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    extract_tpl._strip_calc_full_on_load(cand_path)

    base_fp = mfp.build_fingerprint(base_path, ticker="ACME")
    cm = {
        "ops": [],
        "touched_cells": {},
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(base_path),
    }

    res = mchk.run_checks(
        candidate_path=cand_path,
        baseline_path=base_path,
        fingerprint=base_fp,
        coord_map=cm,
        ticker="ACME",
        mode="update",
    )

    # Neither freeze-bounds nor partial section fills produce any C05/C06 or actionable findings
    c05_c06_findings = [f for f in res["findings"] if f["check_id"] in ("C05", "C06")]
    assert c05_c06_findings == []
    assert res["counts"]["actionable"] == 0
    res_build = mchk.run_checks(
        candidate_path=cand_path,
        baseline_path=base_path,
        fingerprint=base_fp,
        coord_map=cm,
        ticker="ACME",
        mode="build",
    )
    assert [f for f in res_build["findings"] if f["check_id"] in ("C05", "C06")] == []

    # Both appear in optional_notices and rendered markdown report for reference
    notices = res["optional_notices"]
    joined = "\n".join(notices)
    assert "冻结线 (8, 6) 超出标签列与表头行区域（标签列 3、表头第 1 行）" in joined
    assert f"1/{note_col} 列" in joined
    assert f"5/{note_col} 列" in joined
    md = mchk._render_check_md(res, "ACME", [])
    assert "## 可选提示（不产生 actionable）" in md
    assert "冻结线 (8, 6) 超出标签列与表头行区域" in md


def test_fix_view_repairs_freeze_scroll_and_sections_without_altering_formulas_or_cache(tmp_path: Path) -> None:
    wb = openpyxl.Workbook()

    # Sheet 1: oversized freeze (8, 6) + partial section fills (1 col and 5 cols)
    ws_a = wb.active
    ws_a.title = "Model - A"
    note_col = _build_small_model_sheet(ws_a, label_cols=3, partial_cols_by_row={3: 1, 6: 5})
    ws_a.views.sheetView[0].pane = Pane(
        xSplit=8,
        ySplit=6,
        topLeftCell="I7",
        activePane="bottomRight",
        state="frozen",
    )
    ws_a.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="I7", sqref="I7")
    ]

    # Sheet 2: valid freeze (3, 1) scrolled far down + partial section fill
    ws_b = wb.create_sheet("Model - B")
    _build_small_model_sheet(ws_b, label_cols=3, partial_cols_by_row={6: 5})
    ws_b.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    ws_b.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="E99", sqref="E99")
    ]

    # Sheet 3: blank divider untouched
    wb.create_sheet("Divider>>")

    in_path = tmp_path / "broken.xlsx"
    out_path = tmp_path / "fixed.xlsx"
    wb.save(in_path)

    # First forecast quarter is col 11 (K) and col 12 (L)
    _inject_cached_v(in_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    _inject_cached_v(in_path, "xl/worksheets/sheet2.xml", {"K4": "115.5"})
    orig_bytes = in_path.read_bytes()

    assert ms.main(["fix-view", str(in_path), "--out", str(in_path)]) == 1
    assert ms.main(["fix-view", str(in_path), "--out", str(out_path)]) == 0
    assert in_path.read_bytes() == orig_bytes
    assert out_path.is_file()

    pal = ms.extract_theme_palette(out_path)
    wb_fixed = openpyxl.load_workbook(out_path, data_only=False)
    try:
        a_ws = wb_fixed["Model - A"]
        assert ms.read_freeze_splits(a_ws) == (3, 1)
        assert ms.read_freeze_panes(a_ws) == "D2"
        # Latest historical quarter is 4Q25 at col 10 (J); scroll starts 2 cols earlier at col 8 (H2), active J2
        assert a_ws.views.sheetView[0].pane.topLeftCell == "H2"
        assert a_ws.views.sheetView[0].selection[-1].activeCell == "J2"
        assert a_ws.views.sheetView[0].showGridLines is False
        assert a_ws["K4"].value == "=J4*1.05"
        assert a_ws["L4"].value == "=K4*1.05"
        a_secs = ms.detect_section_header_rows(a_ws, pal)
        assert len(a_secs) == 2
        assert all(s["is_full"] and s["filled_cols"] == note_col for s in a_secs)

        b_ws = wb_fixed["Model - B"]
        assert ms.read_freeze_splits(b_ws) == (3, 1)
        assert b_ws.views.sheetView[0].pane.topLeftCell == "H2"
        assert b_ws.views.sheetView[0].selection[-1].activeCell == "J2"
        b_secs = ms.detect_section_header_rows(b_ws, pal)
        assert len(b_secs) == 2
        assert all(s["is_full"] and s["filled_cols"] == note_col for s in b_secs)

        assert wb_fixed["Divider>>"].views.sheetView[0].pane is None
    finally:
        wb_fixed.close()

    wb_val = openpyxl.load_workbook(out_path, data_only=True)
    try:
        assert abs(float(wb_val["Model - A"]["K4"].value) - 115.5) < 1e-6
        assert abs(float(wb_val["Model - A"]["L4"].value) - 121.275) < 1e-6
        assert abs(float(wb_val["Model - B"]["K4"].value) - 115.5) < 1e-6
    finally:
        wb_val.close()

    with zipfile.ZipFile(in_path, "r") as zin, zipfile.ZipFile(out_path, "r") as zout:
        assert zin.read("xl/worksheets/sheet3.xml") == zout.read("xl/worksheets/sheet3.xml")


def test_model_edit_preserves_freeze_line_and_resets_scroll_and_fills_new_section(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / "model").mkdir(parents=True)
    base_path = ws_dir / "model" / "ACME-model-v01.xlsx"
    out_path = ws_dir / "model" / "ACME-model-v02.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=True)
    ws.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    ws.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="E99", sqref="E99")
    ]
    ws_other = wb.create_sheet("Model - PEER")
    ws_other["A1"] = "Keep"
    ws_other.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    wb.save(base_path)
    _inject_cached_v(base_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})

    fp = mfp.build_fingerprint(base_path, ticker="ACME")
    plan = {
        "cell_edits": [
            {"sheet": "Model - ACME", "cell": "A9", "value": "Segment B", "style_role": "sec_submodel"},
            {"sheet": "Model - ACME", "cell": "C10", "value": "Segment B Volume"},
        ],
    }
    medit.apply_edit_plan(
        baseline_path=base_path,
        plan=plan,
        output_path=out_path,
        ticker="ACME",
        workspace_dir=ws_dir,
        fingerprint=fp,
        skip_recalc=True,
    )

    wb_out = openpyxl.load_workbook(out_path, data_only=False)
    try:
        ws_out = wb_out["Model - ACME"]
        assert ms.read_freeze_splits(ws_out) == (3, 1)
        assert ws_out.views.sheetView[0].pane.topLeftCell == "H2"
        assert ws_out.views.sheetView[0].selection[-1].activeCell == "J2"
        for c in range(1, note_col + 1):
            assert ms.get_cell_fill_rgb(ws_out.cell(9, c)) == ms.SEC_SUBMODEL_FILL
        assert wb_out["Model - PEER"].views.sheetView[0].pane.topLeftCell == "E99"
    finally:
        wb_out.close()


def test_c04_consensus_comparison_role_avoids_false_positives_and_catches_real_leaks(tmp_path: Path) -> None:
    """Items 1 & 2: Consensus block ends at first blank row; comparison outputs are recognized by
    row label or text verdict (with graph safety guards), while House forecasts referencing
    consensus (e.g. CapEx = ConsensusRev * HistCapEx / HistRev) are still flagged.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"
    ws["F1"] = "2027E"

    # External consensus reference block placed ABOVE Income Statement, terminated by blank row 7
    ws["A2"] = "Street Consensus"
    ws["A2"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws["C3"] = "Revenue"
    ws["E3"] = 1100.0
    ws["F3"] = 1250.0
    # Comparison rows identified by row label (Beat/Miss, Diff $, Diff %) and text verdict (=IF(...,"Beat","Miss"))
    ws["C4"] = "vs Consensus %"
    ws["E4"] = "=E8/E3-1"
    ws["F4"] = "=IFERROR((F8-F3)/ABS(F3),0)"
    ws["C5"] = "Diff ($)"
    ws["E5"] = "=E8-E3"
    ws["C6"] = "Beat / Miss Status"
    ws["E6"] = '=IF(E8>=E3,"Beat","Miss")'
    # Row 7 intentionally BLANK -> terminates consensus block!

    # House rows right after blank row 7 (NO section header above row 8 to test blank-row boundary!)
    ws["C8"] = "Total Revenue"
    ws["D8"] = 1000.0
    ws["E8"] = "=D8*1.12"
    ws["F8"] = "=E8*1.10"
    ws["C9"] = "Net Income"
    ws["D9"] = 200.0
    ws["E9"] = "=E8*0.2"
    ws["F9"] = "=F8*0.2"
    ws["C10"] = "CapEx"
    ws["D10"] = 80.0
    ws["E10"] = "=E8*0.08"

    # Dedicated consensus sheet too, referenced by a cross-sheet comparison cell on Model
    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Period"
    ws_cons["B1"] = "Metric"
    ws_cons["C1"] = "House"
    ws_cons["D1"] = "Consensus Snapshot"
    ws_cons["E1"] = "Source"
    ws_cons["F1"] = "As-Of Date"
    ws_cons["A2"] = "2026E"
    ws_cons["B2"] = "Total Revenue"
    ws_cons["C2"] = "='Model - ACME'!E8"
    ws_cons["D2"] = 1100.0
    ws_cons["E2"] = "Bloomberg"
    ws_cons["F2"] = "2026-12-01"
    ws["C11"] = "Surprise %"
    ws["E11"] = "=E8/'vs Consensus'!D2-1"

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    clean_path = tmp_path / "clean_compare.xlsx"
    wb.save(clean_path)
    _inject_cached_v(
        clean_path,
        "xl/worksheets/sheet1.xml",
        {
            "E4": "0.01818",
            "F4": "-0.0144",
            "E5": "20.0",
            "E8": "1120.0",
            "F8": "1232.0",
            "E9": "224.0",
            "F9": "246.4",
            "E10": "89.6",
            "E11": "0.01818",
        },
    )

    clean_fp = mfp.build_fingerprint(clean_path, ticker="ACME")
    # Blank row 7 ended the consensus block, so row 8 Total Revenue is a House anchor (NOT snapshot!)
    assert clean_fp["sheets"]["Model - ACME"]["semantic_anchors"]["total_revenue_row"] == 8
    snap_cells = set(clean_fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert {"E3", "F3"} == snap_cells
    assert "D8" not in snap_cells
    assert clean_fp["sheets"]["Model - ACME"]["cells"]["E3"]["subcategory"] == "consensus_snapshot"

    cm_clean = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E3", "F3", "E4", "F4", "E5", "E6", "E11"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(clean_path),
    }
    res_clean = mchk.run_checks(
        candidate_path=clean_path,
        baseline_path=clean_path,
        fingerprint=clean_fp,
        coord_map=cm_clean,
        ticker="ACME",
        mode="update",
    )
    c04_clean = [f for f in res_clean["findings"] if f["check_id"] == "C04"]
    assert c04_clean == []

    # Inject genuine C04 violations:
    # 1) Hard-coded House Total Revenue (F8, right after blank row 7) equal to consensus snapshot (1250.0)
    # 2) House Net Income (E9) referencing consensus snapshot (=E3*0.2)
    # 3) House CapEx (E10) = Consensus Revenue * Historical CapEx / Historical Revenue (=E3*D10/D8)
    # 4) Driver labeled "Diff Growth" feeding House forecast (E12 -> E13) — NOT a leaf comparison!
    faulty_path = tmp_path / "faulty_leak.xlsx"
    wb_bad = openpyxl.load_workbook(clean_path, data_only=False)
    ws_bad = wb_bad["Model - ACME"]
    ws_bad["F8"] = 1250.0
    ws_bad["E9"] = "=E3*0.2"
    ws_bad["E10"] = "=E3*D10/D8"
    ws_bad["C12"] = "Diff Growth"
    ws_bad["E12"] = "=E3/D8-1"
    ws_bad["C13"] = "Derived Forecast"
    ws_bad["E13"] = "=D8*(1+E12)"
    wb_bad.save(faulty_path)
    wb_bad.close()

    cm_bad = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["F8", "E9", "E10", "E12", "E13"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(clean_path),
    }
    res_bad = mchk.run_checks(
        candidate_path=faulty_path,
        baseline_path=clean_path,
        fingerprint=clean_fp,
        coord_map=cm_bad,
        ticker="ACME",
        mode="update",
    )
    c04_bad_cells = {
        f["cell"]
        for f in res_bad["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert {"F8", "E9", "E10", "E12", "E13"}.issubset(c04_bad_cells)
    assert not ({"E3", "F3", "E4", "F4", "E5", "E6", "E11"} & c04_bad_cells)


def test_sparse_sheet_scanning_does_not_materialize_empty_cells() -> None:
    """Item 3: Scanning a sparse sheet (80 period headers + 1 cell at row 10000) keeps len(ws._cells) unchanged."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "SparseModel"
    for i in range(80):
        yr = 2000 + (i // 4)
        q = (i % 4) + 1
        ws.cell(1, 5 + i, f"{q}Q{yr % 100:02d}")
    ws.cell(10000, 1, "Footer Note")
    before_count = len(ws._cells)
    assert before_count == 81

    struct = ms._detect_sheet_period_structure(ws)
    assert struct["header_row"] == 1
    assert ms.find_section_end_col(ws, structure=struct) == 84
    assert ms.detect_section_header_rows(ws, structure=struct) == []
    assert mfp._parse_fy_end_month(ws) == (12, False)
    assert mfp._detect_consensus_snapshot_cells(ws, ws.title, {}, period_cols=struct["period_cols"], header_row=1) == []
    assert len(ws._cells) == before_count


def test_fix_view_leaves_unfrozen_and_split_sheets_untouched(tmp_path: Path) -> None:
    """Item 4: fix-view only adjusts views whose pane.state is frozen/frozenSplit."""
    wb = openpyxl.Workbook()
    ws_unfrozen = wb.active
    ws_unfrozen.title = "NoPane"
    _build_small_model_sheet(ws_unfrozen, label_cols=3, section_full=True)

    ws_split = wb.create_sheet("SplitPane")
    _build_small_model_sheet(ws_split, label_cols=3, section_full=True)
    ws_split.views.sheetView[0].pane = Pane(xSplit=2400, ySplit=1800, state="split")

    ws_frozen = wb.create_sheet("FrozenPane")
    _build_small_model_sheet(ws_frozen, label_cols=3, section_full=True)
    ws_frozen.views.sheetView[0].pane = Pane(
        xSplit=8, ySplit=5, topLeftCell="I6", activePane="bottomRight", state="frozen"
    )

    in_p = tmp_path / "mixed_views.xlsx"
    out_p = tmp_path / "mixed_views_fixed.xlsx"
    wb.save(in_p)

    res = ms.fix_workbook_view(in_p, out_p)
    assert "NoPane" not in res["sheets"]
    assert "SplitPane" not in res["sheets"]
    assert "FrozenPane" in res["sheets"]

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        assert wb_out["NoPane"].views.sheetView[0].pane is None
        sp = wb_out["SplitPane"].views.sheetView[0].pane
        assert sp is not None and sp.state == "split" and sp.xSplit == 2400 and sp.ySplit == 1800
        assert ms.read_freeze_splits(wb_out["FrozenPane"]) == (3, 1)
    finally:
        wb_out.close()


def test_section_fill_preserves_inherited_style_and_merges_consistently(tmp_path: Path) -> None:
    """Item 5: Section fill preserves inherited column/row style (changing only fill), skips cross-row
    merge interiors without creating/altering <c>, counts same-row merges once at master, and
    reports coverage identical to re-reading.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    ws["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E", "2028E"), start=4):
        ws.cell(1, idx, label)
    # Give column E (col 5) an inherited column style (italic font + percent format)
    ws.column_dimensions["E"].font = Font(name="Calibri", size=10, italic=True)
    ws.column_dimensions["E"].number_format = "0.0%"

    # Section header on row 3: A3:B3 merged horizontally (same-row merge); F2:F4 merged vertically (cross-row merge!)
    ws["A3"] = "Section One"
    ws["A3"].font = Font(name="Arial", size=8, bold=True)
    ws["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws.merge_cells("A3:B3")
    ws["F2"] = "Vertical Banner"
    ws.merge_cells("F2:F4")

    # Verify openpyxl fill_section_row leaves F3 untouched (cross-row merge interior)
    wb_opy = openpyxl.Workbook()
    ws_opy = wb_opy.active
    ws_opy["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E", "2028E"), start=4):
        ws_opy.cell(1, idx, label)
    ws_opy["A3"] = "Section One"
    ws_opy["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_opy.merge_cells("A3:B3")
    ws_opy["F2"] = "Vertical Banner"
    ws_opy.merge_cells("F2:F4")
    ms.fill_section_row(ws_opy, 3)
    assert ms.get_cell_fill_rgb(ws_opy["C3"]) == ms.SEC_REPORT_FILL
    assert ms.get_cell_fill_rgb(ws_opy["G3"]) == ms.SEC_REPORT_FILL
    assert ms.get_cell_fill_rgb(ws_opy["F3"]) is None

    in_p = tmp_path / "merges_in.xlsx"
    out_p = tmp_path / "merges_out.xlsx"
    wb.save(in_p)

    # Inject explicit <col style> on col 5 (E) if openpyxl wrote one, and check before/after
    rep = ms.fix_workbook_view(in_p, out_p)
    sec_rep = rep["sheets"]["Model"]["fixed_sections"]
    assert len(sec_rep) == 1
    # Columns A..G = 7 cols; B3 is same-row merge interior (-1), F3 is cross-row merge interior (-1) -> 5 fillable slots
    assert sec_rep[0]["before_cols"] == 1
    assert sec_rep[0]["after_cols"] == 5

    # Re-read output and confirm report matches re-read coverage exactly
    wb_re = openpyxl.load_workbook(out_p, data_only=False)
    try:
        re_secs = ms.detect_section_header_rows(wb_re["Model"])
        assert len(re_secs) == 1
        assert re_secs[0]["filled_cols"] == sec_rep[0]["after_cols"] == 5
        assert re_secs[0]["expected_cols"] == 5
        assert re_secs[0]["is_full"] is True
        # Inherited column E style preserved while fill was applied
        e3 = wb_re["Model"]["E3"]
        assert ms.get_cell_fill_rgb(e3) == ms.SEC_REPORT_FILL
        assert e3.number_format == "0.0%"
        assert e3.font.italic is True
    finally:
        wb_re.close()

    # Confirm XML never created/modified <c r="F3"> or <c r="B3">
    with zipfile.ZipFile(out_p, "r") as zf:
        sroot = etree.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        row3_refs = {
            c.get("r")
            for row in sroot.iter(f"{{{_SML}}}row")
            if row.get("r") == "3"
            for c in row.findall(f"{{{_SML}}}c")
        }
        assert "F3" not in row3_refs
        assert "B3" not in row3_refs
        assert {"A3", "C3", "D3", "E3", "G3"}.issubset(row3_refs)


def test_style_from_fills_full_row_only_for_section_header_rows(tmp_path: Path) -> None:
    """Item 6: model_edit style_from extends fill across the row only when both source and target
    have the section-header row role; ordinary labeled data rows only style the single target cell.
    """
    ws_dir = tmp_path / "ws"
    (ws_dir / "model").mkdir(parents=True)
    base_p = ws_dir / "model" / "ACME-model-v01.xlsx"
    out_p = ws_dir / "model" / "ACME-model-v02.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=True)
    # Row 4 is a data row (has values in period cols); add a colored label in A4 (NOT a section header)
    ws["A4"] = "Highlight"
    ws["A4"].fill = PatternFill(fill_type="solid", fgColor="D9E1F2")
    wb.save(base_p)
    _inject_cached_v(base_p, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})

    fp = mfp.build_fingerprint(base_p, ticker="ACME")
    plan = {
        "cell_edits": [
            # True section copy: A3 (section header) -> A9 (new section header, no data in other cols)
            {"sheet": "Model - ACME", "cell": "A9", "value": "New Section", "style_from": "A3"},
            # Ordinary data-row label: A3 -> A7 (row 7 has numeric data -> NOT a section row!)
            {"sheet": "Model - ACME", "cell": "A7", "value": "Tag", "style_from": "A3"},
            # Copying non-section colored label A4 -> A10 -> only styles A10
            {"sheet": "Model - ACME", "cell": "A10", "value": "Plain Label", "style_from": "A4"},
        ]
    }
    medit.apply_edit_plan(
        baseline_path=base_p,
        plan=plan,
        output_path=out_p,
        ticker="ACME",
        workspace_dir=ws_dir,
        fingerprint=fp,
        skip_recalc=True,
    )

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        w = wb_out["Model - ACME"]
        # Row 9 (true section header) filled across full row
        assert all(ms.get_cell_fill_rgb(w.cell(9, c)) == ms.SEC_REPORT_FILL for c in range(1, note_col + 1))
        # Row 7 (data row) only styled A7, not B7..
        assert ms.get_cell_fill_rgb(w["A7"]) == ms.SEC_REPORT_FILL
        assert ms.get_cell_fill_rgb(w["B7"]) is None
        # Row 10 (copied from non-section cell A4) only styled A10
        assert ms.get_cell_fill_rgb(w["A10"]) == "D9E1F2"
        assert ms.get_cell_fill_rgb(w["B10"]) is None
    finally:
        wb_out.close()


def test_find_section_end_col_uses_period_header_or_contiguous_block_and_subs_template(tmp_path: Path) -> None:
    """Items 7 & 8: Section right boundary comes from the period header row when present,
    or the contiguous non-empty block when absent; Subs template uses the same range function.
    """
    wb = openpyxl.Workbook()
    ws_p = wb.active
    ws_p.title = "WithPeriods"
    ws_p["A1"] = "($ MM)"
    ws_p["D1"] = "2025"
    ws_p["E1"] = "2026E"
    ws_p["F1"] = "Notes"
    ws_p["Z10"] = "Stray note outside header"
    assert ms.find_section_end_col(ws_p, row=3) == 6  # period header row ends at F (6)

    ws_np = wb.create_sheet("NoPeriods")
    # Block 1 (rows 1..3): spans cols 1..5
    ws_np["A1"] = "Header"
    ws_np["E1"] = "ColE"
    ws_np["A2"] = "Section 1"
    ws_np["D3"] = 10
    # Row 4 blank separator
    # Block 2 (rows 5..6): spans cols 1..8
    ws_np["A5"] = "Section 2"
    ws_np["H6"] = 20
    assert ms.find_section_end_col(ws_np, row=2) == 5
    assert ms.find_section_end_col(ws_np, row=5) == 8

    # Item 8: extract_default_template Subs sheet fills section row dynamically to header row's right col
    fixture = REPO_ROOT / "tests" / "fixtures" / "dalton" / "china_ecommerce_baseline_fixture.xlsx"
    out_tpl = tmp_path / "tpl.xlsx"
    res = extract_tpl.extract_default_template(fixture, out_tpl, company_tag="JD")
    assert res["status"] == "ok"
    wb_tpl = openpyxl.load_workbook(out_tpl, data_only=False)
    try:
        ws_subs = wb_tpl["Subs"]
        expected_subs_end = ms.find_section_end_col(ws_subs, row=3)
        secs = ms.detect_section_header_rows(ws_subs)
        assert len(secs) == 1
        assert secs[0]["last_data_col"] == expected_subs_end
        assert secs[0]["is_full"] is True
    finally:
        wb_tpl.close()


def test_c04_label_and_cached_text_only_and_vs_consensus_diff_col(tmp_path: Path) -> None:
    """R5 Item 1: C04 comparison exemption relies strictly on comparison label (row/col) or cached text value.
    Formula string literals (IFERROR/IF with "NM"/"skip") do NOT exempt normal House rows, while `*`/`+`
    scaling (`=10000*(E4/E3-1)`) and range diffs (`=SUM(E4:E6)-SUM(E3:E3)`) on comparison-labeled rows
    and touched `Diff`/`Diff %` columns on consensus-named sheets are NOT flagged.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"

    # Standalone consensus snapshot row (E3)
    ws["C3"] = "Consensus Revenue"
    ws["E3"] = 1000.0
    # House segment rows (E4:E6) + House Total Revenue (E8)
    ws["C4"] = "Segment A"
    ws["D4"] = 450.0
    ws["E4"] = 500.0
    ws["C5"] = "Segment B"
    ws["D5"] = 350.0
    ws["E5"] = 400.0
    ws["C6"] = "Segment C"
    ws["D6"] = 180.0
    ws["E6"] = 200.0
    ws["C8"] = "Total Revenue"
    ws["D8"] = 980.0
    ws["E8"] = "=SUM(E4:E6)"

    # Comparison rows that MUST NOT be flagged:
    # 1) Label "vs Consensus (bps)" with `*` scaling
    ws["C7"] = "vs Consensus (bps)"
    ws["E7"] = "=10000*(E4/E3-1)"
    # 2) Label "Diff" with SUM range refs
    ws["C9"] = "Diff"
    ws["E9"] = "=SUM(E4:E6)-SUM(E3:E3)"
    # 3) Generic label "Status" whose CACHED VALUE itself is text ("Beat")
    ws["C12"] = "Status"
    ws["E12"] = '=IF(E8>=E3,"Beat","Miss")'

    # Normal House rows referencing snapshot with quoted strings inside formulas -> MUST BE FLAGGED:
    ws["C10"] = "CapEx"
    ws["D10"] = 80.0
    ws["E10"] = '=IFERROR(E3*D10/D8,"NM")'
    ws["C11"] = "CapEx Alt"
    ws["D11"] = 80.0
    ws["E11"] = '=IF(E3*D10/D8>0,E3*D10/D8,"skip")'

    # Consensus-named sheet matching template layout (Period | Metric | House | Consensus Snapshot | Diff % | ...)
    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Period"
    ws_cons["B1"] = "Metric"
    ws_cons["C1"] = "House"
    ws_cons["D1"] = "Consensus Snapshot"
    ws_cons["E1"] = "Diff %"
    ws_cons["F1"] = "Source Type"
    ws_cons["G1"] = "As-Of Date"
    ws_cons["A2"] = "2026E"
    ws_cons["B2"] = "Total Revenue"
    ws_cons["C2"] = "='Model - ACME'!E8"
    ws_cons["D2"] = 1000.0
    ws_cons["E2"] = '=IF(OR(D2="",D2=0),"",(C2-D2)/ABS(D2))'
    ws_cons["F2"] = "Bloomberg"
    ws_cons["G2"] = "2026-12-01"
    # Row 3: Diff column (plain "Diff") touched in this round -> must NOT be flagged
    ws_cons["A3"] = "2026E"
    ws_cons["B3"] = "Segment A"
    ws_cons["C3"] = "='Model - ACME'!E4"
    ws_cons["D3"] = 480.0
    ws_cons["E3"] = "=100*(C3-D3)/ABS(D3)"
    ws_cons["F3"] = "Bloomberg"
    ws_cons["G3"] = "2026-12-01"

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    cand_p = tmp_path / "r5_c04_cand.xlsx"
    wb.save(cand_p)
    _inject_cached_v(
        cand_p,
        "xl/worksheets/sheet1.xml",
        {
            "E7": "-5000.0",
            "E8": "1100.0",
            "E9": "100.0",
            "E10": "81.63",
            "E11": "81.63",
            "E12": "Beat",
        },
        str_cells={"E12"},
    )
    _inject_cached_v(
        cand_p,
        "xl/worksheets/sheet2.xml",
        {"C2": "1100.0", "E2": "0.1", "C3": "500.0", "E3": "4.1667"},
    )

    cand_fp = mfp.build_fingerprint(cand_p, ticker="ACME")
    cm = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E7", "E9", "E10", "E11", "E12"],
            "vs Consensus": ["E2", "E3"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(cand_p),
    }
    res = mchk.run_checks(
        candidate_path=cand_p,
        baseline_path=cand_p,
        fingerprint=cand_fp,
        coord_map=cm,
        ticker="ACME",
        mode="update",
    )
    c04_act = {
        (f["sheet"], f["cell"])
        for f in res["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert ("Model - ACME", "E10") in c04_act
    assert ("Model - ACME", "E11") in c04_act
    assert ("Model - ACME", "E7") not in c04_act
    assert ("Model - ACME", "E9") not in c04_act
    assert ("Model - ACME", "E12") not in c04_act
    assert ("vs Consensus", "E2") not in c04_act
    assert ("vs Consensus", "E3") not in c04_act

    # If a House forecast depends on a comparison row (E7), BOTH E7 and downstream E13 are flagged
    wb_dep = openpyxl.load_workbook(cand_p, data_only=False)
    ws_dep = wb_dep["Model - ACME"]
    ws_dep["C13"] = "Derived Forecast"
    ws_dep["E13"] = "=E8*(1+E7/10000)"
    # And if a non-comparison House cell on vs Consensus references snapshot D2, it is flagged too
    wb_dep["vs Consensus"]["C4"] = "=D2*1.05"
    wb_dep["vs Consensus"]["A4"] = "2026E"
    wb_dep["vs Consensus"]["B4"] = "Bad House"
    dep_p = tmp_path / "r5_c04_dep.xlsx"
    wb_dep.save(dep_p)
    wb_dep.close()

    cm_dep = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E7", "E13"],
            "vs Consensus": ["C4", "E2"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(cand_p),
    }
    res_dep = mchk.run_checks(
        candidate_path=dep_p,
        baseline_path=cand_p,
        fingerprint=cand_fp,
        coord_map=cm_dep,
        ticker="ACME",
        mode="update",
    )
    c04_dep = {
        (f["sheet"], f["cell"])
        for f in res_dep["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert ("Model - ACME", "E7") in c04_dep
    assert ("Model - ACME", "E13") in c04_dep
    assert ("vs Consensus", "C4") in c04_dep
    assert ("vs Consensus", "E2") not in c04_dep


def test_c04_snapshot_candidate_only_consensus_sheet_boundary_and_whole_word(tmp_path: Path) -> None:
    """R5 Item 2:
    - C04 builds snapshot set strictly from candidate (never merges stale coords from base_fp).
    - Consensus-named sheet snapshot scan terminates at blank row or next section header.
    - Section keywords use whole-word matching so 'Non-consensus' is NOT treated as a consensus block.
    """
    # 1) Whole-word section keyword test + consensus-named sheet boundary test
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - ACME"
    ws_m["A1"] = "($ MM)"
    ws_m["D1"] = "2025"
    ws_m["E1"] = "2026E"
    ws_m["A2"] = "Non-consensus Adjustments"
    ws_m["A2"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_m["C3"] = "Non-consensus Revenue"
    ws_m["E3"] = 999.0
    ws_m["A5"] = "Street Consensus"
    ws_m["A5"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_m["C6"] = "Revenue"
    ws_m["E6"] = 1000.0

    ws_c = wb.create_sheet("vs Consensus")
    ws_c["A1"] = "Period"
    ws_c["B1"] = "Metric"
    ws_c["C1"] = "House"
    ws_c["D1"] = "Consensus Snapshot"
    ws_c["E1"] = "Diff %"
    ws_c["A2"] = "2026E"
    ws_c["B2"] = "Total Revenue"
    ws_c["C2"] = "='Model - ACME'!E3"
    ws_c["D2"] = 1000.0
    ws_c["E2"] = "=(C2-D2)/ABS(D2)"
    # Row 3 BLANK -> terminates consensus table on vs Consensus!
    ws_c["A4"] = "Internal Note"
    ws_c["D4"] = 555.0
    # Second consensus table terminated immediately by next section header (no blank row)
    ws_c["A6"] = "Period"
    ws_c["B6"] = "Metric"
    ws_c["D6"] = "Street"
    ws_c["A7"] = "2027E"
    ws_c["B7"] = "Total Revenue"
    ws_c["D7"] = 1200.0
    ws_c["A8"] = "Income Statement"
    ws_c["A8"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_c["A9"] = "2027E"
    ws_c["D9"] = 1300.0

    p = tmp_path / "boundaries.xlsx"
    wb.save(p)
    fp = mfp.build_fingerprint(p, ticker="ACME")

    assert mfp._classify_section("Non-consensus") is None
    assert mfp._classify_section("Non-consensus Adjustments") is None
    assert mfp._classify_section("Street Consensus") == "consensus"

    m_snaps = set(fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert m_snaps == {"E6"}
    assert "E3" not in m_snaps

    c_snaps = set(fp["sheets"]["vs Consensus"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert c_snaps == {"D2", "D7"}
    assert "D4" not in c_snaps
    assert "D9" not in c_snaps

    # 2) Candidate-only snapshot set: coordinate E3 was a snapshot in baseline, now repurposed as House in candidate
    wb_base = openpyxl.Workbook()
    ws_b = wb_base.active
    ws_b.title = "Model - ACME"
    ws_b["A1"] = "($ MM)"
    ws_b["D1"] = "2025"
    ws_b["E1"] = "2026E"
    ws_b["A2"] = "Street Consensus"
    ws_b["C3"] = "Revenue"
    ws_b["E3"] = 1000.0
    ws_b["C5"] = "Total Revenue"
    ws_b["D5"] = 900.0
    ws_b["E5"] = "=D5*1.1"
    wb_base.create_sheet("README & Changelog")["A1"] = "Version"
    base_p = tmp_path / "base_snap.xlsx"
    wb_base.save(base_p)
    base_fp = mfp.build_fingerprint(base_p, ticker="ACME")
    assert base_fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"] == ["E3"]

    wb_cand = openpyxl.load_workbook(base_p, data_only=False)
    ws_cand = wb_cand["Model - ACME"]
    ws_cand["A2"] = "House Drivers"
    ws_cand["C3"] = "Driver Volume"
    ws_cand["E3"] = 1000.0
    ws_cand["E5"] = "=E3*1.2"
    cand_p = tmp_path / "cand_repurposed.xlsx"
    wb_cand.save(cand_p)
    wb_cand.close()

    res = mchk.run_checks(
        candidate_path=cand_p,
        baseline_path=base_p,
        fingerprint=base_fp,
        coord_map={
            "ops": [],
            "touched_cells": {"Model - ACME": ["A2", "C3", "E3", "E5"]},
            "added_period_cols": {},
            "rollover_actual_cols": {},
            "rollover_actual_cells": {},
            "cache_donor_path": str(base_p),
        },
        ticker="ACME",
        mode="update",
    )
    c04_findings = [f for f in res["findings"] if f["check_id"] == "C04"]
    assert c04_findings == []


def test_fill_section_row_inherits_col_or_row_style_and_xml_col_ranges_uncapped() -> None:
    """R5 Item 3:
    - openpyxl fill_section_row inherits column style (falling back to row style) on newly created cells.
    - XML column style range lookup handles wide <col min="1" max="5000"/> without a 2000-column cutoff.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E"), start=3):
        ws.cell(1, idx, label)

    ws.column_dimensions["D"].font = Font(name="Calibri", size=10, italic=True)
    ws.column_dimensions["D"].number_format = "0.0%"
    ws.row_dimensions[3].font = Font(name="Georgia", size=11, bold=True)
    ws.row_dimensions[3].number_format = "#,##0"

    ws["A3"] = "Section Header"
    ws["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws["E3"] = "Existing"
    ws["E3"].font = Font(name="Courier New", size=9)
    ws["E3"].number_format = "@"

    ms.fill_section_row(ws, 3, end_col=5, skip_col=1)

    # Newly created cell in col D inherits col D style (col takes precedence over row) + fill
    assert ms.get_cell_fill_rgb(ws["D3"]) == ms.SEC_REPORT_FILL
    assert ws["D3"].font.name == "Calibri" and ws["D3"].font.italic is True
    assert ws["D3"].number_format == "0.0%"

    # Newly created cell in col C (no col style) falls back to row 3 style + fill
    assert ms.get_cell_fill_rgb(ws["C3"]) == ms.SEC_REPORT_FILL
    assert ws["C3"].font.name == "Georgia" and ws["C3"].font.bold is True
    assert ws["C3"].number_format == "#,##0"

    # Existing styled cell E3 preserves its own font/number_format and only updates fill
    assert ms.get_cell_fill_rgb(ws["E3"]) == ms.SEC_REPORT_FILL
    assert ws["E3"].font.name == "Courier New"
    assert ws["E3"].number_format == "@"

    # XML <col min="1" max="5000" style="7"/> works past col 2001 with no c_min + 2000 cap
    sh_xml = etree.fromstring(
        f'<worksheet xmlns="{_SML}"><cols>'
        '<col min="1" max="5000" style="7"/>'
        '<col min="2400" max="2600" style="9"/>'
        "</cols></worksheet>"
    )
    ranges = ms._col_style_ranges_from_sheet_xml(sh_xml)
    assert ms._lookup_col_style_xf(ranges, 2005) == 7
    assert ms._lookup_col_style_xf(ranges, 2500) == 9
    assert ms._lookup_col_style_xf(ranges, 5000) == 7
    assert ms._lookup_col_style_xf(ranges, 5001) is None


def test_fix_view_preserves_frozen_splits_when_no_period_header_found(tmp_path: Path) -> None:
    """R5 Item 4: When no period header row is found on a frozen sheet, fix-view preserves
    the original frozen column/row split and only repositions the viewport scroll cells.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "Key"
    ws["B1"] = "Value"
    ws["C1"] = "Notes"
    ws["A2"] = "Ticker"
    ws["B2"] = "ACME"
    ws["C2"] = "Reference"
    ws.views.sheetView[0].pane = Pane(
        xSplit=3, ySplit=2, topLeftCell="Z99", activePane="bottomRight", state="frozen"
    )
    ws.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="Z99", sqref="Z99")]

    in_p = tmp_path / "no_period_in.xlsx"
    out_p = tmp_path / "no_period_out.xlsx"
    wb.save(in_p)

    rep = ms.fix_workbook_view(in_p, out_p)
    v_rep = rep["sheets"]["Summary"]["view"]
    assert v_rep["old_splits"] == [3, 2]
    assert v_rep["new_splits"] == [3, 2]
    assert v_rep["top_left_cell"] == "D3"
    assert v_rep["active_cell"] == "D3"

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        ws_out = wb_out["Summary"]
        assert ms.read_freeze_splits(ws_out) == (3, 2)
        assert ws_out.views.sheetView[0].pane.topLeftCell == "D3"
    finally:
        wb_out.close()


def test_fix_view_unhides_content_keeps_early_collapse_and_normalizes_fonts(tmp_path: Path) -> None:
    """Step 1 Item 1: fix-view retracts freeze pane, unhides non-empty rows & non-early cols,
    preserves left-side early-year collapsed outline cols, and normalizes non-Arial/等线 fonts
    to Arial 8 (keeping 等线 8, fixing 等线 11 to 等线 8) without altering formulas/caches."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    ws["A1"] = "($ MM)"
    # Annual cols: C=2018, D=2019 (early collapsed), E=2020 (mid hidden), F=2025, G=2026E
    # Quarterly cols: I=1Q22 (early collapsed), J=2Q22 (visible), K=3Q22 (mid hidden), L=4Q25, M=1Q26E..P=4Q26E
    headers = {
        3: "2018", 4: "2019", 5: "2020", 6: "2025", 7: "2026E",
        9: "1Q22", 10: "2Q22", 11: "3Q22", 12: "4Q25", 13: "1Q26E", 14: "2Q26E", 15: "3Q26E", 16: "4Q26E",
    }
    for ci, lbl in headers.items():
        ws.cell(1, ci, lbl).font = Font(name="Calibri", size=11)

    ws["B2"] = "Total Revenue"
    ws["B2"].font = Font(name="Noto Sans CJK SC", size=10, bold=True, color="0000FF")
    ws["B3"] = "营业收入"
    ws["B3"].font = Font(name="等线", size=8, color="008000")
    ws["B4"] = "净利润"
    ws["B4"].font = Font(name="等线", size=11, bold=True)
    ws["B5"] = "Hidden Cash Flow"
    ws["B5"].font = Font(name="Calibri", size=11)
    for ci in headers:
        ws.cell(2, ci, 100 + ci).font = Font(name="Calibri", size=11, color="0000FF")
        ws.cell(5, ci, 50 + ci).font = Font(name="Arial", size=8)
    ws["M2"] = "=L2*1.1"
    ws["M2"].font = Font(name="Calibri", size=11)

    # Row 5 (has content, outlineLevel=0) hidden -> must be unhidden
    # Row 6 (has content, outlineLevel=1) hidden -> MUST stay hidden (outline group preserved)
    # Row 8 (empty, outlineLevel=0) hidden -> stays hidden
    ws["B6"] = "Ratio Detail"
    ws["B6"].font = Font(name="Calibri", size=11)
    ws.row_dimensions[5].hidden = True
    ws.row_dimensions[6].hidden = True
    ws.row_dimensions[6].outlineLevel = 1
    ws.row_dimensions[8].hidden = True

    # Chinese cell with Calibri 11 -> must normalize to 等线 8
    ws["B7"] = "毛利率"
    ws["B7"].font = Font(name="Calibri", size=11)

    # All outlineLevel > 0 hidden cols (C, D, I, K) MUST stay hidden; only outlineLevel == 0 col E unhides
    for col_l in ("C", "D", "I", "K"):
        ws.column_dimensions[col_l].hidden = True
        ws.column_dimensions[col_l].outlineLevel = 1
    ws.column_dimensions["E"].hidden = True

    ws.views.sheetView[0].pane = Pane(xSplit=10, ySplit=4, topLeftCell="K5", activePane="bottomRight", state="frozen")
    ws.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="K5", sqref="K5")]

    in_p = tmp_path / "view_in.xlsx"
    out_p = tmp_path / "view_out.xlsx"
    wb.save(in_p)
    _inject_cached_v(in_p, "xl/worksheets/sheet1.xml", {"M2": "123.2"})

    rep = ms.fix_workbook_view(in_p, out_p)
    sh_rep = rep["sheets"]["Model"]
    assert sh_rep["view"]["new_splits"] == [2, 1]
    assert sh_rep["unhidden_rows"] == {"count": 1, "sample": [5]}
    assert sh_rep["unhidden_cols"] == {"count": 1, "sample": ["E"]}
    assert sh_rep["fonts_fixed"] > 0

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        w = wb_out["Model"]
        assert ms.read_freeze_splits(w) == (2, 1)
        assert not w.row_dimensions[5].hidden
        assert w.row_dimensions[6].hidden is True
        assert w.row_dimensions[8].hidden is True
        # All outlineLevel > 0 cols remain hidden; non-outline col E unhidden
        for col_l in ("C", "D", "I", "K"):
            assert w.column_dimensions[col_l].hidden is True
        assert not w.column_dimensions["E"].hidden
        # Font normalization: Chinese -> 等线 8, non-Chinese -> Arial 8, preserving bold/color
        assert w["B2"].font.name == "Arial" and w["B2"].font.size == 8 and w["B2"].font.bold is True
        assert ms.get_cell_font_rgb(w["B2"]) == "0000FF"
        assert w["B3"].font.name == "等线" and w["B3"].font.size == 8
        assert ms.get_cell_font_rgb(w["B3"]) == "008000"
        assert w["B4"].font.name == "等线" and w["B4"].font.size == 8 and w["B4"].font.bold is True
        assert w["B7"].font.name == "等线" and w["B7"].font.size == 8
        assert w["M2"].value == "=L2*1.1"
        assert w["M2"].font.name == "Arial" and w["M2"].font.size == 8
    finally:
        wb_out.close()

    wb_val = openpyxl.load_workbook(out_p, data_only=True)
    try:
        assert abs(float(wb_val["Model"]["M2"].value) - 123.2) < 1e-6
    finally:
        wb_val.close()


def test_internal_refs_placeholders_notice_only_and_remaining_issues_summary(tmp_path: Path) -> None:
    """Step 1 Items 2 & 5: internal tool/path refs & <YYYY placeholders are notice-only per sheet
    (never actionable), and remaining-issues.md starts with a per-code summary (3 examples each)
    plus fixed notices."""
    ws_dir = tmp_path / "ws"
    rdir = ws_dir / "research" / "2026-12-17-model-ACME"
    (ws_dir / "model").mkdir(parents=True)
    cand = ws_dir / "model" / "ACME-model-v01.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    ws["A1"] = "($ MM)"
    for idx, p in enumerate(("2018", "2025", "2026E", "2027E", "2028E"), start=4):
        ws.cell(1, idx, p)
    for idx, p in enumerate(("1Q24", "4Q25", "1Q26E", "2Q26E", "3Q26E", "4Q26E"), start=10):
        ws.cell(1, idx, p)
    ws["C3"] = "Revenue"
    ws["D3"] = 100.0
    ws["E3"] = 200.0
    ws["F3"] = "=E3*1.1"
    ws["G3"] = "=F3*1.1"
    ws["H3"] = "=G3*1.1"

    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Period"
    ws_cons["F1"] = "Source"
    ws_cons["F2"] = "Yahoo Finance (dalton_estimates)"
    ws_cons["F3"] = ".agents/skills/dalton-model"
    ws_cons["F4"] = "research/2026-12-17-model-ACME/model_dump/consensus.json"

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["B1"] = "Date"
    ws_rm["A2"] = "v01"
    ws_rm["B2"] = "<YYYY-MM-DD>"

    wb.save(cand)
    wb.close()
    _inject_cached_v(cand, "xl/worksheets/sheet1.xml", {"F3": "220", "G3": "242", "H3": "266.2"})

    res = mchk.write_check_and_ledger(
        workspace_dir=ws_dir,
        ticker="ACME",
        research_dir=rdir,
        candidate_path=cand,
        mode="update",
        manual=True,
    )
    # Also verify remaining-issues.md on disk starts with the summary section
    rem_disk = (rdir / "model_dump" / "remaining-issues.md").read_text(encoding="utf-8")
    assert rem_disk.startswith("## 摘要\n")
    assert "`vs Consensus`" in rem_disk and "`README & Changelog`" in rem_disk
    # Internal refs / placeholders produce 0 actionable findings of their own
    assert not any(
        "dalton_" in f["message"] or "<YYYY" in f["message"]
        for f in res["findings"]
    )
    notices = res["summary_notices"]
    assert any("`vs Consensus`" in n and "3 格" in n and "F2, F3, F4" in n for n in notices), notices
    assert any("`README & Changelog`" in n and "1 格" in n and "B2" in n for n in notices), notices

    # Summary block rendered directly at top of remaining-issues.md with 3 examples per code + notices
    sample_actionable = [
        {"check_id": "C03", "severity_class": "actionable", "sheet": "Model", "cell": f"E{r}", "message": f"Const {r}"}
        for r in range(1, 6)
    ] + [
        {"check_id": "C10", "severity_class": "actionable", "sheet": "Model", "cell": "F10", "message": "Sum mismatch"}
    ]
    rem_md = mchk._render_remaining_issues_md(
        sample_actionable,
        ["consensus"],
        "a" * 64,
        summary_notices=notices,
    )
    assert rem_md.startswith("## 摘要\n")
    summary_part, detail_part = rem_md.split("## 明细", 1)
    assert "本轮可修合计**：6 条（`C03`: 5、`C10`: 1）" in summary_part
    assert "`C03`（5 条）" in summary_part
    assert "Model!E1" in summary_part and "Model!E3" in summary_part
    assert "Model!E4" not in summary_part  # capped at 3 examples in summary
    assert "其余 2 条见明细" in summary_part
    assert "固定提示（不进修改回路）" in summary_part
    assert "`vs Consensus`" in summary_part and "`README & Changelog`" in summary_part
    assert "Model!E5" in detail_part


def test_default_template_has_clean_fonts_blank_date_and_build_mode_fills_date(tmp_path: Path) -> None:
    """Step 1 Item 6: default_model_template.xlsx has blank README!B2 & zero non-Arial-8 cells,
    and model_edit.py build mode writes today's date to README!B2."""
    tpl_path = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "assets" / "default_model_template.xlsx"
    wb = openpyxl.load_workbook(tpl_path, data_only=False)
    try:
        assert wb["README & Changelog"]["B2"].value is None
        bad_fonts = []
        for ws in wb.worksheets:
            for _, _, cell in ms._iter_stored_cells(ws):
                if ms._cell_has_value(cell):
                    f = cell.font
                    if f is None or f.name not in ("Arial", "等线") or f.size != 8:
                        bad_fonts.append((ws.title, cell.coordinate, f.name if f else None, f.size if f else None))
        assert bad_fonts == [], bad_fonts
    finally:
        wb.close()

    ws_dir = tmp_path / "ws"
    dump_dir = ws_dir / "research" / "2026-12-17-model-ACME" / "model_dump"
    dump_dir.mkdir(parents=True)
    out_p = dump_dir / "ACME-model-v01-staged.xlsx"
    fp = mfp.build_fingerprint(tpl_path, ticker="ACME")
    medit.apply_edit_plan(
        baseline_path=tpl_path,
        plan={"cell_edits": [{"sheet": "Model", "cell": "K4", "value": 100.0}]},
        output_path=out_p,
        ticker="ACME",
        workspace_dir=ws_dir,
        fingerprint=fp,
        skip_recalc=True,
        staging=True,
        mode="build",
    )
    wb_built = openpyxl.load_workbook(out_p, data_only=False)
    try:
        date_val = str(wb_built["README & Changelog"]["B2"].value or "")
        assert len(date_val) == 10 and date_val[4] == "-" and date_val[7] == "-", date_val
    finally:
        wb_built.close()


def test_remaining_issues_summary_and_check_md_enforce_strict_length_caps() -> None:
    """Round 2 Items 1 & 3: summary caps notices at 8 (160 chars each), check codes at 12,
    keeping summary under 40 lines / 6 KB; model-check.md caps optional_notices at 30."""
    # 15 distinct check codes (thousands of items) + 25 overly long notices
    actionable = [
        {
            "check_id": f"C{idx:02d}",
            "severity_class": "actionable",
            "sheet": "Model",
            "cell": f"E{r}",
            "message": f"Violation {idx}-{r} " + ("x" * 120),
        }
        for idx in range(1, 16)
        for r in range(1, 201)
    ]
    notices = [f"`Sheet{i}`：含内部工具名/内部路径（{i} 格，如 " + ("A1, " * 60) + ")" for i in range(1, 26)]

    rem_md = mchk._render_remaining_issues_md(
        actionable,
        ["consensus"],
        "b" * 64,
        summary_notices=notices,
    )
    summary_part, _ = rem_md.split("## 明细", 1)
    summary_lines = summary_part.splitlines()
    assert len(summary_lines) <= 40, len(summary_lines)
    assert len(summary_part.encode("utf-8")) <= 6144, len(summary_part.encode("utf-8"))
    assert "其他 3 类共 600 条" in summary_part
    assert "另有 17 条提示，见 model-check.md" in summary_part
    notice_bullet_lines = [ln for ln in summary_lines if ln.startswith("  - `Sheet")]
    assert len(notice_bullet_lines) == 8
    assert all(len(ln) <= 165 for ln in notice_bullet_lines)

    fake_res = {
        "candidate_path": "/tmp/cand.xlsx",
        "candidate_sha256": "b" * 64,
        "baseline_path": None,
        "baseline_sha256": None,
        "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
        "findings": [],
        "optional_notices": [f"Notice {i}: " + ("y" * 300) for i in range(45)],
    }
    chk_md = mchk._render_check_md(fake_res, "ACME", [])
    assert "另有 15 条提示已省略" in chk_md
    opt_section = chk_md.split("## 可选提示（不产生 actionable）", 1)[1]
    opt_bullets = [ln for ln in opt_section.splitlines() if ln.startswith("- Notice ")]
    assert len(opt_bullets) == 30
    assert all(len(ln) <= 245 for ln in opt_bullets)


def test_fix_view_round4_precision_scope_tolerance_inplace_and_c06_compliance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 & Round 5 Items 1–2:
    - Entirely hidden outline group stays hidden;
    - Intentional +1/+2 freeze col/row stays untouched; >2 retracted;
    - --ticker limits repair strictly to target-company sheets (company_tag == ticker);
      shared sheets (Comps / README) and peer sheets stay byte-for-byte untouched;
    - --in-place updates coord_map candidate_sha256, and subsequent C06 check has 0 actionable;
    - CLI output reports compact counts, fixed_sections as integer count, and workbook-wide sample_coords[:10].
    """
    ws_dir = tmp_path / "ws"
    rdir = ws_dir / "research" / "2026-12-17-model-ACME"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True)
    (ws_dir / "model").mkdir(parents=True)
    base_p = ws_dir / "model" / "ACME-model-v01.xlsx"
    cand_p = ws_dir / "model" / "ACME-model-v02.xlsx"

    def _build_wb(p: Path, *, include_v2: bool) -> None:
        wb = openpyxl.Workbook()
        # Target sheet 1: excessive freeze (9, 5) vs label_cols=3, hdr=1; entire annual block hidden in outlineLevel=1;
        # plus 12 hidden non-outline content rows to verify sample[:10] cap.
        ws_a = wb.active
        ws_a.title = "Model - ACME"
        _build_small_model_sheet(ws_a, label_cols=3, section_full=True)
        for col_l in ("D", "E", "F", "G"):  # ENTIRE annual group hidden in outlineLevel=1
            ws_a.column_dimensions[col_l].hidden = True
            ws_a.column_dimensions[col_l].outlineLevel = 1
        for r_i in range(10, 22):
            ws_a.cell(r_i, 3, f"Hidden row {r_i}").font = Font(name="Calibri", size=11)
            ws_a.row_dimensions[r_i].hidden = True
        ws_a.views.sheetView[0].pane = Pane(
            xSplit=9, ySplit=5, topLeftCell="J6", activePane="bottomRight", state="frozen"
        )
        ws_a.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="J6", sqref="J6")]

        # Target sheet 2: intentional +1 col freeze (xSplit=4 vs label_cols=3, ySplit=1) -> MUST stay (4, 1)
        ws_b = wb.create_sheet("Drivers - ACME")
        _build_small_model_sheet(ws_b, label_cols=3, section_full=True)
        ws_b.views.sheetView[0].pane = Pane(
            xSplit=4, ySplit=1, topLeftCell="E2", activePane="bottomRight", state="frozen"
        )
        ws_b.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="E2", sqref="E2")]

        # Peer sheet: non-Arial font + excessive freeze -> MUST stay byte-for-byte untouched under --ticker ACME
        ws_peer = wb.create_sheet("Model - PEER")
        _build_small_model_sheet(ws_peer, label_cols=3, section_full=True)
        ws_peer["C4"].font = Font(name="Calibri", size=11)
        ws_peer.views.sheetView[0].pane = Pane(
            xSplit=9, ySplit=5, topLeftCell="J6", activePane="bottomRight", state="frozen"
        )
        ws_peer.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="J6", sqref="J6")]

        # Shared sheet (company_tag is None): non-Arial font + hidden row -> MUST stay byte-for-byte untouched
        ws_comps = wb.create_sheet("Comps")
        ws_comps["A1"] = "Peer Comparison"
        ws_comps["A1"].font = Font(name="Calibri", size=11)
        ws_comps["A2"] = "Hidden Comp"
        ws_comps["A2"].font = Font(name="Calibri", size=11)
        ws_comps.row_dimensions[2].hidden = True

        ws_rm = wb.create_sheet("README & Changelog")
        ws_rm["A1"] = "Version"
        ws_rm["B1"] = "Date"
        ws_rm["A2"] = "v01"
        ws_rm["B2"] = "2026-12-01"
        ws_rm["A2"].font = Font(name="Calibri", size=11)
        if include_v2:
            ws_rm["A3"] = "v02"
            ws_rm["B3"] = "2026-12-17"
        wb.save(p)
        wb.close()

    _build_wb(base_p, include_v2=False)
    _build_wb(cand_p, include_v2=True)
    for p in (base_p, cand_p):
        _inject_cached_v(p, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
        _inject_cached_v(p, "xl/worksheets/sheet2.xml", {"K4": "115.5", "L4": "121.275"})
        _inject_cached_v(p, "xl/worksheets/sheet3.xml", {"K4": "115.5", "L4": "121.275"})

    with zipfile.ZipFile(cand_p, "r") as zf:
        peer_xml_before = zf.read("xl/worksheets/sheet3.xml")
        comps_xml_before = zf.read("xl/worksheets/sheet4.xml")
        readme_xml_before = zf.read("xl/worksheets/sheet5.xml")

    cm_path = dump_dir / "coord_map.json"
    cm_path.write_text(
        json.dumps({"candidate_sha256": mfp.file_sha256(cand_p), "touched_cells": {}}),
        encoding="utf-8",
    )

    rc = ms.main([
        "fix-view",
        str(cand_p),
        "--ticker", "ACME",
        "--coord-map", str(cm_path),
        "--in-place",
    ])
    assert rc == 0
    cli_rep = json.loads(capsys.readouterr().out)
    assert cli_rep["in_place"] is True
    assert cli_rep["sha256"] == mfp.file_sha256(cand_p)
    assert json.loads(cm_path.read_text(encoding="utf-8"))["candidate_sha256"] == cli_rep["sha256"]
    assert isinstance(cli_rep["fixed_sections"], int)
    assert "sheets" not in cli_rep
    assert cli_rep["rows_unhidden"] == 12
    assert len(cli_rep["sample_coords"]) == 10

    with zipfile.ZipFile(cand_p, "r") as zf:
        assert zf.read("xl/worksheets/sheet3.xml") == peer_xml_before
        assert zf.read("xl/worksheets/sheet4.xml") == comps_xml_before
        assert zf.read("xl/worksheets/sheet5.xml") == readme_xml_before

    wb_after = openpyxl.load_workbook(cand_p, data_only=False)
    try:
        assert ms.read_freeze_splits(wb_after["Model - ACME"]) == (3, 1)
        assert ms.read_freeze_splits(wb_after["Drivers - ACME"]) == (4, 1)  # +1 col preserved!
        assert ms.read_freeze_splits(wb_after["Model - PEER"]) == (9, 5)    # peer untouched!
        assert wb_after["Comps"]["A1"].font.name == "Calibri"               # shared untouched!
        assert wb_after["Comps"].row_dimensions[2].hidden is True           # shared untouched!
        assert wb_after["README & Changelog"]["A2"].font.name == "Calibri"  # shared untouched!
        for col_l in ("D", "E", "F", "G"):
            assert wb_after["Model - ACME"].column_dimensions[col_l].hidden is True
    finally:
        wb_after.close()

    # Subsequent check: retracted freeze pane is compliant (0 C06 actionable) and peer sheet untouched (0 C14)
    chk = mchk.run_checks(
        candidate_path=cand_p,
        baseline_path=base_p,
        ticker="ACME",
        coord_map=json.loads(cm_path.read_text(encoding="utf-8")),
        mode="update",
    )
    assert chk["candidate_sha256"] == cli_rep["sha256"]
    c06_c14_act = [
        f for f in chk["findings"]
        if f["check_id"] in ("C06", "C14") and f["severity_class"] == "actionable"
    ]
    assert c06_c14_act == [], c06_c14_act


def test_round4_detail_caps_cli_stdout_and_fallback_ledger_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 Items 5 & 6:
    - model-check.md & remaining-issues.md cap details at 30 per check code;
    - write_check_and_ledger writes full findings to model-findings.json;
    - CLI `check` stdout JSON truncates findings per code with findings_total/findings_truncated;
    - write_fallback_ledger merges prior check actionable items & notices BEFORE rendering summary.
    """
    ws_dir = tmp_path / "ws"
    rdir = ws_dir / "research" / "2026-12-17-model-ACME"
    (ws_dir / "model").mkdir(parents=True)
    cand = ws_dir / "model" / "ACME-model-v01.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    ws["A1"] = "($ MM)"
    for idx, p in enumerate(("2018", "2025", "2026E", "2027E", "2028E"), start=4):
        ws.cell(1, idx, p)
    # Missing next-FY 4 quarters (1Q27E..4Q27E) -> triggers C02 actionable
    for idx, p in enumerate(("1Q24", "3Q26", "4Q26E"), start=10):
        ws.cell(1, idx, p)
    ws["A2"] = "Income Statement"
    ws["C3"] = "Total Revenue"
    ws["D3"] = 100.0
    # Add 40 hardcoded black-font forecast output rows in 2026E -> triggers 40 C03 actionable findings (> 30 cap!)
    # Plus 35 OFFSET dynamic refs in 2027E to verify dynamic_refs stdout truncation + total count
    for r_i in range(4, 44):
        ws.cell(r_i, 3, f"Operating Profit {r_i}")
        ws.cell(r_i, 5, 10.0)
        c_fc = ws.cell(r_i, 6, 12.0)  # hardcoded forecast amount (black font, non-driver)
        c_fc.font = Font(name="Arial", size=8, color="000000")
        if r_i < 39:
            ws.cell(r_i, 7, f"=OFFSET(F{r_i},0,0)")
    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["B1"] = "Date"
    ws_rm["A2"] = "v01"
    ws_rm["B2"] = "<YYYY-MM-DD>"
    wb.save(cand)
    wb.close()

    rc = mchk.main([
        "check",
        "--workspace", str(ws_dir),
        "--ticker", "ACME",
        "--research-dir", str(rdir),
        "--candidate", str(cand),
        "--mode", "build",
        "--manual",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert len(cli_out["findings"]) == 30
    assert cli_out["findings_total"] > 30
    assert cli_out["findings_truncated"] is True
    assert len(cli_out["dynamic_refs"]) == 30
    assert cli_out["dynamic_refs_total"] == 35
    assert "optional_notices_total" in cli_out
    assert "summary_notices_total" in cli_out
    if isinstance(cli_out.get("gridcraft_check"), dict):
        assert "mismatches" not in cli_out["gridcraft_check"]
        assert "mismatches_count" in cli_out["gridcraft_check"]

    dump_dir = rdir / "model_dump"
    full_json = json.loads((dump_dir / "model-findings.json").read_text(encoding="utf-8"))
    assert len(full_json["findings"]) == cli_out["findings_total"]
    assert len(full_json["dynamic_refs"]) == 35
    chk_md = (dump_dir / "model-check.md").read_text(encoding="utf-8")
    rem_md = (dump_dir / "remaining-issues.md").read_text(encoding="utf-8")
    assert "`[C03]` 另有 " in chk_md and "model-findings.json" in chk_md
    assert "`[C03 | 本轮可修未消]` 另有 " in rem_md and "model-findings.json" in rem_md

    # Fallback ledger for SAME SHA merges prior check actionable items (C02 & C03) + notices into summary
    fb = mchk.write_fallback_ledger(
        workspace_dir=ws_dir,
        ticker="ACME",
        research_dir=rdir,
        candidate_path=cand,
        failed_stages=["consensus"],
        manual=True,
        reason="consensus stage timed out",
    )
    assert fb["final_status"] == "delivered_with_open_issues"
    rem_fb = (dump_dir / "remaining-issues.md").read_text(encoding="utf-8")
    summary_fb, detail_fb = rem_fb.split("## 明细", 1)
    assert "本轮可修合计**：0 条" not in summary_fb
    assert "`C02`: 1" in summary_fb
    assert "`C03`: " in summary_fb
    assert "`README & Changelog`" in summary_fb
    assert "[C02 | 本轮可修未消]" in detail_fb

    # Round 5 Item 6: Fallback ledger for a DIFFERENT candidate SHA must NOT carry stale notices/findings!
    cand_new = ws_dir / "model" / "ACME-model-v02.xlsx"
    wb_new = openpyxl.load_workbook(cand, data_only=False)
    wb_new["README & Changelog"]["B2"] = "2026-12-17"
    wb_new.save(cand_new)
    wb_new.close()
    fb_new = mchk.write_fallback_ledger(
        workspace_dir=ws_dir,
        ticker="ACME",
        research_dir=rdir,
        candidate_path=cand_new,
        failed_stages=["check"],
        manual=True,
        reason="check timed out on v02",
    )
    assert fb_new["final_status"] == "delivered_with_open_issues"
    rem_new = (dump_dir / "remaining-issues.md").read_text(encoding="utf-8")
    assert "`README & Changelog`" not in rem_new
    assert "`C02`" not in rem_new and "`C03`" not in rem_new


def test_model_edit_fills_blank_or_placeholder_readme_b2_in_update_mode(tmp_path: Path) -> None:
    """Round 4 Item 8: model_edit.py fills blank or <YYYY README!B2 with today's date in update mode too."""
    for label, b2_init in (("blank", None), ("placeholder", "<YYYY-MM-DD>")):
        ws_dir = tmp_path / label
        (ws_dir / "model").mkdir(parents=True)
        base_p = ws_dir / "model" / "ACME-model-v01.xlsx"
        out_p = ws_dir / "model" / "ACME-model-v02.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Model"
        ws["A1"] = "($ MM)"
        ws["C1"] = "2025"
        ws["D1"] = "2026E"
        ws["B2"] = "Revenue"
        ws["C2"] = 100.0
        ws["D2"] = 110.0
        ws_rm = wb.create_sheet("README & Changelog")
        ws_rm["A1"] = "Version"
        ws_rm["B1"] = "Date"
        ws_rm["A2"] = "v01"
        ws_rm["B2"] = b2_init
        wb.save(base_p)
        wb.close()

        fp = mfp.build_fingerprint(base_p, ticker="ACME")
        medit.apply_edit_plan(
            baseline_path=base_p,
            plan={
                "cell_edits": [{"sheet": "Model", "cell": "D2", "value": 120.0}],
                "changelog_entry": {"version": "v02", "date": "2020-01-01", "summary": "test"},
            },
            output_path=out_p,
            ticker="ACME",
            workspace_dir=ws_dir,
            fingerprint=fp,
            skip_recalc=True,
            mode="update",
        )
        wb_out = openpyxl.load_workbook(out_p, data_only=False)
        try:
            got = str(wb_out["README & Changelog"]["B2"].value or "")
            assert got == date.today().isoformat(), (label, got)
        finally:
            wb_out.close()
