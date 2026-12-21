"""Disk-derived inventory of Dalton skills under ``plugins/dalton/skills/``.

Reuses ``dalton_registry`` frontmatter parsing so tests do not duplicate YAML
or list-coercion logic, and derive skill sets from declarations instead of
hardcoding counts or full skill lists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harness.agent.middleware.skills.dalton_registry import (
    DALTON_SKILLS_DIR,
    _capabilities,
    _for_profile,
    _str_tuple,
    disabled_dalton_skills,
    loaded_dalton_skill_frontmatter,
)
from src.dalton.capabilities import CapabilityId

REPO_ROOT: Path = Path(__file__).resolve().parents[3]


def _read_release_trimmed(skills_dir: Path) -> frozenset[str]:
    trimmed_file = skills_dir / ".release_trimmed"
    if not trimmed_file.is_file():
        return frozenset()
    return frozenset(
        line.strip()
        for line in trimmed_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def disk_skill_frontmatter(skills_dir: Path = DALTON_SKILLS_DIR) -> dict[str, dict[str, Any]]:
    """Return ``{skill_name: frontmatter}`` for every skill directory in *skills_dir*."""
    declared = loaded_dalton_skill_frontmatter(skills_dir)
    if not declared:
        raise AssertionError(f"No Dalton skills found in {skills_dir}")
    return declared


def disk_skill_names(skills_dir: Path = DALTON_SKILLS_DIR) -> list[str]:
    """Sorted list of Dalton skill directory names containing ``SKILL.md``."""
    return sorted(disk_skill_frontmatter(skills_dir))


def disk_skill_specs(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> list[tuple[str, str | None, tuple[str, ...]]]:
    """``(name, command, depends_on_skills)`` tuples derived from ``SKILL.md``."""
    return [
        (name, meta.get("command") or None, _str_tuple(meta.get("depends_on_skills")))
        for name, meta in sorted(disk_skill_frontmatter(skills_dir).items())
    ]


def disk_skill_required_capabilities(
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> dict[str, tuple[str, ...]]:
    """``{skill_name: required_capability_values}`` derived from ``SKILL.md``."""
    return {
        name: _str_tuple(meta.get("requires_capabilities"))
        for name, meta in sorted(disk_skill_frontmatter(skills_dir).items())
    }


def disk_capability_gated_skills(skills_dir: Path = DALTON_SKILLS_DIR) -> frozenset[str]:
    """Skills declaring a non-empty ``requires_capabilities`` in ``SKILL.md``."""
    return frozenset(
        name for name, caps in disk_skill_required_capabilities(skills_dir).items() if caps
    )


def disk_disabled_skills(
    active_capabilities: frozenset[Any],
    skills_dir: Path = DALTON_SKILLS_DIR,
) -> frozenset[str]:
    """Reuse ``dalton_registry`` capability gating (incl. overrides and ``.release_trimmed``)."""
    active = frozenset(
        cap if isinstance(cap, CapabilityId) else CapabilityId(cap)
        for cap in active_capabilities
    )
    if skills_dir.resolve() == DALTON_SKILLS_DIR.resolve():
        return disabled_dalton_skills(capabilities=active)
    declared = disk_skill_frontmatter(skills_dir)
    return _read_release_trimmed(skills_dir) | frozenset(
        name
        for name, meta in declared.items()
        if (required := _capabilities(_for_profile(name, meta).get("requires_capabilities")))
        and not all(cap in active for cap in required)
    )


def disk_everflow_only_skills(skills_dir: Path = DALTON_SKILLS_DIR) -> tuple[str, ...]:
    """Sorted skills declaring ``release: everflow_only`` in ``SKILL.md``."""
    return tuple(
        name
        for name, meta in sorted(disk_skill_frontmatter(skills_dir).items())
        if meta.get("release") == "everflow_only"
    )


def disk_report_skill_names(skills_dir: Path = DALTON_SKILLS_DIR) -> frozenset[str]:
    """Skills declaring ``report_profiles`` or ``report_profiles_provider`` in ``SKILL.md``."""
    return frozenset(
        name
        for name, meta in disk_skill_frontmatter(skills_dir).items()
        if meta.get("report_profiles") or meta.get("report_profiles_provider")
    )


def disk_report_profiles(skills_dir: Path = DALTON_SKILLS_DIR) -> frozenset[str]:
    """Report profile IDs declared across ``SKILL.md`` files (incl. providers and helpers)."""
    from src.dalton.report_skills import load_skill_callable

    profiles: set[str] = set()
    for name, meta in disk_skill_frontmatter(skills_dir).items():
        for field in ("report_profiles", "helper_report_profiles"):
            profiles.update(_str_tuple(meta.get(field)))
        provider = meta.get("report_profiles_provider")
        if provider:
            profiles.update(
                str(item).strip()
                for item in load_skill_callable(str(provider), skill_dir=skills_dir / name)()
                if str(item).strip()
            )
    if not profiles:
        raise AssertionError(f"No report profiles declared in {skills_dir}")
    return frozenset(profiles)


def plugin_report_profiles(skills_dir: Path = DALTON_SKILLS_DIR) -> frozenset[str]:
    """Report profile IDs declared in ``plugins/*/report_skills.yaml`` for skills absent from ``skills_dir``."""
    from src.dalton.report_skills import _load_plugin_report_skills, _plugins_dir

    plugins_dir = _plugins_dir(skills_dir)
    if plugins_dir is None:
        return frozenset()
    builtin = set(disk_skill_frontmatter(skills_dir))
    profiles: set[str] = set()
    for name, meta in _load_plugin_report_skills(plugins_dir).items():
        if name in builtin:
            continue
        for field in ("report_profiles", "helper_report_profiles"):
            profiles.update(_str_tuple(meta.get(field)))
    return frozenset(profiles)
