"""Minimal unit tests for modeling check / consensus / basis / audit / schema false-positive fixes."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
from lxml import etree
from openpyxl.comments import Comment

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
AUDIT_SCRIPT = REPO_ROOT / "plugins" / "langalpha_deliverables" / "skills" / "xlsx" / "scripts" / "audit.py"
CORE_COMMON_SCHEMA = REPO_ROOT / "src" / "dalton" / "knowledge" / "schemas" / "common.schema.json"
SKILL_COMMON_SCHEMA = (
    REPO_ROOT
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-init-company"
    / "references"
    / "schemas"
    / "common.schema.json"
)


def _load_mod(name: str, path: Path) -> Any:
    for mod_dir in (SCRIPTS_DIR, path.parent):
        if str(mod_dir) not in sys.path:
            sys.path.insert(0, str(mod_dir))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mfp = _load_mod("model_fingerprint_fixes", SCRIPTS_DIR / "model_fingerprint.py")
mchk = _load_mod("model_check_fixes", SCRIPTS_DIR / "model_check.py")
mcons = _load_mod("model_consensus_fixes", SCRIPTS_DIR / "model_consensus.py")
mstyle = _load_mod("model_style_fixes", SCRIPTS_DIR / "model_style.py")
mbasis = _load_mod("model_basis_fixes", SCRIPTS_DIR / "model_basis.py")
xlsx_audit = _load_mod("xlsx_audit_fixes", AUDIT_SCRIPT)


def _inject_cached_v(xlsx_path: Path, sheet_xml: str, values: dict[str, str]) -> None:
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    root = etree.fromstring(payload[sheet_xml])
    want = {k.upper(): str(v) for k, v in values.items()}
    for c_el in root.iter(f"{{{sml}}}c"):
        ref = (c_el.get("r") or "").upper()
        if ref in want:
            v_el = c_el.find(f"{{{sml}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{sml}}}v")
            v_el.text = want[ref]
    payload[sheet_xml] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            zout.writestr(info.filename, payload[info.filename])


def test_model_basis_consensus_check_single_target_sheet_selector(tmp_path: Path) -> None:
    """Item 2: Only model_basis._select_target_model_sheet defines primary-sheet selection; all callers agree."""
    assert not hasattr(mcons, "_select_target_model_sheet")
    assert not hasattr(mchk, "_select_primary_pl_sheet")

    ws_dir = tmp_path / "ws"
    model_dir = ws_dir / "model"
    model_dir.mkdir(parents=True)
    wb_path = model_dir / "ACME-model-v01.xlsx"

    wb = openpyxl.Workbook()
    ws_bs = wb.active
    assert ws_bs is not None
    ws_bs.title = "Balance Sheet"
    ws_bs["A1"] = "($ MM)"
    ws_bs["D1"] = "2025"
    ws_bs["E1"] = "2026E"
    ws_bs["C2"] = "Total Assets"
    ws_bs["D2"] = 5000.0
    ws_bs["E2"] = 5500.0

    ws_is = wb.create_sheet("Income Statement")
    ws_is["A1"] = "($ MM)"
    ws_is["D1"] = "2025"
    ws_is["E1"] = "2026E"
    ws_is["C2"] = "Total Revenue"
    ws_is["D2"] = 1000.0
    ws_is["E2"] = 1200.0

    ws_m = wb.create_sheet("Model")
    ws_m["A1"] = "($ MM)"
    ws_m["D1"] = "2025"
    ws_m["E1"] = "2026E"
    ws_m["C2"] = "Memo Item"
    ws_m["D2"] = 10.0
    ws_m["E2"] = 12.0
    wb.save(wb_path)
    wb.close()

    fp = mfp.build_fingerprint(wb_path, ticker="ACME")

    # Auto-inferred unit record on Balance Sheet must NOT be treated as an analyst primary-sheet declaration
    mbasis.record_inferred_model_basis(
        workspace_dir=ws_dir,
        ticker="ACME",
        sheet="Balance Sheet",
        currency="USD",
        unit_scale=1_000_000,
        evidence="auto-inferred from Balance Sheet",
    )

    # All three callers pick Income Statement (revenue + periods beats Model with memo-only row)
    basis_sel = mbasis._select_target_model_sheet(fp, "ACME", workspace_dir=ws_dir)
    _, cons_basis = mcons._extract_house_values_from_model(wb_path, "ACME")
    check_sel = mchk.model_basis._select_target_model_sheet(fp, "ACME", workspace_dir=ws_dir)
    trend_md = "\n".join(mchk._extract_trend_table(fp, "ACME", workspace_dir=ws_dir))

    assert basis_sel == "Income Statement"
    assert cons_basis["target_sheet"] == "Income Statement"
    assert check_sel == "Income Statement"
    assert "总收入" in trend_md

    # A unit-only declaration on a sheet without revenue + periods does not move the primary sheet
    mbasis.declare_model_basis(
        workspace_dir=ws_dir,
        ticker="ACME",
        sheet="Balance Sheet",
        currency="USD",
        unit_scale=1_000_000,
    )
    assert mbasis._select_target_model_sheet(fp, "ACME", workspace_dir=ws_dir) == "Income Statement"

    # Tie-breaker: when Income Statement and Model have equal anchors & period cols, Model* wins
    tie_path = tmp_path / "tie.xlsx"
    wb_tie = openpyxl.Workbook()
    ws_t1 = wb_tie.active
    assert ws_t1 is not None
    ws_t1.title = "Income Statement"
    ws_t1["A1"] = "($ MM)"
    ws_t1["D1"] = "2025"
    ws_t1["E1"] = "2026E"
    ws_t1["C2"] = "Total Revenue"
    ws_t1["D2"] = 100.0
    ws_t1["E2"] = 120.0
    ws_t2 = wb_tie.create_sheet("Model")
    ws_t2["A1"] = "($ MM)"
    ws_t2["D1"] = "2025"
    ws_t2["E1"] = "2026E"
    ws_t2["C2"] = "Total Revenue"
    ws_t2["D2"] = 100.0
    ws_t2["E2"] = 120.0
    wb_tie.save(tie_path)
    wb_tie.close()
    assert mbasis._select_target_model_sheet(mfp.build_fingerprint(tie_path, ticker="ACME"), "ACME") == "Model"

    # Among revenue + period candidates, an analyst-declared sheet beats the Model* tie-break
    assert (
        mbasis._select_target_model_sheet(
            mfp.build_fingerprint(tie_path, ticker="ACME"), "ACME", declared_sheets=["Income Statement"]
        )
        == "Income Statement"
    )

    # Consensus sheets recognised by the fingerprint are never the primary sheet, even with more anchors
    cons_path = tmp_path / "cons.xlsx"
    wb_c = openpyxl.Workbook()
    ws_c1 = wb_c.active
    assert ws_c1 is not None
    ws_c1.title = "市场预期"
    ws_c1["A1"] = "($ MM)"
    ws_c1["D1"] = "2025"
    ws_c1["E1"] = "2026E"
    for r_i, lbl in enumerate(("Total Revenue", "Gross Profit", "Operating Income", "Net Income"), start=2):
        ws_c1[f"C{r_i}"] = lbl
        ws_c1[f"D{r_i}"] = 100.0
        ws_c1[f"E{r_i}"] = 120.0
    ws_c2 = wb_c.create_sheet("Model")
    ws_c2["A1"] = "($ MM)"
    ws_c2["D1"] = "2025"
    ws_c2["E1"] = "2026E"
    ws_c2["C2"] = "Total Revenue"
    ws_c2["D2"] = 100.0
    ws_c2["E2"] = 120.0
    wb_c.save(cons_path)
    wb_c.close()
    cons_fp = mfp.build_fingerprint(cons_path, ticker="ACME")
    assert mfp._is_consensus_sheet_name("市场预期")
    assert mbasis._select_target_model_sheet(cons_fp, "ACME") == "Model"

    # The Model* fallback skips consensus-named sheets too
    fb_fp = {
        "sheet_order": [{"name": "Model 市场预期", "company_tag": None}, {"name": "Model - ACME", "company_tag": None}],
        "sheets": {"Model 市场预期": {}, "Model - ACME": {}},
    }
    assert mbasis._select_target_model_sheet(fb_fp, "ACME", declared_sheets=[]) == "Model - ACME"

    # Fallback to Model* when no sheet has revenue + period headers
    wb2_path = tmp_path / "fallback.xlsx"
    wb2 = openpyxl.Workbook()
    ws_notes = wb2.active
    assert ws_notes is not None
    ws_notes.title = "Notes"
    ws_notes["A1"] = "Readme"
    ws_m2 = wb2.create_sheet("Model")
    ws_m2["A1"] = "($ MM)"
    ws_m2["D1"] = "2025"
    ws_m2["C2"] = "Headcount"
    ws_m2["D2"] = 500
    wb2.save(wb2_path)
    wb2.close()
    assert mbasis._select_target_model_sheet(mfp.build_fingerprint(wb2_path, ticker="ACME"), "ACME") == "Model"


def test_model_check_external_ref_input_narrowed_and_shared_between_c03_and_c04(tmp_path: Path) -> None:
    """Item 3: Blue no-fill House Total Revenue is STILL flagged by C03, while consensus-sheet / consensus-labeled external refs are exempted in C03 and tracked as snapshots in C04."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"

    # House Total Revenue hardcoded as blue no-fill constant in forecast col -> MUST trigger C03!
    ws["C2"] = "Total Revenue"
    ws["D2"] = 1000.0
    mstyle.apply_cell_style(ws["D2"], "historical_actual")
    ws["E2"] = 1150.0
    mstyle.apply_cell_style(ws["E2"], "external_input")

    # External reference row matching consensus/sell-side keyword -> exempted by C03, added to C04 snapshots
    ws["C4"] = "卖方预期收入"
    ws["D4"] = 980.0
    ws["E4"] = 1150.0
    mstyle.apply_cell_style(ws["E4"], "external_input")

    # House formula reading the sell-side external ref cell -> MUST trigger C04 (shared snapshot set!)
    ws["C5"] = "Operating Income"
    ws["D5"] = 200.0
    ws["E5"] = "=E4*0.2"
    mstyle.apply_cell_style(ws["E5"], "formula")

    # Comparison formulas using 一致预期 / 卖方 / Consensus -> exempted in C04
    ws["C6"] = "一致预期"
    ws["E6"] = "=E5-'Street vs House'!E2"
    ws["C7"] = "卖方对比"
    ws["E7"] = "=E5/'Street vs House'!E2-1"
    ws["C8"] = "Consensus"
    ws["E8"] = "=E5-'Street vs House'!E2"

    # Generic comparison word without a consensus keyword -> house forecast constant, still reviewed by C03
    ws["C9"] = "Budget Variance"
    ws["E9"] = 50.0
    mstyle.apply_cell_style(ws["E9"], "external_input")

    # Consensus-named sheet with forecast period column + blue no-fill external input -> NOT flagged by C03/C04
    ws_cons = wb.create_sheet("Street vs House")
    ws_cons["A1"] = "($ MM)"
    ws_cons["D1"] = "2025"
    ws_cons["E1"] = "2026E"
    ws_cons["C2"] = "Total Revenue"
    ws_cons["D2"] = 1000.0
    ws_cons["E2"] = 1150.0
    mstyle.apply_cell_style(ws_cons["E2"], "external_input")

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    cand = tmp_path / "ext_ref.xlsx"
    wb.save(cand)
    wb.close()
    _inject_cached_v(cand, "xl/worksheets/sheet1.xml", {"E5": "230.0", "E6": "-920.0", "E7": "-0.8", "E8": "-920.0"})

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=None,
        ticker="ACME",
        coord_map={
            "touched_cells": {
                "Model - ACME": ["E2", "E4", "E5", "E6", "E7", "E8", "E9"],
                "Street vs House": ["E2"],
            }
        },
        mode="build",
    )
    c03_act = {
        (f["sheet"], f["cell"])
        for f in res["findings"]
        if f["check_id"] == "C03" and f["severity_class"] == "actionable"
    }
    c04_act = {
        (f["sheet"], f["cell"])
        for f in res["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }

    # House forecast Total Revenue (Model - ACME!E2) MUST still be flagged by C03
    assert ("Model - ACME", "E2") in c03_act, c03_act
    c03_all = {(f["sheet"], f["cell"]) for f in res["findings"] if f["check_id"] == "C03"}
    assert ("Model - ACME", "E9") in c03_all, c03_all
    # Consensus sheet (Street vs House!E2) and sell-side row (Model - ACME!E4) must NOT be flagged by C03
    assert ("Street vs House", "E2") not in c03_act, c03_act
    assert ("Model - ACME", "E4") not in c03_act, c03_act
    # C04 shares the external ref snapshot set: House formula E5 reading E4 IS flagged, while E4 and Street vs House!E2 are NOT
    assert ("Model - ACME", "E5") in c04_act, c04_act
    assert ("Model - ACME", "E4") not in c04_act, c04_act
    assert ("Street vs House", "E2") not in c04_act, c04_act
    for word in ("一致预期", "卖方", "Consensus"):
        assert mchk._COMPARISON_LABEL_RE.search(word), word


def test_model_check_c05_note_comment_summary_and_c08_zero_message(tmp_path: Path) -> None:
    """Items 1 & 4: C05 summarizes comments per sheet, relaxes '<' note prefix, and C08 gives explicit keep-0 hint."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"
    ws["F1"] = "Notes"

    # Row 2: hist_estimate with non-empty note NOT starting with '<' -> accepted
    ws["C2"] = "Estimated Segment"
    ws["D2"] = 120.0
    mstyle.apply_cell_style(ws["D2"], "historical_estimate", hist_est_variant="yellow")
    ws["F2"] = "公司电话会估算"
    mstyle.apply_cell_style(ws["F2"], "source_note")

    # Row 3: hist_estimate with empty note -> still flagged by C05
    ws["C3"] = "Unnoted Estimate"
    ws["D3"] = 80.0
    mstyle.apply_cell_style(ws["D3"], "historical_estimate", hist_est_variant="yellow")

    # Row 4: bare 0 forecast input without note -> C08 actionable with explicit keep-0 message
    ws["C4"] = "Other Expense"
    ws["D4"] = 50.0
    ws["E4"] = 0.0
    mstyle.apply_cell_style(ws["E4"], "driver_assumption")

    # Multiple new Excel cell comments on same sheet -> summarized into ONE C05 finding
    ws["D2"].comment = Comment("note 1", "Author")
    ws["D3"].comment = Comment("note 2", "Author")
    ws["E4"].comment = Comment("note 3", "Author")

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    cand = tmp_path / "c05_c08.xlsx"
    wb.save(cand)
    wb.close()

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=None,
        ticker="ACME",
        coord_map={"touched_cells": {"Model - ACME": ["D2", "D3", "E4"]}},
        mode="build",
    )
    c05_act = [f for f in res["findings"] if f["check_id"] == "C05" and f["severity_class"] == "actionable"]
    c05_comments = [f for f in c05_act if "批注" in f["message"]]
    c05_notes = [f for f in c05_act if "备注列" in f["message"] and "批注" not in f["message"]]

    assert len(c05_comments) == 1, c05_comments
    assert c05_comments[0]["sheet"] == "Model - ACME"
    assert c05_comments[0]["details"]["count"] == 3

    assert {f["cell"] for f in c05_notes} == {"D3"}, c05_notes

    c08_act = [f for f in res["findings"] if f["check_id"] == "C08" and f["severity_class"] == "actionable"]
    assert len(c08_act) == 1 and c08_act[0]["cell"] == "E4", c08_act
    assert "写一句原因即可；有意设为 0 的保持 0" in c08_act[0]["message"]


def test_audit_total_label_and_common_schema_cy_period() -> None:
    """Item 7: audit.py TOTAL_LABEL drops standalone net/net debt while keeping net income; both common schemas accept CY\\d{4}."""
    assert xlsx_audit.TOTAL_LABEL.search("Total Revenue")
    assert xlsx_audit.TOTAL_LABEL.search("Subtotal")
    assert xlsx_audit.TOTAL_LABEL.search("Net Income")
    assert not xlsx_audit.TOTAL_LABEL.search("Net Debt")
    assert not xlsx_audit.TOTAL_LABEL.search("Net Additions")
    assert not xlsx_audit.TOTAL_LABEL.search("Net")

    core_doc = json.loads(CORE_COMMON_SCHEMA.read_text(encoding="utf-8"))
    skill_doc = json.loads(SKILL_COMMON_SCHEMA.read_text(encoding="utf-8"))
    assert core_doc["$defs"]["period"] == skill_doc["$defs"]["period"]

    period_re = re.compile(core_doc["$defs"]["period"]["pattern"])
    assert period_re.match("CY2026")
    assert period_re.match("FY2026")
    assert not period_re.match("XY2026")
