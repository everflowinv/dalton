"""Lightweight tests for named CLI identity configs, build script, and release inclusion."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
EVERFLOW_IDENTITY = REPO_ROOT / "scripts" / "dalton" / "cli" / "identity.everflow.json"
STANDALONE_IDENTITY = REPO_ROOT / "scripts" / "standalone" / "cli" / "identity.json"
BUILD_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "cli" / "build_named_cli.sh"
RELEASE_EXCLUSIONS = REPO_ROOT / "scripts" / "standalone" / "release_exclusions.py"


@pytest.mark.parametrize(
    ("identity_path", "expected_package", "expected_server"),
    [
        (EVERFLOW_IDENTITY, "@everflowinv/dalton-cli", "https://dalton.everflowinv.com:8443"),
        (STANDALONE_IDENTITY, "dalton-cli", "http://127.0.0.1:8088"),
    ],
)
def test_identity_passes_upstream_validation(
    identity_path: Path, expected_package: str, expected_server: str
) -> None:
    script = (
        "import fs from 'node:fs';"
        "import { validateIdentity } from './cli/scripts/identity.mjs';"
        f"const raw = JSON.parse(fs.readFileSync({json.dumps(str(identity_path))}, 'utf8'));"
        "console.log(JSON.stringify(validateIdentity(raw)));"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"validateIdentity failed for {identity_path}: {proc.stderr}"
    parsed = json.loads(proc.stdout.strip())
    assert parsed == {
        "packageName": expected_package,
        "command": "dalton",
        "aliases": [],
        "displayName": "Dalton",
        "namespace": "dalton",
        "defaultServer": expected_server,
    }


def test_standalone_identity_ships_cleanly_in_core_release() -> None:
    content = STANDALONE_IDENTITY.read_text(encoding="utf-8")
    assert "everflowinv" not in content.lower()
    printed = subprocess.run(
        ["python3", str(RELEASE_EXCLUSIONS)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    for deny in printed:
        assert not "scripts/standalone/cli/identity.json".startswith(deny)


def test_build_named_cli_script_syntax_and_usage(tmp_path: Path) -> None:
    syntax = subprocess.run(
        ["bash", "-n", str(BUILD_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    missing_args = subprocess.run(
        ["bash", str(BUILD_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_args.returncode != 0

    missing_identity = subprocess.run(
        ["bash", str(BUILD_SCRIPT), str(tmp_path / "missing.json"), str(tmp_path / "out")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_identity.returncode != 0


def test_build_named_cli_rejects_unsafe_file_name(tmp_path: Path) -> None:
    bad_name = subprocess.run(
        ["bash", str(BUILD_SCRIPT), str(EVERFLOW_IDENTITY), str(tmp_path / "out"), "HEAD", "../dalton"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_name.returncode == 2
    assert not (tmp_path / "out").exists()
