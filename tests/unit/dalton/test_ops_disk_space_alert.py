"""The host status exporter tells administrators when a production disk runs low."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import create_autospec

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts/dalton/ops/prod/export_ops_status.py"
_NOW = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
_GIB = 1024**3


@pytest.fixture(scope="module")
def ops():
    spec = importlib.util.spec_from_file_location("export_ops_status_disk", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _send(code: str, detail: str) -> tuple[bool, int | None, str | None]: ...


def _disk(name: str, free: int) -> dict:
    return {"name": name, "free": free * _GIB, "total": 1000 * _GIB, "min_free_gib": 100}


def test_a_low_disk_is_told_at_once_then_daily_until_it_recovers(ops, tmp_path):
    state = tmp_path / "state.json"
    sender = create_autospec(_send, return_value=(True, 200, None))

    def run(disks, hours):
        return ops.dispatch_disk_space_alert(
            disks, state_file=state, now=_NOW + timedelta(hours=hours), sender=sender
        )

    assert run([_disk("数据盘", 100)], 0) is None
    text = run([_disk("数据盘", 31)], 1)
    assert "数据盘剩 31 GB（共 1000 GB）" in text
    sender.assert_called_once_with("host_monitor_alert", text)
    assert run([_disk("数据盘", 30)], 2) is None
    # Docker down for a minute: the disk stays known, so it is not announced again.
    assert run([], 3) is None
    assert run([_disk("数据盘", 30)], 4) is None
    # Another disk running low does not wait for the day to pass.
    text = run([_disk("数据盘", 30), _disk("外置硬盘", 9)], 5)
    assert "外置硬盘" in text and "数据盘" not in text
    assert run([_disk("数据盘", 29)], 30) is not None
    # Recovered, then low again within the day: that is news.
    assert run([_disk("数据盘", 400)], 31) is None
    assert run([_disk("数据盘", 50)], 32) is not None
    # Recovered only after the daily reminder was due: that is remembered too.
    assert run([_disk("数据盘", 400)], 90) is None
    assert run([_disk("外置硬盘", 9)], 91) is not None
    assert run([_disk("数据盘", 50), _disk("外置硬盘", 9)], 92) is not None


def test_each_disk_keeps_its_own_day(ops, tmp_path):
    state = tmp_path / "state.json"
    sender = create_autospec(_send, return_value=(True, 200, None))
    data, external = _disk("数据盘", 31), _disk("外置硬盘", 9)

    def run(disks, hours):
        return ops.dispatch_disk_space_alert(
            disks, state_file=state, now=_NOW + timedelta(hours=hours), sender=sender
        )

    run([data, external], 0)
    # The data disk could not be read when both were due; it is told once it can be.
    assert "数据盘" not in run([external], 24)
    assert "数据盘" in run([data, external], 25)
    # A recovery counts even when the other disk's alert fails to send.
    sender.return_value = (False, 502, "bad gateway")
    assert run([_disk("数据盘", 400), external], 49) is None
    sender.return_value = (True, 200, None)
    assert "数据盘" in run([data], 50)


def test_a_failed_send_is_tried_again(ops, tmp_path):
    state = tmp_path / "state.json"
    sender = create_autospec(_send, side_effect=[(False, 503, "down"), (True, 200, None)])
    disks = [_disk("数据盘", 31)]
    assert ops.dispatch_disk_space_alert(disks, state_file=state, now=_NOW, sender=sender) is None
    assert ops.dispatch_disk_space_alert(disks, state_file=state, now=_NOW, sender=sender)


def test_the_data_disk_is_read_inside_docker(ops, monkeypatch):
    out = "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/vdb1 1000 900 100 90% /data\n"
    run = create_autospec(subprocess.run, return_value=subprocess.CompletedProcess([], 0, stdout=out))
    monkeypatch.setattr(ops.subprocess, "run", run)
    disk = ops.read_disk_space()[-1]
    assert (disk["name"], disk["free"], disk["total"]) == ("服务器数据盘", 100 * 1024, 1000 * 1024)

    run.assert_called_once_with(
        ["docker", "exec", "dalton-langalpha-postgres-1", "df", "-Pk", "/var/lib/postgresql"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )

    run.side_effect = subprocess.TimeoutExpired("docker", 15)
    assert "服务器数据盘" not in [d["name"] for d in ops.read_disk_space()]


def test_the_exporter_sends_it_and_a_failed_check_leaves_the_status_file(ops, tmp_path, monkeypatch):
    read = create_autospec(ops.read_disk_space, return_value=[_disk("数据盘", 31)])
    monkeypatch.setattr(ops, "read_disk_space", read)
    monkeypatch.setattr(ops, "collect_ops_jobs", create_autospec(ops.collect_ops_jobs, return_value=[]))
    post = create_autospec(ops.post_gateway_ops_alert, return_value=(True, 200, None))
    monkeypatch.setattr(ops, "post_gateway_ops_alert", post)
    output, absent = tmp_path / "status.json", tmp_path / "absent"

    def export():
        output.unlink(missing_ok=True)
        ops.export_once(
            output_path=output,
            pg_backup_log_file=absent,
            pg_backup_plist_file=absent,
            backend_watchdog_plist_file=absent,
            watchdog_failures_file=absent,
            now=_NOW,
            disk_alert_state_file=tmp_path / "state.json",
            gateway_url="http://127.0.0.1:1",
            service_token="token",
        )
        assert output.is_file()

    export()
    assert post.call_args.args[0] == "host_monitor_alert"
    assert "数据盘剩 31 GB" in post.call_args.args[1]
    read.side_effect = RuntimeError("unreadable")
    export()
    post.assert_called_once()


def test_a_refused_guidepoint_login_is_told_daily_until_a_new_login(ops, tmp_path):
    state, metrics = tmp_path / "state.json", tmp_path / "guidepoint_refresh_metrics.json"
    tokens = tmp_path / "guidepoint_mcp_tokens.json"
    tokens.write_text("{}", encoding="utf-8")
    sender = create_autospec(_send, return_value=(True, 200, None))

    def run(hours, *, rejected=None, login=None):
        metrics.write_text(
            json.dumps({"login_rejected_at": rejected and (_NOW + timedelta(hours=rejected)).isoformat()}),
            encoding="utf-8",
        )
        if login is not None:
            os.utime(tokens, times=((_NOW + timedelta(hours=login)).timestamp(),) * 2)
        return ops.dispatch_guidepoint_login_alert(
            ops.read_guidepoint_login(tokens), state_file=state, now=_NOW + timedelta(hours=hours), sender=sender
        )

    assert run(1, login=0) is None
    assert "重新登录 Guidepoint" in run(3, rejected=2)
    assert run(5, rejected=4) is None
    assert run(28, rejected=27) is not None
    # A new login ends it, and that one being refused within the day is news.
    assert run(30, rejected=27, login=29) is None
    assert run(32, rejected=31) is not None


def test_a_host_without_guidepoint_says_nothing(ops, tmp_path):
    assert ops.read_guidepoint_login(tmp_path / "guidepoint_mcp_tokens.json") is None


def test_the_login_alert_reads_the_file_the_connector_was_given(ops, tmp_path, monkeypatch):
    monkeypatch.setenv("GUIDEPOINT_TOKENS_FILE", str(tmp_path / "elsewhere.json"))
    tokens = ops.resolve_default_paths()["guidepoint_tokens_file"]
    assert tokens == (tmp_path / "elsewhere.json").resolve()
    (tmp_path / "guidepoint_refresh_metrics.json").write_text(
        json.dumps({"login_rejected_at": "2027-01-01T00:00:00+00:00"}), encoding="utf-8"
    )
    assert ops.read_guidepoint_login(tokens) == "rejected"
