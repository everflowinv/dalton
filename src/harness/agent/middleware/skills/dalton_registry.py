"""Dalton built-in skill registry definitions.

Merged into ``SKILL_REGISTRY`` at the end of ``registry.py`` via
``DALTON-HOOK(skills-registry)``. The skill list is the set of directories in
the deployed ``plugins/dalton/skills/`` (never a user workspace), and every
attribute comes from that skill's ``SKILL.md`` YAML frontmatter, read once at
import time. Fields this module reads besides ``description``:

- ``command``: slash command.
- ``depends_on_skills``: skills kept on (and synced) whenever this one loads.
- ``requires_capabilities``: deployment capabilities that must all be on.
- ``any_capabilities``: deployment capabilities where at least one must be on
  (mirrors ``src/dalton/tools/__init__.py``).
- ``feature``: feature flag key (as upstream ``market-watch``).
- ``tool_set``: switchable tool set whose tools this skill teaches (as upstream ``market-watch``).
- ``hidden``: activated programmatically only, out of listings.
- ``supersedes_upstream``: upstream skills this one replaces; they stay hidden.
- ``gated_upstream_skills``: upstream skills gated with ``UPSTREAM_RESEARCH_SKILLS``.
- ``visible_with_capabilities``: the skill is hidden unless one of these
  capabilities is on.
- ``profile_scope``: ``"finance"`` (default) or ``"platform"``; skills outside
  the active turn scope are withheld in ``turn_skill_registry()``.
A deployment plugin may change a skill for one profile with a
``plugins/<plugin>/skill_overrides.yaml`` file (``profile: <profile>`` plus
``skills: {<skill>: {...}}``), applied while ``src.dalton.profile`` resolves to
that profile. Its fields are ``requires_capabilities``, ``any_capabilities`` and
``visible_with_capabilities``; an override's
``requires_capabilities`` applies only when the skill's own
``requires_capabilities`` is non-empty. A release package that strips the
plugin strips its overrides.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from functools import partial
import logging
import re
from pathlib import Path
from types import MappingProxyType

import yaml

logger = logging.getLogger(__name__)

from src.dalton.bot_profiles import normalize_profile_scope
from src.dalton.capabilities import (
    CORE_CAPABILITY,
    CapabilityId,
    effective_capabilities,
    has_capability,
    is_capability_requirement_satisfied,
    runtime_switch_enabled,
)
from src.dalton.profile import resolve_profile

from .registry import SkillDefinition

# src/harness/agent/middleware/skills/dalton_registry.py -> repo root
DALTON_SKILLS_DIR: Path = (
    Path(__file__).resolve().parents[5] / "plugins" / "dalton" / "skills"
)

# Written into the Core release package (`TRIMMED_SKILLS_FILE` in
# scripts/standalone/release_exclusions.py): one name per line for each
# built-in skill the package trims. Absent from a full checkout.
def _read_release_trimmed_skills(skills_dir: Path) -> frozenset[str]:
    trimmed_file = skills_dir / ".release_trimmed"
    if not trimmed_file.is_file():
        return frozenset()
    return frozenset(
        line.strip()
        for line in trimmed_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


RELEASE_TRIMMED_FILE: Path = DALTON_SKILLS_DIR / ".release_trimmed"
_RELEASE_TRIMMED_SKILLS: frozenset[str] = _read_release_trimmed_skills(DALTON_SKILLS_DIR)

# DALTON-HOOK(skills-registry): per-profile skill overrides shipped by deployment plugins.
_SKILL_OVERRIDE_FILES: tuple[Path, ...] = tuple(
    sorted(DALTON_SKILLS_DIR.parents[1].glob("*/skill_overrides.yaml"))
)

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.DOTALL)

# DALTON-HOOK(skills-registry): derive upstream research bundle skills directly from Dalton plugin_loader.
from src.dalton.plugin_loader import upstream_research_bundle_skills

UPSTREAM_RESEARCH_BUNDLE_SKILLS: frozenset[str] = upstream_research_bundle_skills(
    plugins_dir=DALTON_SKILLS_DIR.parents[1]
)


def read_skill_frontmatter(name: str, *, skills_dir: Path = DALTON_SKILLS_DIR) -> dict:
    """Read and parse the YAML frontmatter of ``<skills_dir>/<name>/SKILL.md``."""
    skill_md = skills_dir / name / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"Missing Dalton SKILL.md for '{name}': {skill_md}")
    raw = skill_md.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(raw)
    if match is None:
        raise ValueError(f"Missing YAML frontmatter in {skill_md}")
    meta = yaml.safe_load(match.group(1))
    if not isinstance(meta, dict):
        raise ValueError(f"Invalid YAML frontmatter in {skill_md}")
    return meta


def read_skill_description(name: str, *, skills_dir: Path = DALTON_SKILLS_DIR) -> str:
    """Read and validate ``description`` from ``<skills_dir>/<name>/SKILL.md`` frontmatter."""
    skill_md = skills_dir / name / "SKILL.md"
    meta = read_skill_frontmatter(name, skills_dir=skills_dir)
    desc = meta.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise ValueError(f"Missing or empty 'description' in {skill_md}")
    return desc.strip()



def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _capabilities(raw: object) -> tuple[CapabilityId, ...]:
    return tuple(CapabilityId(value) for value in _str_tuple(raw))


_ALL_PROFILES = "*"


def _load_skill_overrides() -> dict[str, dict[str, dict]]:
    """``{profile: {skill: fields}}`` from every plugin ``skill_overrides.yaml``.

    An override file omitting ``profile`` applies to every profile (``"*"``).
    """
    out: dict[str, dict[str, dict]] = {}
    for path in _SKILL_OVERRIDE_FILES:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw_profile = data.get("profile")
        profile_key = str(raw_profile).strip() if raw_profile else _ALL_PROFILES
        skills = out.setdefault(profile_key, {})
        for name, fields in (data.get("skills") or {}).items():
            skills.setdefault(name, {}).update(fields or {})
    return out


_PROFILE_OVERRIDES: dict[str, dict[str, dict]] = _load_skill_overrides()
_OVERRIDDEN_SKILLS: frozenset[str] = frozenset(
    name for skills in _PROFILE_OVERRIDES.values() for name in skills
)


def _for_profile(name: str, meta: Mapping) -> Mapping:
    """*meta* with any global (``"*"``) and active-profile plugin overrides applied."""
    if name not in _OVERRIDDEN_SKILLS:
        return meta
    global_override = _PROFILE_OVERRIDES.get(_ALL_PROFILES, {}).get(name)
    profile_override = _PROFILE_OVERRIDES.get(resolve_profile().value, {}).get(name)
    if not global_override and not profile_override:
        return meta
    return {**meta, **(global_override or {}), **(profile_override or {})}


def _holds_only_caches(folder: Path) -> bool:
    """True when *folder* holds files and every one sits inside a ``__pycache__`` folder."""
    files = [f for f in folder.rglob("*") if f.is_file()]
    return bool(files) and all("__pycache__" in f.relative_to(folder).parts for f in files)


def loaded_dalton_skill_frontmatter(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> dict[str, dict]:
    """Return ``{skill name: SKILL.md frontmatter}`` for every skill directory in *skills_dir*.

    Only the deployed skills directory is scanned (DALTON-HOOK(skills-registry));
    a release package that strips a skill simply has no directory for it.
    """
    declared: dict[str, dict] = {}
    for path in sorted(skills_dir.iterdir()):
        if not path.is_dir() or path.name.startswith("."):
            continue
        # A skill removed from git can leave its ignored caches behind
        # (scripts/__pycache__); a folder holding nothing else is no skill.
        # Any other folder without SKILL.md still fails loud below.
        if not (path / "SKILL.md").is_file() and _holds_only_caches(path):
            logger.warning("Skipping leftover Dalton skill folder (caches only): %s", path)
            continue
        declared[path.name] = read_skill_frontmatter(path.name, skills_dir=skills_dir)
    return declared


_DECLARED: Mapping[str, dict] = MappingProxyType(loaded_dalton_skill_frontmatter())

# (skill_name, command, requires), from ``command`` / ``depends_on_skills``.
_DALTON_SKILL_SPECS: tuple[tuple[str, str | None, tuple[str, ...]], ...] = tuple(
    (name, meta.get("command") or None, _str_tuple(meta.get("depends_on_skills")))
    for name, meta in _DECLARED.items()
)

# Upstream skill -> superseding Dalton skill, derived from ``supersedes_upstream`` frontmatter.
SUPERSEDED_UPSTREAM_REPLACEMENTS: Mapping[str, str] = MappingProxyType(
    {
        upstream: name
        for name, meta in _DECLARED.items()
        for upstream in _str_tuple(meta.get("supersedes_upstream"))
    }
)

# Sub-file overrides where a superseded upstream skill's reference maps to a
# differently named file under the superseding Dalton skill.
SUPERSEDED_UPSTREAM_FILE_REPLACEMENTS: Mapping[tuple[str, str], str] = MappingProxyType(
    {
        ("research-conventions", "references/evidence.md"): "references/evidence-and-sources.md",
        ("research-conventions", "references/intake.md"): "references/writing.md",
        ("research-conventions", "references/judgment.md"): "references/risk-reward.md",
    }
)

# Upstream skills unconditionally hidden in every Dalton profile (both Core and
# Everflow) via `_superseded_gate`: the 19 research skills replaced by Dalton
# skills (``supersedes_upstream``) plus ``order-execution`` (Dalton never binds
# brokerage order tools in either profile; see ``DALTON-HOOK(hide-trading)``).
SUPERSEDED_UPSTREAM_SKILLS: frozenset[str] = frozenset(SUPERSEDED_UPSTREAM_REPLACEMENTS) | frozenset(
    {"order-execution"}
)

def _declared_gated_upstream_skills(declared: Mapping[str, dict]) -> frozenset[str]:
    return frozenset(
        upstream
        for meta in declared.values()
        for upstream in _str_tuple(meta.get("gated_upstream_skills"))
    )


def _capability_gated_upstream_skills(declared: Mapping[str, dict]) -> frozenset[str]:
    """Upstream skills that follow ``CapabilityId.UPSTREAM_RESEARCH_SKILLS``: the
    research bundle plus declared ``gated_upstream_skills``, minus the
    ``SUPERSEDED_UPSTREAM_SKILLS`` that stay unconditionally hidden (one subtraction
    over both candidate sets keeps that precedence)."""
    return (
        UPSTREAM_RESEARCH_BUNDLE_SKILLS | _declared_gated_upstream_skills(declared)
    ) - SUPERSEDED_UPSTREAM_SKILLS


# Upstream skills declared via ``gated_upstream_skills`` frontmatter to follow
# ``CapabilityId.UPSTREAM_RESEARCH_SKILLS`` (Core default on, Everflow off).
_GATED_UPSTREAM_SKILLS: frozenset[str] = _declared_gated_upstream_skills(_DECLARED)

# Full set hidden when ``UPSTREAM_RESEARCH_SKILLS`` is off (the upstream research
# bundle plus any upstream skills declared via ``gated_upstream_skills``).
UPSTREAM_RESEARCH_GATED_SKILLS: frozenset[str] = (
    UPSTREAM_RESEARCH_BUNDLE_SKILLS | _GATED_UPSTREAM_SKILLS
)

# Subset controlled by ``CapabilityId.UPSTREAM_RESEARCH_SKILLS`` (Core default on,
# Everflow default off). The ``SUPERSEDED_UPSTREAM_SKILLS`` remain unconditionally
# hidden in Core too.
UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS: frozenset[str] = _capability_gated_upstream_skills(_DECLARED)


def remap_superseded_requires(requires: tuple[str, ...]) -> tuple[str, ...]:
    """Redirect dependencies on superseded upstream skills to their Dalton replacements."""
    if not requires or not any(req in SUPERSEDED_UPSTREAM_REPLACEMENTS for req in requires):
        return requires
    return tuple(dict.fromkeys(SUPERSEDED_UPSTREAM_REPLACEMENTS.get(req, req) for req in requires))

_HIDDEN_DALTON_SKILLS: frozenset[str] = frozenset(
    name for name, meta in _DECLARED.items() if meta.get("hidden") is True
)

_DALTON_SKILL_FEATURES: Mapping[str, str] = MappingProxyType(
    {name: str(meta["feature"]) for name, meta in _DECLARED.items() if meta.get("feature")}
)


def _capability_requirement(
    caps: tuple[CapabilityId, ...],
) -> CapabilityId | tuple[CapabilityId, ...] | None:
    if not caps:
        return CORE_CAPABILITY
    return caps[0] if len(caps) == 1 else caps


# Deployment capability binding for every built-in Dalton skill, from
# ``requires_capabilities``. CORE_CAPABILITY (None) = available in every
# deployment; a CapabilityId or tuple[CapabilityId, ...] = requires all named.
DALTON_SKILL_CAPABILITY_MAP: Mapping[
    str, CapabilityId | tuple[CapabilityId, ...] | None
] = MappingProxyType(
    {
        name: _capability_requirement(_capabilities(meta.get("requires_capabilities")))
        for name, meta in _DECLARED.items()
    }
)

DALTON_SKILL_PROFILE_SCOPES: Mapping[str, str] = MappingProxyType(
    {
        name: normalize_profile_scope(
            meta.get("profile_scope"),
            f"Dalton SKILL.md for '{name}'",
        )
        for name, meta in _DECLARED.items()
    }
)


def turn_cli_gated_skills() -> frozenset[str]:
    """Return skill names declaring ``requires_turn_cli`` in active overrides."""
    from src.dalton.computer_cli_guard import declares_requires_turn_cli  # DALTON-HOOK(computer-cli-guard)

    return frozenset(
        name for name in _OVERRIDDEN_SKILLS if declares_requires_turn_cli(_for_profile(name, {}))
    )


def withheld_dalton_skills_for_turn(
    *,
    turn_cli_available: bool = False,
) -> frozenset[str]:
    """Return built-in Dalton/overridden skill names inactive for this turn."""
    out: set[str] = set()
    if not turn_cli_available:
        out.update(turn_cli_gated_skills())
    from harness.agent.parts import left_out

    if not left_out():
        return frozenset(out)
    from src.dalton.bot_profiles import is_profile_scope_active

    active_scopes: dict[str, bool] = {}
    for name, scope in DALTON_SKILL_PROFILE_SCOPES.items():
        if scope not in active_scopes:
            active_scopes[scope] = is_profile_scope_active(scope)
        if not active_scopes[scope]:
            out.add(name)
    return frozenset(out)


def _is_skill_meta_enabled(
    name: str,
    meta: Mapping,
    capabilities: frozenset[CapabilityId] | None,
) -> bool:
    declared = _for_profile(name, meta)
    required = (
        _capabilities(declared.get("requires_capabilities"))
        if _capabilities(meta.get("requires_capabilities"))
        else ()
    )
    any_caps = _capabilities(declared.get("any_capabilities"))
    if not required and not any_caps:
        return True
    active = effective_capabilities() if capabilities is None else capabilities
    if required and not all(cap in active for cap in required):
        return False
    if any_caps and not is_capability_requirement_satisfied(any_caps, active):
        return False
    return True


def is_dalton_skill_enabled(
    name: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Return True iff Dalton skill *name* is permitted by the active capabilities.

    Evaluated dynamically on every lookup (no import-time freeze) so runtime
    profile/capability changes take effect immediately across registry accessors.
    """
    return _is_skill_meta_enabled(name, _DECLARED.get(name) or {}, capabilities)


def _resolve_hidden(name: str, meta: Mapping, default_hidden: bool) -> bool:
    declared = _for_profile(name, meta)
    caps = _capabilities(declared.get("visible_with_capabilities"))
    if not caps:
        return default_hidden
    return not any(has_capability(cap) for cap in caps)


def is_dalton_skill_hidden(name: str, default_hidden: bool = False) -> bool:
    """Resolve the dynamic ``hidden`` flag from ``visible_with_capabilities`` declarations."""
    return _resolve_hidden(name, _DECLARED.get(name) or {}, default_hidden)


def disabled_dalton_skills(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
    skills_dir: Path | None = None,
) -> frozenset[str]:
    """Return built-in Dalton skill names currently disabled by capabilities,
    plus those the release package trimmed (a restored backup may still hold them)."""
    active = effective_capabilities() if capabilities is None else capabilities
    if skills_dir is not None and skills_dir.resolve() != DALTON_SKILLS_DIR.resolve():
        declared = loaded_dalton_skill_frontmatter(skills_dir)
        return _read_release_trimmed_skills(skills_dir) | frozenset(
            name
            for name, meta in declared.items()
            if not _is_skill_meta_enabled(name, meta, active)
        )
    return _RELEASE_TRIMMED_SKILLS | frozenset(
        name
        for name in DALTON_SKILL_CAPABILITY_MAP
        if not is_dalton_skill_enabled(name, capabilities=active)
    )


def _definitions(declared: Mapping[str, dict]) -> dict[str, SkillDefinition]:
    definitions: dict[str, SkillDefinition] = {}
    for name, meta in declared.items():
        desc = meta.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError(f"Missing or empty 'description' in Dalton SKILL.md for '{name}'")
        definitions[name] = SkillDefinition(
            name=name,
            description=desc.strip(),
            skill_md_path=f"skills/{name}/SKILL.md",
            command=meta.get("command") or None,
            feature=str(meta["feature"]) if meta.get("feature") else None,
            requires=_str_tuple(meta.get("depends_on_skills")),
            hidden=_resolve_hidden(name, meta, meta.get("hidden") is True),
            tool_set=str(meta["tool_set"]).strip() or None if meta.get("tool_set") else None,
            system_gate=(
                partial(is_dalton_skill_enabled, name)
                if meta.get("requires_capabilities") or meta.get("any_capabilities")
                else None
            ),
        )
    return definitions


def build_dalton_skill_definitions(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> dict[str, SkillDefinition]:
    """Build ``SkillDefinition`` entries for every Dalton skill in *skills_dir* from its frontmatter."""
    return _definitions(loaded_dalton_skill_frontmatter(skills_dir))


def is_declared_override_enabled(
    name: str,
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> bool:
    """Evaluate runtime switches, turn-CLI requirements, and capabilities in ``skill_overrides.yaml``."""
    declared = _for_profile(name, {})
    from src.dalton.computer_cli_guard import declares_requires_turn_cli, is_computer_cli_enabled  # DALTON-HOOK(computer-cli-guard)

    if declares_requires_turn_cli(declared) and not is_computer_cli_enabled():
        return False
    switches = _str_tuple(declared.get("requires_switches"))
    if switches and not all(runtime_switch_enabled(sw) for sw in switches):
        return False
    caps = _capabilities(declared.get("requires_capabilities"))
    any_caps = _capabilities(declared.get("any_capabilities"))
    if caps or any_caps:
        active = effective_capabilities() if capabilities is None else capabilities
        if caps and not all(cap in active for cap in caps):
            return False
        if any_caps and not is_capability_requirement_satisfied(any_caps, active):
            return False
    return True


def _skill_has_override_gate(name: str) -> bool:
    from src.dalton.computer_cli_guard import declares_requires_turn_cli  # DALTON-HOOK(computer-cli-guard)

    return any(
        bool(
            declares_requires_turn_cli(fields)
            or _str_tuple(fields.get("requires_switches"))
            or _str_tuple(fields.get("requires_capabilities"))
            or _str_tuple(fields.get("any_capabilities"))
        )
        for profile_skills in _PROFILE_OVERRIDES.values()
        if (fields := profile_skills.get(name))
    )


def apply_declared_skill_overrides(skills: dict[str, SkillDefinition]) -> None:
    """Attach declarative gates from ``plugins/*/skill_overrides.yaml`` to matching skills."""
    for name in _OVERRIDDEN_SKILLS:
        defn = skills.get(name)
        if defn is None or not _skill_has_override_gate(name):
            continue
        existing = defn.system_gate
        override_gate = partial(is_declared_override_enabled, name)
        if existing is None:
            gate = override_gate
        else:
            def gate(prev=existing, check=override_gate) -> bool:
                return prev() and check()
        skills[name] = replace(defn, system_gate=gate)


DALTON_SKILL_DEFINITIONS: dict[str, SkillDefinition] = _definitions(_DECLARED)
