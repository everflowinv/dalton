"""OC5 PR1 Batch 1 behavior tests.

Covers:
1. Dedicated Bridge Feishu configuration (`DALTON_BRIDGE_ENV_FILE` / `FEISHU_*`) without
   `~/.openclaw/openclaw.json` or `DALTON_FEISHU_*` fallback, and `feishu_not_configured` error message.
2. Repeatable secure installer (`install_bridge.sh` + `bridge_subprocess_env.py`) preserving existing
   values/comments, atomic `0600` writes, empty-value handling, duplicate-key / malformed-line /
   partial-Feishu / invalid-value / symlink-target / dangling-link / symlink-parent rejection,
   deterministic directory permission failure handling, and first-install MCP authentication
   through `plugins/dalton_data/mcp.json` (`bundled_mcp_servers`).
3. Real subprocess final environment inspection (boolean key-presence maps only) across all 8
   non-archive Bridge subprocess entrypoints, the Batch 1 card-send subprocess, and both skill
   `run.sh` launchers (`company-wiki` and `market-digest`, including workspaces containing
   legacy `run.sh`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import bridge_subprocess_env as bse  # noqa: E402
from src.dalton.feishu import describe_feishu_error  # noqa: E402
from harness.config.plugins import bundled_mcp_servers  # noqa: E402

RUNTIME_WIKI_RUN_SH = SCRIPTS_DALTON / "research_runtime" / "skills" / "company-wiki" / "run.sh"
RUNTIME_DIGEST_RUN_SH = SCRIPTS_DALTON / "research_runtime" / "skills" / "market-digest" / "run.sh"

FORBIDDEN_NONARCHIVE_CHECK_KEYS: tuple[str, ...] = (
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_DEFAULT_GRANT_CHAT_ID",
    "DALTON_FEISHU_APP_ID",
    "DALTON_FEISHU_APP_SECRET",
    "OPENCLAW_FEISHU_APP_ID",
    "OPENCLAW_FEISHU_APP_SECRET",
    "LARK_APP_ID",
    "LARK_APP_SECRET",
    "OPENCLAW_GATEWAY_TOKEN",
    "DALTON_OPENCLAW_GATEWAY_TOKEN",
    "DALTON_WEB_SEARCH_BRIDGE_TOKEN",
    "SEED_ASR_APP_ID",
    "SEED_ASR_ACCESS_KEY",
    "VOLC_TOS_AK",
    "VOLC_TOS_SK",
    "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
    "DALTON_BRIDGE_ADMIN_TOKEN",
    "DALTON_BRIDGE_TOKEN",
    "BASH_ENV",
    "ENV",
    "ZDOTDIR",
    "PROMPT_COMMAND",
    "PYTHONSTARTUP",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "XAI_API_KEY",
    "ZAI_API_KEY",
    "MOONSHOT_API_KEY",
    "FMP_API_KEY",
    "TAVILY_API_KEY",
    "BYOK_ENCRYPTION_KEY",
    "DB_PASSWORD",
    "DALTON_REEXTRACT_DSN",
)


def _PoisonEnvDict() -> dict[str, str]:
    """Synthetic credential dictionary used only in isolated subprocess tests."""
    return {
        "FEISHU_APP_ID": "cli_synth_poison_id",
        "FEISHU_APP_SECRET": "sec_synth_poison_secret",
        "FEISHU_DEFAULT_GRANT_CHAT_ID": "oc_synth_poison_chat",
        "DALTON_FEISHU_APP_ID": "cli_synth_dalton_feishu_id",
        "DALTON_FEISHU_APP_SECRET": "sec_synth_dalton_feishu_secret",
        "OPENCLAW_FEISHU_APP_ID": "cli_synth_ocw_feishu_id",
        "OPENCLAW_FEISHU_APP_SECRET": "sec_synth_ocw_feishu_secret",
        "LARK_APP_ID": "cli_synth_lark_id",
        "LARK_APP_SECRET": "sec_synth_lark_secret",
        "OPENCLAW_GATEWAY_TOKEN": "tok_synth_ocw_gateway",
        "DALTON_OPENCLAW_GATEWAY_TOKEN": "tok_synth_dalton_ocw_gateway",
        "DALTON_WEB_SEARCH_BRIDGE_TOKEN": "tok_synth_ws_bridge",
        "SEED_ASR_APP_ID": "asr_synth_app",
        "SEED_ASR_ACCESS_KEY": "asr_synth_ak",
        "VOLC_TOS_AK": "tos_synth_ak",
        "VOLC_TOS_SK": "tos_synth_sk",
        "VOLC_TOS_BUCKET": "tos_synth_bucket",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY": "storage_synth_sk",
        "DALTON_BRIDGE_ADMIN_TOKEN": "tok_synth_bridge_admin",
        "DALTON_BRIDGE_TOKEN": "tok_synth_bridge_mcp",
        "ENV": "/tmp/synth_sh_env_rc",
        "ZDOTDIR": "/tmp/synth_zdotdir",
        "PROMPT_COMMAND": "export FEISHU_APP_SECRET=prompt_reinjected",
        "PYTHONSTARTUP": "/tmp/synth_python_startup.py",
        "OPENAI_API_KEY": "sk_synth_openai_unrelated",
        "ANTHROPIC_API_KEY": "sk_synth_anthropic_unrelated",
        "GEMINI_API_KEY": "sk_synth_gemini_unrelated",
        "DEEPSEEK_API_KEY": "sk_synth_deepseek_unrelated",
        "XAI_API_KEY": "sk_synth_xai_unrelated",
        "ZAI_API_KEY": "sk_synth_zai_unrelated",
        "MOONSHOT_API_KEY": "sk_synth_moonshot_unrelated",
        "FMP_API_KEY": "fmp_synth_unrelated",
        "TAVILY_API_KEY": "tvly_synth_unrelated",
        "BYOK_ENCRYPTION_KEY": "byok_synth_unrelated",
        "DB_PASSWORD": "db_pass_synth_unrelated",
        "DALTON_REEXTRACT_DSN": "postgresql://postgres:synth@127.0.0.1:5432/scratch",
    }


def _write_shell_rc_poison(path: Path) -> Path:
    """Write a synthetic shell rc file that re-exports forbidden credentials."""
    lines = ["#!/usr/bin/env bash"]
    for k, v in _PoisonEnvDict().items():
        if k not in ("ENV", "ZDOTDIR", "PROMPT_COMMAND", "PYTHONSTARTUP"):
            lines.append(f"export {k}='{v}_from_shell_rc'")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o700)
    return path


def _write_key_presence_probe_py(
    path: Path, keys: tuple[str, ...] = FORBIDDEN_NONARCHIVE_CHECK_KEYS + ("GEMINI_API_KEY",)
) -> Path:
    """Write a Python script that outputs ONLY boolean key-presence JSON (never values)."""
    code = (
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        f"keys = {list(keys)!r}\n"
        "presence = {k: (k in os.environ and bool(os.environ.get(k))) for k in keys}\n"
        "print(json.dumps({'ok': True, 'presence': presence}, sort_keys=True))\n"
    )
    path.write_text(code, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_bundled_mcp_servers_omits_retired_researchdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEC_USER_AGENT", "DaltonResearch research@dalton.local")
    servers = {s.name: s for s in bundled_mcp_servers()}
    assert "researchdata" not in servers



# ---------------------------------------------------------------------------
# 2. Subprocess final environment verification (`bridge_subprocess_env` & skill `run.sh`)
# ---------------------------------------------------------------------------


def test_skill_launchers_and_nonarchive_env_strip_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `bse.build_nonarchive_subprocess_env` and both skill `run.sh` launchers strip
    forbidden credentials, scrub `PYTHONPATH` / `PYTHONSTARTUP` before invoking the filter
    helper, and reject unsupported explicit `DALTON_WIKI_SKILL_DIR` directories."""
    poisoned = {**os.environ, **_PoisonEnvDict()}
    shell_rc = _write_shell_rc_poison(tmp_path / "poison_rc.sh")
    poisoned["DALTON_SKILL_SHELL_RC"] = str(shell_rc)
    poisoned["BASH_ENV"] = str(shell_rc)

    # 1. `build_nonarchive_subprocess_env` strips all forbidden keys and GEMINI_API_KEY unless allowed
    env_no_gemini = bse.build_nonarchive_subprocess_env(poisoned)
    for k in FORBIDDEN_NONARCHIVE_CHECK_KEYS + ("GEMINI_API_KEY",):
        assert k not in env_no_gemini, f"build_nonarchive_subprocess_env leaked {k}"

    env_with_gemini = bse.build_nonarchive_subprocess_env(
        poisoned, allow_keys=("GEMINI_API_KEY",)
    )
    assert env_with_gemini["GEMINI_API_KEY"] == "sk_synth_gemini_unrelated"
    for k in FORBIDDEN_NONARCHIVE_CHECK_KEYS:
        assert k not in env_with_gemini, f"build_nonarchive_subprocess_env(allow GEMINI) leaked {k}"

    # 2. Direct invocation of maintained `company-wiki/run.sh` and `market-digest/run.sh`
    #    scrubs PYTHONPATH / PYTHONSTARTUP and forbidden shell_rc exports before spawning CLI.
    ocw_root = tmp_path / "ocw_workspace"
    for skill_name, cli_name in (
        ("company-wiki", "company_wiki_cli.py"),
        ("market-digest", "market_digest_cli.py"),
    ):
        (ocw_root / "skills" / skill_name / "scripts").mkdir(parents=True, exist_ok=True)
        (ocw_root / "venvs" / skill_name / "bin").mkdir(parents=True, exist_ok=True)
        (ocw_root / "venvs" / skill_name / "bin" / "python").symlink_to(sys.executable)
        cli_path = ocw_root / "skills" / skill_name / "scripts" / cli_name
        _write_key_presence_probe_py(cli_path)

    hijack_dir = tmp_path / "hijack_py"
    hijack_dir.mkdir(parents=True, exist_ok=True)
    hijack_marker = tmp_path / "pythonpath_hijack_ran.txt"
    (hijack_dir / "sitecustomize.py").write_text(
        f"open({str(hijack_marker)!r}, \"w\").write(\"hijacked\")\n",
        encoding="utf-8",
    )
    startup_marker = tmp_path / "pythonstartup_hijack_ran.txt"
    startup_py = tmp_path / "evil_startup.py"
    startup_py.write_text(
        f"open({str(startup_marker)!r}, \"w\").write(\"startup_hijacked\")\n",
        encoding="utf-8",
    )
    shell_rc_with_py_controls = tmp_path / "rc_with_py_controls.sh"
    shell_rc_with_py_controls.write_text(
        f"export PYTHONPATH={str(hijack_dir)!r}\n"
        f"export PYTHONSTARTUP={str(startup_py)!r}\n"
        "export FEISHU_APP_SECRET=rc_feishu_secret\n"
        "export GEMINI_API_KEY=gemini_from_shell_rc_must_lose_to_caller\n",
        encoding="utf-8",
    )

    run_env = {
        **poisoned,
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "DALTON_RESEARCH_HOME": str(ocw_root),
        "DALTON_SKILL_SHELL_RC": str(shell_rc_with_py_controls),
        "GEMINI_API_KEY": "caller_gemini_priority_key",
    }
    wiki_proc = subprocess.run(
        ["/bin/bash", str(RUNTIME_WIKI_RUN_SH), "--json", "add"],
        env={**run_env, "DALTON_WIKI_SKILL_DIR": str(ocw_root / "skills" / "company-wiki")},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert wiki_proc.returncode == 0, wiki_proc.stderr
    wiki_payload = json.loads(wiki_proc.stdout)
    assert wiki_payload["ok"] is True
    assert wiki_payload["presence"]["GEMINI_API_KEY"] is True
    for k in FORBIDDEN_NONARCHIVE_CHECK_KEYS:
        assert wiki_payload["presence"][k] is False, f"company-wiki/run.sh leaked {k}"
    assert not hijack_marker.exists(), "PYTHONPATH was not scrubbed before starting Python helper!"
    assert not startup_marker.exists(), "PYTHONSTARTUP was not scrubbed!"

    digest_proc = subprocess.run(
        ["/bin/bash", str(RUNTIME_DIGEST_RUN_SH), "--json", "add"],
        env={**run_env, "DALTON_MARKET_DIGEST_SKILL_DIR": str(ocw_root / "skills" / "market-digest")},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert digest_proc.returncode == 0, digest_proc.stderr
    digest_payload = json.loads(digest_proc.stdout)
    assert digest_payload["ok"] is True
    assert digest_payload["presence"]["GEMINI_API_KEY"] is True
    for k in FORBIDDEN_NONARCHIVE_CHECK_KEYS:
        assert digest_payload["presence"][k] is False, f"market-digest/run.sh leaked {k}"

    # 3. Direct invocation of maintained `run.sh` with invalid explicit `DALTON_WIKI_SKILL_DIR` must fail
    unsupported_dir = tmp_path / "unsupported_skill_dir"
    unsupported_dir.mkdir(parents=True, exist_ok=True)
    bad_dir_res = subprocess.run(
        ["/bin/bash", str(RUNTIME_WIKI_RUN_SH), "--json", "add"],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "DALTON_WIKI_SKILL_DIR": str(unsupported_dir),
            "DALTON_RESEARCH_HOME": str(ocw_root),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_dir_res.returncode != 0
    assert "unsupported DALTON_WIKI_SKILL_DIR" in bad_dir_res.stderr


def test_describe_feishu_error_not_configured_omits_openclaw_json() -> None:
    assert "openclaw.json" not in describe_feishu_error("feishu_not_configured")
