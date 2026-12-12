"""Unit tests for OpenClaw decoupling batch 2a (research_runtime in Dalton)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME = SCRIPTS_DALTON / "research_runtime"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import bridge_subprocess_env as bse  # noqa: E402


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_run_sh_scripts_do_not_source_shell_profiles_and_pin_python_versions() -> None:
    expected_pins = {
        RESEARCH_RUNTIME / "skills" / "findata-analyst" / "run.sh": ("3.12", "venvs/findata-analyst"),
        RESEARCH_RUNTIME / "skills" / "cn-hk-findata" / "run.sh": ("3.12", "venvs/cn-hk-findata"),
        RESEARCH_RUNTIME / "skills" / "company-wiki" / "run.sh": ("3.14", "venvs/company-wiki"),
        RESEARCH_RUNTIME / "skills" / "market-digest" / "run.sh": ("3.13", "venvs/market-digest"),
        RESEARCH_RUNTIME / "skills" / "employee-reviews" / "scripts" / "run.sh": ("3.14", "venvs/employee-reviews"),
    }
    for path, (ver, venv_sub) in expected_pins.items():
        text = path.read_text(encoding="utf-8")
        assert ".zshrc" not in text
        assert ".bash_profile" not in text
        assert ".zprofile" not in text
        assert "DALTON_SKILL_SHELL_RC" not in text
        assert "sort -V" not in text
        assert ver in text
        assert venv_sub in text

    ce_text = (RESEARCH_RUNTIME / "scripts" / "consensus_estimates.sh").read_text(encoding="utf-8")
    assert "pyvenv.cfg" in ce_text
    assert "python3" in ce_text
    assert "python3.14 is required" not in ce_text


def test_research_image_ingest_tmtb_no_unbound_local_and_download_dir_compat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(RESEARCH_RUNTIME / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    img_mod = _load_module("test_research_images_mod", RESEARCH_RUNTIME / "scripts" / "research_images.py")
    ingest_mod = _load_module(
        "test_research_image_ingest_mod",
        RESEARCH_RUNTIME / "scripts" / "research_image_ingest.py",
    )

    research_home = tmp_path / "research_home"
    dl_dir = tmp_path / "legacy_alphaengine_downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    src_img = dl_dir / "chart.png"
    src_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    monkeypatch.setenv("DALTON_ALPHAENGINE_DOWNLOAD_DIR", str(dl_dir))
    monkeypatch.setenv("DALTON_NODE_BIN", "/usr/bin/env")

    seen_probe_envs: list[dict[str, str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_probe_envs.append(dict(kwargs.get("env") or {}))
        assert cmd[1].endswith("scripts/alphaengine-mcp/export-image-source.mjs")
        res = create_autospec(subprocess.CompletedProcess, instance=True)
        res.returncode = 0
        res.stdout = json.dumps({"ok": True, "status": "no_inline_images", "attachment_available": True})
        res.stderr = ""
        return res

    monkeypatch.setattr(ingest_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        ingest_mod,
        "mcp",
        lambda name, args: {"local_path": str(src_img)},
    )

    store = img_mod.ImageStore(research_home, code_root=RESEARCH_RUNTIME)
    job = {"key": "k_tmtb_1", "kind": "tmtb", "doc_key": "alphaengine:doc123"}
    items = ingest_mod.discover(job, store)
    assert len(items) == 1
    assert items[0]["path"] == str(research_home / "state" / "research-images" / "originals" / "k_tmtb_1" / "chart.png")
    assert Path(items[0]["path"]).is_file()
    assert seen_probe_envs[-1]["DALTON_RESEARCH_HOME"] == str(research_home)

    # Disallowed download path outside allowed download dirs must still fail closed
    outside_img = tmp_path / "outside.png"
    outside_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(ingest_mod, "mcp", lambda name, args: {"local_path": str(outside_img)})
    with pytest.raises(ValueError, match="unexpected_download_path"):
        ingest_mod.discover({"key": "k_tmtb_2", "kind": "tmtb", "doc_key": "alphaengine:doc456"}, store)




def test_consensus_estimates_reads_legacy_pyvenv_cfg_and_falls_back_to_python3(
    tmp_path: Path,
) -> None:
    code_dir = tmp_path / "code"
    (code_dir / "scripts").mkdir(parents=True, exist_ok=True)
    ce_sh = code_dir / "scripts" / "consensus_estimates.sh"
    ce_sh.write_bytes((RESEARCH_RUNTIME / "scripts" / "consensus_estimates.sh").read_bytes())
    ce_sh.chmod(0o755)
    (code_dir / "scripts" / "consensus_estimates_requirements.txt").write_text("", encoding="utf-8")
    (code_dir / "scripts" / "consensus_estimates.py").write_text(
        "import json, sys; print(json.dumps({'ok': True, 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )

    research_home = tmp_path / "research_home"
    venv_dir = research_home / "venvs" / "consensus-estimates"
    (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
    fake_py = venv_dir / "bin" / "python"
    fake_py.symlink_to(sys.executable)
    (venv_dir / ".deps_ok").write_text("", encoding="utf-8")

    (research_home / "state" / "venvs").mkdir(parents=True, exist_ok=True)
    (research_home / "state" / "venvs" / "consensus-estimates.python_version").write_text(
        f"{sys.version_info.major}.{sys.version_info.minor}\n",
        encoding="utf-8",
    )
    (venv_dir / "pyvenv.cfg").write_text(
        f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
        encoding="utf-8",
    )

    # Missing legacy pyvenv.cfg -> consensus_estimates.sh runs via python3 fallback cleanly
    res = subprocess.run(
        ["/bin/bash", str(ce_sh), "--ticker", "NVDA"],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "DALTON_RESEARCH_CODE": str(code_dir),
            "DALTON_RESEARCH_HOME": str(research_home),
            "DALTON_CONSENSUS_LEGACY_PYVENV_CFG": str(tmp_path / "nonexistent_pyvenv.cfg"),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["argv"] == ["--ticker", "NVDA"]


def test_data_sources_agent_reach_removed_and_dead_openclaw_tools_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for k in ("DALTON_OCW_ROOT", "DALTON_RESEARCH_CODE", "DALTON_RESEARCH_HOME"):
        monkeypatch.delenv(k, raising=False)
    ds = json.loads((RESEARCH_RUNTIME / "config" / "data_sources.json").read_text(encoding="utf-8"))
    by_id = {r["id"]: r for r in ds["routes"]}

    # agent-reach route & retired skill removed
    assert "agent-reach" not in by_id
    assert not (RESEARCH_RUNTIME / "skills" / "agent-reach").exists()

    # Dead openclaw__* routes are marked disabled & hidden with tool=None
    for rid in ("web-news", "web-page", "x-search"):
        assert by_id[rid]["tool"] is None
        assert by_id[rid]["disabled"] is True
        assert by_id[rid]["hidden"] is True

    gw_mod = _load_module("test_data_gateway_mod", RESEARCH_RUNTIME / "scripts" / "data_gateway.py")
    reg_self = gw_mod.catalog(include_hidden=True)
    assert all(r["id"] != "agent-reach" for r in reg_self["routes"])


def test_build_research_runtime_subprocess_env_enforces_allowlists() -> None:
    env = bse.build_research_runtime_subprocess_env(
        {
            "PATH": "/usr/bin:/bin",
            "FEISHU_APP_SECRET": "secret_feishu",
            "OPENAI_API_KEY": "secret_openai",
            "GEMINI_API_KEY": "gem_from_base",
            "BASH_ENV": "/tmp/evil.sh",
        },
        runtime_env={
            "DALTON_RESEARCH_CODE": "/tmp/code",
            "DALTON_RESEARCH_HOME": "/tmp/home",
            "EDGAR_IDENTITY": "Dalton <a@b.com>",
            "GEMINI_API_KEY": "gem_allowed",
            "OPENAI_API_KEY": "must_not_pass",
            "DALTON_BRIDGE_TOKEN": "must_not_pass",
        },
        allow_secret_keys=("GEMINI_API_KEY", "OPENAI_API_KEY"),
    )
    assert env["DALTON_RESEARCH_CODE"] == "/tmp/code"
    assert env["DALTON_RESEARCH_HOME"] == "/tmp/home"
    assert env["EDGAR_IDENTITY"] == "Dalton <a@b.com>"
    assert env["GEMINI_API_KEY"] == "gem_allowed"
    assert "OPENAI_API_KEY" not in env
    assert "FEISHU_APP_SECRET" not in env
    assert "DALTON_BRIDGE_TOKEN" not in env
    assert "BASH_ENV" not in env


def test_company_filings_alert_guidepoint_and_catalog_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ds = json.loads((RESEARCH_RUNTIME / "config" / "data_sources.json").read_text(encoding="utf-8"))
    by_id = {r["id"]: r for r in ds["routes"]}
    assert (RESEARCH_RUNTIME / by_id["filings"]["skill"]).is_file()
    assert (RESEARCH_RUNTIME / by_id["guidepoint"]["skill"]).is_file()
    assert by_id["transcript"]["skill"] is None
    assert by_id["last30days"]["disabled"] is True
    assert by_id["last30days"]["hidden"] is True
    assert by_id["last30days"]["tool"] is None
    assert by_id["last30days"]["skill"] is None

    filings_md = (RESEARCH_RUNTIME / by_id["filings"]["skill"]).read_text(encoding="utf-8")
    assert "dalton-daily-filing-alert" in filings_md
    assert "openclaw cron" not in filings_md.lower()
    gp_md = (RESEARCH_RUNTIME / by_id["guidepoint"]["skill"]).read_text(encoding="utf-8")
    # lane 123: after the 3b cutover the Guidepoint MCP is hosted by dalton-research-host (:8951).
    assert "dalton-research-host" in gp_md

    # edgar_enrich must error cleanly without issuing HTTP requests if EDGAR_IDENTITY is unset
    edgar_mod = _load_module(
        "test_edgar_enrich_mod",
        RESEARCH_RUNTIME / "skills" / "company-filings-alert" / "scripts" / "edgar_enrich.py",
    )
    monkeypatch.delenv("EDGAR_IDENTITY", raising=False)
    monkeypatch.setattr(edgar_mod, "USER_AGENT", "")
    mock_urlopen = create_autospec(edgar_mod.urllib.request.urlopen)
    monkeypatch.setattr(edgar_mod.urllib.request, "urlopen", mock_urlopen)
    with pytest.raises(edgar_mod.EnrichError, match="EDGAR_IDENTITY"):
        edgar_mod._sec_get("https://data.sec.gov/submissions/CIK0001045810.json")
    mock_urlopen.assert_not_called()

    # filings run.sh checks $DALTON_RESEARCH_HOME/venvs/company-filings-alert in new mode and legacy path in legacy mode
    import hashlib

    run_sh = RESEARCH_RUNTIME / "skills" / "company-filings-alert" / "run.sh"
    req_sha = hashlib.sha256((RESEARCH_RUNTIME / "skills" / "company-filings-alert" / "requirements.txt").read_bytes()).hexdigest()
    new_home = tmp_path / "new_home"
    new_py = new_home / "venvs" / "company-filings-alert" / "bin" / "python"
    new_py.parent.mkdir(parents=True)
    new_py.write_text("#!/bin/sh\necho new_mode_ok\n", encoding="utf-8")
    new_py.chmod(0o755)
    (new_home / "venvs" / "company-filings-alert" / ".requirements.sha256").write_text(req_sha + "\n", encoding="utf-8")
    res_new = subprocess.run(
        ["/bin/bash", str(run_sh), "--help"],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "DALTON_RESEARCH_CODE": str(RESEARCH_RUNTIME),
            "DALTON_RESEARCH_HOME": str(new_home),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert res_new.returncode == 0
    assert "new_mode_ok" in res_new.stdout

    gw_res = subprocess.run(
        [sys.executable, str(RESEARCH_RUNTIME / "scripts" / "data_gateway.py"), "self-test"],
        env={**os.environ, "DALTON_RESEARCH_CODE": str(RESEARCH_RUNTIME)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert gw_res.returncode == 0, gw_res.stderr
    st = json.loads(gw_res.stdout)
    assert st["ok"] is True


def test_personal_configs_runtime_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_root = tmp_path / "new_home"
    (home_root / "config").mkdir(parents=True)
    (home_root / "config" / "config.json").write_text(
        json.dumps({"newsletter_email": "new@example.invalid", "senders": []}),
        encoding="utf-8",
    )
    (home_root / "config" / "eve_tracking_mirror.json").write_text(
        json.dumps({"enabled": True, "source_chat_id": "oc_new", "target": "user:2"}),
        encoding="utf-8",
    )

    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(RESEARCH_RUNTIME))
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(home_root))
    md_new = _load_module("test_md_cfg_new", RESEARCH_RUNTIME / "skills" / "market-digest" / "scripts" / "market_digest_cli.py")
    assert md_new.load_config()["newsletter_email"] == "new@example.invalid"
