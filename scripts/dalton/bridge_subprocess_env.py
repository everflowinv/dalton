#!/usr/bin/env python3
"""Subprocess environment filtering and atomic host-service plist rendering.

Used by `dalton-research-host`, `host_task_daemon.py`, `seed_asr_client.py`,
`host_services_switch.sh`, and the `company-wiki` / `market-digest` skill `run.sh` launchers.

Pure Python 3 standard library only so host launchd and skill virtualenvs can invoke
this module without third-party dependencies.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, MutableMapping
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


def _is_numbered_backup_of(key: str, secret_keys: frozenset[str]) -> bool:
    """True for ``X_API_KEY_2``-style backup slots of a stripped key."""
    base, _, slot = key.rpartition("_")
    return slot.isdigit() and base in secret_keys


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
    `PROMPT_COMMAND`, `PYTHONSTARTUP`, etc.), and all unrelated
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
    stripped_keys = _nonarchive_stripped_provider_keys(repo_root)
    for key in list(cleaned):
        if key not in explicitly_allowed and (key in stripped_keys or _is_numbered_backup_of(key, stripped_keys)):
            del cleaned[key]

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
                or _is_numbered_backup_of(key, stripped_provider_keys)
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
    """Parse `KEY=VALUE` lines with matching outer quote stripping."""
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
        ):
            target_env.pop(key, None)
            continue
        if key not in pre_env and key not in allowed_keys:
            target_env.pop(key, None)

    for key, pre_raw in pre_env.items():
        if (
            _is_stripped_credential_key(key)
            or _is_shell_injection_key(key)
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
        .replace("__GUIDEPOINT_TOKENS_FILE__", xml_escape(str(tokens_abs)))
        .replace("__LOG_DIR__", xml_escape(str(eff_logs)))
    )

    _validate_rendered_plist(rendered, template_path=template_path)
    meta = {
        "python_bin": python_bin,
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
    bridge_env_path: Path | None = None,
    research_home: Path | str | None = None,
) -> tuple[str, dict[str, str], Path]:
    """Unified LaunchAgent plist template renderer for host services."""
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
    )

    _validate_rendered_plist(rendered, template_path=template_path)
    meta = {
        "python_bin": eff_py,
    }
    return rendered, meta, eff_logs


def render_host_service_plist_atomic(
    *,
    template_path: Path,
    dest_path: Path,
    repo_root: Path,
    home_dir: Path,
    bridge_env_path: Path | None = None,
    logs_dir: Path | None = None,
    research_home: Path | str | None = None,
    python_bin: Path | str | None = None,
    runtime_env_key: str = "DALTON_RESEARCH_HOME",
    runtime_env_val: str | None = None,
    node_bin: str | None = None,
    create_logs_dir: bool = False,
) -> dict[str, str]:
    """Render a host-service LaunchAgent plist atomically (`0644` + fsync)."""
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
        meta = render_host_service_plist_atomic(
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
    p_rh.add_argument("--tokens-file", default=None)

    p_hs = sub.add_parser(
        "render-host-service-plist",
        help="Atomically render a host-service LaunchAgent plist with fsync",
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
