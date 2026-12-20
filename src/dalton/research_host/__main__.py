"""CLI entrypoint for ``python -m src.dalton.research_host``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, MutableMapping
from pathlib import Path

import uvicorn

from src.dalton.capabilities import apply_service_dotenv_entries
from src.dalton.config_env import load_shared_dotenv, parse_and_resolve_dotenv
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.research_host.connector_registry import (
    discover_extra_shared_runtime_modules,
)
from src.dalton.uvicorn_runtime import configure_uv_threadpool_size, default_uvicorn_loop

logger = logging.getLogger("dalton-research-host")

# Strict allowlist for optional host-specific env files (`--env-file` /
# `DALTON_RESEARCH_HOST_ENV_FILE`). Only connection, token, path, and host-runtime
# keys are accepted; any profile or capability-affecting key is ignored with a warning
# so research-host capabilities can never diverge from the backend's shared `.env`.
# Extra host runtime modules under `DALTON_EXTRA_PLUGINS_DIR` may declare
# additional credential/runtime keys via `EXTRA_HOST_ENV_KEYS`.
ALLOWED_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_RESEARCH_HOME",
        "DALTON_WIKI_DATA_DIR",
        "DALTON_RESEARCH_CODE",
        "DALTON_RESEARCH_HOST_BIND",
        "DALTON_RESEARCH_HOST_PORT",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_WIKI_INGEST_AUDIT_FILE",
        "DALTON_RESEARCH_FANOUT_GRACE_S",
        "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_HOST_OWNERSHIP_FILE",
        "DALTON_RESEARCH_EXTERNAL_ACCESS_CACHE_TTL_S",
    }
)


def _discover_extra_module_env_keys(env: Mapping[str, str]) -> frozenset[str]:
    discovered: set[str] = set()
    try:
        mods = discover_extra_shared_runtime_modules(environ=env)
    except Exception as exc:
        logger.debug("Skipping EXTRA_HOST_ENV_KEYS discovery: %s", exc)
        return frozenset()
    for mod in mods:
        keys = getattr(mod, "EXTRA_HOST_ENV_KEYS", None)
        if keys:
            for k in keys:
                if isinstance(k, str) and k.strip():
                    discovered.add(k.strip())
    return frozenset(discovered)


def _apply_extra_module_host_env_overrides(
    target_env: MutableMapping[str, str],
    host_env_file: str,
) -> None:
    """Allow extra host runtime modules under ``DALTON_EXTRA_PLUGINS_DIR`` to apply host-env overrides."""
    host_path = Path(host_env_file).expanduser()
    if not host_path.is_file():
        return
    resolved_path = host_path.resolve()
    try:
        mods = discover_extra_shared_runtime_modules(environ=target_env)
    except Exception as exc:
        logger.debug("Skipping apply_host_env_overrides discovery: %s", exc)
        return
    for mod in mods:
        hook = getattr(mod, "apply_host_env_overrides", None)
        if callable(hook):
            try:
                hook(target_env, resolved_path)
            except Exception as exc:
                logger.debug("Skipping apply_host_env_overrides for %s: %s", getattr(mod, "__name__", mod), exc)


def _is_allowed_host_env_key(key: str) -> bool:
    return key.strip() in ALLOWED_HOST_ENV_KEYS


def load_shared_and_host_env(
    *,
    env_file: str | None = None,
    repo_env_file: str | None = None,
    environ: MutableMapping[str, str] | None = None,
) -> list[Path]:
    """Load shared backend `.env` and optional host env file via shared `config_env` rules."""
    target_env: MutableMapping[str, str] = os.environ if environ is None else environ
    loaded: list[Path] = []
    merged: dict[str, str] = dict(target_env)
    shared_loaded = load_shared_dotenv(repo_env_file, environ=merged)
    if shared_loaded is not None:
        loaded.append(shared_loaded)

    host_raw = str(env_file or "").strip() or str(target_env.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip()
    if host_raw:
        host_path = Path(host_raw).expanduser()
        if host_path.is_file():
            resolved_host = host_path.resolve()
            parsed_host = parse_and_resolve_dotenv(
                resolved_host,
                base_env=merged,
                override=False,
            )
            probe_env = dict(merged)
            if not str(probe_env.get("DALTON_EXTRA_PLUGINS_DIR") or "").strip():
                host_extra_dir = str(parsed_host.get("DALTON_EXTRA_PLUGINS_DIR") or "").strip()
                if host_extra_dir:
                    probe_env["DALTON_EXTRA_PLUGINS_DIR"] = host_extra_dir
            extra_keys = _discover_extra_module_env_keys(probe_env)
            apply_service_dotenv_entries(
                merged,
                parsed_host,
                resolved_path=resolved_host,
                allowed_service_keys=ALLOWED_HOST_ENV_KEYS | extra_keys,
            )
            loaded.append(resolved_host)

    for k, v in merged.items():
        target_env.setdefault(k, v)
    if host_raw:
        _apply_extra_module_host_env_overrides(target_env, host_raw)
    return loaded


def build_config_from_env(
    *,
    env_file: str | None = None,
    repo_env_file: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ResearchHostConfig:
    """Build `ResearchHostConfig` using the shared backend capability env + host connection settings."""
    explicit_host_raw = str(env_file or "").strip()
    if environ is None:
        host_raw = explicit_host_raw or str(os.environ.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip()
        load_shared_and_host_env(env_file=env_file, repo_env_file=repo_env_file)
        cfg = ResearchHostConfig.from_env()
    else:
        host_raw = explicit_host_raw or str(environ.get("DALTON_RESEARCH_HOST_ENV_FILE") or "").strip()
        merged = dict(environ)
        load_shared_and_host_env(env_file=env_file, repo_env_file=repo_env_file, environ=merged)
        cfg = ResearchHostConfig.from_env(merged)
    if host_raw:
        cfg.host_env_file = Path(host_raw).expanduser().resolve()
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dalton Research Host (MCP + ingest service)")
    parser.add_argument("--host", default=None, help="Bind host (default from DALTON_RESEARCH_HOST_BIND or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from DALTON_RESEARCH_HOST_PORT or 8951)")
    parser.add_argument("--env-file", default=None, help="Optional host env file (connection/token/path settings only)")
    parser.add_argument("--repo-env-file", default=None, help="Optional shared backend .env file path")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Verify module imports and configuration parsing without binding ports or touching data",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = build_config_from_env(env_file=args.env_file, repo_env_file=args.repo_env_file)
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = int(args.port)

    if args.self_test:
        for raw_p in cfg.extra_python_paths:
            p = raw_p.strip()
            if p and p not in sys.path:
                sys.path.insert(0, p)
        loaded_mods = discover_extra_shared_runtime_modules(environ=cfg.environ)
        loaded_rt = ",".join(getattr(m, "__name__", "") for m in loaded_mods if getattr(m, "__name__", "")) or "none"
        print(
            f"research-host self-test ok (host={cfg.host}, port={cfg.port}, shared_runtime={loaded_rt})"
        )
        return 0

    configure_uv_threadpool_size()
    app = create_app(cfg)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        loop=default_uvicorn_loop(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
