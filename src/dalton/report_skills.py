"""Report skills as declared in each skill's own ``SKILL.md`` frontmatter.

A report skill declares, in its frontmatter:

- ``report_profiles: [<profile>, ...]`` — the report profiles it delivers; or
- ``report_profiles_provider: "<module>:<function>"`` or ``"<rel/script.py>:<function>"`` —
  a zero-argument function returning the profiles when the set is data-driven;
- ``report_profile_inference: ticker | am_pm`` (optional) — how to pick one
  profile from the task text when the skill has several;
- ``reads_owner_watchlist: true`` (optional) — company tasks running this skill
  read the task owner's personal watchlist;
- ``shared_helper_scripts: [<path in the skill>, ...]`` (optional) — helper
  scripts other tasks call directly; naming such a path in a task does not
  mean the task runs this skill;
- ``helper_report_profiles: [<profile>, ...]`` (optional) — report profiles of
  tasks that only use this skill's shared helper scripts;
- ``unsupported_ticker_explainer: "<module>:<function>"`` or ``"<rel/script.py>:<function>"``
  (optional, ``ticker`` skills) — returns the reason a ticker outside the skill's
  profiles is not supported. Whether a ticker is supported is decided by the profiles alone.
- ``report_profile_labels: {<profile>: {zh-CN: ..., en-US: ...}}`` (optional) —
  display names of the listed profiles (``report_profiles`` and
  ``helper_report_profiles``) for the app's report-type picker;
- ``report_radar: industry_weekly`` (optional) — the app offers one-click Radar
  adds from this skill's reports. Skills with ``reads_owner_watchlist`` count
  as ``owner_watchlist``.
- ``journal_cross_workspace: true`` (optional) — automations running this skill
  may append verdicts into the task owner's other workspaces through the
  director proxy path.
- ``writes_tracker_calendar: true`` (optional) — automations running this skill
  may sync earnings dates into the task owner's bound personal calendar via
  ``dalton_calendar(action="earnings_sync")``.
- ``tool_grants: [<grant>, ...]`` (optional) — generic tool-action grants that
  automations running this skill hold (checked by each plugin tool via
  ``report_profiles_with_grant``).

Core code only reads these fields; it never lists report skills by name. Only
skills the registry currently exposes count: a skill stripped from the core
release package, or whose capability is off, is absent here.

When a skill is not present in the built-in skills directory, deployments may
declare the same fields (plus ``requires_capabilities``) under ``skills:`` in
``plugins/*/report_skills.yaml`` (skipped when ``is_core_profile()`` is true).
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

logger = logging.getLogger(__name__)


class ReportProfilesUnavailable(RuntimeError):
    """A skill's profiles provider failed: its profiles are unknown for now, not empty."""

    def __init__(self, skill: str) -> None:
        super().__init__(f"report profiles of skill {skill!r} are unavailable")
        self.skill = skill


def load_skill_module(target: str, *, skill_dir: Path | None = None) -> ModuleType:
    """Load a dotted module name or a skill-relative Python script inside *skill_dir*."""
    if not target:
        raise ValueError("empty skill module target")
    if target.endswith(".py") or "/" in target or "\\" in target:
        if skill_dir is None:
            raise ValueError(f"skill_dir is required for relative script target: {target!r}")
        rel = Path(target)
        if rel.is_absolute() or ".." in rel.parts or "\\" in target:
            raise ValueError(f"skill script target escapes skill directory: {target!r}")
        root = skill_dir.resolve()
        script_path = (skill_dir / rel).resolve()
        if not script_path.is_relative_to(root) or not script_path.is_file():
            raise FileNotFoundError(f"skill script not found inside {root}: {target!r}")
        safe_skill = skill_dir.name.replace("-", "_")
        safe_stem = script_path.stem.replace("-", "_")
        mod_name = f"_dalton_skill_script_{safe_skill}_{safe_stem}"
        cached = sys.modules.get(mod_name)
        if cached is not None and getattr(cached, "__file__", None) == str(script_path):
            return cached
        mod_spec = importlib.util.spec_from_file_location(mod_name, script_path)
        if mod_spec is None or mod_spec.loader is None:
            raise ImportError(f"cannot load skill script {script_path}")
        module = importlib.util.module_from_spec(mod_spec)
        sys.modules[mod_name] = module
        try:
            mod_spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        return module
    return importlib.import_module(target)


def load_skill_callable(spec: str, *, skill_dir: Path | None = None) -> Callable[..., Any]:
    """Load ``<module>:<attr>`` or skill-relative ``<path/to/script.py>:<attr>``."""
    target, sep, attr = spec.partition(":")
    if not sep or not target or not attr:
        raise ValueError(f"invalid skill callable spec: {spec!r}")
    module = load_skill_module(target, skill_dir=skill_dir)
    fn = getattr(module, attr)
    if not callable(fn):
        raise TypeError(f"attribute {attr!r} in {target!r} is not callable")
    return fn


@dataclass(frozen=True)
class ReportSkill:
    name: str
    static_profiles: tuple[str, ...]
    profiles_provider: str | None
    inference: str | None
    reads_owner_watchlist: bool
    shared_helper_scripts: tuple[str, ...]
    helper_report_profiles: tuple[str, ...]
    unsupported_ticker_explainer: str | None = None
    profile_labels: Mapping[str, Mapping[str, str]] = MappingProxyType({})
    radar: str | None = None
    journal_cross_workspace: bool = False
    writes_tracker_calendar: bool = False
    tool_grants: tuple[str, ...] = ()
    skill_dir: Path | None = None
    requires_capabilities: tuple[str, ...] = ()

    @property
    def declares_profiles(self) -> bool:
        return bool(self.static_profiles or self.profiles_provider)

    def profiles(self) -> tuple[str, ...]:
        """The declared profiles. Raises ``ReportProfilesUnavailable`` when the provider fails."""
        if self.profiles_provider:
            try:
                return tuple(
                    load_skill_callable(self.profiles_provider, skill_dir=self.skill_dir)()
                )
            except Exception as exc:
                logger.warning("report profiles provider failed for %s", self.name, exc_info=True)
                raise ReportProfilesUnavailable(self.name) from exc
        return self.static_profiles


def _str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _labels(raw: object) -> Mapping[str, Mapping[str, str]]:
    if not isinstance(raw, Mapping):
        return MappingProxyType({})
    return MappingProxyType(
        {
            str(profile): MappingProxyType({str(k): str(v) for k, v in names.items()})
            for profile, names in raw.items()
            if isinstance(names, Mapping)
        }
    )


def _plugins_dir(skills_dir: Path) -> Path | None:
    if len(skills_dir.parents) < 2:
        return None
    candidate = skills_dir.parents[1]
    return candidate if candidate.name == "plugins" else None


def _skill_from_meta(
    name: str,
    meta: Mapping[str, Any],
    *,
    skill_dir: Path | None,
) -> ReportSkill:
    return ReportSkill(
        name=name,
        static_profiles=_str_tuple(meta.get("report_profiles")),
        profiles_provider=str(meta.get("report_profiles_provider") or "").strip() or None,
        inference=str(meta.get("report_profile_inference") or "").strip() or None,
        reads_owner_watchlist=meta.get("reads_owner_watchlist") is True,
        shared_helper_scripts=_str_tuple(meta.get("shared_helper_scripts")),
        helper_report_profiles=_str_tuple(meta.get("helper_report_profiles")),
        unsupported_ticker_explainer=str(meta.get("unsupported_ticker_explainer") or "").strip()
        or None,
        profile_labels=_labels(meta.get("report_profile_labels")),
        radar=str(meta.get("report_radar") or "").strip()
        or ("owner_watchlist" if meta.get("reads_owner_watchlist") is True else None),
        journal_cross_workspace=meta.get("journal_cross_workspace") is True,
        writes_tracker_calendar=meta.get("writes_tracker_calendar") is True,
        tool_grants=_str_tuple(meta.get("tool_grants")),
        skill_dir=skill_dir,
        requires_capabilities=_str_tuple(meta.get("requires_capabilities")),
    )


def _is_declared_report_skill(skill: ReportSkill) -> bool:
    return bool(
        skill.declares_profiles
        or skill.helper_report_profiles
        or skill.shared_helper_scripts
        or skill.radar
        or skill.journal_cross_workspace
        or skill.writes_tracker_calendar
    )


def _load_plugin_report_skills(plugins_dir: Path) -> dict[str, Mapping[str, Any]]:
    import yaml

    entries: dict[str, Mapping[str, Any]] = {}
    if not plugins_dir.is_dir():
        return entries
    for decl_file in sorted(plugins_dir.glob("*/report_skills.yaml")):
        raw = yaml.safe_load(decl_file.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            continue
        skills = raw.get("skills")
        if not isinstance(skills, Mapping):
            continue
        for name, meta in skills.items():
            skill_name = str(name).strip()
            if skill_name and isinstance(meta, Mapping) and skill_name not in entries:
                entries[skill_name] = meta
    return entries


def _build(
    skills_dir: Path,
    plugins_dir: Path | None = None,
    core_mode: bool = False,
) -> Mapping[str, ReportSkill]:
    from harness.agent.middleware.skills.dalton_registry import (
        loaded_dalton_skill_frontmatter,
    )

    builtin = loaded_dalton_skill_frontmatter(skills_dir)
    skills: dict[str, ReportSkill] = {}
    for name, meta in builtin.items():
        skill = _skill_from_meta(name, meta, skill_dir=skills_dir / name)
        if _is_declared_report_skill(skill):
            skills[name] = skill
    if not core_mode and plugins_dir is not None:
        for name, meta in _load_plugin_report_skills(plugins_dir).items():
            if name in builtin:
                continue
            skill = _skill_from_meta(name, meta, skill_dir=None)
            if _is_declared_report_skill(skill):
                skills[name] = skill
    return MappingProxyType(skills)


@lru_cache(maxsize=None)
def _cached(
    skills_dir: Path,
    plugins_dir: Path | None,
    core_mode: bool,
) -> Mapping[str, ReportSkill]:
    return _build(skills_dir, plugins_dir, core_mode)


def _enabled_declarations() -> list[ReportSkill]:
    from harness.agent.middleware.skills import dalton_registry
    from src.dalton.capabilities import effective_capabilities, has_capability
    from src.dalton.profile import is_core_profile

    skills_dir = dalton_registry.DALTON_SKILLS_DIR
    declared = _cached(skills_dir, _plugins_dir(skills_dir), is_core_profile())
    if not declared:
        return []
    disabled = dalton_registry.disabled_dalton_skills()
    active_caps = (
        effective_capabilities()
        if any(skill.skill_dir is None and skill.requires_capabilities for skill in declared.values())
        else None
    )
    return [
        skill
        for name, skill in declared.items()
        if (
            all(
                has_capability(cap, capabilities=active_caps)
                for cap in skill.requires_capabilities
            )
            if skill.skill_dir is None
            else name not in disabled
        )
    ]


def report_skills() -> Mapping[str, ReportSkill]:
    """Return ``{skill name: ReportSkill}`` for exposed skills that declare report profiles."""
    return {s.name: s for s in _enabled_declarations() if s.declares_profiles}


def declared_report_radars() -> frozenset[str]:
    """Every ``report_radar`` kind declared by currently exposed report skills."""
    return frozenset(skill.radar for skill in _enabled_declarations() if skill.radar)


def is_industry_weekly_radar_enabled() -> bool:
    """Whether any exposed report skill declares ``report_radar: industry_weekly``."""
    return "industry_weekly" in declared_report_radars()


def _collect_profiles(
    skills: Iterable[ReportSkill],
    *,
    include_helpers: bool = True,
) -> frozenset[str]:
    profiles: set[str] = set()
    for skill in skills:
        if skill.declares_profiles:
            try:
                profiles.update(skill.profiles())
            except ReportProfilesUnavailable:
                pass
        if include_helpers:
            profiles.update(skill.helper_report_profiles)
    return frozenset(profiles)


def declared_report_profiles() -> frozenset[str]:
    """Every report profile the exposed skills declare, helper-only profiles included.

    A skill whose provider fails is left out; ``is_declared_report_profile``
    tells a profile it may hold apart from an unknown one.
    """
    return _collect_profiles(_enabled_declarations())


def is_declared_report_profile(profile: object) -> bool:
    """Whether an exposed skill declares *profile*.

    Raises ``ReportProfilesUnavailable`` when no available skill declares it
    and a provider failed, so a profile that provider may hold is not judged
    invalid.
    """
    unavailable: ReportProfilesUnavailable | None = None
    for skill in _enabled_declarations():
        if profile in skill.helper_report_profiles:
            return True
        if skill.declares_profiles:
            try:
                if profile in skill.profiles():
                    return True
            except ReportProfilesUnavailable as exc:
                unavailable = exc
    if unavailable is not None:
        raise unavailable
    return False


def shared_helper_script_paths() -> tuple[str, ...]:
    """``<skill>/<path>`` of every shared helper script the exposed skills declare."""
    return tuple(
        sorted(
            f"{skill.name}/{path}"
            for skill in _enabled_declarations()
            for path in skill.shared_helper_scripts
        )
    )


def report_profile_catalog() -> dict[str, list[dict[str, object]]]:
    """The report profiles and Radar skills of the exposed skills, for the app.

    ``profiles`` lists each skill's ``report_profiles`` and ``helper_report_profiles``
    with its display names and Radar kind, and the profiles a provider returns
    now (one per configured ticker), which carry no Radar kind and are named by
    the app unless the skill labels them. A provider that fails is skipped.
    """
    profiles: list[dict[str, object]] = []
    radar_skills: list[dict[str, object]] = []
    for skill in _enabled_declarations():
        for profile in skill.static_profiles:
            profiles.append(_catalog_entry(skill, profile, skill.radar))
        if skill.profiles_provider:
            try:
                provided = skill.profiles()
            except ReportProfilesUnavailable:
                provided = ()
            for profile in provided:
                profiles.append(_catalog_entry(skill, profile, None))
        for profile in skill.helper_report_profiles:
            profiles.append(_catalog_entry(skill, profile, None))
        if skill.radar:
            radar_skills.append({"skill": skill.name, "radar": skill.radar})
    return {"profiles": profiles, "radar_skills": radar_skills}


def _catalog_entry(skill: ReportSkill, profile: str, radar: str | None) -> dict[str, object]:
    label = skill.profile_labels.get(profile)
    return {
        "profile": profile,
        "skill": skill.name,
        "label": dict(label) if label else None,
        "radar": radar,
    }


def automation_allows_cross_workspace_journal(
    automation: Mapping[str, object] | None,
) -> bool:
    """Whether *automation* may append verdicts to the task owner's other workspaces.

    True when either ``automation["metadata"]["journal_cross_workspace"]`` is
    ``True`` or the task's validated ``metadata["report_profile"]`` resolves to
    an exposed report skill that declares ``journal_cross_workspace: true`` in
    its ``SKILL.md`` frontmatter.
    """
    if not isinstance(automation, Mapping):
        return False
    metadata = automation.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    if metadata.get("journal_cross_workspace") is True:
        return True

    from src.dalton.database.automation_reports import parse_report_profile
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        resolve_report_profile_and_skill,
    )

    try:
        parsed, err = parse_report_profile(metadata, automation=automation)
    except ReportProfilesUnavailable:
        return False
    if err is not None or parsed is None:
        return False

    raw_instruction = automation.get("instruction")
    instruction = str(raw_instruction) if raw_instruction is not None else None
    raw_name = automation.get("name")
    name = str(raw_name) if raw_name is not None else None
    try:
        _, skill = resolve_report_profile_and_skill(
            instruction,
            requested_profile=parsed["profile"],
            metadata=metadata,
            name=name,
        )
    except (ReportDeliveryError, ReportProfilesUnavailable):
        return False
    return bool(skill is not None and skill.journal_cross_workspace)


def tracker_calendar_write_skills() -> Mapping[str, ReportSkill]:
    """Return ``{skill name: ReportSkill}`` for exposed skills declaring ``writes_tracker_calendar: true``."""
    return {s.name: s for s in _enabled_declarations() if s.writes_tracker_calendar}


def automation_writes_tracker_calendar(
    automation: Mapping[str, object] | None,
) -> bool:
    """Whether *automation* runs an exposed skill declaring ``writes_tracker_calendar: true``.

    Matches by ``metadata.report_profile`` (when present) or by skill directory
    token in ``instruction``, never by task display ``name``.
    """
    if not isinstance(automation, Mapping):
        return False
    write_skills = tuple(tracker_calendar_write_skills().values())
    if not write_skills:
        return False

    metadata = automation.get("metadata")
    profile = ""
    if isinstance(metadata, Mapping):
        rp = metadata.get("report_profile")
        if isinstance(rp, Mapping):
            profile = str(rp.get("profile") or "").strip().lower()
        elif isinstance(rp, str):
            profile = rp.strip().lower()
    if profile:
        for skill in write_skills:
            if profile in skill.helper_report_profiles:
                return True
            if skill.declares_profiles:
                try:
                    if profile in skill.profiles():
                        return True
                except ReportProfilesUnavailable:
                    continue

    raw_instruction = automation.get("instruction")
    instruction = str(raw_instruction or "")
    if not instruction:
        return False
    from src.dalton.services.report_delivery import (
        _compile_skill_token_patterns,
        _strip_shared_helper_scripts,
    )

    scrubbed = _strip_shared_helper_scripts(instruction)
    skill_names = tuple(sorted(skill.name for skill in write_skills))
    return any(pat.search(scrubbed) for _, pat in _compile_skill_token_patterns(skill_names))


def report_profiles_with_grant(grant: str) -> frozenset[str]:
    """Every report profile declared by an exposed skill carrying *grant* in ``tool_grants``."""
    key = str(grant or "").strip()
    if not key:
        return frozenset()
    return _collect_profiles(
        skill for skill in _enabled_declarations() if key in skill.tool_grants
    )


def clear_report_skills_cache() -> None:
    """Drop cached declarations (tests that swap the skills directory or profile)."""
    _cached.cache_clear()
