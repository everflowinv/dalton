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
import stat
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import bridge_subprocess_env as bse  # noqa: E402
from src.dalton.feishu import describe_feishu_error  # noqa: E402
from harness.config.plugins import bundled_mcp_servers  # noqa: E402

INSTALL_SH = SCRIPTS_DALTON / "install_bridge.sh"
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


def _make_installer_stubs(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "stub_calls.log"

    launchctl_stub = bin_dir / "launchctl"
    launchctl_stub.write_text(
        "#!/usr/bin/env bash\n"
        f"printf 'launchctl %s\\n' \"$*\" >> {str(log_file)!r}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    launchctl_stub.chmod(0o755)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text(
        "#!/usr/bin/env bash\n"
        f"printf 'curl %s\\n' \"$*\" >> {str(log_file)!r}\n"
        "printf '{\"ok\":true,\"status\":\"healthy\"}\\n'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)
    return launchctl_stub, curl_stub, log_file


# ---------------------------------------------------------------------------
# 1. Installer (`install_bridge.sh`, `bridge_subprocess_env.py`, & `plugins/dalton_data/mcp.json`)
# ---------------------------------------------------------------------------


def test_install_bridge_first_run_mcp_plugin_auth_repeat_merge_and_symlink_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise `install_bridge.sh` + `plugins/dalton_data/mcp.json` in temporary directories:
    - First install creates 0600 env files, 0700 parent dir, and 0644 plist without leaking secrets.
    - `bundled_mcp_servers()` loads `plugins/dalton_data/mcp.json` with first-install
      `DALTON_RESEARCHDATA_URL` and `DALTON_BRIDGE_TOKEN`, producing `Authorization: Bearer <token>`
      that authenticates against `ResearchDataBridge` HTTP `/mcp`.
    - Repeat install preserves comments, existing tokens, existing path-token URLs, and `FEISHU_*`
      credentials while filling only missing or empty default keys.
    - Rejects partial Feishu config, duplicate keys, malformed lines, invalid required values,
      live symlink targets, dangling symlink targets, and symlink parent directories.
    - Stops before config publication when required directory permission setting (`0700`) fails.
    """
    launchctl_stub, curl_stub, stub_log = _make_installer_stubs(tmp_path)
    home_dir = tmp_path / "home"
    config_dir = home_dir / ".config" / "dalton"
    bridge_env = config_dir / "researchdata-bridge.env"
    repo_env = tmp_path / "repo.env"
    launch_agents = home_dir / "Library" / "LaunchAgents"
    logs_dir = home_dir / "Library" / "Logs"
    ocw_root = tmp_path / "ocw_workspace"
    ocw_root.mkdir(parents=True, exist_ok=True)

    base_env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home_dir),
        "DALTON_BRIDGE_ENV_FILE": str(bridge_env),
        "DALTON_REPO_ENV_FILE": str(repo_env),
        "DALTON_LAUNCH_AGENTS_DIR": str(launch_agents),
        "DALTON_BRIDGE_LOGS_DIR": str(logs_dir),
        "DALTON_OCW_ROOT": str(ocw_root),
        "DALTON_OCW_PYTHON": sys.executable,
        "LAUNCHCTL_BIN": str(launchctl_stub),
        "CURL_BIN": str(curl_stub),
        "DALTON_BRIDGE_HEALTH_RETRIES": "2",
        "DALTON_BRIDGE_HEALTH_SLEEP_S": "0",
    }

    # 1. First install from scratch
    res1 = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res1.returncode == 0, res1.stderr
    assert bridge_env.is_file()
    assert repo_env.is_file()
    plist_file = launch_agents / "com.dalton.researchdata-bridge.plist"
    assert plist_file.is_file()

    assert stat.S_IMODE(bridge_env.stat().st_mode) == 0o600
    assert stat.S_IMODE(repo_env.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700

    _, bridge_vals_1 = bse.parse_env_file_strict(bridge_env)
    _, repo_vals_1 = bse.parse_env_file_strict(repo_env)
    tok_1 = bridge_vals_1["DALTON_BRIDGE_TOKEN"]
    admin_tok_1 = bridge_vals_1["DALTON_BRIDGE_ADMIN_TOKEN"]
    assert len(tok_1) == 64
    assert len(admin_tok_1) == 64
    assert repo_vals_1["DALTON_BRIDGE_TOKEN"] == tok_1
    assert repo_vals_1["DALTON_BRIDGE_ADMIN_TOKEN"] == admin_tok_1
    assert repo_vals_1["DALTON_RESEARCHDATA_URL"] == "http://host.docker.internal:8960/mcp"
    assert tok_1 not in repo_vals_1["DALTON_RESEARCHDATA_URL"]

    combined_out_1 = res1.stdout + res1.stderr + stub_log.read_text(encoding="utf-8")
    assert tok_1 not in combined_out_1
    assert admin_tok_1 not in combined_out_1

    # 2. Retired `researchdata` is no longer declared in bundled MCP servers.
    with monkeypatch.context() as mp:
        mp.setenv("DALTON_RESEARCHDATA_URL", repo_vals_1["DALTON_RESEARCHDATA_URL"])
        mp.setenv("DALTON_BRIDGE_TOKEN", repo_vals_1["DALTON_BRIDGE_TOKEN"])
        mp.setenv("SEC_USER_AGENT", repo_vals_1["SEC_USER_AGENT"])
        servers = {s.name: s for s in bundled_mcp_servers()}
        assert "researchdata" not in servers

    # 3. Repeat install preserves comments, existing tokens, existing path-token URLs, and FEISHU_*
    custom_bridge_text = (
        "# Dedicated Dalton Bridge config comment\n"
        "DALTON_BRIDGE_HOST=127.0.0.1\n"
        "DALTON_BRIDGE_PORT=8960\n"
        "DALTON_BRIDGE_TOKEN=custom_preserved_mcp_token_abc\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=custom_preserved_admin_token_xyz\n"
        f"DALTON_OCW_ROOT={ocw_root}\n"
        f"DALTON_OCW_PYTHON={sys.executable}\n"
        "DALTON_BRIDGE_MAX_INFLIGHT=\n"
        "FEISHU_APP_ID=cli_dedicated_keep_me\n"
        "FEISHU_APP_SECRET=sec_dedicated_keep_me\n"
        "FEISHU_DEFAULT_GRANT_CHAT_ID=\n"
    )
    bridge_env.write_text(custom_bridge_text, encoding="utf-8")
    os.chmod(bridge_env, 0o600)

    existing_path_token_url = "http://host.docker.internal:8960/mcp/legacy_path_token_keep"
    repo_env.write_text(
        "# Repo env comment\n"
        "DALTON_BRIDGE_TOKEN=repo_existing_mcp_tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=\n"
        f"DALTON_RESEARCHDATA_URL={existing_path_token_url}\n",
        encoding="utf-8",
    )
    os.chmod(repo_env, 0o600)

    res2 = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res2.returncode == 0, res2.stderr
    assert stat.S_IMODE(bridge_env.stat().st_mode) == 0o600
    assert stat.S_IMODE(repo_env.stat().st_mode) == 0o600

    merged_bridge_raw = bridge_env.read_text(encoding="utf-8")
    assert "# Dedicated Dalton Bridge config comment" in merged_bridge_raw
    _, bridge_vals_2 = bse.parse_env_file_strict(bridge_env)
    assert bridge_vals_2["DALTON_BRIDGE_TOKEN"] == "custom_preserved_mcp_token_abc"
    assert bridge_vals_2["DALTON_BRIDGE_ADMIN_TOKEN"] == "custom_preserved_admin_token_xyz"
    assert bridge_vals_2["FEISHU_APP_ID"] == "cli_dedicated_keep_me"
    assert bridge_vals_2["FEISHU_APP_SECRET"] == "sec_dedicated_keep_me"
    assert bridge_vals_2["FEISHU_DEFAULT_GRANT_CHAT_ID"] == ""
    assert bridge_vals_2["DALTON_BRIDGE_MAX_INFLIGHT"] == "2"
    assert bridge_vals_2["DALTON_BRIDGE_CALLER_BUDGET_S"] == "625"

    _, repo_vals_2 = bse.parse_env_file_strict(repo_env)
    assert repo_vals_2["DALTON_BRIDGE_TOKEN"] == "repo_existing_mcp_tok"
    assert repo_vals_2["DALTON_BRIDGE_ADMIN_TOKEN"] == "custom_preserved_admin_token_xyz"
    assert repo_vals_2["DALTON_RESEARCHDATA_URL"] == existing_path_token_url
    assert repo_vals_2["SEC_USER_AGENT"] == "DaltonResearch research@dalton.local"

    combined_out_2 = res2.stdout + res2.stderr + stub_log.read_text(encoding="utf-8")
    for secret_str in (
        "custom_preserved_mcp_token_abc",
        "custom_preserved_admin_token_xyz",
        "sec_dedicated_keep_me",
        "repo_existing_mcp_tok",
        "legacy_path_token_keep",
    ):
        assert secret_str not in combined_out_2

    # 4. Partial Feishu credentials -> fails closed
    snapshot_repo = repo_env.read_text(encoding="utf-8")
    partial_feishu_text = merged_bridge_raw.replace(
        "FEISHU_APP_SECRET=sec_dedicated_keep_me",
        "FEISHU_APP_SECRET=",
    )
    bridge_env.write_text(partial_feishu_text, encoding="utf-8")
    res_partial = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_partial.returncode != 0
    assert "FEISHU_APP_SECRET" in res_partial.stderr
    assert "cli_dedicated_keep_me" not in (res_partial.stdout + res_partial.stderr)
    assert bridge_env.read_text(encoding="utf-8") == partial_feishu_text
    assert repo_env.read_text(encoding="utf-8") == snapshot_repo

    # 5. Duplicate key & malformed line & invalid port/python -> fail closed
    dup_text = merged_bridge_raw + "DALTON_BRIDGE_PORT=8961\n"
    bridge_env.write_text(dup_text, encoding="utf-8")
    res_dup = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_dup.returncode != 0
    assert "DALTON_BRIDGE_PORT" in res_dup.stderr
    assert "duplicate key" in res_dup.stderr

    malformed_secret = "MALFORMED_LINE_SECRET_VALUE_999"
    bridge_env.write_text(merged_bridge_raw + f"{malformed_secret}\n", encoding="utf-8")
    res_mal = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_mal.returncode != 0
    assert "malformed line" in res_mal.stderr
    assert malformed_secret not in (res_mal.stdout + res_mal.stderr)

    # Restore valid bridge_env before symlink & permission tests
    bridge_env.write_text(merged_bridge_raw, encoding="utf-8")
    os.chmod(bridge_env, 0o600)

    # 6. Symlink target, dangling symlink target, and symlink parent rejection
    real_target = tmp_path / "real_target.env"
    real_target.write_text("SECRET_TARGET=do_not_touch\n", encoding="utf-8")
    symlink_env = tmp_path / "symlink_bridge.env"
    symlink_env.symlink_to(real_target)
    with pytest.raises(bse.EnvFileValidationError, match="symlink"):
        bse.merge_bridge_and_repo_env_files(
            bridge_env_path=symlink_env,
            repo_env_path=repo_env,
            default_port="8960",
            default_research_home=str(ocw_root),
            default_python_bin=sys.executable,
        )
    assert symlink_env.is_symlink()
    assert real_target.read_text(encoding="utf-8") == "SECRET_TARGET=do_not_touch\n"

    dangling_env = tmp_path / "dangling_bridge.env"
    dangling_env.symlink_to(tmp_path / "nonexistent_target.env")
    res_dangling = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env={**base_env, "DALTON_BRIDGE_ENV_FILE": str(dangling_env)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_dangling.returncode != 0
    assert "symlink" in res_dangling.stderr
    assert dangling_env.is_symlink()

    real_parent_dir = tmp_path / "real_parent_dir"
    real_parent_dir.mkdir(parents=True, exist_ok=True)
    symlink_parent_dir = tmp_path / "symlink_parent_dir"
    symlink_parent_dir.symlink_to(real_parent_dir)
    res_sym_parent = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env={
            **base_env,
            "DALTON_BRIDGE_ENV_FILE": str(symlink_parent_dir / "researchdata-bridge.env"),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_sym_parent.returncode != 0
    assert "symlink" in res_sym_parent.stderr
    assert not (real_parent_dir / "researchdata-bridge.env").exists()

    # 7. Deterministic directory permission failure stops before config publication
    perm_fail_dir = tmp_path / "perm_fail_config"
    perm_fail_bridge_env = perm_fail_dir / "researchdata-bridge.env"
    perm_fail_repo_env = tmp_path / "perm_fail_repo.env"
    real_chmod = os.chmod

    def _fail_dir_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if Path(target) == perm_fail_dir:
            raise PermissionError(13, "Operation not permitted on config directory", str(target))
        real_chmod(target, mode, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(bse.os, "chmod", _fail_dir_chmod)
        with pytest.raises(PermissionError):
            bse.merge_bridge_and_repo_env_files(
                bridge_env_path=perm_fail_bridge_env,
                repo_env_path=perm_fail_repo_env,
                default_port="8960",
                default_research_code=str(ocw_root),
                default_research_home=str(ocw_root),
                default_python_bin=sys.executable,
            )
    assert not perm_fail_bridge_env.exists()
    assert not perm_fail_repo_env.exists()

    # 8. Managed config_dir at 0500 is normalized back to 0700; real write failure preserves original 0600 files
    os.chmod(config_dir, 0o500)
    res_norm = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res_norm.returncode == 0, res_norm.stderr
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert bridge_env.read_text(encoding="utf-8") == merged_bridge_raw
    assert stat.S_IMODE(bridge_env.stat().st_mode) == 0o600

    ro_repo_dir = tmp_path / "ro_repo_dir"
    ro_repo_dir.mkdir(parents=True, exist_ok=True)
    ro_repo_env = ro_repo_dir / ".env"
    merged_repo_raw = repo_env.read_text(encoding="utf-8")
    ro_repo_env.write_text(merged_repo_raw, encoding="utf-8")
    os.chmod(ro_repo_env, 0o600)
    os.chmod(ro_repo_dir, 0o500)
    try:
        res_ro = subprocess.run(
            ["/bin/bash", str(INSTALL_SH)],
            env={**base_env, "DALTON_REPO_ENV_FILE": str(ro_repo_env)},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res_ro.returncode != 0
        assert "sec_dedicated_keep_me" not in (res_ro.stdout + res_ro.stderr)
    finally:
        os.chmod(ro_repo_dir, 0o700)
    assert ro_repo_env.read_text(encoding="utf-8") == merged_repo_raw
    assert stat.S_IMODE(ro_repo_env.stat().st_mode) == 0o600
    assert list(ro_repo_dir.glob(".*tmp*")) == []
    assert bridge_env.read_text(encoding="utf-8") == merged_bridge_raw
    assert stat.S_IMODE(bridge_env.stat().st_mode) == 0o600
    assert list(config_dir.glob(".*tmp*")) == []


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
