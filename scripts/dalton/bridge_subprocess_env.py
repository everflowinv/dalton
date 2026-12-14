#!/usr/bin/env python3
"""Subprocess environment filtering and atomic host-service plist rendering.

Used by `dalton-research-host`, `host_task_daemon.py`, `seed_asr_client.py`,
`host_services_switch.sh`, and the `company-wiki` / `market-digest` skill `run.sh` launchers.

Pure Python 3 standard library only so host launchd and skill virtualenvs can invoke
this module without third-party dependencies.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import sys
import tempfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

DEFAULT_SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
DEFAULT_NO_PROXY_HOSTS: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "::1",
    "host.docker.internal",
)

# Host-only ASR/TOS, Feishu, OpenClaw gateway, broker, and web-search bridge credentials.
ASR_CREDENTIAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SEED_ASR_APP_ID",
        "SEED_ASR_ACCESS_KEY",
        "VOLC_TOS_AK",
        "VOLC_TOS_SK",
        "VOLC_TOS_BUCKET",
        "VOLC_TOS_REGION",
        "VOLC_TOS_ENDPOINT",
        "FEISHU_APP_ID",
        "FEISHU_APP_SECRET",
        "FEISHU_DEFAULT_GRANT_CHAT_ID",
        "DALTON_FEISHU_APP_ID",
        "DALTON_FEISHU_APP_SECRET",
        "DALTON_FEISHU_DEFAULT_GRANT_CHAT_ID",
        "OPENCLAW_FEISHU_APP_ID",
        "OPENCLAW_FEISHU_APP_SECRET",
        "LARK_APP_ID",
        "LARK_APP_SECRET",
        "OPENCLAW_GATEWAY_TOKEN",
        "DALTON_OPENCLAW_GATEWAY_TOKEN",
        "DALTON_WEB_SEARCH_BRIDGE_TOKEN",
        "DALTON_DISCORD_BOT_TOKEN",
    }
)

ASR_STORAGE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_ASR_STORAGE_REGION",
        "DALTON_ASR_STORAGE_ADDRESSING_STYLE",
        "DALTON_ASR_STORAGE_KEY_PREFIX",
    }
)

STRIPPED_CREDENTIAL_ENV_PREFIXES: tuple[str, ...] = (
    "SEED_ASR_",
    "VOLC_TOS_",
    "DALTON_ASR_STORAGE_",
    "FEISHU_",
    "LARK_",
    "OPENCLAW_FEISHU_",
    "DALTON_FEISHU_",
)

BRIDGE_TOKEN_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_BRIDGE_TOKEN",
        "DALTON_HOST_TASK_ADMIN_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_TRANSCRIPTION_TOKEN",
    }
)

SHELL_INJECTION_ENV_KEYS: frozenset[str] = frozenset(
    {
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        "BASHOPTS",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "CDPATH",
        "GLOBIGNORE",
    }
)

SHELL_INJECTION_ENV_PREFIXES: tuple[str, ...] = ("BASH_FUNC_",)

NONARCHIVE_STRIPPED_PROVIDER_AND_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DEEPSEEK_API_KEY",
        "XAI_API_KEY",
        "DASHSCOPE_API_KEY",
        "ZAI_API_KEY",
        "MOONSHOT_API_KEY",
        "MINIMAX_API_KEY",
        "KIMI_API_KEY",
        "OPENROUTER_API_KEY",
        "CEREBRAS_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "COHERE_API_KEY",
        "TOGETHER_API_KEY",
        "FIREWORKS_API_KEY",
        "PERPLEXITY_API_KEY",
        "DALTON_XAI_OAUTH_CLIENT_ID",
        "DALTON_XAI_GROK_CLIENT_VERSION",
        "TAVILY_API_KEY",
        "BRAVE_API_KEY",
        "EXA_API_KEY",
        "SERPER_API_KEY",
        "FMP_API_KEY",
        "FINNHUB_API_KEY",
        "POLYGON_API_KEY",
        "TIINGO_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "FIRECRAWL_API_KEY",
        "BYOK_ENCRYPTION_KEY",
        "DB_PASSWORD",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "SUPABASE_SECRET_KEY",
        "SUPABASE_SERVICE_ROLE_KEY",
        "DALTON_REEXTRACT_DSN",
        "DATABASE_URL",
        "INTERNAL_SERVICE_TOKEN",
        "INTERNAL_SERVICE_ROLLOVER_TOKEN",
        "DAYTONA_API_KEY",
        "E2B_API_KEY",
    }
)

CARD_SEND_EXPLICIT_FEISHU_KEYS: tuple[str, ...] = (
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_DEFAULT_GRANT_CHAT_ID",
)

# Explicit non-secret runtime environment keys passed through to research_runtime subprocesses.
RESEARCH_RUNTIME_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_RESEARCH_CODE",
        "DALTON_RESEARCH_HOME",
        "DALTON_EMBED_PYTHON",
        "DALTON_HOST_PLATFORM",
        "EDGAR_IDENTITY",
        "DALTON_BRIDGE_ENV_FILE",
        "DALTON_GUIDEPOINT_MCP_URL",
        "DALTON_BRIDGE_INTERNAL_CALL",
        "DALTON_REQUEST_DEADLINE_EPOCH_MS",
        "DALTON_ENABLED_LIBRARY_SOURCES",
    }
)

# Internal bridge/probe markers that MUST be stripped from runner=host data task subprocesses.
HOST_TASK_STRIPPED_INTERNAL_ENV_KEYS: tuple[str, ...] = (
    "DALTON_BRIDGE_INTERNAL_CALL",
    "DALTON_REQUEST_DEADLINE_EPOCH_MS",
    "DALTON_OPS_CONTROLLED_PROBE",
)

# Per-route secret keys explicitly allowed for research_runtime skills that require them
# (instead of sourcing ~/.zshrc or ~/.bash_profile inside run.sh).
RESEARCH_EXPLICIT_SECRET_ALLOWLIST: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "FIRECRAWL_API_KEY",
    }
)

ARCHIVE_BASE_REQUIRED_KEYS: tuple[str, ...] = ("PATH", "HOME", "LANG", "TZ")

ARCHIVE_WORKSPACE_RUNTIME_KEYS: frozenset[str] = frozenset(
    {
        "SANDBOX_PROVIDER",
        "DOCKER_SANDBOX_IMAGE",
        "DOCKER_SANDBOX_DEV_MODE",
        "DOCKER_SANDBOX_HOST_DIR",
        "DOCKER_SANDBOX_VOLUMES",
        "DAYTONA_API_KEY",
        "DAYTONA_SERVER_URL",
        "E2B_API_KEY",
        "LANGALPHA_CONFIG_FILE",
        "PTC_CONFIG_FILE",
        "DALTON_DOTENV_PATH",
        "DALTON_REPO_ENV_FILE",
    }
)

ARCHIVE_BASE_OPTIONAL_PROCESS_KEYS: frozenset[str] = frozenset(
    {
        "TMPDIR",
        "TEMP",
        "TMP",
        "LC_ALL",
        "LC_CTYPE",
        "USER",
        "LOGNAME",
        "SYSTEMROOT",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "DALTON_ARCHIVE_MEM_TRACE",
        "DALTON_ARCHIVE_PID_FILE",
        "DALTON_ARCHIVE_STATE_FILE",
        *ARCHIVE_WORKSPACE_RUNTIME_KEYS,
    }
)

ARCHIVE_DB_REQUIRED_KEYS: tuple[str, ...] = (
    "DB_HOST",
    "DB_PORT",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
)
ARCHIVE_DB_OPTIONAL_KEYS: tuple[str, ...] = ("DB_SSLMODE",)

ARCHIVE_OWNER_REQUIRED_KEYS: tuple[str, ...] = (
    "AUTH_USER_ID",
    "DALTON_ENABLED",
)
ARCHIVE_OWNER_OPTIONAL_MODE_KEYS: tuple[str, ...] = (
    "HOST_MODE",
    "DALTON_AUTH_MODE",
    "APP_ENV",
    "DALTON_PROFILE",
    "DALTON_HOST_PLATFORM",
)

DIRECT_EMBEDDING_CONFIG_KEYS: tuple[str, ...] = (
    "DALTON_EMBEDDING_PROVIDER",
    "DALTON_EMBEDDING_MODEL",
    "DALTON_EMBEDDING_API_MODEL",
    "DALTON_EMBEDDING_DIMENSIONS",
    "DALTON_EMBEDDING_BASE_URL",
    "DALTON_EMBEDDING_TASK_TYPE_DOC",
    "DALTON_EMBEDDING_TASK_TYPE_QUERY",
)

DIRECT_EMBEDDING_CREDENTIAL_KEYS: tuple[str, ...] = (
    "DALTON_EMBEDDING_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
)

XAI_OAUTH_ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_XAI_OAUTH_CLIENT_ID",
        "DALTON_XAI_GROK_CLIENT_VERSION",
    }
)
XAI_OAUTH_REQUIRED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_XAI_OAUTH_CLIENT_ID",
    }
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class EnvFileValidationError(ValueError):
    """Raised when an env file contains duplicate keys, syntax errors, or invalid values."""

    def __init__(
        self,
        *,
        path: Path,
        reason: str,
        key: str | None = None,
        lineno: int | None = None,
    ) -> None:
        self.path = path
        self.key = key
        self.lineno = lineno
        self.reason = reason
        loc = f"{path}"
        if lineno is not None:
            loc = f"{loc}:{lineno}"
        if key:
            msg = f"{loc}: key {key}: {reason}"
        else:
            msg = f"{loc}: {reason}"
        super().__init__(msg)


def _is_shell_injection_key(key: str) -> bool:
    upper = key.upper()
    return (
        key in SHELL_INJECTION_ENV_KEYS
        or upper in SHELL_INJECTION_ENV_KEYS
        or any(upper.startswith(prefix) for prefix in SHELL_INJECTION_ENV_PREFIXES)
    )


def _is_stripped_credential_key(key: str) -> bool:
    upper = key.upper()
    return (
        key in ASR_CREDENTIAL_ENV_KEYS
        or key in ASR_STORAGE_ENV_KEYS
        or upper in ASR_CREDENTIAL_ENV_KEYS
        or upper in ASR_STORAGE_ENV_KEYS
        or any(upper.startswith(prefix) for prefix in STRIPPED_CREDENTIAL_ENV_PREFIXES)
    )


def has_asr_credentials_in_env(env: Mapping[str, str] | None = None) -> bool:
    """Return True if `env` contains any stripped ASR, TOS, Feishu, gateway, or broker key."""
    src = env if env is not None else os.environ
    return any(_is_stripped_credential_key(k) for k in src)


def strip_asr_credentials_from_env(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a copy of `env` with ASR/TOS, Feishu, OpenClaw gateway, broker, and shell injection keys removed."""
    src = env if env is not None else os.environ
    return {
        k: str(v)
        for k, v in src.items()
        if not _is_stripped_credential_key(k) and not _is_shell_injection_key(k)
    }


def _nonarchive_stripped_provider_keys(repo_root: Path | None = None) -> frozenset[str]:
    _, _, catalog_provider_keys = _load_catalog_maps(repo_root)
    return frozenset(NONARCHIVE_STRIPPED_PROVIDER_AND_SECRET_KEYS | catalog_provider_keys)


def build_nonarchive_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_env: Mapping[str, str] | None = None,
    drop_keys: Iterable[str] = (),
    allow_keys: Iterable[str] = (),
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Build filtered environment for the 8 non-archive Bridge subprocess entrypoints and skills.

    Strips all ASR/TOS, Feishu (`FEISHU_*`, `LARK_*`, `OPENCLAW_FEISHU_*`, `DALTON_FEISHU_*`),
    gateway/broker tokens, shell startup injection variables (`BASH_ENV`, `ENV`, `ZDOTDIR`,
    `PROMPT_COMMAND`, `PYTHONSTARTUP`, etc.), `DALTON_BRIDGE_TOKEN`, and all unrelated
    LLM/search/market/DB/encryption secrets unless explicitly listed in `allow_keys`.
    """
    merged: dict[str, str] = {}
    src = base_env if base_env is not None else os.environ
    for k, v in src.items():
        if v is not None:
            merged[str(k)] = str(v)
    if extra_env:
        for k, v in extra_env.items():
            if v is not None:
                merged[str(k)] = str(v)

    cleaned = strip_asr_credentials_from_env(merged)
    for token_key in BRIDGE_TOKEN_ENV_KEYS:
        cleaned.pop(token_key, None)

    explicitly_allowed = {str(k).strip() for k in allow_keys if str(k).strip()}
    for secret_key in _nonarchive_stripped_provider_keys(repo_root):
        if secret_key not in explicitly_allowed:
            cleaned.pop(secret_key, None)

    for key in drop_keys:
        cleaned.pop(str(key), None)
    if not cleaned.get("PATH", "").strip():
        cleaned["PATH"] = DEFAULT_SYSTEM_PATH
    return cleaned


# DALTON-HOOK(host-job-secrets): controlled Vault secret + plain env injection for runner=host
def build_host_task_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    allowed_secrets: Mapping[str, str] | None = None,
    plain_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Build subprocess env for `runner: host` tasks with Vault-supplied secrets.

    Always starts from `build_nonarchive_subprocess_env` so no credentials leak from
    the bridge process's own environment, then injects manifest-validated `plain_env`
    and `allowed_secrets` (never shell-injection or bridge-token keys).
    """
    cleaned = build_nonarchive_subprocess_env(
        base_env,
        extra_env=extra_env,
        drop_keys=HOST_TASK_STRIPPED_INTERNAL_ENV_KEYS,
        repo_root=repo_root,
    )
    stripped_provider_keys = _nonarchive_stripped_provider_keys(repo_root)
    if plain_env:
        for raw_key, raw_val in plain_env.items():
            key = str(raw_key or "").strip()
            if (
                not key
                or raw_val is None
                or key in BRIDGE_TOKEN_ENV_KEYS
                or key in HOST_TASK_STRIPPED_INTERNAL_ENV_KEYS
                or _is_shell_injection_key(key)
                or _is_stripped_credential_key(key)
                or key in stripped_provider_keys
            ):
                continue
            cleaned[key] = str(raw_val)
    if allowed_secrets:
        for raw_key, raw_val in allowed_secrets.items():
            key = str(raw_key or "").strip()
            if (
                not key
                or raw_val is None
                or key in BRIDGE_TOKEN_ENV_KEYS
                or key in HOST_TASK_STRIPPED_INTERNAL_ENV_KEYS
                or _is_shell_injection_key(key)
            ):
                continue
            cleaned[key] = str(raw_val)
    for stripped_k in HOST_TASK_STRIPPED_INTERNAL_ENV_KEYS:
        cleaned.pop(stripped_k, None)
    return cleaned


def build_research_runtime_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    runtime_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    allow_secret_keys: Iterable[str] = (),
    drop_keys: Iterable[str] = (),
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Build filtered env for `research_runtime` children using explicit runtime/secret allowlists."""
    allowed_secrets = tuple(
        sorted(
            {
                str(k).strip()
                for k in allow_secret_keys
                if str(k).strip() in RESEARCH_EXPLICIT_SECRET_ALLOWLIST
            }
        )
    )
    merged_extra: dict[str, str] = {}
    if extra_env:
        for raw_k, raw_v in extra_env.items():
            key = str(raw_k or "").strip()
            if key and raw_v is not None:
                merged_extra[key] = str(raw_v)
    if runtime_env:
        for raw_k, raw_v in runtime_env.items():
            key = str(raw_k or "").strip()
            if raw_v is None or not key:
                continue
            if key in RESEARCH_RUNTIME_ENV_KEYS or key in allowed_secrets:
                merged_extra[key] = str(raw_v)
    return build_nonarchive_subprocess_env(
        base_env,
        extra_env=merged_extra,
        drop_keys=drop_keys,
        allow_keys=allowed_secrets,
        repo_root=repo_root,
    )


def parse_env_file_dict(path: Path) -> dict[str, str]:
    """Parse `KEY=VALUE` lines using the same unquoting rule as `researchdata_bridge.py`."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'").strip('"')
            if k:
                out[k] = v
    except OSError:
        return out
    return out


def _repo_root_default() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_catalog_maps(
    repo_root: Path | None = None,
) -> tuple[dict[str, str], dict[str, dict[str, Any]], set[str]]:
    """Return `(model_to_provider, provider_info, all_known_provider_env_keys)`."""
    root = repo_root or _repo_root_default()
    if not (root / "src" / "llms" / "manifest" / "providers.json").is_file():
        default_root = _repo_root_default()
        if (default_root / "src" / "llms" / "manifest" / "providers.json").is_file():
            root = default_root
    model_to_provider: dict[str, str] = {}
    provider_info: dict[str, dict[str, Any]] = {}
    all_provider_env_keys: set[str] = set(XAI_OAUTH_ALLOWED_ENV_KEYS)

    def _ingest_provider_config(cfg_map: Mapping[str, Any]) -> None:
        for p_name, p_cfg in cfg_map.items():
            if not isinstance(p_cfg, dict):
                continue
            p_env = p_cfg.get("env_key")
            p_access = p_cfg.get("access_type")
            valid_p_env = (
                str(p_env).strip()
                if isinstance(p_env, str)
                and _ENV_KEY_RE.fullmatch(p_env.strip())
                and p_env.strip() == p_env.strip().upper()
                else None
            )
            if valid_p_env:
                all_provider_env_keys.add(valid_p_env)
            provider_info[str(p_name)] = {
                "env_key": valid_p_env,
                "access_type": p_access,
            }
            variants = p_cfg.get("variants")
            if isinstance(variants, dict):
                for v_name, v_cfg in variants.items():
                    if not isinstance(v_cfg, dict):
                        continue
                    if "env_key" in v_cfg:
                        raw_ve = v_cfg.get("env_key")
                        v_env = (
                            str(raw_ve).strip()
                            if isinstance(raw_ve, str)
                            and _ENV_KEY_RE.fullmatch(raw_ve.strip())
                            and raw_ve.strip() == raw_ve.strip().upper()
                            else None
                        )
                    else:
                        v_env = valid_p_env
                    if v_env:
                        all_provider_env_keys.add(v_env)
                    provider_info[str(v_name)] = {
                        "env_key": v_env,
                        "access_type": v_cfg.get("access_type", p_access),
                    }

    providers_doc = _read_json_dict(root / "src" / "llms" / "manifest" / "providers.json")
    if isinstance(providers_doc.get("provider_config"), dict):
        _ingest_provider_config(providers_doc["provider_config"])
    if isinstance(providers_doc.get("models"), dict):
        for p_name, items in providers_doc["models"].items():
            if not isinstance(items, list):
                continue
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                mid = str(entry.get("id") or "").strip()
                if mid:
                    model_to_provider.setdefault(mid, str(p_name))
                for alias in entry.get("alias") or []:
                    if isinstance(alias, str) and alias.strip():
                        model_to_provider.setdefault(alias.strip(), str(p_name))

    models_doc = _read_json_dict(root / "src" / "llms" / "manifest" / "models.json")
    for m_key, m_cfg in models_doc.items():
        if isinstance(m_cfg, dict) and isinstance(m_cfg.get("provider"), str):
            model_to_provider[str(m_key)] = m_cfg["provider"].strip()

    for overlay_rel in (
        Path("src/dalton/llm/native_overlay.json"),
    ):
        ov = _read_json_dict(root / overlay_rel)
        ov_providers = ov.get("providers")
        if isinstance(ov_providers, dict) and isinstance(ov_providers.get("provider_config"), dict):
            _ingest_provider_config(ov_providers["provider_config"])
        ov_models = ov.get("models")
        if isinstance(ov_models, dict):
            for m_key, m_cfg in ov_models.items():
                if isinstance(m_cfg, dict) and isinstance(m_cfg.get("provider"), str):
                    model_to_provider[str(m_key)] = m_cfg["provider"].strip()

    return model_to_provider, provider_info, all_provider_env_keys


def _infer_provider_from_model_name(model: str) -> str | None:
    m = model.strip()
    if not m:
        return None
    lower = m.lower()
    if lower == "grok-oauth" or (lower.startswith("grok-") and lower.endswith("-oauth")):
        return "xai-oauth"
    if lower.endswith("-oauth"):
        if lower.startswith("muse-"):
            return "muse-oauth"
        if lower.startswith("gemini-") or lower.startswith("gpt-oss-"):
            return "antigravity-oauth"
        if lower.startswith("claude-") and any(
            lower.endswith(sfx) for sfx in ("-low-oauth", "-medium-oauth", "-high-oauth")
        ):
            return "antigravity-oauth"
        if lower.startswith("claude-"):
            return "claude-oauth"
        if lower.startswith("gpt-"):
            return "codex-oauth"
        return "oauth"
    if lower.startswith("deepseek-"):
        return "deepseek"
    if lower.startswith("gemini-"):
        return "gemini"
    if lower.startswith("grok-"):
        return "xai"
    if lower.startswith("claude-"):
        return "anthropic"
    if lower.startswith("gpt-"):
        return "openai"
    if lower.startswith("glm-") and lower.endswith("-plan"):
        return "z-ai-cn-coding"
    if lower.startswith("glm-") and lower.endswith("-cn"):
        return "z-ai-cn"
    if lower.startswith("glm-"):
        return "z-ai"
    if lower.startswith("qwen") and lower.endswith("-intl"):
        return "dashscope-intl"
    if lower.startswith("qwen"):
        return "dashscope"
    if lower.startswith("kimi-") and lower.endswith("-coding"):
        return "moonshot-coding"
    if lower.startswith("kimi-"):
        return "moonshot"
    if lower.startswith("minimax-"):
        return "minimax"
    return None


def resolve_provider_env_keys_for_models(
    models: Iterable[str | None],
    *,
    repo_root: Path | None = None,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Resolve `(allowed_provider_keys, conditionally_required_keys, all_known_provider_keys)` for `models`."""
    model_to_provider, provider_info, all_provider_keys = _load_catalog_maps(repo_root)
    allowed: set[str] = set()
    required: set[str] = set()

    for raw_model in models:
        m = str(raw_model or "").strip()
        if not m:
            continue
        provider = model_to_provider.get(m) or _infer_provider_from_model_name(m)
        if not provider:
            continue
        if provider == "xai-oauth":
            allowed.update(XAI_OAUTH_ALLOWED_ENV_KEYS)
            required.update(XAI_OAUTH_REQUIRED_ENV_KEYS)
            continue
        if provider.endswith("-oauth") or provider == "oauth":
            continue
        p_meta = provider_info.get(provider) or {}
        env_key = p_meta.get("env_key")
        if (
            isinstance(env_key, str)
            and env_key
            and not _is_stripped_credential_key(env_key)
            and env_key not in BRIDGE_TOKEN_ENV_KEYS
        ):
            allowed.add(env_key)

    return frozenset(allowed), frozenset(required), frozenset(all_provider_keys)


def _merge_no_proxy(existing: str | None) -> str:
    items: list[str] = []
    if existing:
        for part in str(existing).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    for req in DEFAULT_NO_PROXY_HOSTS:
        if req not in items:
            items.append(req)
    return ",".join(items)


def scrub_post_dotenv_import_env(
    target_env: MutableMapping[str, str],
    pre_import_env: Mapping[str, str] | None = None,
    *,
    extra_preserve_keys: Iterable[str] = (),
    repo_root: Path | None = None,
) -> None:
    """Re-filter `target_env` after late config/dotenv loads (`load_from_files` / `load_dotenv_async`).

    Removes all stripped Feishu/gateway/ASR credentials and shell injection vars,
    drops any non-allowlisted keys newly injected from `.env`, and preserves the caller's
    pre-load environment plus selected workspace keys.
    """
    _ = repo_root
    pre_env = pre_import_env if pre_import_env is not None else {}

    allowed_keys = frozenset(
        set(ARCHIVE_BASE_REQUIRED_KEYS)
        | set(ARCHIVE_BASE_OPTIONAL_PROCESS_KEYS)
        | set(ARCHIVE_DB_REQUIRED_KEYS)
        | set(ARCHIVE_DB_OPTIONAL_KEYS)
        | set(ARCHIVE_OWNER_REQUIRED_KEYS)
        | set(ARCHIVE_OWNER_OPTIONAL_MODE_KEYS)
        | set(ARCHIVE_WORKSPACE_RUNTIME_KEYS)
        | set(DIRECT_EMBEDDING_CONFIG_KEYS)
        | set(DIRECT_EMBEDDING_CREDENTIAL_KEYS)
        | {"no_proxy", "DALTON_OCW_AGENTS_ROOT"}
    )

    if extra_preserve_keys:
        allowed_keys = frozenset(set(allowed_keys) | {str(k) for k in extra_preserve_keys if k})

    for key in list(target_env.keys()):
        if (
            _is_stripped_credential_key(key)
            or _is_shell_injection_key(key)
            or key == "DALTON_BRIDGE_TOKEN"
        ):
            target_env.pop(key, None)
            continue
        if key not in pre_env and key not in allowed_keys:
            target_env.pop(key, None)

    for key, pre_raw in pre_env.items():
        if (
            _is_stripped_credential_key(key)
            or _is_shell_injection_key(key)
            or key == "DALTON_BRIDGE_TOKEN"
        ):
            continue
        pre_val = str(pre_raw or "").strip()
        if pre_val:
            target_env[key] = pre_val

    if "no_proxy" in pre_env or "no_proxy" in target_env:
        target_env["no_proxy"] = _merge_no_proxy(
            pre_env.get("no_proxy") or target_env.get("no_proxy")
        )


def inspect_env_key_presence(
    keys: Iterable[str],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, bool]:
    """Return boolean key-presence map ONLY (never exposing any environment value)."""
    src = env if env is not None else os.environ
    return {str(k): (str(k) in src and bool(str(src.get(str(k)) or ""))) for k in keys}


# ---------------------------------------------------------------------------
# Strict `.env` parsing & secure atomic installer merge (`install_bridge.sh`)
# ---------------------------------------------------------------------------


_MACOS_SYSTEM_ROOT_SYMLINKS: frozenset[str] = frozenset({"/var", "/tmp", "/etc"})


def _validate_safe_parent_chain(target_path: Path, *, report_path: Path) -> None:
    """Reject any symlinked or non-directory ancestor in `target_path` (excluding OS root links)."""
    abs_parent = Path(os.path.abspath(str(target_path)))
    for candidate in (abs_parent, *abs_parent.parents):
        cand_str = str(candidate)
        if cand_str in _MACOS_SYSTEM_ROOT_SYMLINKS:
            continue
        if candidate.is_symlink():
            raise EnvFileValidationError(
                path=report_path,
                reason=f"unsafe symlink parent directory ({candidate})",
            )
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            raise EnvFileValidationError(
                path=report_path,
                reason=f"parent path is not a directory ({candidate})",
            )


def validate_safe_directory_target(dir_path: Path) -> None:
    """Validate that `dir_path` and its ancestors are safe real directories (never symlinks)."""
    _validate_safe_parent_chain(dir_path, report_path=dir_path)


def validate_safe_regular_file_target(
    path: Path,
    *,
    allow_missing: bool = True,
) -> None:
    """Validate that `path` has safe real parent directories and is a regular file (never a symlink)."""
    _validate_safe_parent_chain(path.parent, report_path=path)
    if path.is_symlink():
        raise EnvFileValidationError(
            path=path,
            reason="target path must not be a symlink",
        )
    try:
        st = path.lstat()
    except FileNotFoundError as exc:
        if not allow_missing:
            raise EnvFileValidationError(
                path=path,
                reason="required file does not exist",
            ) from exc
        return
    if stat.S_ISDIR(st.st_mode):
        raise EnvFileValidationError(path=path, reason="target path is a directory")
    if not stat.S_ISREG(st.st_mode):
        raise EnvFileValidationError(path=path, reason="target path is not a regular file")


def _fsync_directory(dir_path: Path, *, strict: bool = False) -> None:
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        if strict:
            raise
        return
    try:
        os.fsync(fd)
    except OSError:
        if strict:
            raise
    finally:
        os.close(fd)


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int = 0o600,
    parent_mode: int | None = None,
) -> None:
    """Atomically write `content` to `path` with exact `mode` permissions via temp file + `os.replace`."""
    validate_safe_regular_file_target(path, allow_missing=True)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    validate_safe_directory_target(path.parent)
    if parent_mode is not None:
        os.chmod(path.parent, parent_mode)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    closed = False
    try:
        os.fchmod(fd, mode)
        payload = content.encode("utf-8")
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.chmod(tmp_path, mode)
        validate_safe_regular_file_target(path, allow_missing=True)
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def parse_env_file_strict(
    path: Path,
) -> tuple[list[tuple[str, str | None, str]], dict[str, str]]:
    """Strictly parse an env file, rejecting symlinks, malformed `KEY=VALUE` lines, and duplicate keys.

    Returns `(entries, unquoted_values)` where each entry is `(kind, key_or_none, raw_line)`
    and `unquoted_values` applies `v.strip().strip("'").strip('"')` matching `_read_env_file_dict`.
    Never includes raw values in raised error messages.
    """
    validate_safe_regular_file_target(path, allow_missing=True)
    if not path.exists():
        return [], {}

    raw_text = path.read_text(encoding="utf-8")
    entries: list[tuple[str, str | None, str]] = []
    values: dict[str, str] = {}
    seen_lines: dict[str, int] = {}

    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            entries.append(("verbatim", None, raw_line))
            continue
        if "=" not in stripped:
            raise EnvFileValidationError(
                path=path,
                lineno=lineno,
                reason="malformed line (expected KEY=VALUE)",
            )
        raw_key, raw_val = stripped.split("=", 1)
        key = raw_key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            raise EnvFileValidationError(
                path=path,
                lineno=lineno,
                reason="invalid environment variable name syntax",
            )
        if key in seen_lines:
            raise EnvFileValidationError(
                path=path,
                key=key,
                lineno=lineno,
                reason=f"duplicate key (first defined at line {seen_lines[key]})",
            )
        seen_lines[key] = lineno
        unquoted = raw_val.strip().strip("'").strip('"').strip()
        values[key] = unquoted
        entries.append(("kv", key, raw_line))

    return entries, values


_PLIST_PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")
_DEFAULT_OWNERSHIP_REL_PATH = Path(
    "var/dalton/cutover-snapshots/research-host/handoff-journal.json"
)


def _validate_rendered_plist(rendered: str, *, template_path: Path) -> None:
    leftover = sorted(set(_PLIST_PLACEHOLDER_RE.findall(rendered)))
    if leftover:
        raise EnvFileValidationError(
            path=template_path,
            reason=f"unreplaced template placeholder(s): {', '.join(leftover)}",
        )
    try:
        plistlib.loads(rendered.encode("utf-8"))
    except Exception as exc:
        raise EnvFileValidationError(
            path=template_path,
            reason=f"rendered plist failed plistlib validation: {exc}",
        ) from exc


def _resolve_repo_venv_python(repo_root: Path) -> Path:
    """Return `<repo>/.venv/bin/python` without dereferencing the venv symlink."""
    venv_py = repo_root.expanduser().resolve() / ".venv" / "bin" / "python"
    if not (venv_py.is_file() and os.access(venv_py, os.X_OK)):
        raise EnvFileValidationError(
            path=venv_py,
            reason="repository virtualenv Python not found or not executable (run `uv sync --frozen` first)",
        )
    return venv_py


def _resolve_abs_without_symlink_deref(path: Path) -> Path:
    return Path(os.path.abspath(str(path.expanduser())))


_SHELL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHELL_ASSIGN_LINE_RE = re.compile(r"^(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_SHELL_UNQUOTED_META_CHARS: frozenset[str] = frozenset({";", "|", "&", "<", ">", "(", ")", "`"})
_KNOWN_PROXY_OPTIONAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_RESEARCH_HOME",
        "DALTON_OCW_ROOT",
        "GUIDEPOINT_ENV_FILE",
        "GUIDEPOINT_PYTHON",
        "GUIDEPOINT_PROXY_PORT",
        "GUIDEPOINT_TOKENS_FILE",
        "DALTON_GUIDEPOINT_TOKENS_FILE",
        "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
        "DALTON_HOST_OWNERSHIP_FILE",
        "GUIDEPOINT_PROXY_ADMIN_TOKEN",
        "GUIDEPOINT_UPSTREAM_URL",
        "GUIDEPOINT_TOKEN_URL",
    }
)


def _expand_shell_dollar(
    raw: str,
    idx: int,
    env: Mapping[str, str],
    *,
    path: Path,
    lineno: int,
    key: str,
) -> tuple[str, int]:
    """Expand `$VAR`, `${VAR}`, `${VAR:-default}`, or `${VAR-default}` at `raw[idx] == '$'`.

    Rejects command substitution `$(...)`, arithmetic `$((...))`, unsupported parameter
    operators, special shell parameters, and any undefined/indeterminate variable reference
    so unparseable or runtime-dependent shell syntax fails closed.
    """
    n = len(raw)
    if idx + 1 >= n:
        return "$", idx + 1
    nxt = raw[idx + 1]
    if nxt == "(":
        raise EnvFileValidationError(
            path=path,
            key=key,
            reason=f"line {lineno}: command/arithmetic substitution '$(' is not reliably parseable",
        )
    if nxt == "{":
        # Find matching '}' respecting nested single/double quotes and nested ${...}
        depth = 1
        pos = idx + 2
        in_sq = False
        in_dq = False
        while pos < n and depth > 0:
            ch = raw[pos]
            if in_sq:
                if ch == "'":
                    in_sq = False
                pos += 1
                continue
            if in_dq:
                if ch == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if ch == '"':
                    in_dq = False
                pos += 1
                continue
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == "'":
                in_sq = True
                pos += 1
                continue
            if ch == '"':
                in_dq = True
                pos += 1
                continue
            if ch == "$" and pos + 1 < n and raw[pos + 1] == "{":
                depth += 1
                pos += 2
                continue
            if ch == "}":
                depth -= 1
                if depth == 0:
                    break
                pos += 1
                continue
            pos += 1
        if depth != 0:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: unclosed '${{...}}' parameter expansion",
            )
        inner = raw[idx + 2 : pos]
        if not inner:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: empty '${{}}' parameter expansion",
            )
        if _SHELL_IDENT_RE.fullmatch(inner):
            if inner not in env:
                raise EnvFileValidationError(
                    path=path,
                    key=key,
                    reason=(
                        f"line {lineno}: cannot deterministically resolve undefined/runtime "
                        f"variable '${{{inner}}}' in sourced env file"
                    ),
                )
            return str(env[inner]), pos + 1
        m_def = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(:-|-)([\s\S]*)$", inner)
        if not m_def:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: unsupported parameter expansion syntax in '${{...}}'",
            )
        var_name, op, default_expr = m_def.group(1), m_def.group(2), m_def.group(3)
        if op == ":-":
            if var_name in env and env[var_name] != "":
                return str(env[var_name]), pos + 1
        else:
            if var_name in env:
                return str(env[var_name]), pos + 1
        if var_name not in env and var_name not in _KNOWN_PROXY_OPTIONAL_ENV_KEYS:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=(
                    f"line {lineno}: cannot deterministically resolve unknown variable "
                    f"'${{{var_name}{op}...}}' in sourced env file"
                ),
            )
        expanded_default = _parse_shell_rhs_value(
            default_expr,
            env,
            path=path,
            lineno=lineno,
            key=key,
            allow_inline_comment=False,
        )
        return expanded_default, pos + 1

    if nxt.isalpha() or nxt == "_":
        end = idx + 2
        while end < n and (raw[end].isalnum() or raw[end] == "_"):
            end += 1
        var_name = raw[idx + 1 : end]
        if var_name not in env:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=(
                    f"line {lineno}: cannot deterministically resolve undefined/runtime "
                    f"variable '${var_name}' in sourced env file"
                ),
            )
        return str(env[var_name]), end

    if nxt in ("'", '"', " ", "\t"):
        return "$", idx + 1

    raise EnvFileValidationError(
        path=path,
        key=key,
        reason=f"line {lineno}: unsupported shell parameter expansion '${nxt}'",
    )


def _parse_shell_rhs_value(
    rhs: str,
    env: Mapping[str, str],
    *,
    path: Path,
    lineno: int,
    key: str,
    allow_inline_comment: bool = True,
) -> str:
    """Parse a single bash `source` assignment RHS with quotes, `$VAR`/`${VAR}`, and inline `#` comments."""
    out: list[str] = []
    n = len(rhs)
    i = 0

    # Leading unquoted tilde expansion (`~` or `~/...`)
    if rhs == "~" or rhs.startswith("~/"):
        home_val = str(env.get("HOME") or "")
        if not home_val:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: cannot expand '~' without HOME",
            )
        out.append(home_val)
        i = 1
    elif rhs.startswith("~"):
        raise EnvFileValidationError(
            path=path,
            key=key,
            reason=f"line {lineno}: unsupported user-specific tilde expansion",
        )

    while i < n:
        ch = rhs[i]
        if ch == "'":
            end = rhs.find("'", i + 1)
            if end < 0:
                raise EnvFileValidationError(
                    path=path,
                    key=key,
                    reason=f"line {lineno}: unclosed single quote",
                )
            out.append(rhs[i + 1 : end])
            i = end + 1
            continue

        if ch == '"':
            i += 1
            closed = False
            while i < n:
                c = rhs[i]
                if c == '"':
                    closed = True
                    i += 1
                    break
                if c == "\\":
                    if i + 1 >= n:
                        raise EnvFileValidationError(
                            path=path,
                            key=key,
                            reason=f"line {lineno}: trailing backslash inside double quote",
                        )
                    nxt = rhs[i + 1]
                    if nxt in ('"', "\\", "$", "`"):
                        out.append(nxt)
                    else:
                        out.append("\\" + nxt)
                    i += 2
                    continue
                if c == "`":
                    raise EnvFileValidationError(
                        path=path,
                        key=key,
                        reason=f"line {lineno}: backtick command substitution is not reliably parseable",
                    )
                if c == "$":
                    val, i = _expand_shell_dollar(rhs, i, env, path=path, lineno=lineno, key=key)
                    out.append(val)
                    continue
                out.append(c)
                i += 1
            if not closed:
                raise EnvFileValidationError(
                    path=path,
                    key=key,
                    reason=f"line {lineno}: unclosed double quote",
                )
            continue

        if ch in (" ", "\t"):
            rest = rhs[i:].lstrip(" \t")
            if not rest:
                break
            if allow_inline_comment and rest.startswith("#"):
                break
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: unquoted whitespace / trailing tokens in sourced shell assignment",
            )

        if ch == "\\":
            if i + 1 >= n:
                raise EnvFileValidationError(
                    path=path,
                    key=key,
                    reason=f"line {lineno}: multiline line continuation is not reliably parseable",
                )
            out.append(rhs[i + 1])
            i += 2
            continue

        if ch in _SHELL_UNQUOTED_META_CHARS:
            raise EnvFileValidationError(
                path=path,
                key=key,
                reason=f"line {lineno}: unsupported shell metacharacter '{ch}' in sourced env file",
            )

        if ch == "$":
            val, i = _expand_shell_dollar(rhs, i, env, path=path, lineno=lineno, key=key)
            out.append(val)
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def parse_sourced_shell_env_strict(
    path: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Strictly parse a bash-sourced env file (e.g. `guidepoint_mcp.env`) in real `source` order.

    Supports `KEY=VALUE` / `export KEY=VALUE`, single/double quotes, `$VAR` / `${VAR}` /
    `${VAR:-default}` / `${VAR-default}` expansion using inherited + previously assigned
    variables, `~/` expansion, and inline `#` comments preceded by unquoted whitespace.
    Rejects any shell construct that cannot be reliably evaluated statically (command
    substitution, conditionals, `source`, multiline continuations, unclosed quotes, etc.).
    """
    validate_safe_regular_file_target(path, allow_missing=False)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EnvFileValidationError(
            path=path,
            reason=f"failed reading sourced shell env file ({type(exc).__name__})",
        ) from exc

    env: dict[str, str] = {str(k): str(v) for k, v in (base_env or {}).items()}
    assigned: dict[str, str] = {}

    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        m = _SHELL_ASSIGN_LINE_RE.match(stripped)
        if not m:
            raise EnvFileValidationError(
                path=path,
                reason=f"line {lineno}: unsupported non-assignment shell syntax in sourced env file",
            )
        key, rhs = m.group(1), m.group(2)
        val = _parse_shell_rhs_value(
            rhs,
            env,
            path=path,
            lineno=lineno,
            key=key,
            allow_inline_comment=True,
        )
        env[key] = val
        assigned[key] = val

    return assigned


def _read_plist_launch_spec_strict(plist_path: Path) -> tuple[dict[str, str], list[str]]:
    """Strictly read `EnvironmentVariables` and `ProgramArguments` from a launchd plist."""
    validate_safe_regular_file_target(plist_path, allow_missing=False)
    try:
        parsed = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:
        raise EnvFileValidationError(
            path=plist_path,
            reason=f"failed parsing plist ({type(exc).__name__})",
        ) from exc
    if not isinstance(parsed, Mapping):
        raise EnvFileValidationError(path=plist_path, reason="plist root is not a dict")
    env_map = parsed.get("EnvironmentVariables")
    if env_map is None:
        env_vars: dict[str, str] = {}
    elif not isinstance(env_map, Mapping):
        raise EnvFileValidationError(
            path=plist_path,
            key="EnvironmentVariables",
            reason="EnvironmentVariables is not a dict",
        )
    else:
        env_vars = {str(k): str(v) for k, v in env_map.items() if isinstance(k, str) and v is not None}

    raw_args = parsed.get("ProgramArguments")
    if raw_args is None:
        prog_args: list[str] = []
    elif not isinstance(raw_args, list) or not all(isinstance(item, str) for item in raw_args):
        raise EnvFileValidationError(
            path=plist_path,
            key="ProgramArguments",
            reason="ProgramArguments is not a list of strings",
        )
    else:
        prog_args = list(raw_args)
    return env_vars, prog_args


def _read_plist_env_vars_strict(plist_path: Path) -> dict[str, str]:
    """Strictly read `EnvironmentVariables` from an existing launchd plist (fail closed on corruption)."""
    env_vars, _ = _read_plist_launch_spec_strict(plist_path)
    return env_vars


def _extract_launcher_script_dir(
    program_args: Sequence[str],
    *,
    existing_plist_found: bool,
    repo_abs: Path,
) -> str | None:
    """Resolve `SCRIPT_DIR` matching `guidepoint_mcp_proxy_run.sh` (`dirname ${BASH_SOURCE[0]}`)."""
    if not existing_plist_found:
        return str(repo_abs / "scripts" / "dalton" / "research_runtime" / "scripts")
    if not program_args:
        return None
    idx = 0
    if Path(program_args[0]).name == "env":
        idx = 1
        while idx < len(program_args):
            tok = program_args[idx]
            if tok == "--":
                idx += 1
                break
            if tok.startswith("-") or ("=" in tok and not tok.startswith("/")):
                idx += 1
                continue
            break
    if idx >= len(program_args):
        return None
    cmd = program_args[idx]
    script_arg: str | None = None
    if Path(cmd).name in ("bash", "sh", "zsh"):
        j = idx + 1
        while j < len(program_args):
            tok = program_args[j]
            if tok == "--":
                j += 1
                break
            if tok == "-c" or tok.startswith("-c"):
                return None
            if tok in ("-o", "+o"):
                j += 2
                continue
            if tok.startswith("-") or tok.startswith("+"):
                j += 1
                continue
            break
        if j < len(program_args):
            script_arg = program_args[j]
    else:
        script_arg = cmd
    if not script_arg:
        return None
    sp = Path(script_arg)
    if not sp.is_absolute():
        return None
    return str(Path(os.path.abspath(str(sp))).parent)


def _require_abs_proxy_path(raw: str, *, path: Path, key: str) -> Path:
    p = Path(raw)
    if not p.is_absolute():
        raise EnvFileValidationError(
            path=path,
            key=key,
            reason=f"resolved path {raw!r} is not absolute and cannot be deterministically resolved",
        )
    return Path(os.path.abspath(str(p)))


def resolve_legacy_proxy_effective_paths(
    *,
    repo_root: Path,
    home_dir: Path,
    existing_proxy_plist_path: Path | None = None,
    bridge_env_vals: Mapping[str, str] | None = None,
    guidepoint_env_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve legacy `com.dalton.guidepoint-mcp-proxy` effective paths in real runtime order.

    Single source of truth shared by Stage A rendering, post-render verification, and `preflight.py`.
    Actual launcher order (`guidepoint_mcp_proxy_run.sh` + `guidepoint_lock.py`):
      1. Inherit `EnvironmentVariables` from `com.dalton.guidepoint-mcp-proxy.plist`.
      2. Initialize launcher shell variables before `source "$ENV_FILE"`:
         - `SCRIPT_DIR` (directory of the launcher script)
         - `RESEARCH_HOME` (`DALTON_RESEARCH_HOME` > `$HOME/Library/Application Support/Everflow/research`)
         - `ENV_FILE` (`GUIDEPOINT_ENV_FILE` > `$RESEARCH_HOME/config/guidepoint_mcp.env`)
         - `PYTHON_BIN` (`GUIDEPOINT_PYTHON` > `/opt/homebrew/bin/python3.12`)
      3. `source "$ENV_FILE"` (overrides any keys inherited from the plist, with variable
         expansion against plist + launcher variables and fail-closed on undefined/unknown vars).
      4. Resolve paths via `guidepoint_lock.py` priority:
         - tokens: `GUIDEPOINT_TOKENS_FILE` > `DALTON_GUIDEPOINT_TOKENS_FILE` > `$RESEARCH_HOME/config/guidepoint_mcp_tokens.json`
         - ownership: `DALTON_GUIDEPOINT_OWNERSHIP_FILE` > `DALTON_HOST_OWNERSHIP_FILE` > canonical repo journal.
    """
    repo_abs = repo_root.expanduser().resolve()
    home_abs = home_dir.expanduser().resolve()
    bvals = dict(bridge_env_vals or {})

    plist_env: dict[str, str] = {}
    plist_prog_args: list[str] = []
    existing_plist_found = False
    plist_src_path = existing_proxy_plist_path.expanduser() if existing_proxy_plist_path is not None else repo_abs
    if existing_proxy_plist_path is not None:
        p = existing_proxy_plist_path.expanduser()
        if p.exists() or p.is_symlink():
            existing_plist_found = True
            plist_env, plist_prog_args = _read_plist_launch_spec_strict(p)

    eff_env: dict[str, str] = {"HOME": str(home_abs)}
    eff_env.update(plist_env)
    launcher_home = _require_abs_proxy_path(
        str(eff_env.get("HOME") or str(home_abs)),
        path=plist_src_path,
        key="HOME",
    )

    # Match `guidepoint_mcp_proxy_run.sh`: when an existing plist is present, launcher only reads
    # plist env (`DALTON_RESEARCH_HOME` > default); bridge_env_vals is only a
    # fallback default when rendering fresh without an existing plist.
    if existing_plist_found:
        raw_rh = str(eff_env.get("DALTON_RESEARCH_HOME") or "").strip()
    else:
        raw_rh = (
            str(eff_env.get("DALTON_RESEARCH_HOME") or "").strip()
            or str(bvals.get("DALTON_RESEARCH_HOME") or "").strip()
        )
    research_home_abs = (
        _require_abs_proxy_path(raw_rh, path=plist_src_path, key="DALTON_RESEARCH_HOME")
        if raw_rh
        else (launcher_home / "Library" / "Application Support" / "Everflow" / "research")
    )

    if guidepoint_env_path is not None:
        gp_env_abs = _resolve_abs_without_symlink_deref(guidepoint_env_path)
    elif str(eff_env.get("GUIDEPOINT_ENV_FILE") or "").strip():
        gp_env_abs = _require_abs_proxy_path(
            str(eff_env["GUIDEPOINT_ENV_FILE"]).strip(),
            path=plist_src_path,
            key="GUIDEPOINT_ENV_FILE",
        )
    else:
        gp_env_abs = research_home_abs / "config" / "guidepoint_mcp.env"

    python_bin_val = str(eff_env.get("GUIDEPOINT_PYTHON") or "").strip() or "/opt/homebrew/bin/python3.12"
    script_dir_val = _extract_launcher_script_dir(
        plist_prog_args,
        existing_plist_found=existing_plist_found,
        repo_abs=repo_abs,
    )

    # Launcher shell variables set in `guidepoint_mcp_proxy_run.sh` before `set -a; source "$ENV_FILE"`.
    source_base_env = dict(eff_env)
    source_base_env["RESEARCH_HOME"] = str(research_home_abs)
    source_base_env["ENV_FILE"] = str(gp_env_abs)
    source_base_env["PYTHON_BIN"] = python_bin_val
    if script_dir_val is not None:
        source_base_env["SCRIPT_DIR"] = script_dir_val

    sourced_vals: dict[str, str] = {}
    if gp_env_abs.exists() or gp_env_abs.is_symlink():
        sourced_vals = parse_sourced_shell_env_strict(gp_env_abs, base_env=source_base_env)
        # `source "$ENV_FILE"` overwrites same-named plist variables!
        eff_env.update(sourced_vals)

    if not eff_env.get("DALTON_RESEARCH_HOME"):
        eff_env["DALTON_RESEARCH_HOME"] = str(research_home_abs)

    # Effective tokens path follows exact `guidepoint_lock.resolve_guidepoint_tokens_file()` priority:
    # primary `GUIDEPOINT_TOKENS_FILE` ALWAYS beats alias `DALTON_GUIDEPOINT_TOKENS_FILE`, even if
    # primary came from plist and alias came from sourced `guidepoint_mcp.env`.
    final_tokens_raw = (
        str(eff_env.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
        or str(eff_env.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip()
    )
    if final_tokens_raw:
        tokens_abs = _require_abs_proxy_path(
            final_tokens_raw,
            path=gp_env_abs if gp_env_abs.exists() else plist_src_path,
            key="GUIDEPOINT_TOKENS_FILE",
        )
    else:
        final_rh_raw = str(eff_env.get("DALTON_RESEARCH_HOME") or "").strip()
        final_rh = (
            _require_abs_proxy_path(
                final_rh_raw,
                path=gp_env_abs if gp_env_abs.exists() else plist_src_path,
                key="DALTON_RESEARCH_HOME",
            )
            if final_rh_raw
            else research_home_abs
        )
        tokens_abs = final_rh / "config" / "guidepoint_mcp_tokens.json"

    final_own_raw = (
        str(eff_env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
        or str(eff_env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
    )
    ownership_abs = (
        _require_abs_proxy_path(
            final_own_raw,
            path=gp_env_abs if gp_env_abs.exists() else plist_src_path,
            key="DALTON_GUIDEPOINT_OWNERSHIP_FILE",
        )
        if final_own_raw
        else (repo_abs / _DEFAULT_OWNERSHIP_REL_PATH)
    )

    sourced_primary_tokens = str(sourced_vals.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
    sourced_alias_tokens = str(sourced_vals.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip()
    sourced_primary_own = str(sourced_vals.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip()
    sourced_alias_own = str(sourced_vals.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
    sourced_tokens_raw = sourced_primary_tokens or sourced_alias_tokens
    sourced_ownership_raw = sourced_primary_own or sourced_alias_own

    return {
        "existing_plist_found": existing_plist_found,
        "env_file_exists": gp_env_abs.is_file(),
        "research_home": str(research_home_abs),
        "guidepoint_env_file": str(gp_env_abs),
        "tokens_file": str(tokens_abs),
        "ownership_file": str(ownership_abs),
        "effective_env": eff_env,
        "sourced_vals": sourced_vals,
        "env_file_primary_tokens_override": (
            str(_require_abs_proxy_path(sourced_primary_tokens, path=gp_env_abs, key="GUIDEPOINT_TOKENS_FILE"))
            if sourced_primary_tokens
            else ""
        ),
        "env_file_tokens_override": (
            str(_require_abs_proxy_path(sourced_tokens_raw, path=gp_env_abs, key="GUIDEPOINT_TOKENS_FILE"))
            if sourced_tokens_raw
            else ""
        ),
        "env_file_ownership_override": (
            str(
                _require_abs_proxy_path(
                    sourced_ownership_raw,
                    path=gp_env_abs,
                    key="DALTON_GUIDEPOINT_OWNERSHIP_FILE",
                )
            )
            if sourced_ownership_raw
            else ""
        ),
        "plist_tokens_override": (
            str(
                _require_abs_proxy_path(
                    str(plist_env.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
                    or str(plist_env.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip(),
                    path=plist_src_path,
                    key="GUIDEPOINT_TOKENS_FILE",
                )
            )
            if (
                str(plist_env.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
                or str(plist_env.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip()
            )
            else ""
        ),
    }


def _build_research_host_plist_xml(
    *,
    template_path: Path,
    repo_root: Path,
    home_dir: Path,
    research_host_env_path: Path | None = None,
    repo_env_path: Path | None = None,
    logs_dir: Path | None = None,
    research_code: Path | str | None = None,
    research_home: Path | str | None = None,
    ownership_file_path: Path | None = None,
    tokens_file_path: Path | None = None,
) -> tuple[str, dict[str, str], Path]:
    validate_safe_regular_file_target(template_path, allow_missing=False)

    repo_abs = repo_root.expanduser().resolve()
    home_abs = home_dir.expanduser().resolve()
    host_env_abs = (
        _resolve_abs_without_symlink_deref(research_host_env_path)
        if research_host_env_path is not None
        else (home_abs / ".config" / "dalton" / "research-host.env")
    )
    host_vals: dict[str, str] = {}
    if host_env_abs.is_file():
        validate_safe_regular_file_target(host_env_abs, allow_missing=False)
        _, host_vals = parse_env_file_strict(host_env_abs)

    repo_env_abs = (
        _resolve_abs_without_symlink_deref(repo_env_path)
        if repo_env_path is not None
        else (repo_abs / ".env")
    )
    eff_research_code = (
        str(_resolve_abs_without_symlink_deref(Path(research_code)))
        if research_code is not None and str(research_code).strip()
        else str(
            _resolve_abs_without_symlink_deref(Path(host_vals["DALTON_RESEARCH_CODE"]))
            if str(host_vals.get("DALTON_RESEARCH_CODE") or "").strip()
            else (repo_abs / "scripts" / "dalton" / "research_runtime")
        )
    )
    eff_research_home = (
        str(_resolve_abs_without_symlink_deref(Path(research_home)))
        if research_home is not None and str(research_home).strip()
        else str(
            _resolve_abs_without_symlink_deref(Path(host_vals["DALTON_RESEARCH_HOME"]))
            if str(host_vals.get("DALTON_RESEARCH_HOME") or "").strip()
            else (home_abs / "Library" / "Application Support" / "Everflow" / "research")
        )
    )
    ownership_abs = (
        _resolve_abs_without_symlink_deref(ownership_file_path)
        if ownership_file_path is not None
        else (repo_abs / _DEFAULT_OWNERSHIP_REL_PATH)
    )
    raw_tokens = (
        str(tokens_file_path)
        if tokens_file_path is not None and str(tokens_file_path).strip()
        else (
            str(host_vals.get("GUIDEPOINT_TOKENS_FILE") or "").strip()
            or str(host_vals.get("DALTON_GUIDEPOINT_TOKENS_FILE") or "").strip()
        )
    )
    tokens_abs = (
        _resolve_abs_without_symlink_deref(Path(raw_tokens))
        if raw_tokens
        else (Path(eff_research_home) / "config" / "guidepoint_mcp_tokens.json")
    )
    eff_logs = (
        _resolve_abs_without_symlink_deref(logs_dir)
        if logs_dir is not None
        else (home_abs / "Library" / "Logs")
    )

    python_bin = str(_resolve_repo_venv_python(repo_abs))
    tpl = template_path.read_text(encoding="utf-8")
    rendered = (
        tpl.replace("__PYTHON_BIN__", xml_escape(python_bin))
        .replace("__RESEARCH_HOST_ENV_FILE__", xml_escape(str(host_env_abs)))
        .replace("__REPO_ENV_FILE__", xml_escape(str(repo_env_abs)))
        .replace("__REPO__", xml_escape(str(repo_abs)))
        .replace("__HOME__", xml_escape(str(home_abs)))
        .replace("__RESEARCH_CODE__", xml_escape(eff_research_code))
        .replace("__RESEARCH_HOME__", xml_escape(eff_research_home))
        .replace("__GUIDEPOINT_OWNERSHIP_FILE__", xml_escape(str(ownership_abs)))
        .replace("__GUIDEPOINT_TOKENS_FILE__", xml_escape(str(tokens_abs)))
        .replace("__LOG_DIR__", xml_escape(str(eff_logs)))
    )

    _validate_rendered_plist(rendered, template_path=template_path)
    meta = {
        "python_bin": python_bin,
        "ownership_file": str(ownership_abs),
        "tokens_file": str(tokens_abs),
    }
    return rendered, meta, eff_logs


def render_research_host_plist_atomic(
    *,
    template_path: Path,
    dest_path: Path,
    repo_root: Path,
    home_dir: Path,
    research_host_env_path: Path | None = None,
    repo_env_path: Path | None = None,
    logs_dir: Path | None = None,
    research_code: Path | str | None = None,
    research_home: Path | str | None = None,
    ownership_file_path: Path | None = None,
    tokens_file_path: Path | None = None,
    create_logs_dir: bool = False,
) -> dict[str, str]:
    """Render `com.dalton.research-host.plist` atomically (`0644` + fsync) with literal absolute paths."""
    validate_safe_regular_file_target(dest_path, allow_missing=True)
    rendered, meta, eff_logs = _build_research_host_plist_xml(
        template_path=template_path,
        repo_root=repo_root,
        home_dir=home_dir,
        research_host_env_path=research_host_env_path,
        repo_env_path=repo_env_path,
        logs_dir=logs_dir,
        research_code=research_code,
        research_home=research_home,
        ownership_file_path=ownership_file_path,
        tokens_file_path=tokens_file_path,
    )
    if create_logs_dir:
        validate_safe_directory_target(eff_logs)
        eff_logs.mkdir(parents=True, exist_ok=True)
        validate_safe_directory_target(eff_logs)
    atomic_write_text(dest_path, rendered, mode=0o644)
    return {
        "dest": str(dest_path),
        **meta,
    }


def _build_launchd_service_plist_xml(
    *,
    template_path: Path,
    repo_root: Path,
    home_dir: Path,
    logs_dir: Path | None = None,
    runtime_env_key: str = "DALTON_RESEARCH_HOME",
    runtime_env_val: str | None = None,
    node_bin: str | None = None,
    python_bin: Path | str | None = None,
    guidepoint_env_path: Path | None = None,
    tokens_file_path: Path | None = None,
    ownership_file_path: Path | None = None,
    bridge_env_path: Path | None = None,
    research_home: Path | str | None = None,
) -> tuple[str, dict[str, str], Path]:
    """Unified LaunchAgent plist template renderer for host services (including guidepoint-mcp-proxy)."""
    validate_safe_regular_file_target(template_path, allow_missing=False)

    repo_abs = repo_root.expanduser().resolve()
    home_abs = home_dir.expanduser().resolve()
    bridge_vals: dict[str, str] = {}
    if bridge_env_path is not None and bridge_env_path.expanduser().is_file():
        validate_safe_regular_file_target(bridge_env_path, allow_missing=False)
        _, bridge_vals = parse_env_file_strict(bridge_env_path)

    if runtime_env_val is not None and str(runtime_env_val).strip():
        eff_research_home = str(_resolve_abs_without_symlink_deref(Path(runtime_env_val)))
    elif research_home is not None and str(research_home).strip():
        eff_research_home = str(_resolve_abs_without_symlink_deref(Path(research_home)))
    elif str(bridge_vals.get("DALTON_RESEARCH_HOME") or "").strip():
        eff_research_home = str(
            _resolve_abs_without_symlink_deref(Path(bridge_vals["DALTON_RESEARCH_HOME"]))
        )
    else:
        eff_research_home = str(home_abs / "Library" / "Application Support" / "Everflow" / "research")

    gp_env_abs = (
        _resolve_abs_without_symlink_deref(guidepoint_env_path)
        if guidepoint_env_path is not None
        else (Path(eff_research_home) / "config" / "guidepoint_mcp.env")
    )
    tokens_abs = (
        _resolve_abs_without_symlink_deref(tokens_file_path)
        if tokens_file_path is not None
        else (Path(eff_research_home) / "config" / "guidepoint_mcp_tokens.json")
    )
    ownership_abs = (
        _resolve_abs_without_symlink_deref(ownership_file_path)
        if ownership_file_path is not None
        else (repo_abs / _DEFAULT_OWNERSHIP_REL_PATH)
    )
    eff_logs = (
        _resolve_abs_without_symlink_deref(logs_dir)
        if logs_dir is not None
        else (home_abs / "Library" / "Logs")
    )

    if python_bin is not None and str(python_bin).strip():
        eff_py = str(_resolve_abs_without_symlink_deref(Path(python_bin)))
    else:
        eff_py = str(_resolve_repo_venv_python(repo_abs))

    eff_node = (
        str(_resolve_abs_without_symlink_deref(Path(node_bin)))
        if node_bin is not None and str(node_bin).strip()
        else "/opt/homebrew/bin/node"
    )

    tpl = template_path.read_text(encoding="utf-8")
    rendered = (
        tpl.replace("__REPO__", xml_escape(str(repo_abs)))
        .replace("__HOME__", xml_escape(str(home_abs)))
        .replace("__LOG_DIR__", xml_escape(str(eff_logs)))
        .replace("__RUNTIME_ENV_KEY__", xml_escape(str(runtime_env_key)))
        .replace("__RUNTIME_ENV_VAL__", xml_escape(eff_research_home))
        .replace("__NODE_BIN__", xml_escape(eff_node))
        .replace("__PYTHON_BIN__", xml_escape(eff_py))
        .replace("__GUIDEPOINT_ENV_FILE__", xml_escape(str(gp_env_abs)))
        .replace("__GUIDEPOINT_TOKENS_FILE__", xml_escape(str(tokens_abs)))
        .replace("__GUIDEPOINT_OWNERSHIP_FILE__", xml_escape(str(ownership_abs)))
    )

    _validate_rendered_plist(rendered, template_path=template_path)
    meta = {
        "python_bin": eff_py,
        "ownership_file": str(ownership_abs),
        "tokens_file": str(tokens_abs),
        "guidepoint_env_file": str(gp_env_abs),
    }
    return rendered, meta, eff_logs


def render_guidepoint_proxy_plist_atomic(
    *,
    template_path: Path,
    dest_path: Path,
    repo_root: Path,
    home_dir: Path,
    bridge_env_path: Path | None = None,
    logs_dir: Path | None = None,
    research_home: Path | str | None = None,
    guidepoint_env_path: Path | None = None,
    tokens_file_path: Path | None = None,
    ownership_file_path: Path | None = None,
    python_bin: Path | str | None = None,
    runtime_env_key: str = "DALTON_RESEARCH_HOME",
    runtime_env_val: str | None = None,
    node_bin: str | None = None,
    create_logs_dir: bool = False,
) -> dict[str, str]:
    """Render a host-service LaunchAgent plist (e.g. `guidepoint-mcp-proxy`) atomically (`0644` + fsync)."""
    validate_safe_regular_file_target(dest_path, allow_missing=True)
    rendered, meta, eff_logs = _build_launchd_service_plist_xml(
        template_path=template_path,
        repo_root=repo_root,
        home_dir=home_dir,
        logs_dir=logs_dir,
        runtime_env_key=runtime_env_key,
        runtime_env_val=runtime_env_val,
        node_bin=node_bin,
        python_bin=python_bin,
        guidepoint_env_path=guidepoint_env_path,
        tokens_file_path=tokens_file_path,
        ownership_file_path=ownership_file_path,
        bridge_env_path=bridge_env_path,
        research_home=research_home,
    )
    if create_logs_dir:
        validate_safe_directory_target(eff_logs)
        eff_logs.mkdir(parents=True, exist_ok=True)
        validate_safe_directory_target(eff_logs)
    atomic_write_text(dest_path, rendered, mode=0o644)
    return {
        "dest": str(dest_path),
        **meta,
    }


# ---------------------------------------------------------------------------
# CLI entrypoints (`exec-nonarchive`, `render-research-host-plist`, etc.)
# ---------------------------------------------------------------------------


def _cmd_exec_nonarchive(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("bridge_subprocess_env exec-nonarchive: missing command", file=sys.stderr)
        return 2
    env = build_nonarchive_subprocess_env(
        os.environ,
        drop_keys=(
            "DALTON_BRIDGE_ENV_FILTER_PY",
            "DALTON_WIKI_EXPLICIT_RUN_SH",
            "DALTON_MARKET_DIGEST_EXPLICIT_RUN_SH",
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONUSERBASE",
            "PYTHONSTARTUP",
            "PYTHONINSPECT",
            "PYTHONEXECUTABLE",
        ),
        allow_keys=getattr(args, "allow_env", None) or (),
    )
    os.execvpe(cmd[0], cmd, env)
    return 127


def _cmd_render_research_host_plist(args: argparse.Namespace) -> int:
    try:
        meta = render_research_host_plist_atomic(
            template_path=Path(args.template).expanduser(),
            dest_path=Path(args.dest).expanduser(),
            repo_root=Path(args.repo_root).expanduser(),
            home_dir=Path(args.home).expanduser(),
            research_host_env_path=Path(args.research_host_env).expanduser() if args.research_host_env else None,
            repo_env_path=Path(args.repo_env).expanduser() if args.repo_env else None,
            logs_dir=Path(args.logs_dir).expanduser() if args.logs_dir else None,
            ownership_file_path=Path(args.ownership_file).expanduser() if args.ownership_file else None,
            tokens_file_path=Path(args.tokens_file).expanduser() if args.tokens_file else None,
        )
    except EnvFileValidationError as exc:
        print(f"[render_research_host_plist] ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"[render_research_host_plist] ERROR: failed writing launchd plist ({type(exc).__name__}: errno={exc.errno})",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(meta, ensure_ascii=False))
    return 0


def _cmd_render_host_service_plist(args: argparse.Namespace) -> int:
    try:
        meta = render_guidepoint_proxy_plist_atomic(
            template_path=Path(args.template).expanduser(),
            dest_path=Path(args.dest).expanduser(),
            repo_root=Path(args.repo_root).expanduser(),
            home_dir=Path(args.home).expanduser(),
            bridge_env_path=Path(args.bridge_env).expanduser() if args.bridge_env else None,
            logs_dir=Path(args.logs_dir).expanduser() if args.logs_dir else None,
            runtime_env_key=str(args.runtime_env_key or "DALTON_RESEARCH_HOME"),
            runtime_env_val=args.runtime_env_val,
            node_bin=args.node_bin,
            python_bin=args.python_bin,
            guidepoint_env_path=Path(args.guidepoint_env).expanduser() if args.guidepoint_env else None,
            tokens_file_path=Path(args.tokens_file).expanduser() if args.tokens_file else None,
            ownership_file_path=Path(args.ownership_file).expanduser() if args.ownership_file else None,
            create_logs_dir=False,
        )
    except EnvFileValidationError as exc:
        print(f"[render_host_service_plist] ERROR: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"[render_host_service_plist] ERROR: failed writing launchd plist ({type(exc).__name__}: errno={exc.errno})",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(meta, ensure_ascii=False))
    return 0


def _cmd_check_env_keys(args: argparse.Namespace) -> int:
    presence = inspect_env_key_presence(args.keys)
    print(json.dumps(presence, sort_keys=True))
    return 0


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dalton host subprocess environment filter and plist renderer"
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_na = sub.add_parser("exec-nonarchive", help="Scrub credentials and exec command")
    p_na.add_argument(
        "--allow-env",
        action="append",
        default=[],
        dest="allow_env",
        help="Explicitly allow a specific credential variable (repeatable)",
    )
    p_na.add_argument("command", nargs=argparse.REMAINDER)

    p_rh = sub.add_parser("render-research-host-plist", help="Atomically render com.dalton.research-host plist")
    p_rh.add_argument("--template", required=True)
    p_rh.add_argument("--dest", required=True)
    p_rh.add_argument("--repo-root", required=True)
    p_rh.add_argument("--home", required=True)
    p_rh.add_argument("--research-host-env", default=None)
    p_rh.add_argument("--repo-env", default=None)
    p_rh.add_argument("--logs-dir", default=None)
    p_rh.add_argument("--ownership-file", default=None)
    p_rh.add_argument("--tokens-file", default=None)

    p_hs = sub.add_parser(
        "render-host-service-plist",
        help="Atomically render a host-service LaunchAgent plist (e.g. guidepoint-mcp-proxy) with fsync",
    )
    p_hs.add_argument("--template", required=True)
    p_hs.add_argument("--dest", required=True)
    p_hs.add_argument("--repo-root", required=True)
    p_hs.add_argument("--home", required=True)
    p_hs.add_argument("--bridge-env", default=None)
    p_hs.add_argument("--logs-dir", default=None)
    p_hs.add_argument("--runtime-env-key", default="DALTON_RESEARCH_HOME")
    p_hs.add_argument("--runtime-env-val", default=None)
    p_hs.add_argument("--node-bin", default=None)
    p_hs.add_argument("--python-bin", default=None)
    p_hs.add_argument("--guidepoint-env", default=None)
    p_hs.add_argument("--tokens-file", default=None)
    p_hs.add_argument("--ownership-file", default=None)

    p_ck = sub.add_parser("check-env-keys", help="Output boolean presence map for named keys")
    p_ck.add_argument("keys", nargs="+")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_cli_parser().parse_args(argv)
    if args.subcommand == "exec-nonarchive":
        return _cmd_exec_nonarchive(args)
    if args.subcommand == "render-research-host-plist":
        return _cmd_render_research_host_plist(args)
    if args.subcommand == "render-host-service-plist":
        return _cmd_render_host_service_plist(args)
    if args.subcommand == "check-env-keys":
        return _cmd_check_env_keys(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
