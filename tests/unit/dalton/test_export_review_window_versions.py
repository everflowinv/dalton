"""The review-window export's version header (24h review item 22, 2026-10-28).

Names the host repo HEAD, backend image id and creation time, backend container
start time, and where backend log coverage begins so a container rebuild that
lost early logs does not read as an empty system.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPTS_DALTON = Path(__file__).resolve().parents[3] / "scripts" / "dalton"
SCRIPT = SCRIPTS_DALTON / "export_review_window.sh"

_FAKE_DOCKER = """#!/usr/bin/env bash
if [[ "$1 $2" == "image inspect" ]]; then
  echo "{image_created}"
  exit 0
fi
if [[ "$1" == "inspect" ]]; then
  if [[ "$*" == *"{{{{.State.StartedAt}}}}"* ]]; then
    echo "{started_at}"
    exit 0
  fi
  echo "sha256:fakeimage"
  exit 0
fi
echo "2026-10-27 23:00:02,000 [INFO] backend stdout line"
echo "2026-10-27 23:00:01,000 [ERROR] backend stderr line" >&2
"""


def _run_export(
    tmp_path: Path,
    *,
    started_at: str,
    image_created: str = "2026-10-01T08:00:00Z",
) -> str:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        _FAKE_DOCKER.format(image_created=image_created, started_at=started_at),
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    out_file = tmp_path / "exported.txt"
    proc = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--since",
            "2026-10-27 22:50",
            "-o",
            str(out_file),
        ],
        env={
            **os.environ,
            "TZ": "America/New_York",
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "DALTON_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return out_file.read_text(encoding="utf-8")


def test_header_names_backend_version_and_the_lost_coverage(tmp_path):
    """A container started inside the window says so: the missing early
    backend logs are a rebuild loss, not an empty system."""
    exported = _run_export(
        tmp_path,
        started_at="2026-10-28T03:30:00.123456789Z",  # 23:30 EDT, after --since
    )

    assert "researchdata_bridge_server_version" not in exported
    assert "websearch_bridge_server_version" not in exported
    assert "backend_image_id: sha256:fakeimage" in exported
    assert "backend_image_created: 2026-10-01T08:00:00Z" in exported
    assert "backend_container_started: 2026-10-28T03:30:00.123456789Z" in exported
    assert (
        "backend_log_coverage: backend logs only cover after "
        "2026-10-28T03:30:00.123456789Z" in exported
    )
    assert "lost with the container rebuild" in exported


def test_header_reports_full_window_when_container_predates_since(tmp_path):
    exported = _run_export(
        tmp_path,
        started_at="2026-10-27T02:30:00Z",  # 22:30 EDT on the 26th, before --since
    )

    assert "backend_log_coverage: full window" in exported
    assert "lost with the container rebuild" not in exported
    assert "researchdata_bridge_server_version" not in exported
