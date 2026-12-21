"""Tests for shared allowlisted dotenv loading in prod/data_backup.sh and prod/_dotenv.sh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
OPS_DIR = REPO_ROOT / "scripts" / "dalton" / "ops"
PROD_DIR = OPS_DIR / "prod"
DATA_BACKUP_SH = PROD_DIR / "data_backup.sh"
BACKUP_SH = PROD_DIR / "backup.sh"
DOTENV_SH = PROD_DIR / "_dotenv.sh"
BACKUP_LIB = PROD_DIR / "backup_lib.py"


def _make_env_capture_python(tmp_path: Path, capture_file: Path) -> Path:
    """Wrapper python that captures os.environ at verify-mount and stops cleanly."""
    py_wrap = tmp_path / "capture_python.py"
    py_wrap.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

if len(sys.argv) >= 3 and sys.argv[2] == "verify-mount":
    Path({str(capture_file)!r}).write_text(
        json.dumps(dict(os.environ), sort_keys=True),
        encoding="utf-8",
    )
    sys.stderr.write("STOP_AFTER_ENV_LOAD\\n")
    sys.exit(99)
sys.exit(subprocess.call([{sys.executable!r}, *sys.argv[1:]]))
""",
        encoding="utf-8",
    )
    py_wrap.chmod(0o755)
    return py_wrap


def _base_env(
    tmp_path: Path,
    *,
    offsite_env: Path,
    py_wrap: Path,
    alerts_file: Path,
    log_file: Path,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "DALTON_OFFSITE_BACKUP_ENV_FILE": str(offsite_env),
        "DALTON_REPO_PYTHON": str(py_wrap),
        "DALTON_EXTERNAL_MOUNT_ROOT": str(tmp_path / "ext"),
        "DALTON_BACKUP_ROOT": str(tmp_path / "ext" / "backups"),
        "DALTON_BACKUP_ALERTS_FILE": str(alerts_file),
        "DALTON_OFFSITE_BACKUP_LOG_FILE": str(log_file),
        "DALTON_BACKUP_KEY_FILE": str(tmp_path / "backup.key"),
    }
    if extra:
        env.update(extra)
    return env


def test_data_backup_sh_loads_allowlisted_dotenv_with_unquoted_spaces_and_ignores_others(
    tmp_path: Path,
) -> None:
    """12-21 regression: unquoted values with spaces must not trigger bash command execution."""
    (tmp_path / "home").mkdir()
    capture_file = tmp_path / "captured_env.json"
    alerts_file = tmp_path / "alerts.log"
    log_file = tmp_path / "offsite.log"
    py_wrap = _make_env_capture_python(tmp_path, capture_file)

    prod_env = tmp_path / "prod.env"
    prod_env.write_text(
        "\n"
        "PREVIEW_PROXY_FRAME_ANCESTORS=https://a.example https://b.example\n"
        "UNRELATED_SECRET=should-not-leak\n"
        "REDIS_BASE=fake-redis\n"
        "REDIS_PASSWORD=${REDIS_BASE}-interp\n"
        "STORAGE_PROVIDER=s3\n"
        "STORAGE_BUCKET_NAME=fake-bucket\n"
        "DALTON_ASR_STORAGE_BUCKET_NAME=fake-asr\n"
        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME=fake-chat\n"
        "APP_ENV=production\n"
        "DATABASE_URL=postgresql://fake/db\n"
        "PUBLIC_APP_URL=https://app.example\n",
        encoding="utf-8",
    )
    offsite_env = tmp_path / "offsite-backup.env"
    offsite_env.write_text(
        f'DALTON_PROD_ENV_FILE="{prod_env}"\n'
        'STORAGE_BUCKET_NAME="override-from-offsite"\n',
        encoding="utf-8",
    )

    res = subprocess.run(
        ["bash", str(DATA_BACKUP_SH)],
        env=_base_env(
            tmp_path,
            offsite_env=offsite_env,
            py_wrap=py_wrap,
            alerts_file=alerts_file,
            log_file=log_file,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "STOP_AFTER_ENV_LOAD" in res.stderr
    assert capture_file.is_file()

    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    # Allowlisted keys are exported (with ${VAR} interpolation)
    assert captured["REDIS_PASSWORD"] == "fake-redis-interp"
    assert captured["STORAGE_PROVIDER"] == "s3"
    assert captured["DALTON_ASR_STORAGE_BUCKET_NAME"] == "fake-asr"
    assert captured["DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME"] == "fake-chat"
    assert captured["APP_ENV"] == "production"
    # offsite-backup.env still overrides prod .env
    assert captured["STORAGE_BUCKET_NAME"] == "override-from-offsite"
    # Non-allowlisted keys do NOT enter the environment
    for blocked in (
        "PREVIEW_PROXY_FRAME_ANCESTORS",
        "UNRELATED_SECRET",
        "REDIS_BASE",
        "DATABASE_URL",
        "PUBLIC_APP_URL",
    ):
        assert blocked not in captured, f"{blocked} leaked into data_backup.sh env"


def test_data_backup_sh_fails_loud_on_dotenv_syntax_error(tmp_path: Path) -> None:
    """Malformed prod .env must abort with ENV_LOAD_FAILED instead of being swallowed."""
    (tmp_path / "home").mkdir()
    capture_file = tmp_path / "captured_env.json"
    alerts_file = tmp_path / "alerts.log"
    log_file = tmp_path / "offsite.log"
    py_wrap = _make_env_capture_python(tmp_path, capture_file)

    bad_env = tmp_path / "bad.env"
    bad_env.write_text('UNCLOSED="secret-value-never-printed\n', encoding="utf-8")
    offsite_env = tmp_path / "offsite-backup.env"
    offsite_env.write_text(f'DALTON_PROD_ENV_FILE="{bad_env}"\n', encoding="utf-8")

    res = subprocess.run(
        ["bash", str(DATA_BACKUP_SH)],
        env=_base_env(
            tmp_path,
            offsite_env=offsite_env,
            py_wrap=py_wrap,
            alerts_file=alerts_file,
            log_file=log_file,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert not capture_file.exists()
    alert_text = alerts_file.read_text(encoding="utf-8")
    assert "ENV_LOAD_FAILED" in alert_text
    assert "secret-value-never-printed" not in alert_text
    assert "secret-value-never-printed" not in res.stderr


def test_data_backup_sh_skips_symlink_and_respects_load_flag(tmp_path: Path) -> None:
    """Symlinked .env and DALTON_DATA_BACKUP_LOAD_PROD_ENV=0 both skip loading cleanly."""
    (tmp_path / "home").mkdir()
    alerts_file = tmp_path / "alerts.log"
    log_file = tmp_path / "offsite.log"

    bad_env = tmp_path / "bad.env"
    bad_env.write_text('UNCLOSED="oops\n', encoding="utf-8")
    link_env = tmp_path / "link.env"
    link_env.symlink_to(bad_env)

    # 1. Symlinked .env is skipped
    cap_link = tmp_path / "cap_link.json"
    offsite_link = tmp_path / "offsite_link.env"
    offsite_link.write_text(f'DALTON_PROD_ENV_FILE="{link_env}"\n', encoding="utf-8")
    r_link = subprocess.run(
        ["bash", str(DATA_BACKUP_SH)],
        env=_base_env(
            tmp_path,
            offsite_env=offsite_link,
            py_wrap=_make_env_capture_python(tmp_path, cap_link),
            alerts_file=alerts_file,
            log_file=log_file,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert "STOP_AFTER_ENV_LOAD" in r_link.stderr
    assert cap_link.is_file()

    # 2. DALTON_DATA_BACKUP_LOAD_PROD_ENV=0 skips even a regular malformed .env
    cap_off = tmp_path / "cap_off.json"
    offsite_off = tmp_path / "offsite_off.env"
    offsite_off.write_text(f'DALTON_PROD_ENV_FILE="{bad_env}"\n', encoding="utf-8")
    r_off = subprocess.run(
        ["bash", str(DATA_BACKUP_SH)],
        env=_base_env(
            tmp_path,
            offsite_env=offsite_off,
            py_wrap=_make_env_capture_python(tmp_path, cap_off),
            alerts_file=alerts_file,
            log_file=log_file,
            extra={"DALTON_DATA_BACKUP_LOAD_PROD_ENV": "0"},
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert "STOP_AFTER_ENV_LOAD" in r_off.stderr
    assert cap_off.is_file()


def test_dotenv_helper_preserves_caller_exit_trap_and_is_shared(tmp_path: Path) -> None:
    """load_dotenv_allowlist must not overwrite or clear caller-installed EXIT traps."""
    env_file = tmp_path / "ok.env"
    env_file.write_text("REDIS_PASSWORD=ok-val\nOTHER=skip\n", encoding="utf-8")
    bad_file = tmp_path / "bad.env"
    bad_file.write_text("BROKEN_LINE_WITHOUT_EQUALS\n", encoding="utf-8")

    # Success case preserves EXIT trap
    ok_res = subprocess.run(
        [
            "bash",
            "-c",
            (
                'set -euo pipefail; '
                f'source "{DOTENV_SH}"; '
                'trap \'echo CALLER_EXIT_OK\' EXIT; '
                f'load_dotenv_allowlist "{sys.executable}" "{BACKUP_LIB}" "{env_file}" REDIS_PASSWORD; '
                'echo "PW=${REDIS_PASSWORD:-}"'
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    assert "PW=ok-val" in ok_res.stdout
    assert "CALLER_EXIT_OK" in ok_res.stdout

    # Failure case preserves EXIT trap and populates DOTENV_LOAD_ERROR
    err_res = subprocess.run(
        [
            "bash",
            "-c",
            (
                'set -euo pipefail; '
                f'source "{DOTENV_SH}"; '
                'trap \'echo CALLER_EXIT_ERR\' EXIT; '
                f'if load_dotenv_allowlist "{sys.executable}" "{BACKUP_LIB}" "{bad_file}" REDIS_PASSWORD; then '
                '  exit 0; '
                'else '
                '  echo "ERR=${DOTENV_LOAD_ERROR}"; exit 42; '
                'fi'
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert err_res.returncode == 42
    assert "CALLER_EXIT_ERR" in err_res.stdout
    assert "dotenv parse error" in err_res.stdout

    # Both scripts share _dotenv.sh and neither directly sources .env
    backup_text = BACKUP_SH.read_text(encoding="utf-8")
    data_text = DATA_BACKUP_SH.read_text(encoding="utf-8")
    assert 'source "${SCRIPT_DIR}/_dotenv.sh"' in backup_text
    assert 'source "${PROD_DIR}/_dotenv.sh"' in data_text
    assert 'source "${REPO_ROOT}/.env"' not in backup_text
    assert 'source "${PROD_ENV_FILE}"' not in data_text
