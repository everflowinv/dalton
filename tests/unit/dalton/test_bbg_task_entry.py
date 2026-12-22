"""Run the BBG shell entry with local transfer and converter substitutes."""

from __future__ import annotations

import csv
from datetime import date, timedelta
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest


ENTRY = (
    Path(__file__).resolve().parents[3]
    / "scripts/dalton/data_assets/scripts/bbg_remote_refresh.sh"
)
CONVERTER = ENTRY.with_name("bbg_export_to_csv.py")


def _executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o700)


@pytest.mark.parametrize("conversion_succeeds", [True, False])
def test_bbg_uses_task_workspace_and_python(tmp_path, conversion_succeeds):
    workspace = tmp_path / "task workspace"
    (workspace / "scripts").mkdir(parents=True)
    (workspace / "temp").mkdir()
    output = workspace / "temp/bbg_data_latest.csv"
    output.write_text("existing data\n")
    transfers = tmp_path / "transfers.log"
    python_calls = tmp_path / "python.log"
    commands = tmp_path / "commands"
    commands.mkdir()
    _executable(commands / "ssh", "#!/bin/sh\nexit 0\n")
    _executable(
        commands / "scp",
        "#!/bin/sh\nfor dest do :; done\n"
        'case "$dest" in "$TEST_WORKSPACE"/temp/*) ;; *) exit 90 ;; esac\n'
        'printf "%s\\n" "$dest" >> "$TEST_TRANSFERS"\n'
        'printf "new data\\n" > "$dest"\n',
    )
    for command in ("tee", "rm", "mv"):
        binary = f"/bin/{command}" if command in ("rm", "mv") else "/usr/bin/tee"
        _executable(
            commands / command,
            "#!/bin/sh\n"
            'for arg do\n'
            '  case "$arg" in -*) continue ;; "$TEST_WORKSPACE"/temp/*) ;; *) exit 90 ;; esac\n'
            'done\n'
            f'exec {binary} "$@"\n',
        )
    python = commands / "task-python"
    _executable(
        python,
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_PYTHON_CALLS"\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )
    (workspace / "scripts/bbg_export_to_csv.py").write_text(
        "import argparse, json, os\n"
        "from pathlib import Path\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--input', required=True)\n"
        "parser.add_argument('--output', required=True)\n"
        "args = parser.parse_args()\n"
        "if os.environ['TEST_CONVERSION_SUCCEEDS'] != '1': raise SystemExit(1)\n"
        "Path(args.output).write_bytes(Path(args.input).read_bytes())\n"
        "print(json.dumps({'ok': True, 'output': args.output}))\n"
    )
    env = {
        **os.environ,
        "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
        "OPENCLAW_WORKSPACE": str(workspace),
        "DALTON_PYTHON_BIN": str(python),
        "DALTON_DATA_TASK_BBG_HOST": "bbg@bbg.example",
        "DALTON_DATA_TASK_BBG_CSV_REMOTE": "C:/test/output/bbg_data_latest.csv",
        "DALTON_DATA_TASK_BBG_XLSX_REMOTE": "C:/test/data.xlsx",
        "TEST_WORKSPACE": str(workspace),
        "TEST_TRANSFERS": str(transfers),
        "TEST_PYTHON_CALLS": str(python_calls),
        "TEST_CONVERSION_SUCCEEDS": "1" if conversion_succeeds else "0",
    }
    result = subprocess.run(
        ["bash", str(ENTRY), "--pull-only"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == (0 if conversion_succeeds else 1), result.stderr
    assert output.read_text() == ("new data\n" if conversion_succeeds else "existing data\n")
    assert len(python_calls.read_text().splitlines()) == (1 if conversion_succeeds else 2)
    assert all(str(workspace / "temp") in p for p in transfers.read_text().splitlines())
    assert str(workspace / "scripts/bbg_export_to_csv.py") in python_calls.read_text()
    assert (workspace / "temp/bbg_remote_refresh.log").is_file()

    foreign_workspace = tmp_path / "foreign workspace"
    foreign_temp = foreign_workspace / "temp"
    foreign_temp.mkdir(parents=True)
    for name in ("bbg_remote_refresh.log", "bbg_data_remote.incoming.csv", "bbg_data_remote.incoming.xlsx"):
        (foreign_temp / name).write_text("preserved\n")
    shutil.copy2(ENTRY.with_name("data_tasks_env.sh"), tmp_path / "data_tasks_env.sh")
    altered_entry = tmp_path / "fixed-workspace.sh"
    entry_src = ENTRY.read_text()
    assert "resolve_data_task_env" in entry_src
    altered_entry.write_text(entry_src.replace(
        "resolve_data_task_env",
        f"resolve_data_task_env\nWORKSPACE={shlex.quote(str(foreign_workspace))}",
        1,
    ))
    rejected = subprocess.run(
        ["bash", str(altered_entry), "--pull-only"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert rejected.returncode != 0
    assert "No such file or directory" not in rejected.stderr
    assert all(path.read_text() == "preserved\n" for path in foreign_temp.iterdir())


def _load_converter():
    spec = importlib.util.spec_from_file_location("bbg_export_to_csv", CONVERTER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_bbg_csv(
    path: Path,
    *,
    num_rows: int = 255,
    overrides: dict[tuple[int, int], str] | None = None,
) -> None:
    rows: list[list[str]] = [
        [
            "GSSL", "", "", "GSSL_RSI14", "", "", "GSMB", "", "",
            "QQQ_1M", "", "", "QQQ_3M", "", "", "GSCB", "", "", "GSCB_RSI30", "",
        ],
        [
            "Date", "PX_LAST", "", "Date", "RSI_14D", "", "Date", "RSI_14D", "",
            "Date", "1M_IV", "", "Date", "3M_IV", "", "Date", "PX_LAST", "", "Date", "RSI_30D",
        ],
    ]
    base_day = date(2025, 1, 1)
    for idx in range(num_rows):
        day = (base_day + timedelta(days=idx)).isoformat()
        val = f"{100.0 + idx * 0.1:.2f}"
        rows.append([
            day, val, "", day, val, "", day, val, "",
            day, val, "", day, val, "", day, val, "", day, val,
        ])
    for (row_idx, col_idx), cell in (overrides or {}).items():
        rows[row_idx][col_idx] = cell
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerows(rows)


@pytest.mark.parametrize("cell_pos", [(0, 0), (2, 0)])
def test_bbg_export_rejects_com_spill_error_code_and_preserves_output(tmp_path, cell_pos):
    src = tmp_path / "incoming.csv"
    output = tmp_path / "bbg_data_latest.csv"
    output.write_text("existing data\n")
    _write_bbg_csv(src, overrides={cell_pos: "-2146826243"})

    result = subprocess.run(
        [sys.executable, str(CONVERTER), "--input", str(src), "--output", str(output)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    assert "#SPILL!" in payload["error"]
    assert output.read_text() == "existing data\n"


def test_bbg_export_accepts_valid_csv(tmp_path):
    src = tmp_path / "incoming.csv"
    output = tmp_path / "bbg_data_latest.csv"
    output.write_text("existing data\n")
    _write_bbg_csv(src, num_rows=255)

    result = subprocess.run(
        [sys.executable, str(CONVERTER), "--input", str(src), "--output", str(output)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert all(count == 255 for count in payload["counts"].values())
    assert output.read_text() != "existing data\n"


def test_bbg_validate_recognizes_all_excel_com_error_codes_and_strings():
    converter = _load_converter()
    expected = {
        -2146826288: "#NULL!",
        -2146826281: "#DIV/0!",
        -2146826273: "#VALUE!",
        -2146826265: "#REF!",
        -2146826259: "#NAME?",
        -2146826252: "#NUM!",
        -2146826246: "#N/A",
        -2146826243: "#SPILL!",
    }
    assert converter.COM_ERROR_CODES == expected
    assert converter.ERROR_VALUES == set(expected.values())

    for code, name in expected.items():
        for bad_value in (code, float(code), name):
            with pytest.raises(ValueError, match=r"Export contains formula/data errors") as exc_info:
                converter.validate([(bad_value,)])
            assert name in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info:
        converter.validate([("#N/A Connection",)])
    assert "#N/A Connection" in str(exc_info.value)
