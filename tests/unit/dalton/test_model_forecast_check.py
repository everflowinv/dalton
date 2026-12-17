"""``dalton-model/scripts/model_forecast_check.py``: previous-version forecast vs new actuals."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"


def _load() -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        "model_forecast_check_under_test", SCRIPTS_DIR / "model_forecast_check.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


fc = _load()

PRIOR = "model/ABC-model-v01.xlsx"
NEW = "model/ABC-model-v02.xlsx"
RD = "research/2026-11-01-deep-3Q26"

# Prior v01: 3Q26 is a forecast column. F10 revenue, F12 operating margin (a
# percent-formatted cell), F14 a driver, F16 a KPI the update leaves as forecast.
PRIOR_CELLS: dict[str, Any] = {
    "F10": 100.0,
    "F12": 0.20,
    "F14": 5.0,
    "F16": 7.0,
    "H20": 4.2,
}
NEW_CELLS: dict[str, Any] = {
    "F10": 110.0,
    "F12": 0.18,
    "F14": 6.0,
    "F16": 7.0,
    "H20": 4.5,
}


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _write_model(
    ws: Path,
    rel: str,
    cells: dict[str, Any],
    pct: tuple[str, ...] = (),
    formulas: dict[str, tuple[str, float]] | None = None,
    pct_format: str = "0.0%",
) -> str:
    """*formulas*: ``coord -> (expression, cached value)``, as if Excel had recalculated."""
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    sheet = wb.active
    sheet.title = "Model"
    for coord, val in cells.items():
        sheet[coord] = val
    for coord, (expr, _) in (formulas or {}).items():
        sheet[coord] = f"={expr}"
    for coord in pct:
        sheet[coord].number_format = pct_format
    wb.save(target)
    if formulas:
        part = "xl/worksheets/sheet1.xml"
        with zipfile.ZipFile(target) as zin:
            entries = {n: zin.read(n) for n in zin.namelist()}
        xml = entries[part].decode("utf-8")
        for expr, cached in formulas.values():
            xml = xml.replace(f"<f>{expr}</f><v></v>", f"<f>{expr}</f><v>{cached}</v>")
        entries[part] = xml.encode("utf-8")
        tmp = target.with_suffix(".tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
            for name, data in entries.items():
                zout.writestr(name, data)
        shutil.move(tmp, target)
    return hashlib.sha256(target.read_bytes()).hexdigest()


def _prior_version(extra_kos: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {
        "id": "v01",
        "path": PRIOR,
        "created_at": "2026-08-01T00:00:00+00:00",
        "reason": "建模",
        "recalculated": True,
        "actuals_through": {"period": "2Q26"},
        "key_outputs": [
            {
                "name": "Total revenue",
                "cell": "Model!F10",
                "value": 99.0,
                "unit": "USD_mn",
                "period": "3Q26",
            },
            {
                "name": "Operating margin",
                "cell": "Model!F12",
                "value": 20.0,
                "unit": "pct",
                "period": "3Q26",
                "kind": "driver",
            },
            {
                "name": "Active users",
                "cell": "Model!F16",
                "value": 7.0,
                "unit": "count_mn",
                "period": "3Q26",
            },
            {
                "name": "FY2026 EPS",
                "cell": "Model!H20",
                "value": 4.2,
                "unit": "per_share",
                "period": "FY2026",
            },
            *extra_kos,
        ],
    }


def _workspace(
    ws: Path,
    *,
    new_cells: dict[str, Any] | None = None,
    new_pct: tuple[str, ...] = ("F12",),
    ops: list[dict[str, Any]] | None = None,
    filled: tuple[str, ...] = ("F10", "F12", "F14"),
    prior_cells: dict[str, Any] | None = None,
    prior_formulas: dict[str, tuple[str, float]] | None = None,
    new_formulas: dict[str, tuple[str, float]] | None = None,
    extra_kos: tuple[dict[str, Any], ...] = (),
    pending: list[str] | None = None,
    prior_pct: tuple[str, ...] = ("F12",),
    rolled_cols: dict[str, list[str]] | None = None,
    recast: tuple[str, ...] = (),
    basis: dict[str, Any] | None = None,
    mapping_rows: list[dict[str, Any]] | None = None,
    pct_format: str = "0.0%",
) -> None:
    """A model rolled forward one quarter: v01 forecast 3Q26, v02 holds its actuals.

    *pending* writes ``data/actuals/ABC/mapping.json`` with those ``pending_cells``;
    ``None`` leaves the mapping file out. *rolled_cols* is the coord map's declared
    ``rollover_actual_cols``; ``None`` leaves it out (columns are then inferred).
    """
    prior_sha = _write_model(
        ws,
        PRIOR,
        prior_cells or PRIOR_CELLS,
        pct=prior_pct,
        formulas=prior_formulas,
        pct_format=pct_format,
    )
    new_sha = _write_model(
        ws,
        NEW,
        new_cells or NEW_CELLS,
        pct=new_pct,
        formulas=new_formulas,
        pct_format=pct_format,
    )
    _write_json(
        ws / "data" / "models.json",
        {
            "schema_version": 1,
            "current": "v01",
            "versions": [_prior_version(extra_kos)],
        },
    )
    if pending is not None:
        _write_json(
            ws / "data" / "actuals" / "ABC" / "mapping.json",
            {
                "ticker": "ABC",
                "rows": mapping_rows or [],
                "pending_cells": pending,
                **({"model_basis": basis} if basis else {}),
            },
        )
    _write_json(
        ws / "data" / "drivers.json",
        {
            "drivers": [
                {
                    "id": "K1",
                    "name": "Paid units growth",
                    "sensitivity": {
                        "model_ref": {
                            "kind": "model_cell",
                            "cell": "Model!F14",
                            "period": "3Q26",
                        }
                    },
                },
                {
                    "id": "K2",
                    "name": "Long-run margin",
                    "sensitivity": {
                        "model_ref": {
                            "kind": "model_cell",
                            "cell": "Model!H22",
                            "period": "FY2027",
                        }
                    },
                },
            ]
        },
    )
    _write_json(
        ws / RD / "model_dump" / "coord_map.json",
        {
            "ticker": "ABC",
            "baseline_sha256": prior_sha,
            "candidate_sha256": new_sha,
            "ops": ops or [],
            "rollover_actual_cells": {"Model": list(filled)},
            "recast_actual_cells": {"Model": list(recast)},
            **(
                {"rollover_actual_cols": rolled_cols} if rolled_cols is not None else {}
            ),
        },
    )
    _write_json(
        ws / "research" / "2026-08-01-model-ABC" / "model_dump" / "consensus-diff.json",
        {
            "model_path": f"/sandbox/ws/{PRIOR}",
            "model_sha256": prior_sha,
            "generated_at": "2026-08-01T01:00:00+00:00",
            "items": [
                {
                    "period": "3Q26",
                    "metric": "Total Revenue",
                    "house": 100.0,
                    "house_cell": "Model!F10",
                    "consensus": 105.0,
                    "basis_aligned": True,
                    "status": "ok",
                },
                # Basis not aligned: its consensus value must not be used.
                {
                    "period": "3Q26",
                    "metric": "Operating margin",
                    "house": 0.2,
                    "house_cell": "Model!F12",
                    "consensus": 0.19,
                    "basis_aligned": False,
                    "status": "missing_evidence",
                },
                {
                    "period": "FY2026",
                    "metric": "EPS",
                    "house": 4.2,
                    "house_cell": "Model!H20",
                    "consensus": 4.0,
                },
            ],
        },
    )


def _check(
    ws: Path, capsys: pytest.CaptureFixture[str], *extra: str, period: bool = True
) -> dict[str, Any]:
    args = [
        "check",
        "--workspace-dir",
        str(ws),
        "--model",
        NEW,
        "--research-dir",
        str(ws / RD),
    ]
    if period:
        args += ["--period", "FY2026Q3"]
    assert fc.main([*args, *extra]) == 0
    return json.loads(capsys.readouterr().out)


def test_rolled_quarter_matches_hand_computed_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    out = _check(tmp_path, capsys)

    assert out["status"] == "ok", out
    assert out["period"] == "3Q26" and out["prior_version"] == "v01"
    assert out["prior_path"] == PRIOR and out["new_model"] == NEW
    rows = {r["name"]: r for r in out["items"]}
    # Active users (F16) still holds the forecast: not filled this round, not counted.
    assert set(rows) == {"Total revenue", "Operating margin", "Paid units growth"}

    rev = rows["Total revenue"]
    assert (rev["forecast"], rev["consensus"], rev["actual"]) == (100.0, 105.0, 110.0)
    assert rev["house_dev"] == pytest.approx(10.0)
    assert rev["house_dev_pct"] == pytest.approx(9.09)  # 10 / 110
    assert rev["consensus_dev_pct"] == pytest.approx(4.55)  # 5 / 110
    assert rev["closer"] == "consensus"

    margin = rows[
        "Operating margin"
    ]  # Excel 20% / 18% read in percent, deviation in pp
    assert margin["unit"] == "pct"
    assert margin["forecast"] == pytest.approx(20.0) and margin[
        "actual"
    ] == pytest.approx(18.0)
    assert (
        margin["house_dev"] == pytest.approx(-2.0) and margin["house_dev_pct"] is None
    )
    assert margin["consensus"] is None and margin["closer"] is None
    assert rows["Paid units growth"]["kind"] == "driver"
    assert (
        rows["Paid units growth"]["forecast"],
        rows["Paid units growth"]["actual"],
    ) == (5.0, 6.0)

    check = out["prior_forecast_check"]
    assert check["period"] == "3Q26" and check["prior_version"] == "v01"
    assert check["items"][0] == {
        "name": "Total revenue",
        "forecast": 100.0,
        "consensus": 105.0,
        "actual": 110.0,
        "unit": "USD_mn",
        "closer": "consensus",
    }
    assert check["items"][1]["unit"] == "pct" and "closer" not in check["items"][1]
    assert check["items"][2] == {
        "name": "Paid units growth",
        "forecast": 5.0,
        "actual": 6.0,
    }

    dump = tmp_path / RD / "model_dump"
    assert (
        json.loads((dump / "forecast-vs-actual.json").read_text(encoding="utf-8"))[
            "items"
        ]
        == out["items"]
    )
    md = (dump / "forecast-vs-actual.md").read_text(encoding="utf-8")
    assert "| Total revenue USD_mn | Model!F10 | 100 | 105 | 110 | +9.1% |" in md
    assert (
        "| Operating margin | Model!F12 | 20.0% | — | 18.0% | -2.0pp | — | — | |" in md
    )

    # The check drops straight into the new version's record and passes the schema.
    from src.dalton.knowledge.validate import validate_update

    new_version = {
        "id": "v02",
        "path": NEW,
        "created_at": "2026-11-01T00:00:00+00:00",
        "reason": "3Q26 业绩后更新",
        "prior_forecast_check": check,
    }
    doc = {
        "schema_version": 1,
        "current": "v02",
        "versions": [_prior_version(), new_version],
    }
    res = validate_update("models", None, doc)
    assert res.ok is True, res.errors


def test_period_defaults_to_quarter_after_prior_actuals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    out = _check(tmp_path, capsys, period=False)
    assert out["status"] == "ok" and out["period"] == "3Q26"


def test_inserted_row_maps_to_new_coordinates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A new row 11 pushes margin to F13 and the driver to F15; F12 now holds another line.
    new_cells = {"F10": 110.0, "F12": 80.0, "F13": 0.18, "F15": 6.0, "F17": 7.0}
    _workspace(
        tmp_path,
        new_cells=new_cells,
        new_pct=("F13",),
        ops=[{"op": "insert_rows", "sheet": "model", "at": 11, "count": 1}],
        filled=("F10", "F13", "F15"),
    )
    rows = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}
    assert rows["Operating margin"]["cell"] == "Model!F13"
    assert rows["Operating margin"]["actual"] == pytest.approx(18.0)
    assert rows["Paid units growth"]["cell"] == "Model!F15"
    assert rows["Paid units growth"]["actual"] == 6.0
    assert rows["Total revenue"]["actual"] == 110.0


def test_deleted_row_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Row 12 (margin) deleted: the driver moves up to F13.
    new_cells = {"F10": 110.0, "F13": 6.0, "F15": 7.0}
    _workspace(
        tmp_path,
        new_cells=new_cells,
        new_pct=(),
        ops=[{"op": "delete_rows", "sheet": "Model", "at": 12, "count": 1}],
        filled=("F10", "F13"),
    )
    rows = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}
    assert set(rows) == {"Total revenue", "Paid units growth"}
    assert rows["Paid units growth"]["cell"] == "Model!F13"
    assert rows["Paid units growth"]["actual"] == 6.0


def test_percent_without_cached_forecast_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prior_cells = {
        **PRIOR_CELLS,
        "F12": None,
    }  # empty cache; registered 20.0 has unclear scale
    _workspace(tmp_path, prior_cells=prior_cells)
    names = {r["name"] for r in _check(tmp_path, capsys)["items"]}
    assert names == {"Total revenue", "Paid units growth"}


def test_coord_map_for_other_models_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    cm_path = tmp_path / RD / "model_dump" / "coord_map.json"
    cm = json.loads(cm_path.read_text(encoding="utf-8"))
    cm["candidate_sha256"] = "0" * 64
    _write_json(cm_path, cm)
    assert _check(tmp_path, capsys)["status"] == "skipped"


def test_first_build_without_prior_version_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path, NEW, {"F10": 110.0})
    out = _check(tmp_path, capsys)
    assert out["status"] == "skipped"
    assert not (tmp_path / RD / "model_dump" / "forecast-vs-actual.json").exists()


def test_skipped_rerun_removes_stale_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    assert _check(tmp_path, capsys)["status"] == "ok"
    dump = tmp_path / RD / "model_dump"
    assert (dump / "forecast-vs-actual.json").exists()

    _write_model(tmp_path, "sources/uploaded.xlsx", {"F10": 1.0})
    out = _check(tmp_path, capsys, "--baseline", "sources/uploaded.xlsx")
    assert out["status"] == "skipped"
    assert not (dump / "forecast-vs-actual.json").exists()
    assert not (dump / "forecast-vs-actual.md").exists()


def test_summary_counts_closer_and_side_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = tmp_path / "AAA", tmp_path / "BBB"
    base = {"created_at": "2026-01-01T00:00:00+00:00", "reason": "r"}
    _write_json(
        a / "data" / "models.json",
        {
            "schema_version": 1,
            "current": "v03",
            "versions": [
                {"id": "v01", "path": "model/a1.xlsx", **base},
                {
                    "id": "v02",
                    "path": "model/a2.xlsx",
                    **base,
                    "prior_forecast_check": {
                        "period": "2Q26",
                        "prior_version": "v01",
                        "items": [
                            # house above consensus, actual above: closer and side right
                            {
                                "name": "Rev",
                                "forecast": 108.0,
                                "consensus": 100.0,
                                "actual": 110.0,
                            },
                            # house below consensus, actual above: consensus closer, side wrong
                            {
                                "name": "Margin",
                                "forecast": 9.0,
                                "consensus": 10.0,
                                "actual": 12.0,
                            },
                            {"name": "Units", "forecast": 5.0, "actual": 6.0},
                        ],
                    },
                },
                {
                    "id": "v03",
                    "path": "model/a3.xlsx",
                    **base,
                    "prior_forecast_check": {
                        "period": "3Q26",
                        "prior_version": "v02",
                        "items": [
                            {
                                "name": "Rev",
                                "forecast": 120.0,
                                "consensus": 118.0,
                                "actual": 119.0,
                            }
                        ],
                    },
                },
            ],
        },
    )
    _write_json(
        b / "data" / "models.json",
        {
            "schema_version": 1,
            "current": "v01",
            "versions": [{"id": "v01", "path": "model/b.xlsx", **base}],
        },
    )

    assert (
        fc.main(
            [
                "summary",
                "--workspace-dir",
                str(a),
                "--workspace-dir",
                str(b),
                "--quarters",
                "4",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    ca, cb = out["companies"]
    assert ca["periods"] == ["2Q26", "3Q26"]
    assert (ca["items"], ca["with_consensus"], ca["house_closer"], ca["tie"]) == (
        4,
        3,
        1,
        1,
    )
    assert (ca["side_calls"], ca["side_right"]) == (3, 2)
    assert cb["periods"] == [] and cb["items"] == 0
    assert out["total"]["house_closer_rate"] == pytest.approx(1 / 3, abs=1e-4)

    assert fc.main(["summary", "--workspace-dir", str(a), "--quarters", "1"]) == 0
    one = json.loads(capsys.readouterr().out)
    assert one["companies"][0]["periods"] == ["3Q26"]

    assert (
        fc.main(
            ["summary", "--workspace-dir", str(a), "--workspace-dir", str(b), "--md"]
        )
        == 0
    )
    md = capsys.readouterr().out
    assert "| BBB | 暂无对账 |" in md


def _ko(name: str, cell: str) -> dict[str, Any]:
    return {"name": name, "cell": cell, "unit": "per_share", "period": "3Q26"}


def _formula_workspace(ws: Path, *, pending: list[str] | None) -> None:
    # F18: EPS derived from the filled revenue in the rolled column F.
    # F22: a subtotal in column F whose row is still waiting for actuals.
    # G24: a formula in column G, which this run did not roll to actuals.
    _workspace(
        ws,
        prior_formulas={
            "F18": ("F10/10", 10.0),
            "F22": ("F14*2", 10.0),
            "G24": ("F10/20", 5.0),
        },
        new_formulas={
            "F18": ("F10/10", 11.0),
            "F22": ("F14*2", 12.0),
            "G24": ("F10/20", 5.5),
        },
        extra_kos=(
            _ko("Diluted EPS", "Model!F18"),
            _ko("Segment subtotal", "Model!F22"),
            _ko("Unrolled formula", "Model!G24"),
        ),
        pending=pending,
    )


def test_formula_results_in_rolled_column_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _formula_workspace(tmp_path, pending=["Model!F22"])
    rows = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}
    assert set(rows) == {
        "Total revenue",
        "Operating margin",
        "Diluted EPS",
        "Paid units growth",
    }
    eps = rows["Diluted EPS"]
    assert (eps["forecast"], eps["actual"]) == (10.0, 11.0)
    assert eps["house_dev_pct"] == pytest.approx(9.09)  # 1 / 11


def test_formula_results_need_the_mapping_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _formula_workspace(tmp_path, pending=None)
    names = {r["name"] for r in _check(tmp_path, capsys)["items"]}
    assert names == {"Total revenue", "Operating margin", "Paid units growth"}


def test_coord_map_without_candidate_hash_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    cm_path = tmp_path / RD / "model_dump" / "coord_map.json"
    cm = json.loads(cm_path.read_text(encoding="utf-8"))
    del cm["candidate_sha256"]
    _write_json(cm_path, cm)
    assert _check(tmp_path, capsys)["status"] == "skipped"


def test_declared_rolled_columns_and_pending_rows_follow_inserted_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Row 11 inserted: prior rows 12+ move down one. The pending row is listed in the
    # previous version's coordinates (F22) and must follow to F23.
    new_cells = {"F10": 110.0, "F12": 80.0, "F13": 0.18, "F15": 6.0, "F17": 7.0}
    _workspace(
        tmp_path,
        new_cells=new_cells,
        new_pct=("F13",),
        ops=[{"op": "insert_rows", "sheet": "Model", "at": 11, "count": 1}],
        filled=("F10", "F13", "F15"),
        prior_formulas={
            "F18": ("F10/10", 10.0),
            "F22": ("F14*2", 10.0),
            "G24": ("F10/20", 5.0),
        },
        new_formulas={
            "F19": ("F10/10", 11.0),
            "F23": ("F15*2", 12.0),
            "G25": ("F10/20", 5.5),
        },
        extra_kos=(
            _ko("Diluted EPS", "Model!F18"),
            _ko("Segment subtotal", "Model!F22"),
            _ko("Recast-only column formula", "Model!G24"),
        ),
        pending=["Model!F22"],
        rolled_cols={"Model": ["F"]},
        recast=("G30",),  # a recast cell in G does not roll column G
    )
    rows = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}
    assert set(rows) == {
        "Total revenue",
        "Operating margin",
        "Diluted EPS",
        "Paid units growth",
    }
    assert rows["Diluted EPS"]["cell"] == "Model!F19"
    assert (rows["Diluted EPS"]["forecast"], rows["Diluted EPS"]["actual"]) == (
        10.0,
        11.0,
    )


def test_percent_stored_as_fraction_without_percent_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No `%` format; the row's actual history (0.19) shows fraction storage, which
    # overrides the declared default ("points"), as in the actuals autofill.
    header = {
        "A1": "Item",
        "E1": "2Q26A",
        "F1": "3Q26E",
        "A12": "Operating margin",
        "E12": 0.19,
    }
    _workspace(
        tmp_path,
        prior_cells={**PRIOR_CELLS, **header},
        new_cells={**NEW_CELLS, **header, "F1": "3Q26A"},
        prior_pct=(),
        new_pct=(),
        pending=[],
        basis={"percent_storage": "points"},
    )
    out = _check(tmp_path, capsys)
    margin = {r["name"]: r for r in out["items"]}["Operating margin"]
    assert margin["forecast"] == pytest.approx(20.0)
    assert margin["actual"] == pytest.approx(18.0)
    assert margin["house_dev"] == pytest.approx(-2.0)
    md = (tmp_path / RD / "model_dump" / "forecast-vs-actual.md").read_text(
        encoding="utf-8"
    )
    assert "| Operating margin | Model!F12 | 20.0% | — | 18.0% | -2.0pp |" in md


def test_failed_rerun_removes_old_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path)
    assert _check(tmp_path, capsys)["status"] == "ok"
    dump = tmp_path / RD / "model_dump"
    assert (dump / "forecast-vs-actual.json").exists()

    # The new workbook is corrupt but its hash is what the coord map records,
    # so the run gets as far as reading cells and fails there.
    (tmp_path / NEW).write_bytes(b"not a workbook")
    cm_path = dump / "coord_map.json"
    cm = json.loads(cm_path.read_text(encoding="utf-8"))
    cm["candidate_sha256"] = hashlib.sha256(b"not a workbook").hexdigest()
    _write_json(cm_path, cm)
    out = _check(tmp_path, capsys)
    assert out["status"] == "skipped"
    assert not (dump / "forecast-vs-actual.json").exists()
    assert not (dump / "forecast-vs-actual.md").exists()


def test_row_declared_percent_storage_wins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The history (0.9) alone would say fraction; the row's declaration says points.
    header = {
        "A1": "Item",
        "E1": "2Q26A",
        "F1": "3Q26E",
        "A12": "Operating margin",
        "E12": 0.9,
    }
    _workspace(
        tmp_path,
        prior_cells={**PRIOR_CELLS, **header, "F12": 0.8},
        new_cells={**NEW_CELLS, **header, "F1": "3Q26A", "F12": 0.7},
        prior_pct=(),
        new_pct=(),
        pending=[],
        mapping_rows=[{"sheet": "Model", "row_hint": 12, "percent_storage": "points"}],
    )
    margin = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}[
        "Operating margin"
    ]
    assert margin["forecast"] == pytest.approx(0.8)
    assert margin["actual"] == pytest.approx(0.7)
    md = (tmp_path / RD / "model_dump" / "forecast-vs-actual.md").read_text(
        encoding="utf-8"
    )
    assert "| Operating margin | Model!F12 | 0.8% | — | 0.7% | -0.1pp |" in md


def test_row_declaration_beats_literal_percent_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `0.0"%"` shows 0.8 as "0.8%" without scaling; the row is declared points.
    _workspace(
        tmp_path,
        prior_cells={**PRIOR_CELLS, "F12": 0.8},
        new_cells={**NEW_CELLS, "F12": 0.7},
        pct_format='0.0"%"',
        pending=[],
        mapping_rows=[{"sheet": "Model", "row_hint": 12, "percent_storage": "points"}],
    )
    margin = {r["name"]: r for r in _check(tmp_path, capsys)["items"]}[
        "Operating margin"
    ]
    assert margin["forecast"] == pytest.approx(0.8)
    assert margin["actual"] == pytest.approx(0.7)
    md = (tmp_path / RD / "model_dump" / "forecast-vs-actual.md").read_text(
        encoding="utf-8"
    )
    assert "| Operating margin | Model!F12 | 0.8% | — | 0.7% | -0.1pp |" in md


def test_c02_checks_all_period_sheets_flags_missing_next_fy_quarters_and_notices_short_history(
    tmp_path: Path,
) -> None:
    """Step 1 Item 3: C02 covers non-Model period sheets (e.g. IS, BS & Cash Flow), marks
    missing next-FY 4 quarters as actionable even if baseline lacked them, and emits
    short-history start (>FY2018A / >24Q1) only as a summary notice."""
    spec = importlib.util.spec_from_file_location("model_check_c02_test", SCRIPTS_DIR / "model_check.py")
    assert spec is not None and spec.loader is not None
    mchk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mchk)

    def _make_wb(path: Path, *, include_changelog_v2: bool) -> None:
        wb = openpyxl.Workbook()
        # Non-'Model*' main forecast sheet 'IS': actuals to 3Q26, forecast stops at 4Q26E (missing 1Q27E..4Q27E!)
        ws_is = wb.active
        assert ws_is is not None
        ws_is.title = "IS"
        ws_is["A1"] = "(RMB MM)"
        for idx, p in enumerate(("2018", "2024", "2025", "2026E", "2027E", "2028E"), start=4):
            ws_is.cell(1, idx, p)
        for idx, p in enumerate(("1Q24", "2Q24", "3Q26", "4Q26E"), start=11):
            ws_is.cell(1, idx, p)
        ws_is["C3"] = "Total Revenue"
        ws_is["D3"] = 100.0

        # Non-'Model*' statement 'BS & Cash Flow': complete next-FY quarters, but short history (2023A, 4Q24)
        ws_bs = wb.create_sheet("BS & Cash Flow")
        ws_bs["A1"] = "(RMB MM)"
        for idx, p in enumerate(("2023", "2024", "2025", "2026E", "2027E", "2028E"), start=4):
            ws_bs.cell(1, idx, p)
        for idx, p in enumerate(("4Q24", "3Q26", "4Q26E", "1Q27E", "2Q27E", "3Q27E", "4Q27E"), start=11):
            ws_bs.cell(1, idx, p)
        ws_bs["C3"] = "Cash"
        ws_bs["D3"] = 50.0

        ws_rm = wb.create_sheet("README & Changelog")
        ws_rm["A1"] = "Version"
        ws_rm["A2"] = "v01"
        if include_changelog_v2:
            ws_rm["A3"] = "v02"
        wb.save(path)
        wb.close()

    base = tmp_path / "base.xlsx"
    cand = tmp_path / "cand.xlsx"
    _make_wb(base, include_changelog_v2=False)
    _make_wb(cand, include_changelog_v2=True)

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="TENC",
        mode="update",
    )
    c02_act = [f for f in res["findings"] if f["check_id"] == "C02" and f["severity_class"] == "actionable"]
    # 'IS' missing 1Q27E..4Q27E is actionable even though baseline also missed them & headers did not change
    assert len(c02_act) == 1, c02_act
    assert c02_act[0]["sheet"] == "IS"
    for q_lbl in ("1Q27E", "2Q27E", "3Q27E", "4Q27E"):
        assert q_lbl in c02_act[0]["message"]

    # Workbook-level history start notice: IS already starts at FY2018A / 1Q24, so 0 workbook-level notice
    assert not any("历史起点不足" in n for n in res["summary_notices"]), res["summary_notices"]


def test_c02_primary_only_hard_check_non_dec_fy_notice_and_single_history_notice(
    tmp_path: Path,
) -> None:
    """Round 4 Item 3:
    - Missing next-FY 4 quarters is actionable ONLY on primary forecast sheet with Dec FY;
    - Secondary period sheets (Drivers / Valuation) missing quarters -> summary notice only;
    - Non-December FY primary sheet missing quarters -> summary notice only;
    - Short history across multiple sheets emits at most ONE workbook-level notice.
    """
    spec = importlib.util.spec_from_file_location("model_check_c02_r4", SCRIPTS_DIR / "model_check.py")
    assert spec is not None and spec.loader is not None
    mchk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mchk)

    # Case 1: Model has full next-FY quarters, Drivers & Valuation miss them, all sheets have short history
    wb = openpyxl.Workbook()
    ws_m = wb.active
    assert ws_m is not None
    ws_m.title = "Model"
    ws_m["A1"] = "($ MM)"
    for idx, p in enumerate(("2021", "2025", "2026E", "2027E", "2028E"), start=4):
        ws_m.cell(1, idx, p)
    for idx, p in enumerate(("3Q24", "3Q26", "4Q26E", "1Q27E", "2Q27E", "3Q27E", "4Q27E"), start=10):
        ws_m.cell(1, idx, p)
    ws_m["C3"] = "Total Revenue"
    ws_m["D3"] = 100.0

    for sec_name in ("Drivers", "Valuation"):
        ws_s = wb.create_sheet(sec_name)
        ws_s["A1"] = "($ MM)"
        for idx, p in enumerate(("2022", "2025", "2026E", "2027E", "2028E"), start=4):
            ws_s.cell(1, idx, p)
        for idx, p in enumerate(("1Q25", "3Q26", "4Q26E"), start=10):
            ws_s.cell(1, idx, p)
        ws_s["C3"] = "Metric"
        ws_s["D3"] = 10.0

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"
    p_dec = tmp_path / "dec_secondary.xlsx"
    wb.save(p_dec)
    wb.close()

    res_dec = mchk.run_checks(candidate_path=p_dec, ticker="ACME", mode="update")
    c02_act = [f for f in res_dec["findings"] if f["check_id"] == "C02" and f["severity_class"] == "actionable"]
    assert c02_act == [], c02_act
    assert any("`Drivers`" in n and "非主预测表" in n for n in res_dec["summary_notices"]), res_dec["summary_notices"]
    assert any("`Valuation`" in n and "非主预测表" in n for n in res_dec["summary_notices"]), res_dec["summary_notices"]
    hist_notices = [n for n in res_dec["summary_notices"] if "历史起点不足" in n]
    assert len(hist_notices) == 1 and "FY2021A" in hist_notices[0] and "3Q24" in hist_notices[0], hist_notices

    # Case 2: Non-December FY (FY ends March) primary Model sheet missing quarters -> notice only, NOT actionable
    wb_nd = openpyxl.Workbook()
    ws_nd = wb_nd.active
    assert ws_nd is not None
    ws_nd.title = "Model"
    ws_nd["A1"] = "($ MM)"
    ws_nd["A2"] = "FY ends March"
    for idx, p in enumerate(("FY18", "FY25", "FY26E", "FY27E", "FY28E"), start=4):
        ws_nd.cell(1, idx, p)
    for idx, p in enumerate(("1Q24", "3Q26", "4Q26E"), start=10):
        ws_nd.cell(1, idx, p)
    ws_nd["C3"] = "Total Revenue"
    ws_nd["D3"] = 100.0
    ws_rm2 = wb_nd.create_sheet("README & Changelog")
    ws_rm2["A1"] = "Version"
    ws_rm2["A2"] = "v01"
    p_non_dec = tmp_path / "non_dec.xlsx"
    wb_nd.save(p_non_dec)
    wb_nd.close()

    res_nd = mchk.run_checks(candidate_path=p_non_dec, ticker="NONDEC", mode="update")
    c02_nd_act = [f for f in res_nd["findings"] if f["check_id"] == "C02" and f["severity_class"] == "actionable"]
    assert c02_nd_act == [], c02_nd_act
    assert any("非 12 月财年" in n for n in res_nd["summary_notices"]), res_nd["summary_notices"]

    # Case 3 (Round 5 Item 3): Primary forecast sheet with ZERO forecast quarters (only actuals 1Q24..4Q25)
    # MUST still produce C02 actionable, while annual span short is notice-only!
    wb_zq = openpyxl.Workbook()
    ws_zq = wb_zq.active
    assert ws_zq is not None
    ws_zq.title = "Model"
    ws_zq["A1"] = "($ MM)"
    for idx, p in enumerate(("2018", "2025", "2026E"), start=4):  # short annual span -> notice only
        ws_zq.cell(1, idx, p)
    for idx, p in enumerate(("1Q24", "4Q25"), start=10):  # quarterly cols with ZERO forecast quarters -> actionable!
        ws_zq.cell(1, idx, p)
    ws_zq["C3"] = "Total Revenue"
    ws_zq["D3"] = 100.0
    ws_rm3 = wb_zq.create_sheet("README & Changelog")
    ws_rm3["A1"] = "Version"
    ws_rm3["A2"] = "v01"
    p_zero_q = tmp_path / "zero_fc_q.xlsx"
    wb_zq.save(p_zero_q)
    wb_zq.close()

    res_zq = mchk.run_checks(candidate_path=p_zero_q, ticker="ACME", mode="build")
    c02_zq_act = [f for f in res_zq["findings"] if f["check_id"] == "C02" and f["severity_class"] == "actionable"]
    assert len(c02_zq_act) == 1 and c02_zq_act[0]["sheet"] == "Model", c02_zq_act
    assert "1Q26E" in c02_zq_act[0]["message"] and "4Q26E" in c02_zq_act[0]["message"]
    assert any("年度预测跨度不足" in n for n in res_zq["summary_notices"]), res_zq["summary_notices"]
