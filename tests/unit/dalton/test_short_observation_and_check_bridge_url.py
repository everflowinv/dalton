"""Unit tests for `legacy_shared.normalize_research_host_url` and `check_bridge.sh` research-host URL normalization."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.request
from unittest.mock import create_autospec

import pytest

from scripts.dalton.research_runtime import legacy_shared

REPO_ROOT = Path(__file__).resolve().parents[3]

# Fake `launchctl`: no host-task-daemon loaded so check_bridge.sh probes research-host only.
_FAKE_LAUNCHCTL_NONE_LOADED = "#!/bin/sh\nexit 113\n"
CHECK_BRIDGE_SH = REPO_ROOT / "scripts" / "dalton" / "check_bridge.sh"


def _make_http_response(status: int, payload: dict[str, Any]) -> Any:
    raw = json.dumps(payload).encode("utf-8")
    resp = create_autospec(http.client.HTTPResponse, instance=True)
    resp.status = status
    resp.headers = {}
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = None
    return resp


def test_normalize_research_host_url_shared_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`legacy_shared.normalize_research_host_url` maps `host.docker.internal` / `{HOST_IP}`
    to `127.0.0.1` on the host and preserves Docker hosts inside a container."""
    exists_stub = create_autospec(os.path.exists, return_value=False)
    monkeypatch.setattr(os.path, "exists", exists_stub)
    assert (
        legacy_shared.normalize_research_host_url("http://host.docker.internal:8951")
        == "http://127.0.0.1:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://HOST.DOCKER.INTERNAL:8951/")
        == "http://127.0.0.1:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://{HOST_IP}:8951/")
        == "http://127.0.0.1:8951"
    )
    assert legacy_shared.normalize_research_host_url("${DALTON_RESEARCH_HOST_URL}") == ""
    assert (
        legacy_shared.normalize_research_host_url("http://127.0.0.1:8951/")
        == "http://127.0.0.1:8951"
    )

    exists_stub.return_value = True
    assert (
        legacy_shared.normalize_research_host_url("http://host.docker.internal:8951")
        == "http://host.docker.internal:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://{HOST_IP}:8951")
        == "http://host.docker.internal:8951"
    )


def test_check_bridge_sh_normalizes_research_host_url_off_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`check_bridge.sh` normalizes `DALTON_RESEARCH_HOST_URL=http://host.docker.internal:8951`
    to `http://127.0.0.1:8951` when running on the host."""
    sh_text = CHECK_BRIDGE_SH.read_text(encoding="utf-8")
    match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert match is not None, "Embedded Python block not found in check_bridge.sh"
    py_code = match.group(1)

    case_dir = tmp_path / "repo"
    case_dir.mkdir()
    (case_dir / ".env").write_text(
        "APP_ENV=dalton\n"
        "DALTON_RESEARCH_HOST_URL=http://host.docker.internal:8951\n",
        encoding="utf-8",
    )
    host_env = tmp_path / "host.env"
    host_env.write_text(
        "DALTON_RESEARCH_HOST_TOKEN=test-rh-tok\n"
        "DALTON_RESEARCH_ADMIN_TOKEN=test-rh-adm\n",
        encoding="utf-8",
    )

    real_exists = os.path.exists

    def _exists_outside_docker(path: Any) -> bool:
        if str(path) == "/.dockerenv":
            return False
        return real_exists(path)

    monkeypatch.setattr(
        os.path,
        "exists",
        create_autospec(os.path.exists, side_effect=_exists_outside_docker),
    )
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://host.docker.internal:8951")

    seen_urls: list[str] = []

    def _urlopen_side_effect(req: Any, timeout: float = 10.0) -> Any:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        seen_urls.append(url)
        assert "host.docker.internal" not in url, f"Unnormalized research host URL reached urlopen: {url}"
        if url == "http://127.0.0.1:8951/healthz":
            return _make_http_response(200, {"ok": True, "draining": False})
        if url.endswith(("/ingest/wiki", "/ingest/sales-notes")):
            return _make_http_response(200, {"ok": True, "status": "preview", "dry_run": True})
        body = json.loads((req.data or b"{}").decode("utf-8"))
        if url.endswith("/mcp/guidepoint"):
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "gp:1", "identity": "expert", "publisher": "Guidepoint"}],
            }
        else:
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "doc:1", "identity": "internal_note", "publisher": "Host"}],
            }
        return _make_http_response(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(_FAKE_LAUNCHCTL_NONE_LOADED, encoding="utf-8")
    fake_lctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_lctl_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", "scripts/dalton/research_runtime/extra_plugins")
    urlopen_stub = create_autospec(urllib.request.urlopen, side_effect=_urlopen_side_effect)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen_stub)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_bridge.sh", str(host_env), str(case_dir)],
    )

    exec(compile(py_code, str(CHECK_BRIDGE_SH), "exec"), {"__name__": "__main__"})

    assert "http://127.0.0.1:8951/healthz" in seen_urls
    assert any(u.startswith("http://127.0.0.1:8951/mcp/") for u in seen_urls)
    assert "http://127.0.0.1:8951/ingest/wiki" in seen_urls
    assert "http://127.0.0.1:8951/ingest/sales-notes" in seen_urls
