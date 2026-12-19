"""Dalton plugin bundle discovery, env expansion, and partial-override helpers.

Keeps upstream ``src/harness/config/plugins.py`` and ``src/harness/config/utils.py``
limited to thin single-line ``DALTON-HOOK(standalone-core)`` delegation calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
import importlib
import json
import logging
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

DALTON_EXTENSION_NAMESPACE = "ai.dalton"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILTIN_PLUGINS_DIR = _REPO_ROOT / "plugins"


@dataclass(frozen=True)
class ExtraResearchConnectorSpec:
    """Generic research connector metadata declared under ``extensions['ai.dalton'].research_connector``."""

    route_id: str
    server_name: str = ""
    role: str = ""
    prefixes: tuple[str, ...] = ()
    probe_operation: str = "list"
    image_source: bool = False
    entrypoint: Path | None = None
    external_readable: bool | None = None
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    supplemental: bool = False


@dataclass(frozen=True)
class ExtraDataMapSpec:
    """Generic data map entry metadata declared under ``extensions['ai.dalton'].data_map``."""

    id: str
    category: str = "research"
    title: str = ""
    rules: str = ""
    description: str = ""
    include_in_all: bool = False


@dataclass(frozen=True)
class ExtraPluginDaltonSpec:
    """Parsed ``extensions['ai.dalton']`` contract for one extra plugin bundle."""

    plugin_name: str
    dir_name: str
    plugin_dir: Path
    enabled_env: str | None = None
    connector_tier: str = ""
    everflow_default: bool = True
    trusted_provenance_servers: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    research_connector: ExtraResearchConnectorSpec | None = None
    data_map: ExtraDataMapSpec | None = None
    image_source: bool = False
    image_source_id: str = ""
    server_name_conflict: bool = False


@lru_cache(maxsize=1)
def builtin_bundled_mcp_server_names() -> frozenset[str]:
    """Return MCP server names declared in built-in ``plugins/*/mcp.json`` bundles."""
    names: set[str] = set()
    if not _BUILTIN_PLUGINS_DIR.is_dir():
        return frozenset()
    try:
        entries = sorted(_BUILTIN_PLUGINS_DIR.iterdir())
    except OSError:
        return frozenset()
    for sub in entries:
        if not sub.is_dir() or sub.name.startswith((".", "_")):
            continue
        mcp_doc = _read_json_object(sub / "mcp.json")
        if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
            for srv_key in mcp_doc["mcpServers"]:
                if isinstance(srv_key, str) and srv_key.strip():
                    names.add(srv_key.strip())
    return frozenset(names)


def _find_agent_config_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Locate ``agent_config.yaml`` following ``harness.config.file_utils`` search order."""
    env = os.environ if environ is None else environ
    env_path = str(env.get("LANGALPHA_CONFIG_FILE") or "").strip()
    if env_path:
        candidate = Path(env_path).expanduser()
        if candidate.is_file():
            return candidate

    cwd = Path.cwd()
    search_dirs: list[Path] = [cwd]
    for parent in (cwd, *cwd.parents):
        if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
            if parent not in search_dirs:
                search_dirs.append(parent)
            break
    repo_root = Path(__file__).resolve().parents[2]
    if repo_root not in search_dirs:
        search_dirs.append(repo_root)
    home_dir = Path.home() / ".ptc-agent"
    if home_dir not in search_dirs:
        search_dirs.append(home_dir)

    for directory in search_dirs:
        candidate = directory / "agent_config.yaml"
        if candidate.is_file():
            return candidate
    return None


def _extract_configured_mcp_server_names(doc: Any) -> set[str]:
    if not isinstance(doc, Mapping):
        return set()
    mcp_section = doc.get("mcp")
    if not isinstance(mcp_section, Mapping):
        return set()
    servers = mcp_section.get("servers")
    if not isinstance(servers, Sequence) or isinstance(servers, (str, bytes, bytearray)):
        return set()
    names: set[str] = set()
    for entry in servers:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        has_command = bool(str(entry.get("command") or "").strip())
        has_url = bool(str(entry.get("url") or "").strip())
        if has_command or has_url:
            names.add(name)
    return names


def agent_config_mcp_server_names(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Return MCP server names explicitly configured (with command/url) in ``agent_config*.yaml``."""
    base_path = _find_agent_config_path(environ)
    if base_path is None:
        return frozenset()
    try:
        import yaml
    except ImportError:
        logger.debug("PyYAML unavailable while reading agent_config MCP server names; skipping YAML check.")
        return frozenset()
    env = os.environ if environ is None else environ
    paths: list[Path] = [base_path]
    try:
        from src.dalton.profile import resolve_yaml_overlay_env

        overlay_env = resolve_yaml_overlay_env(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
    except Exception:
        overlay_env = ""
    if overlay_env:
        overlay_path = base_path.with_name(f"{base_path.stem}.{overlay_env}{base_path.suffix}")
        if overlay_path.is_file():
            paths.append(overlay_path)

    names: set[str] = set()
    for path in paths:
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.warning("Cannot read agent_config %s while checking MCP server names: %s", path, exc)
            continue
        names.update(_extract_configured_mcp_server_names(loaded))
    return frozenset(names)


def iter_extra_plugin_dirs(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Return sorted extra plugin bundle directories from ``DALTON_EXTRA_PLUGINS_DIR``."""
    env = os.environ if environ is None else environ
    raw_extra = str(env.get("DALTON_EXTRA_PLUGINS_DIR") or "").strip()
    if not raw_extra:
        return []
    seen_names: set[str] = set()
    extra_dirs: list[Path] = []
    for raw_root in raw_extra.split(os.pathsep):
        cleaned = raw_root.strip()
        if not cleaned:
            continue
        root_path = Path(cleaned).expanduser()
        if not root_path.is_dir():
            logger.warning("DALTON_EXTRA_PLUGINS_DIR entry is not a directory: %s", root_path)
            continue
        try:
            sub_entries = sorted(root_path.iterdir())
        except OSError as exc:
            logger.warning("DALTON_EXTRA_PLUGINS_DIR cannot be read (%s): %s", root_path, exc)
            continue
        for sub in sub_entries:
            if sub.is_dir() and not sub.name.startswith((".", "_")) and sub.name not in seen_names:
                seen_names.add(sub.name)
                extra_dirs.append(sub)
    return extra_dirs


def has_bundle_assets(path: Path) -> bool:
    """True when a bundle-root entry declares at least one bundle asset.

    Assets are ``plugin.json``, ``mcp.json``, ``skills/`` or ``agents/``; a
    data-only directory such as ``plugins/dalton_data`` (``data_jobs/`` only)
    is not a bundle.
    """
    return (
        (path / "plugin.json").is_file()
        or (path / "mcp.json").is_file()
        or (path / "skills").is_dir()
        or (path / "agents").is_dir()
    )


def append_extra_bundle_dirs(base_dirs: list[Path]) -> list[Path]:
    """Append optional commercial connector bundles from ``DALTON_EXTRA_PLUGINS_DIR``."""
    extra_dirs = iter_extra_plugin_dirs()
    if not extra_dirs:
        return base_dirs
    seen_names = {p.name for p in base_dirs}
    appended: list[Path] = []
    for sub in extra_dirs:
        if sub.name not in seen_names:
            seen_names.add(sub.name)
            appended.append(sub)
    return base_dirs + appended


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Extra plugin unreadable JSON %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def _normalize_rules_field(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return "；".join(str(item).strip() for item in raw if str(item).strip())
    return ""


def _parse_str_tuple(raw: Any, *, strip_colon: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        val = item.strip().rstrip(":") if strip_colon else item.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def _parse_extra_plugin_spec(plugin_dir: Path) -> ExtraPluginDaltonSpec | None:
    manifest = _read_json_object(plugin_dir / "plugin.json")
    if not manifest:
        return None
    extensions = manifest.get("extensions")
    if not isinstance(extensions, Mapping):
        return None
    dalton_ext = extensions.get(DALTON_EXTENSION_NAMESPACE)
    if not isinstance(dalton_ext, Mapping) or not dalton_ext:
        return None

    raw_name = manifest.get("name")
    plugin_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else plugin_dir.name

    raw_env = dalton_ext.get("enabled_env")
    enabled_env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None

    raw_tier = dalton_ext.get("connector_tier")
    connector_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""

    everflow_default = bool(dalton_ext.get("everflow_default", True))
    raw_trusted_servers = _parse_str_tuple(dalton_ext.get("trusted_provenance_servers"))

    rc_spec: ExtraResearchConnectorSpec | None = None
    raw_rc = dalton_ext.get("research_connector")
    if isinstance(raw_rc, Mapping):
        route_id = str(raw_rc.get("route_id") or "").strip().lower()
        if route_id:
            server_name = str(raw_rc.get("server_name") or "").strip()
            role = str(raw_rc.get("role") or "").strip().lower()
            prefixes = _parse_str_tuple(raw_rc.get("prefixes"), strip_colon=True)
            probe_op = str(raw_rc.get("probe_operation") or "list").strip() or "list"
            image_source = bool(raw_rc.get("image_source", dalton_ext.get("image_source", False)))
            entrypoint_path = plugin_dir / "connector.py"
            entrypoint = entrypoint_path if entrypoint_path.is_file() else None
            raw_ext_readable = raw_rc.get("external_readable")
            declared_ext_readable = raw_ext_readable if isinstance(raw_ext_readable, bool) else None
            rc_spec = ExtraResearchConnectorSpec(
                route_id=route_id,
                server_name=server_name,
                role=role,
                prefixes=prefixes,
                probe_operation=probe_op,
                image_source=image_source,
                entrypoint=entrypoint,
                external_readable=declared_ext_readable,
                label_zh=str(raw_rc.get("label_zh") or "").strip(),
                label_en=str(raw_rc.get("label_en") or "").strip(),
                description_zh=str(raw_rc.get("description_zh") or "").strip(),
                description_en=str(raw_rc.get("description_en") or "").strip(),
                supplemental=bool(raw_rc.get("supplemental", False)),
            )

    dm_spec: ExtraDataMapSpec | None = None
    raw_dm = dalton_ext.get("data_map")
    if isinstance(raw_dm, Mapping):
        dm_id = str(raw_dm.get("id") or (rc_spec.route_id if rc_spec else "")).strip().lower()
        if dm_id:
            category = str(raw_dm.get("category") or "research").strip() or "research"
            title = str(raw_dm.get("title") or dm_id).strip() or dm_id
            rules = _normalize_rules_field(raw_dm.get("rules"))
            description = str(raw_dm.get("description") or "").strip() or "未写说明"
            include_in_all = bool(raw_dm.get("include_in_all", False))
            dm_spec = ExtraDataMapSpec(
                id=dm_id,
                category=category,
                title=title,
                rules=rules,
                description=description,
                include_in_all=include_in_all,
            )

    mcp_names: list[str] = []
    seen_mcp: set[str] = set()

    def _add_server(name: Any) -> None:
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned and cleaned not in seen_mcp:
                seen_mcp.add(cleaned)
                mcp_names.append(cleaned)

    mcp_doc = _read_json_object(plugin_dir / "mcp.json")
    if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
        for srv_key in mcp_doc["mcpServers"]:
            _add_server(srv_key)

    trusted_servers: list[str] = []
    for srv in raw_trusted_servers:
        if srv in seen_mcp:
            trusted_servers.append(srv)
        else:
            logger.warning(
                "Extra plugin %r declared trusted_provenance_servers entry %r not in its mcp.json; ignoring.",
                plugin_name,
                srv,
            )

    top_image_source = bool(dalton_ext.get("image_source", False))
    image_source_id = str(
        dalton_ext.get("image_source_id") or (rc_spec.route_id if rc_spec is not None else "")
    ).strip().lower()

    return ExtraPluginDaltonSpec(
        plugin_name=plugin_name,
        dir_name=plugin_dir.name,
        plugin_dir=plugin_dir,
        enabled_env=enabled_env,
        connector_tier=connector_tier,
        everflow_default=everflow_default,
        trusted_provenance_servers=tuple(trusted_servers),
        mcp_servers=tuple(mcp_names),
        research_connector=rc_spec,
        data_map=dm_spec,
        image_source=top_image_source,
        image_source_id=image_source_id,
    )


def load_extra_plugin_dalton_specs(
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Load generic ``extensions['ai.dalton']`` declarations from ``DALTON_EXTRA_PLUGINS_DIR``."""
    dirs = iter_extra_plugin_dirs(environ)
    if not dirs:
        return ()
    from src.dalton.capabilities import MCP_SERVER_CAPABILITY_MAP

    claimed_servers: set[str] = (
        set(MCP_SERVER_CAPABILITY_MAP.keys())
        | set(builtin_bundled_mcp_server_names())
        | set(agent_config_mcp_server_names(environ))
    )
    specs: list[ExtraPluginDaltonSpec] = []
    for plugin_dir in dirs:
        spec = _parse_extra_plugin_spec(plugin_dir)
        if spec is None:
            mcp_doc = _read_json_object(plugin_dir / "mcp.json")
            if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
                for srv_key in mcp_doc["mcpServers"]:
                    if isinstance(srv_key, str) and srv_key.strip():
                        claimed_servers.add(srv_key.strip())
            continue
        rc = spec.research_connector
        rc_server = rc.server_name if rc is not None else ""
        if rc_server and rc_server in claimed_servers:
            logger.warning(
                "Extra plugin %r declared research_connector.server_name %r which conflicts "
                "with a built-in, agent_config, or earlier plugin MCP server; treating plugin as disabled.",
                spec.plugin_name,
                rc_server,
            )
            spec = replace(spec, server_name_conflict=True)
        else:
            claimed_servers.update(spec.mcp_servers)
            if rc_server:
                claimed_servers.add(rc_server)
        specs.append(spec)
    return tuple(specs)


def find_extra_plugin_by_bundle_name(
    bundle_name: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec matching manifest name or directory name (accepting ``_``/``-``)."""
    cleaned = str(bundle_name or "").strip()
    if not cleaned:
        return None
    normalized = cleaned.replace("_", "-") if "_" in cleaned else cleaned
    for spec in load_extra_plugin_dalton_specs(environ):
        candidates = {
            spec.plugin_name,
            spec.plugin_name.replace("_", "-"),
            spec.dir_name,
            spec.dir_name.replace("_", "-"),
        }
        if cleaned in candidates or normalized in candidates:
            return spec
    return None


def find_extra_plugin_by_mcp_server(
    server_name: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec owning ``server_name``."""
    cleaned = str(server_name or "").strip()
    if not cleaned:
        return None
    if cleaned in builtin_bundled_mcp_server_names() or cleaned in agent_config_mcp_server_names(environ):
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if spec.server_name_conflict:
            continue
        if cleaned in spec.mcp_servers:
            return spec
    return None


def find_extra_plugin_by_route_id(
    route_id: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec owning research-connector or data-map route ``route_id``."""
    cleaned = str(route_id or "").strip().lower()
    if not cleaned:
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if spec.research_connector is not None and spec.research_connector.route_id == cleaned:
            return spec
        if spec.data_map is not None and spec.data_map.id == cleaned:
            return spec
    return None


def resolve_bundled_server_env_defaults() -> dict[str, str]:
    """Return profile-aware connector URL defaults unified with backend research-host resolution."""
    from src.dalton.settings import (
        get_dalton_discord_history_mcp_url,
        get_dalton_research_host_base_url,
        resolve_connector_env_defaults,
    )

    env_defaults = dict(resolve_connector_env_defaults())
    env_defaults["DALTON_DISCORD_HISTORY_MCP_URL"] = get_dalton_discord_history_mcp_url()
    resolved_rh = get_dalton_research_host_base_url()
    if resolved_rh:
        normalized = resolved_rh.rstrip("/")
        env_defaults["DALTON_RESEARCH_HOST_URL"] = normalized
        env_defaults["DALTON_RESEARCH_HOST_BASE_URL"] = normalized
    return env_defaults


def expand_bundled_server_value(
    value: Any,
    defaults: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
) -> Any:
    """Recursively expand ``${VAR}`` placeholders with profile-aware defaults and resolved overrides."""
    if isinstance(value, str):
        if (defaults or overrides) and "${" in value:

            def _sub(match: re.Match[str]) -> str:
                var = match.group(1)
                if overrides and var in overrides and overrides[var]:
                    return overrides[var]
                env_val = os.getenv(var)
                if env_val is not None and env_val != "":
                    return env_val
                if defaults and var in defaults:
                    return defaults[var]
                return match.group(0)

            value = re.sub(r"\$\{([^}]+)\}", _sub, value)
        from harness.config.file_utils import substitute_env_vars

        return substitute_env_vars(value)
    if isinstance(value, list):
        return [expand_bundled_server_value(v, defaults, overrides=overrides) for v in value]
    if isinstance(value, dict):
        return {k: expand_bundled_server_value(v, defaults, overrides=overrides) for k, v in value.items()}
    return value


def build_bundled_server_transport_kwargs(
    server_key: str,
    transport: str,
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    """Expand transport fields and inject capability-gated env switches (e.g. ``DALTON_SEC_EXTENDED_TOOLS``)."""
    from src.dalton.capabilities import is_batch3_connectors_enabled
    from src.dalton.settings import get_dalton_research_host_base_url

    env_defaults = resolve_bundled_server_env_defaults()
    resolved_rh = get_dalton_research_host_base_url()
    url_overrides: dict[str, str] = {}
    if resolved_rh:
        normalized_rh = resolved_rh.rstrip("/")
        url_overrides["DALTON_RESEARCH_HOST_URL"] = normalized_rh
        url_overrides["DALTON_RESEARCH_HOST_BASE_URL"] = normalized_rh
    if transport == "stdio":
        env_map = expand_bundled_server_value(dict(entry.get("env") or {}), env_defaults, overrides=url_overrides)
        if server_key == "dalton_sec" and is_batch3_connectors_enabled():
            env_map.setdefault("DALTON_SEC_EXTENDED_TOOLS", "1")
        return {
            "command": expand_bundled_server_value(entry.get("command"), env_defaults, overrides=url_overrides),
            "args": expand_bundled_server_value(list(entry.get("args") or []), env_defaults, overrides=url_overrides),
            "env": env_map,
        }
    return {
        "url": expand_bundled_server_value(entry.get("url"), env_defaults, overrides=url_overrides),
        "headers": expand_bundled_server_value(dict(entry.get("headers") or {}), env_defaults, overrides=url_overrides),
    }


def should_skip_unmounted_partial_override(fields: Mapping[str, Any]) -> bool:
    """Return True when a YAML MCP override lacks command/url because its extra plugin is not mounted."""
    if "command" not in fields and "url" not in fields:
        logger.debug("Skipping partial MCP override for unmounted server %r", fields.get("name"))
        return True
    return False


@dataclass(frozen=True)
class BackendExtensions:
    """Backend tool registrations and FastAPI routers exported by ``plugins/*/backend/extensions.py``."""

    tools: tuple[Any, ...] = ()
    routers: tuple[Any, ...] = ()


@lru_cache(maxsize=1)
def _load_backend_extensions_cached(plugins_root: Path) -> BackendExtensions:
    tools: list[Any] = []
    routers: list[Any] = []
    for ext_path in sorted(plugins_root.glob("*/backend/extensions.py")):
        mod = importlib.import_module(f"plugins.{ext_path.parents[1].name}.backend.extensions")
        tools.extend(mod.TOOL_REGISTRATIONS)
        routers.extend(mod.ROUTERS)
    return BackendExtensions(tools=tuple(tools), routers=tuple(routers))


def load_backend_extensions() -> BackendExtensions:
    """Discover ``*/backend/extensions.py`` under the repo ``plugins/`` root.

    Returns empty ``BackendExtensions`` in core profile (``src.dalton.profile.is_core_profile``).
    Any import or missing-export error in an existing file propagates directly.
    """
    from src.dalton.profile import is_core_profile

    if is_core_profile():
        return BackendExtensions()
    return _load_backend_extensions_cached(_BUILTIN_PLUGINS_DIR)


_BOT_PRESET_LOCALES: tuple[str, ...] = ("zh-CN", "en-US")


def _validate_bilingual_map(
    raw: Any,
    field_name: str,
) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{field_name} must be a bilingual mapping")
    result: dict[str, str] = {}
    for loc in _BOT_PRESET_LOCALES:
        val = raw.get(loc)
        if not isinstance(val, str):
            raise ValueError(f"{field_name}[{loc!r}] must be a string")
        cleaned = val.strip()
        if not cleaned:
            raise ValueError(f"{field_name}[{loc!r}] must be non-empty")
        result[loc] = cleaned
    return result


def _validate_bot_preset(raw: Any) -> dict[str, Any]:
    from src.server.models.bot import BotCreateIn, BotSettings

    if not isinstance(raw, Mapping):
        raise ValueError("preset entry must be a JSON object")

    raw_id = raw.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError("preset 'id' must be a non-empty string")
    preset_id = raw_id.strip()

    name_map = _validate_bilingual_map(raw.get("name"), "name")
    summary_map = _validate_bilingual_map(raw.get("summary"), "summary")
    description_map = _validate_bilingual_map(raw.get("description"), "description")

    remaining = {
        k: v
        for k, v in raw.items()
        if k not in ("id", "name", "summary", "description")
    }
    for forbidden in ("reach", "workspace_id", "settings", "keeps_description"):
        if forbidden in remaining:
            raise ValueError(f"preset must not declare {forbidden!r}")

    settings_data: dict[str, Any] = {}
    for style_key in ("work_style", "reply_style"):
        if style_key in remaining:
            settings_data[style_key] = remaining.pop(style_key)

    settings_obj = BotSettings.model_validate(settings_data) if settings_data else BotSettings()

    validated_names: dict[str, str] = {}
    validated_descriptions: dict[str, str] = {}
    validated: BotCreateIn | None = None
    for loc in _BOT_PRESET_LOCALES:
        validated = BotCreateIn.model_validate(
            {
                **remaining,
                "name": name_map[loc],
                "description": description_map[loc],
                "settings": settings_obj,
            }
        )
        validated_names[loc] = validated.name
        validated_descriptions[loc] = validated.description

    assert validated is not None
    return {
        "id": preset_id,
        "handle": validated.handle,
        "name": validated_names,
        "summary": summary_map,
        "description": validated_descriptions,
        "work_style": settings_obj.work_style,
        "reply_style": settings_obj.reply_style,
    }


def load_declared_bot_presets() -> list[dict[str, Any]]:
    """Read and validate ``extensions['ai.dalton']['bot_presets']`` from enabled bundles.

    Consumes ``harness.config.plugins.bundles_on_disk()`` directly (which already
    merges extra plugin dirs and applies ``is_bundled_plugin_enabled_by_capability``).
    Presets always create all-workspace bots; invalid entries are logged and skipped
    so the capabilities endpoint never fails.
    """
    from harness.config.plugins import bundles_on_disk

    presets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for bundle in bundles_on_disk():
        if not isinstance(bundle.manifest, Mapping):
            continue
        bundle_name = bundle.package or bundle.name
        extensions = bundle.manifest.get("extensions")
        if not isinstance(extensions, Mapping):
            continue
        dalton_ext = extensions.get(DALTON_EXTENSION_NAMESPACE)
        if not isinstance(dalton_ext, Mapping):
            continue
        raw_presets = dalton_ext.get("bot_presets")
        if raw_presets is None:
            continue
        if not isinstance(raw_presets, list):
            logger.warning(
                "Skipping bot_presets in bundle %r: expected list, got %s",
                bundle_name,
                type(raw_presets).__name__,
            )
            continue
        for idx, raw_entry in enumerate(raw_presets):
            try:
                validated = _validate_bot_preset(raw_entry)
            except Exception as exc:
                logger.warning(
                    "Skipping invalid bot preset in bundle %r (index %d): %s",
                    bundle_name,
                    idx,
                    exc,
                )
                continue
            preset_id = validated["id"]
            if preset_id in seen_ids:
                logger.warning(
                    "Skipping duplicate bot preset id %r in bundle %r (index %d)",
                    preset_id,
                    bundle_name,
                    idx,
                )
                continue
            seen_ids.add(preset_id)
            presets.append(validated)
    return presets


# ---------------------------------------------------------------------------
# Unified PluginIndex (M8 / M9) — covers built-in plugins/ + extra plugins
# ---------------------------------------------------------------------------

_VALID_CONNECTOR_TIERS: frozenset[str] = frozenset({"research_host", "direct", "mcp_gateway"})
_VALID_DATA_MAP_CATEGORIES: frozenset[str] = frozenset({"research", "finance", "macro", "community"})
_VALID_PROBE_TARGETS: frozenset[str] = frozenset({"research_host", "dalton_macro", "dalton_sec"})
_RESERVED_CORE_ROUTE_IDS: frozenset[str] = frozenset({"all", "federated"})
_EMPTY_PROBE_ARGS: Mapping[str, Any] = MappingProxyType({})


@dataclass(frozen=True)
class DataMapProbeSpec:
    """Declarative health probe specification for a ``data_map`` entry."""

    target: str = "research_host"
    operation: str = ""
    args: Mapping[str, Any] = _EMPTY_PROBE_ARGS
    window_days: int | None = None
    unprobed_reason: str | None = None


@dataclass(frozen=True)
class PluginDataMapEntry:
    """One normalized ``data_map`` entry declared under ``extensions['ai.dalton']``."""

    id: str
    category: str
    title: str
    rules: str
    description: str
    include_in_all: bool = False
    order: int = 1000
    core_section2: bool = True
    probe: DataMapProbeSpec | None = None


@dataclass(frozen=True)
class PluginResearchConnectorSpec:
    """Normalized ``research_connector`` block under ``extensions['ai.dalton']``."""

    route_id: str
    server_name: str = ""
    role: str = ""
    supplemental: bool = False
    prefixes: tuple[str, ...] = ()
    probe_operation: str = "list"
    image_source: bool = False
    entrypoint: Path | None = None
    external_readable: bool | None = None
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    required_any_tools: tuple[str, ...] = ()
    route_aliases: tuple[str, ...] = ()
    source_requires_host: bool = False


@dataclass(frozen=True)
class PluginMcpGatewaySpec:
    """Normalized ``mcp_gateway`` block under ``extensions['ai.dalton']``."""

    entrypoint: Path | None = None
    register_function: str = "register_mcp_gateway_tools"
    extra_sources: tuple[str, ...] = ()
    readable_library_prefixes: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True)
class PluginDeclaration:
    """Parsed bundle declaration for one built-in or extra plugin directory."""

    plugin_name: str
    dir_name: str
    plugin_dir: Path
    is_builtin: bool
    has_dalton_extension: bool = False
    manifest_readable: bool = True
    capability_declared: bool = False
    capabilities: tuple[str, ...] | None = None
    enabled_env: str | None = None
    everflow_default: bool = True
    connector_tier: str = "direct"
    trusted_provenance_servers: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    required_any_tools: tuple[str, ...] = ()
    research_connector: PluginResearchConnectorSpec | None = None
    data_map: tuple[PluginDataMapEntry, ...] = ()
    image_source: bool = False
    image_source_id: str = ""
    mcp_gateway: PluginMcpGatewaySpec | None = None
    bot_presets: tuple[Mapping[str, Any], ...] = ()
    invalid_reason: str | None = None
    conflict_reason: str | None = None

    @property
    def is_valid(self) -> bool:
        return self.invalid_reason is None and self.conflict_reason is None

    @property
    def effective_image_source_id(self) -> str:
        enabled = self.image_source or (
            self.research_connector is not None and self.research_connector.image_source
        )
        if not enabled:
            return ""
        return self.image_source_id or (
            self.research_connector.route_id if self.research_connector is not None else ""
        )


@dataclass(frozen=True)
class PluginIndex:
    """Unified, conflict-resolved index of built-in and extra plugin declarations."""

    declarations: tuple[PluginDeclaration, ...]
    by_dir: Mapping[Path, PluginDeclaration]
    by_bundle_name: Mapping[str, PluginDeclaration]
    by_mcp_server: Mapping[str, PluginDeclaration]
    by_route_id: Mapping[str, PluginDeclaration]
    by_route_alias: Mapping[str, tuple[PluginDeclaration, ...]]
    by_data_map_id: Mapping[str, tuple[PluginDeclaration, PluginDataMapEntry]]
    pre_claimed_servers: frozenset[str] = frozenset()

    def valid_declarations(
        self,
        *,
        builtin_only: bool = False,
        extra_only: bool = False,
        dalton_only: bool = False,
    ) -> tuple[PluginDeclaration, ...]:
        out: list[PluginDeclaration] = []
        for decl in self.declarations:
            if not decl.is_valid:
                continue
            if builtin_only and not decl.is_builtin:
                continue
            if extra_only and decl.is_builtin:
                continue
            if dalton_only and not decl.has_dalton_extension:
                continue
            out.append(decl)
        return tuple(out)

    def get_by_path(self, path: Path | str) -> PluginDeclaration | None:
        return self.by_dir.get(Path(path).resolve())

    def get_by_bundle_name(self, name: str | None) -> PluginDeclaration | None:
        cleaned = str(name or "").strip()
        return self.by_bundle_name.get(cleaned) if cleaned else None

    def get_by_mcp_server(self, server_name: str | None) -> PluginDeclaration | None:
        cleaned = str(server_name or "").strip()
        if not cleaned:
            return None
        return self.by_mcp_server.get(cleaned)

    def get_by_route_id(self, route_id: str | None) -> PluginDeclaration | None:
        cleaned = str(route_id or "").strip().lower()
        if not cleaned:
            return None
        return self.by_route_id.get(cleaned)

    def get_by_route_alias(self, alias: str | None) -> tuple[PluginDeclaration, ...]:
        cleaned = str(alias or "").strip().lower()
        if not cleaned:
            return ()
        return self.by_route_alias.get(cleaned, ())

    def get_data_map_entry(
        self, route_id: str | None
    ) -> tuple[PluginDeclaration, PluginDataMapEntry] | None:
        cleaned = str(route_id or "").strip().lower()
        if not cleaned:
            return None
        return self.by_data_map_id.get(cleaned)

    def all_data_map_entries(self) -> tuple[tuple[PluginDeclaration, PluginDataMapEntry], ...]:
        items = list(self.by_data_map_id.values())
        items.sort(key=lambda pair: (pair[1].order, pair[1].id))
        return tuple(items)

    def trusted_provenance_servers(self) -> frozenset[str]:
        return frozenset(
            srv
            for srv, owner in self.by_mcp_server.items()
            if owner.is_valid
            and owner.has_dalton_extension
            and srv in owner.trusted_provenance_servers
        )

    def image_source_ids(self) -> frozenset[str]:
        ids: set[str] = set()
        for decl in self.declarations:
            if decl.is_valid and decl.has_dalton_extension:
                src_id = decl.effective_image_source_id
                if src_id:
                    ids.add(src_id)
        return frozenset(ids)

    def required_any_tools_map(self) -> dict[str, frozenset[str]]:
        result: dict[str, frozenset[str]] = {}
        for decl in self.declarations:
            if not (decl.is_valid and decl.has_dalton_extension and decl.required_any_tools):
                continue
            server_name = (
                decl.research_connector.server_name
                if decl.research_connector is not None and decl.research_connector.server_name
                else (decl.mcp_servers[0] if len(decl.mcp_servers) == 1 else "")
            )
            if server_name and self.by_mcp_server.get(server_name) is decl:
                result[server_name] = frozenset(decl.required_any_tools)
        return result


def evaluate_declaration_switch(
    decl: PluginDeclaration,
    *,
    active_capabilities: frozenset[Any] | None = None,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Evaluate a declaration's single-layer switch (capability OR enabled_env/everflow_default).

    When ``capability`` is declared, ``enabled_env`` and ``everflow_default`` are ignored.
    """
    if not decl.is_valid:
        return False
    if not decl.has_dalton_extension:
        # Built-ins without a declaration keep upstream loading; an undeclared extra stays off (design §2.2).
        return decl.is_builtin

    env = os.environ if environ is None else environ

    if decl.capability_declared:
        if decl.capabilities is None:
            return decl.is_builtin
        if active_capabilities is None:
            from src.dalton.capabilities import effective_capabilities

            active = effective_capabilities(profile=profile, environ=environ)
        else:
            active = active_capabilities
        active_values = {c.value if hasattr(c, "value") else str(c) for c in active}
        return any(cap in active_values for cap in decl.capabilities)

    from src.dalton.profile import (
        FALSY_ENV_VALUES,
        DeploymentProfile,
        parse_env_bool,
        resolve_profile,
    )

    if decl.enabled_env:
        raw_override = env.get(decl.enabled_env)
        if raw_override is not None and raw_override.strip():
            cleaned = raw_override.strip().lower()
            if parse_env_bool(cleaned):
                return True
            if cleaned in FALSY_ENV_VALUES:
                return False
            logger.warning(
                "Unrecognized boolean value for %s; treating plugin %r as disabled (fail-closed).",
                decl.enabled_env,
                decl.plugin_name,
            )
            return False

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    if active_profile is DeploymentProfile.CORE:
        return False
    return bool(decl.everflow_default)


def _valid_capability_values() -> frozenset[str]:
    from src.dalton.capabilities import CapabilityId

    return frozenset(cap.value for cap in CapabilityId)


def _read_json_object_strict(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Wrap ``_read_json_object`` to distinguish absent files ``(None, True)`` from unreadable/non-dict ``(None, False)``."""
    if not path.exists():
        return None, True
    doc = _read_json_object(path)
    return doc, doc is not None


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _resolve_gateway_entrypoint(plugin_dir: Path, rel_entry: str) -> Path | None:
    cleaned = str(rel_entry or "connector_tools.py").strip()
    if not cleaned:
        return None
    root = plugin_dir.resolve()
    candidate = (root / cleaned).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        logger.warning(
            "Plugin %s declared mcp_gateway.entrypoint outside plugin dir: %s",
            plugin_dir.name,
            rel_entry,
        )
        return None
    return candidate if candidate.is_file() else None


def _parse_readable_library_prefixes(raw: Any) -> tuple[tuple[str, str | None], ...]:
    if not isinstance(raw, Mapping):
        return ()
    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for pref_raw, cap_raw in raw.items():
        if not isinstance(pref_raw, str):
            continue
        pref = pref_raw.strip().rstrip(":").lower()
        if not pref or pref == "image" or pref in seen:
            continue
        cap = str(cap_raw).strip().lower() if isinstance(cap_raw, str) and cap_raw.strip() else None
        seen.add(pref)
        out.append((pref, cap))
    return tuple(out)


def _parse_data_map_probe(
    raw_probe: Any,
    rc_spec: PluginResearchConnectorSpec | None,
) -> tuple[DataMapProbeSpec | None, str | None]:
    if raw_probe is None:
        if rc_spec is not None:
            return (
                DataMapProbeSpec(
                    target="research_host",
                    operation=rc_spec.probe_operation or "list",
                    args=MappingProxyType({"limit": 1}),
                ),
                None,
            )
        return None, None
    if not isinstance(raw_probe, Mapping):
        return None, "data_map.probe must be an object"

    raw_target = raw_probe.get("target")
    if raw_target is None or (isinstance(raw_target, str) and not raw_target.strip()):
        target = "research_host"
    elif isinstance(raw_target, str) and raw_target.strip().lower() in _VALID_PROBE_TARGETS:
        target = raw_target.strip().lower()
    else:
        return None, f"invalid data_map.probe.target {raw_target!r}"

    raw_unprobed = raw_probe.get("unprobed_reason")
    if raw_unprobed is not None and not isinstance(raw_unprobed, str):
        return None, "data_map.probe.unprobed_reason must be a string"
    unprobed_reason = raw_unprobed.strip() if isinstance(raw_unprobed, str) and raw_unprobed.strip() else None

    raw_op = raw_probe.get("operation")
    if raw_op is not None and not isinstance(raw_op, str):
        return None, "data_map.probe.operation must be a string"
    operation = raw_op.strip() if isinstance(raw_op, str) else ""
    if target == "research_host" and not unprobed_reason and not operation:
        return None, "data_map.probe.operation is required when target == 'research_host' and unprobed_reason is unset"

    raw_args = raw_probe.get("args")
    if raw_args is None:
        args_map: Mapping[str, Any] = _EMPTY_PROBE_ARGS
    elif isinstance(raw_args, Mapping):
        args_map = MappingProxyType(dict(raw_args))
    else:
        return None, "data_map.probe.args must be an object"

    raw_window = raw_probe.get("window_days")
    if raw_window is None:
        window_days: int | None = None
    elif isinstance(raw_window, int) and not isinstance(raw_window, bool) and raw_window > 0:
        window_days = raw_window
    else:
        return None, f"data_map.probe.window_days must be a positive integer, got {raw_window!r}"

    return (
        DataMapProbeSpec(
            target=target,
            operation=operation,
            args=args_map,
            window_days=window_days,
            unprobed_reason=unprobed_reason,
        ),
        None,
    )


def _parse_data_map_entries(
    raw_dm: Any,
    rc_spec: PluginResearchConnectorSpec | None,
) -> tuple[tuple[PluginDataMapEntry, ...], str | None]:
    if raw_dm is None:
        return (), None
    if isinstance(raw_dm, Mapping):
        raw_list: list[Any] = [raw_dm]
    elif isinstance(raw_dm, list):
        raw_list = raw_dm
    else:
        return (), "data_map must be an object or list of objects"

    entries: list[PluginDataMapEntry] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_list):
        if not isinstance(item, Mapping):
            return (), f"data_map[{idx}] must be an object"
        raw_id = item.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            dm_id = raw_id.strip().lower()
        elif raw_id is None and len(raw_list) == 1 and rc_spec is not None and rc_spec.route_id:
            dm_id = rc_spec.route_id
        else:
            return (), f"data_map[{idx}] missing valid id"
        if dm_id in seen_ids:
            return (), f"duplicate data_map id {dm_id!r} in same bundle"
        seen_ids.add(dm_id)

        raw_cat = item.get("category")
        if not isinstance(raw_cat, str) or raw_cat.strip().lower() not in _VALID_DATA_MAP_CATEGORIES:
            return (), f"data_map[{dm_id!r}] invalid category {raw_cat!r}"
        category = raw_cat.strip().lower()

        raw_title = item.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            return (), f"data_map[{dm_id!r}] missing non-empty title"
        title = raw_title.strip()

        if "rules" not in item:
            return (), f"data_map[{dm_id!r}] missing rules"
        raw_rules = item.get("rules")
        if isinstance(raw_rules, str):
            rules = raw_rules.strip()
        elif isinstance(raw_rules, Sequence) and not isinstance(raw_rules, (bytes, bytearray)):
            rules = _normalize_rules_field(raw_rules)
        else:
            return (), f"data_map[{dm_id!r}] invalid rules type"

        raw_desc = item.get("description")
        if not isinstance(raw_desc, str) or not raw_desc.strip():
            return (), f"data_map[{dm_id!r}] missing non-empty description"
        description = raw_desc.strip()

        include_in_all = bool(item.get("include_in_all", False))

        raw_order = item.get("order")
        if raw_order is None:
            order = 1000
        elif isinstance(raw_order, int) and not isinstance(raw_order, bool):
            order = raw_order
        else:
            return (), f"data_map[{dm_id!r}] order must be an integer"

        core_section2 = bool(item.get("core_section2", True))

        probe_spec, probe_err = _parse_data_map_probe(item.get("probe"), rc_spec)
        if probe_err is not None:
            return (), f"data_map[{dm_id!r}]: {probe_err}"

        entries.append(
            PluginDataMapEntry(
                id=dm_id,
                category=category,
                title=title,
                rules=rules,
                description=description,
                include_in_all=include_in_all,
                order=order,
                core_section2=core_section2,
                probe=probe_spec,
            )
        )
    return tuple(entries), None


def _parse_plugin_declaration(
    plugin_dir: Path,
    *,
    is_builtin: bool,
    valid_caps: frozenset[str],
) -> PluginDeclaration:
    resolved_dir = plugin_dir.resolve()
    dir_name = plugin_dir.name

    manifest, manifest_ok = _read_json_object_strict(resolved_dir / "plugin.json")
    mcp_doc, mcp_ok = _read_json_object_strict(resolved_dir / "mcp.json")

    raw_name = manifest.get("name") if isinstance(manifest, Mapping) else None
    plugin_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else dir_name

    mcp_names: list[str] = []
    seen_mcp: set[str] = set()
    mcp_invalid = False
    if mcp_doc is not None and "mcpServers" in mcp_doc and mcp_doc["mcpServers"] is not None:
        if isinstance(mcp_doc["mcpServers"], Mapping):
            for srv_key in mcp_doc["mcpServers"]:
                if isinstance(srv_key, str) and srv_key.strip():
                    cleaned = srv_key.strip()
                    if cleaned not in seen_mcp:
                        seen_mcp.add(cleaned)
                        mcp_names.append(cleaned)
        else:
            mcp_invalid = True

    if not manifest_ok or not mcp_ok or mcp_invalid:
        reason = (
            "unreadable plugin.json"
            if not manifest_ok
            else ("unreadable mcp.json" if not mcp_ok else "invalid mcpServers in mcp.json")
        )
        return PluginDeclaration(
            plugin_name=plugin_name,
            dir_name=dir_name,
            plugin_dir=resolved_dir,
            is_builtin=is_builtin,
            has_dalton_extension=False,
            manifest_readable=False,
            mcp_servers=tuple(mcp_names),
            invalid_reason=reason,
        )

    extensions = manifest.get("extensions") if isinstance(manifest, Mapping) else None
    has_ext_key = isinstance(extensions, Mapping) and DALTON_EXTENSION_NAMESPACE in extensions
    if not has_ext_key:
        return PluginDeclaration(
            plugin_name=plugin_name,
            dir_name=dir_name,
            plugin_dir=resolved_dir,
            is_builtin=is_builtin,
            has_dalton_extension=False,
            manifest_readable=True,
            mcp_servers=tuple(mcp_names),
        )

    assert isinstance(extensions, Mapping)
    dalton_ext = extensions.get(DALTON_EXTENSION_NAMESPACE)
    if not isinstance(dalton_ext, Mapping) or not dalton_ext:
        logger.warning(
            "Plugin %r has invalid or empty extensions[%r]; treating as disabled.",
            plugin_name,
            DALTON_EXTENSION_NAMESPACE,
        )
        return PluginDeclaration(
            plugin_name=plugin_name,
            dir_name=dir_name,
            plugin_dir=resolved_dir,
            is_builtin=is_builtin,
            has_dalton_extension=True,
            manifest_readable=True,
            mcp_servers=tuple(mcp_names),
            invalid_reason="extensions['ai.dalton'] must be a non-empty object",
        )

    def _invalid(reason: str) -> PluginDeclaration:
        logger.warning("Plugin %r (%s) invalid ai.dalton declaration: %s", plugin_name, resolved_dir, reason)
        return PluginDeclaration(
            plugin_name=plugin_name,
            dir_name=dir_name,
            plugin_dir=resolved_dir,
            is_builtin=is_builtin,
            has_dalton_extension=True,
            manifest_readable=True,
            mcp_servers=tuple(mcp_names),
            invalid_reason=reason,
        )

    # 1. Capability / single-layer switch parsing
    capability_declared = "capability" in dalton_ext
    capabilities: tuple[str, ...] | None = None
    enabled_env: str | None = None
    everflow_default = True

    if capability_declared:
        raw_cap = dalton_ext.get("capability")
        if raw_cap is None:
            if not is_builtin:
                return _invalid("extra plugin must not declare capability: null")
            capabilities = None
        elif isinstance(raw_cap, str):
            cleaned_cap = raw_cap.strip()
            if cleaned_cap not in valid_caps:
                return _invalid(f"unknown capability {raw_cap!r}")
            capabilities = (cleaned_cap,)
        elif isinstance(raw_cap, list):
            if not raw_cap:
                return _invalid("capability list must be non-empty")
            parsed_caps: list[str] = []
            seen_caps: set[str] = set()
            for item in raw_cap:
                if not isinstance(item, str) or item.strip() not in valid_caps:
                    return _invalid(f"unknown capability in list: {item!r}")
                cleaned_item = item.strip()
                if cleaned_item not in seen_caps:
                    seen_caps.add(cleaned_item)
                    parsed_caps.append(cleaned_item)
            capabilities = tuple(parsed_caps)
        else:
            return _invalid(f"invalid capability value {raw_cap!r}")
        # Single-layer switch: ignore enabled_env and everflow_default when capability is declared.
        enabled_env = None
        everflow_default = False
    else:
        raw_env = dalton_ext.get("enabled_env")
        enabled_env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None
        everflow_default = bool(dalton_ext.get("everflow_default", True))

    # 2. connector_tier
    raw_tier = dalton_ext.get("connector_tier")
    if raw_tier is None or (isinstance(raw_tier, str) and not raw_tier.strip()):
        connector_tier = "direct"
    elif isinstance(raw_tier, str) and raw_tier.strip().lower() in _VALID_CONNECTOR_TIERS:
        connector_tier = raw_tier.strip().lower()
    else:
        return _invalid(f"invalid connector_tier {raw_tier!r}")

    # 3. trusted_provenance_servers (must belong to bundle's mcp.json)
    raw_trusted = _parse_str_tuple(dalton_ext.get("trusted_provenance_servers"))
    trusted_servers: list[str] = []
    for srv in raw_trusted:
        if srv in seen_mcp:
            trusted_servers.append(srv)
        else:
            logger.warning(
                "Plugin %r declared trusted_provenance_servers entry %r not in its mcp.json; ignoring.",
                plugin_name,
                srv,
            )

    # 4. research_connector
    rc_spec: PluginResearchConnectorSpec | None = None
    conflict_reason: str | None = None
    raw_rc = dalton_ext.get("research_connector")
    if raw_rc is not None:
        if not isinstance(raw_rc, Mapping):
            return _invalid("research_connector must be an object")
        route_id = str(raw_rc.get("route_id") or "").strip().lower()
        if not route_id:
            return _invalid("research_connector.route_id must be a non-empty string")
        explicit_srv = str(raw_rc.get("server_name") or "").strip()
        if explicit_srv:
            server_name = explicit_srv
        elif len(mcp_names) == 1:
            server_name = mcp_names[0]
        else:
            server_name = ""
        if server_name and server_name not in seen_mcp:
            conflict_reason = (
                f"research_connector.server_name {server_name!r} is not declared in bundle mcp.json"
            )
            logger.warning("Plugin %r: %s; treating as disabled.", plugin_name, conflict_reason)

        role = str(raw_rc.get("role") or "").strip().lower()
        prefixes = _parse_str_tuple(raw_rc.get("prefixes"), strip_colon=True)
        probe_op = str(raw_rc.get("probe_operation") or "list").strip() or "list"
        rc_image_source = bool(raw_rc.get("image_source", dalton_ext.get("image_source", False)))
        entrypoint_path = resolved_dir / "connector.py"
        entrypoint = entrypoint_path if entrypoint_path.is_file() else None
        raw_ext_readable = raw_rc.get("external_readable")
        declared_ext_readable = raw_ext_readable if isinstance(raw_ext_readable, bool) else None
        rc_required_tools = _parse_str_tuple(raw_rc.get("required_any_tools"))
        route_aliases = tuple(
            alias.lower() for alias in _parse_str_tuple(raw_rc.get("route_aliases"))
        )
        rc_spec = PluginResearchConnectorSpec(
            route_id=route_id,
            server_name=server_name,
            role=role,
            supplemental=bool(raw_rc.get("supplemental", False)),
            prefixes=prefixes,
            probe_operation=probe_op,
            image_source=rc_image_source,
            entrypoint=entrypoint,
            external_readable=declared_ext_readable,
            label_zh=str(raw_rc.get("label_zh") or "").strip(),
            label_en=str(raw_rc.get("label_en") or "").strip(),
            description_zh=str(raw_rc.get("description_zh") or "").strip(),
            description_en=str(raw_rc.get("description_en") or "").strip(),
            required_any_tools=rc_required_tools,
            route_aliases=route_aliases,
            source_requires_host=bool(raw_rc.get("source_requires_host", False)),
        )

    # 5. required_any_tools (research_connector takes precedence; otherwise top-level)
    required_any_tools = (
        rc_spec.required_any_tools
        if rc_spec is not None and rc_spec.required_any_tools
        else _parse_str_tuple(dalton_ext.get("required_any_tools"))
    )

    # 6. data_map
    dm_entries, dm_err = _parse_data_map_entries(dalton_ext.get("data_map"), rc_spec)
    if dm_err is not None:
        return _invalid(dm_err)

    # 7. image_source / explicit image_source_id (fallback to route_id in effective_image_source_id)
    top_image_source = bool(dalton_ext.get("image_source", False))
    image_source_id = str(dalton_ext.get("image_source_id") or "").strip().lower()

    # 8. mcp_gateway (non-switch metadata only; top-level capability/enabled_env controls enablement)
    gw_spec: PluginMcpGatewaySpec | None = None
    raw_gw = dalton_ext.get("mcp_gateway")
    if raw_gw is not None:
        if not isinstance(raw_gw, Mapping):
            return _invalid("mcp_gateway must be an object")
        if raw_gw:
            gw_entry = _resolve_gateway_entrypoint(
                resolved_dir,
                str(raw_gw.get("entrypoint") or "connector_tools.py"),
            )
            gw_register = (
                str(raw_gw.get("register_function") or "register_mcp_gateway_tools").strip()
                or "register_mcp_gateway_tools"
            )
            gw_spec = PluginMcpGatewaySpec(
                entrypoint=gw_entry,
                register_function=gw_register,
                extra_sources=_parse_str_tuple(raw_gw.get("extra_sources")),
                readable_library_prefixes=_parse_readable_library_prefixes(
                    raw_gw.get("readable_library_prefixes")
                ),
            )

    # 9. bot_presets (reuse _validate_bot_preset)
    bot_presets: list[Mapping[str, Any]] = []
    raw_presets = dalton_ext.get("bot_presets")
    if raw_presets is not None:
        if not isinstance(raw_presets, list):
            logger.warning(
                "Skipping bot_presets in plugin %r: expected list, got %s",
                plugin_name,
                type(raw_presets).__name__,
            )
        else:
            seen_preset_ids: set[str] = set()
            for idx, raw_entry in enumerate(raw_presets):
                try:
                    validated = _validate_bot_preset(raw_entry)
                except Exception as exc:
                    logger.warning(
                        "Skipping invalid bot preset in plugin %r (index %d): %s",
                        plugin_name,
                        idx,
                        exc,
                    )
                    continue
                preset_id = validated["id"]
                if preset_id in seen_preset_ids:
                    logger.warning(
                        "Skipping duplicate bot preset id %r in plugin %r (index %d)",
                        preset_id,
                        plugin_name,
                        idx,
                    )
                    continue
                seen_preset_ids.add(preset_id)
                bot_presets.append(MappingProxyType(validated))

    return PluginDeclaration(
        plugin_name=plugin_name,
        dir_name=dir_name,
        plugin_dir=resolved_dir,
        is_builtin=is_builtin,
        has_dalton_extension=True,
        manifest_readable=True,
        capability_declared=capability_declared,
        capabilities=capabilities,
        enabled_env=enabled_env,
        everflow_default=everflow_default,
        connector_tier=connector_tier,
        trusted_provenance_servers=tuple(trusted_servers),
        mcp_servers=tuple(mcp_names),
        required_any_tools=required_any_tools,
        research_connector=rc_spec,
        data_map=dm_entries,
        image_source=top_image_source,
        image_source_id=image_source_id,
        mcp_gateway=gw_spec,
        bot_presets=tuple(bot_presets),
        conflict_reason=conflict_reason,
    )


def _bundle_name_variants(decl: PluginDeclaration) -> set[str]:
    variants: set[str] = set()
    for raw in (decl.dir_name, decl.plugin_name):
        if raw:
            variants.add(raw)
            variants.add(raw.replace("_", "-"))
            variants.add(raw.replace("-", "_"))
    return variants


def _primary_route_ids(decl: PluginDeclaration) -> set[str]:
    routes: set[str] = set()
    if decl.research_connector is not None and decl.research_connector.route_id:
        routes.add(decl.research_connector.route_id)
    for dm in decl.data_map:
        if dm.id:
            routes.add(dm.id)
    return routes


def _resolve_default_builtin_roots() -> tuple[Path, ...]:
    from harness.config.plugins import bundle_folders

    resolved: list[Path] = []
    seen: set[Path] = set()
    for folder in bundle_folders():
        if not folder.is_dir():
            continue
        r = folder.resolve()
        if r not in seen:
            seen.add(r)
            resolved.append(r)
    return tuple(resolved)


@lru_cache(maxsize=8)
def _load_builtin_declarations_cached(
    resolved_roots: tuple[Path, ...],
) -> tuple[PluginDeclaration, ...]:
    valid_caps = _valid_capability_values()
    found: dict[str, Path] = {}
    for root in resolved_roots:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError as exc:
            logger.warning("Plugin index cannot read built-in root %s: %s", root, exc)
            continue
        for sub in entries:
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            if not has_bundle_assets(sub):
                continue
            if sub.name not in found:
                found[sub.name] = sub.resolve()
    return tuple(
        _parse_plugin_declaration(found[name], is_builtin=True, valid_caps=valid_caps)
        for name in sorted(found)
    )


@lru_cache(maxsize=32)
def _build_plugin_index_cached(
    resolved_builtin_roots: tuple[Path, ...],
    extra_signature: tuple[tuple[Path, int, int, int], ...],
    pre_claimed_servers: frozenset[str],
) -> PluginIndex:
    valid_caps = _valid_capability_values()
    builtin_decls = _load_builtin_declarations_cached(resolved_builtin_roots)

    declarations: list[PluginDeclaration] = []
    by_dir: dict[Path, PluginDeclaration] = {}
    by_bundle_name: dict[str, PluginDeclaration] = {}
    by_mcp_server: dict[str, PluginDeclaration] = {}
    by_route_id: dict[str, PluginDeclaration] = {}
    by_route_alias_mut: dict[str, list[PluginDeclaration]] = {}
    by_data_map_id: dict[str, tuple[PluginDeclaration, PluginDataMapEntry]] = {}

    claimed_bundle_names: set[str] = set()
    # YAML-defined servers only fence extra plugins (built-ins keep their names, as before).
    claimed_servers: set[str] = set()
    claimed_route_ids: set[str] = set(_RESERVED_CORE_ROUTE_IDS)
    claimed_route_aliases: set[str] = set()

    def _register_winner(decl: PluginDeclaration) -> None:
        name_variants = _bundle_name_variants(decl)
        claimed_bundle_names.update(name_variants)
        for variant in name_variants:
            by_bundle_name.setdefault(variant, decl)
        for srv in decl.mcp_servers:
            if srv in claimed_servers:
                logger.warning(
                    "Plugin %r MCP server %r is already claimed by a higher-priority owner; skipping server ownership.",
                    decl.plugin_name,
                    srv,
                )
                continue
            claimed_servers.add(srv)
            by_mcp_server[srv] = decl
        for rid in _primary_route_ids(decl):
            claimed_route_ids.add(rid)
            by_route_id.setdefault(rid, decl)
        if decl.research_connector is not None:
            for alias in decl.research_connector.route_aliases:
                claimed_route_aliases.add(alias)
                by_route_alias_mut.setdefault(alias, []).append(decl)
        for dm in decl.data_map:
            by_data_map_id.setdefault(dm.id, (decl, dm))

    # Phase 1: Built-in roots claim names, MCP servers, and routes first.
    for decl in builtin_decls:
        declarations.append(decl)
        by_dir[decl.plugin_dir] = decl
        if decl.is_valid:
            _register_winner(decl)
        else:
            # Even an unreadable built-in reserves its dir name and parsed servers against extra hijacking.
            claimed_bundle_names.update(_bundle_name_variants(decl))
            claimed_servers.update(decl.mcp_servers)

    claimed_servers.update(pre_claimed_servers)

    # Phase 2: Extra plugins from DALTON_EXTRA_PLUGINS_DIR.
    for sub_dir, _pj_mtime, _mj_mtime, _conn_mtime in extra_signature:
        decl = _parse_plugin_declaration(sub_dir, is_builtin=False, valid_caps=valid_caps)
        if decl.is_valid:
            name_variants = _bundle_name_variants(decl)
            name_conflict = sorted(name_variants & claimed_bundle_names)
            server_conflict = [srv for srv in decl.mcp_servers if srv in claimed_servers]
            rc_srv = decl.research_connector.server_name if decl.research_connector is not None else ""
            if rc_srv and rc_srv in claimed_servers and rc_srv not in server_conflict:
                server_conflict.append(rc_srv)
            primary_routes = _primary_route_ids(decl)
            route_conflict = sorted(primary_routes & (claimed_route_ids | claimed_route_aliases))
            aliases = (
                set(decl.research_connector.route_aliases)
                if decl.research_connector is not None
                else set()
            )
            alias_conflict = sorted(aliases & (claimed_route_ids | primary_routes))

            if name_conflict:
                reason = f"bundle name conflict with higher-priority plugin: {', '.join(name_conflict)}"
                logger.warning("Extra plugin %r disabled: %s", decl.plugin_name, reason)
                decl = replace(decl, conflict_reason=reason)
            elif server_conflict:
                reason = f"MCP server conflict with higher-priority owner: {', '.join(server_conflict)}"
                logger.warning("Extra plugin %r disabled: %s", decl.plugin_name, reason)
                decl = replace(decl, conflict_reason=reason)
            elif route_conflict:
                reason = f"route_id conflict with higher-priority owner: {', '.join(route_conflict)}"
                logger.warning("Extra plugin %r disabled: %s", decl.plugin_name, reason)
                decl = replace(decl, conflict_reason=reason)
            elif alias_conflict:
                reason = f"route_aliases conflict with primary route_id: {', '.join(alias_conflict)}"
                logger.warning("Extra plugin %r disabled: %s", decl.plugin_name, reason)
                decl = replace(decl, conflict_reason=reason)

        declarations.append(decl)
        by_dir[decl.plugin_dir] = decl
        if decl.is_valid:
            _register_winner(decl)

    return PluginIndex(
        declarations=tuple(declarations),
        by_dir=MappingProxyType(by_dir),
        by_bundle_name=MappingProxyType(by_bundle_name),
        by_mcp_server=MappingProxyType(by_mcp_server),
        by_route_id=MappingProxyType(by_route_id),
        by_route_alias=MappingProxyType({k: tuple(v) for k, v in by_route_alias_mut.items()}),
        by_data_map_id=MappingProxyType(by_data_map_id),
        pre_claimed_servers=pre_claimed_servers,
    )


def load_plugin_index(
    *,
    environ: Mapping[str, str] | None = None,
    builtin_roots: Sequence[Path] | None = None,
    pre_claimed_servers: frozenset[str] | None = None,
) -> PluginIndex:
    """Build or return a cached ``PluginIndex`` over built-in ``plugins/`` and ``DALTON_EXTRA_PLUGINS_DIR``.

    Built-in roots are cached via ``lru_cache``; extra plugin directories are keyed by
    ``(sub_dir, plugin_json_mtime_ns, mcp_json_mtime_ns, connector_py_mtime_ns)``.
    """
    resolved_builtin = (
        tuple(Path(p).resolve() for p in builtin_roots)
        if builtin_roots is not None
        else _resolve_default_builtin_roots()
    )
    env = os.environ if environ is None else environ
    raw_extra = str(env.get("DALTON_EXTRA_PLUGINS_DIR") or "").strip()
    if raw_extra:
        resolved_roots = [
            str(p if p.is_absolute() else _REPO_ROOT / p)
            for entry in raw_extra.split(os.pathsep)
            if (cleaned := entry.strip())
            for p in (Path(cleaned).expanduser(),)
        ]
        extra_dirs = [
            d.resolve()
            for d in iter_extra_plugin_dirs({"DALTON_EXTRA_PLUGINS_DIR": os.pathsep.join(resolved_roots)})
        ]
    else:
        extra_dirs = []
    extra_sig = tuple(
        (
            sub_dir,
            _stat_mtime_ns(sub_dir / "plugin.json"),
            _stat_mtime_ns(sub_dir / "mcp.json"),
            _stat_mtime_ns(sub_dir / "connector.py"),
        )
        for sub_dir in extra_dirs
    )
    claimed = (
        agent_config_mcp_server_names(environ)
        if pre_claimed_servers is None
        else pre_claimed_servers
    )
    return _build_plugin_index_cached(resolved_builtin, extra_sig, claimed)


def clear_plugin_index_cache() -> None:
    """Clear both built-in and full ``PluginIndex`` caches."""
    _load_builtin_declarations_cached.cache_clear()
    _build_plugin_index_cached.cache_clear()
