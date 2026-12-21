"""Dalton skills are the deployed ``plugins/dalton/skills/`` directories; each
skill's command, dependencies and required capabilities come from its own
``SKILL.md`` frontmatter.

The upstream pinned sets below document the superseded / capability-gated
upstream skills; Dalton skill specs and capabilities are validated directly
against ``SKILL.md`` frontmatter and cross-field invariants.
A release package that strips a skill directory simply has no such skill.
"""

import shutil
from pathlib import Path

import pytest
import yaml

from harness.agent.middleware.skills.dalton_registry import (
    _DALTON_SKILL_SPECS,
    DALTON_SKILL_CAPABILITY_MAP,
    DALTON_SKILLS_DIR,
    SUPERSEDED_UPSTREAM_SKILLS,
    UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS,
    build_dalton_skill_definitions,
    is_dalton_skill_enabled,
    is_dalton_skill_hidden,
)
from src.dalton.capabilities import CapabilityId, effective_capabilities
from tests.unit.dalton._skill_inventory import (
    disk_everflow_only_skills,
    disk_skill_required_capabilities,
    disk_skill_specs,
)

# Upstream skills hidden as superseded (via Dalton `supersedes_upstream` +
# `order-execution` under `DALTON-HOOK(hide-trading)`).
_PINNED_SUPERSEDED: frozenset[str] = frozenset({
    "3-statements", "catalyst-calendar", "check-deck", "check-model",
    "company-profile", "competitive-analysis", "comps-analysis",
    "earnings-analysis", "earnings-preview", "idea-generation", "impact-analysis",
    "initiating-coverage", "model-update", "morning-note", "order-execution",
    "portfolio-diagnosis", "research-conventions", "sector-overview",
    "thesis-tracker", "trade-pitch",
})

_PINNED_CAPABILITY_GATED_UPSTREAM: frozenset[str] = frozenset({
    "dcf-model", "market-watch", "onboarding",
})


def _copy_skills(tmp_path: Path, drop: str) -> Path:
    dst = tmp_path / "skills"
    shutil.copytree(DALTON_SKILLS_DIR, dst)
    shutil.rmtree(dst / drop)
    return dst


def _set_profile(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    if profile == "core":
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.delenv("DALTON_PROFILE", raising=False)


def _write_synthetic_skill(
    skills_dir: Path,
    name: str,
    frontmatter: dict,
    *,
    raw_extra: str = "",
) -> Path:
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).rstrip()
    (skill_dir / "SKILL.md").write_text(f"---\n{header}\n{raw_extra}---\n# {name}\n", encoding="utf-8")
    return skill_dir


def test_declared_specs_match_skill_frontmatter():
    expected = disk_skill_specs(DALTON_SKILLS_DIR)
    assert expected
    assert list(_DALTON_SKILL_SPECS) == expected


def test_declared_superseded_upstream_skills_match_the_pinned_set():
    assert SUPERSEDED_UPSTREAM_SKILLS == _PINNED_SUPERSEDED
    assert UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS == _PINNED_CAPABILITY_GATED_UPSTREAM


def test_gated_upstream_skills_derived_once_from_frontmatter(tmp_path: Path):
    from harness.agent.middleware.skills import dalton_registry

    assert dalton_registry._GATED_UPSTREAM_SKILLS == frozenset({"onboarding"})
    assert dalton_registry.UPSTREAM_RESEARCH_GATED_SKILLS == (
        dalton_registry.UPSTREAM_RESEARCH_BUNDLE_SKILLS | dalton_registry._GATED_UPSTREAM_SKILLS
    )
    assert dalton_registry.UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS == (
        dalton_registry.UPSTREAM_RESEARCH_BUNDLE_SKILLS - SUPERSEDED_UPSTREAM_SKILLS
    ) | dalton_registry._GATED_UPSTREAM_SKILLS

    stripped_dir = _copy_skills(tmp_path, "dalton-onboarding")
    declared_without = dalton_registry.loaded_dalton_skill_frontmatter(stripped_dir)
    assert dalton_registry._declared_gated_upstream_skills(declared_without) == frozenset()

    (stripped_dir / "dalton-conventions" / "SKILL.md").write_text(
        "---\nname: dalton-conventions\ndescription: x\ngated_upstream_skills: [custom-upstream]\n---\n",
        encoding="utf-8",
    )
    declared_moved = dalton_registry.loaded_dalton_skill_frontmatter(stripped_dir)
    assert dalton_registry._declared_gated_upstream_skills(declared_moved) == frozenset(
        {"custom-upstream"}
    )


def test_superseded_upstream_skills_stay_excluded_from_gated_upstream_skills(
    tmp_path: Path,
):
    from harness.agent.middleware.skills import dalton_registry

    assert dalton_registry.UPSTREAM_RESEARCH_CAPABILITY_GATED_SKILLS.isdisjoint(
        SUPERSEDED_UPSTREAM_SKILLS
    )

    overlap_dir = _copy_skills(tmp_path, "dalton-onboarding")
    (overlap_dir / "dalton-conventions" / "SKILL.md").write_text(
        "---\n"
        "name: dalton-conventions\n"
        "description: x\n"
        "supersedes_upstream: [research-conventions]\n"
        "gated_upstream_skills: [custom-upstream, trade-pitch, order-execution]\n"
        "---\n",
        encoding="utf-8",
    )
    declared_overlap = dalton_registry.loaded_dalton_skill_frontmatter(overlap_dir)
    gated = dalton_registry._capability_gated_upstream_skills(declared_overlap)
    assert "custom-upstream" in gated
    assert gated.isdisjoint(SUPERSEDED_UPSTREAM_SKILLS)


def test_declared_capabilities_match_skill_frontmatter():
    expected = disk_skill_required_capabilities(DALTON_SKILLS_DIR)
    assert expected
    actual = {
        name: tuple(cap.value for cap in (req if isinstance(req, tuple) else (req,)))
        if req is not None
        else ()
        for name, req in DALTON_SKILL_CAPABILITY_MAP.items()
    }
    assert actual == expected


@pytest.mark.parametrize(
    ("profile", "active", "enabled"),
    [
        ("core", {CapabilityId.TRANSCRIPTION}, True),
        ("core", {CapabilityId.ALPHAENGINE}, False),
        ("everflow", {CapabilityId.ALPHAENGINE}, True),
        ("everflow", {CapabilityId.TRANSCRIPTION}, False),
    ],
)
def test_profile_override_replaces_required_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    active: set,
    enabled: bool,
):
    from harness.agent.middleware.skills import dalton_registry

    override_file = tmp_path / "skill_overrides.yaml"
    override_file.write_text(
        "profile: everflow\n"
        "skills:\n"
        "  dalton-transcript-polish:\n"
        "    requires_capabilities: [alphaengine]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dalton_registry, "_SKILL_OVERRIDE_FILES", (override_file,))
    loaded = dalton_registry._load_skill_overrides()
    monkeypatch.setattr(dalton_registry, "_PROFILE_OVERRIDES", loaded)
    monkeypatch.setattr(
        dalton_registry,
        "_OVERRIDDEN_SKILLS",
        frozenset(name for skills in loaded.values() for name in skills),
    )

    _set_profile(monkeypatch, profile)
    assert (
        is_dalton_skill_enabled("dalton-transcript-polish", capabilities=frozenset(active))
        is enabled
    )


def test_global_skill_override_gates_upstream_skill_by_runtime_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from harness.agent.middleware.skills import dalton_registry
    from harness.agent.middleware.skills.registry import SkillDefinition

    override_file = tmp_path / "skill_overrides.yaml"
    override_file.write_text(
        "skills:\n"
        "  sample-upstream-skill:\n"
        "    requires_switches: [computer_cli_tokens]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dalton_registry, "_SKILL_OVERRIDE_FILES", (override_file,))
    loaded = dalton_registry._load_skill_overrides()
    monkeypatch.setattr(dalton_registry, "_PROFILE_OVERRIDES", loaded)
    monkeypatch.setattr(
        dalton_registry,
        "_OVERRIDDEN_SKILLS",
        frozenset(name for skills in loaded.values() for name in skills),
    )

    skills = {
        "sample-upstream-skill": SkillDefinition(
            name="sample-upstream-skill",
            description="Sample",
            skill_md_path="skills/sample-upstream-skill/SKILL.md",
        )
    }
    dalton_registry.apply_declared_skill_overrides(skills)
    gate = skills["sample-upstream-skill"].system_gate
    assert gate is not None

    monkeypatch.delenv("DALTON_COMPUTER_CLI_TOKENS_ENABLED", raising=False)
    assert gate() is False
    monkeypatch.setenv("DALTON_COMPUTER_CLI_TOKENS_ENABLED", "true")
    assert gate() is True


@pytest.mark.parametrize("profile", ["core", "everflow"])
def test_transcript_polish_follows_skill_md_capabilities_without_overrides(
    monkeypatch: pytest.MonkeyPatch, profile: str
):
    _set_profile(monkeypatch, profile)
    assert (
        is_dalton_skill_enabled(
            "dalton-transcript-polish", capabilities=frozenset({CapabilityId.TRANSCRIPTION})
        )
        is True
    )
    assert (
        is_dalton_skill_enabled("dalton-transcript-polish", capabilities=frozenset()) is False
    )


@pytest.mark.parametrize("profile", ["core", "everflow"])
@pytest.mark.parametrize(
    ("storage_configured", "hidden"),
    [
        (True, False),
        (False, True),
    ],
)
def test_transcript_polish_visibility_uses_transcription_capability_in_all_profiles(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    storage_configured: bool,
    hidden: bool,
):
    """Both profiles follow SKILL.md's ``visible_with_capabilities: [transcription]``;
    ``DALTON_CAP_TRANSCRIPTION`` shows the skill when storage is ready."""
    from src.dalton import settings as dalton_settings

    for key in (
        "DALTON_CAP_TRANSCRIPTION",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "1")
    if storage_configured:
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://127.0.0.1:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr-bucket")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "ak")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "sk")
    _set_profile(monkeypatch, profile)
    dalton_settings.get_dalton_config.cache_clear()
    try:
        assert is_dalton_skill_hidden("dalton-transcript-polish") is hidden
    finally:
        dalton_settings.get_dalton_config.cache_clear()
    skill_md = (DALTON_SKILLS_DIR / "dalton-transcript-polish" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "everflow" not in skill_md


def test_every_registered_skill_is_defined_from_the_repo():
    defs = build_dalton_skill_definitions()
    assert set(defs) == {name for name, _, _ in _DALTON_SKILL_SPECS}


@pytest.mark.parametrize("profile", ["core", "everflow"])
def test_a_stripped_skill_directory_is_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
):
    _set_profile(monkeypatch, profile)
    skills_dir = tmp_path / "skills"
    _write_synthetic_skill(
        skills_dir,
        "synth-core",
        {"name": "synth-core", "description": "Core skill"},
    )
    stripped_dir = _write_synthetic_skill(
        skills_dir,
        "synth-everflow",
        {
            "name": "synth-everflow",
            "description": "Everflow-only skill",
            "release": "everflow_only",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-everflow-report"],
        },
    )
    assert set(build_dalton_skill_definitions(skills_dir)) == {"synth-core", "synth-everflow"}

    shutil.rmtree(stripped_dir)
    defs = build_dalton_skill_definitions(skills_dir)
    assert "synth-everflow" not in defs
    assert "synth-core" in defs


def test_removing_synthetic_skill_dir_updates_derived_inventories(tmp_path: Path):
    """Synthesized skills in tmp_path verify removal, inline YAML comments,
    specific capability gating, and .release_trimmed without naming repo skills."""
    from tests.unit.dalton import _skill_inventory as inv

    skills_dir = tmp_path / "skills"
    _write_synthetic_skill(
        skills_dir,
        "synth-core",
        {"name": "synth-core", "description": "Core skill"},
    )
    _write_synthetic_skill(
        skills_dir,
        "synth-commented",
        {"name": "synth-commented", "description": "Gated with inline comment"},
        raw_extra="requires_capabilities: [fund_automations]  # disabled in core\n",
    )
    removed_dir = _write_synthetic_skill(
        skills_dir,
        "synth-removable",
        {
            "name": "synth-removable",
            "description": "Removable report skill",
            "release": "everflow_only",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-removable-report"],
        },
    )
    (skills_dir / ".release_trimmed").write_text("synth-trimmed-only\n", encoding="utf-8")

    # Present before deletion; YAML comment parsed accurately; .release_trimmed included.
    assert inv.disk_skill_names(skills_dir) == ["synth-commented", "synth-core", "synth-removable"]
    assert inv.disk_skill_required_capabilities(skills_dir)["synth-commented"] == ("fund_automations",)
    assert inv.disk_everflow_only_skills(skills_dir) == ("synth-removable",)
    assert inv.disk_report_skill_names(skills_dir) == frozenset({"synth-removable"})
    assert inv.disk_report_profiles(skills_dir) == frozenset({"synth-removable-report"})
    assert inv.disk_disabled_skills(frozenset(), skills_dir) == frozenset(
        {"synth-commented", "synth-removable", "synth-trimmed-only"}
    )
    assert inv.disk_disabled_skills(frozenset({CapabilityId.FUND_AUTOMATIONS}), skills_dir) == frozenset(
        {"synth-trimmed-only"}
    )

    shutil.rmtree(removed_dir)
    defs = build_dalton_skill_definitions(skills_dir)
    assert sorted(defs) == ["synth-commented", "synth-core"]
    assert inv.disk_skill_names(skills_dir) == ["synth-commented", "synth-core"]
    assert [s[0] for s in inv.disk_skill_specs(skills_dir)] == ["synth-commented", "synth-core"]
    assert "synth-removable" not in inv.disk_skill_required_capabilities(skills_dir)
    assert "synth-removable" not in inv.disk_capability_gated_skills(skills_dir)
    assert inv.disk_everflow_only_skills(skills_dir) == ()
    assert inv.disk_report_skill_names(skills_dir) == frozenset()
    assert inv.disk_disabled_skills(frozenset(), skills_dir) == frozenset(
        {"synth-commented", "synth-trimmed-only"}
    )


def test_everflow_only_skills_declare_capabilities_and_are_disabled_in_core(
    monkeypatch: pytest.MonkeyPatch,
):
    from harness.agent.middleware.skills.dalton_registry import disabled_dalton_skills
    from src.config.core import clear_config_cache
    from src.dalton.profile import DeploymentProfile
    from src.dalton.settings import get_dalton_config

    _set_profile(monkeypatch, "core")
    clear_config_cache()
    get_dalton_config.cache_clear()
    try:
        core_caps = effective_capabilities(
            profile=DeploymentProfile.CORE,
            environ={},
            yaml_capabilities={},
        )
        everflow_only = disk_everflow_only_skills(DALTON_SKILLS_DIR)
        assert everflow_only
        req_map = disk_skill_required_capabilities(DALTON_SKILLS_DIR)
        disabled = disabled_dalton_skills(capabilities=core_caps)
        for name in everflow_only:
            assert req_map[name], f"{name} declares release: everflow_only without requires_capabilities"
            assert not is_dalton_skill_enabled(name, capabilities=core_caps), (
                f"{name} is everflow_only yet enabled under Core default capabilities"
            )
            assert name in disabled, f"{name} missing from disabled_dalton_skills() in Core"
    finally:
        clear_config_cache()
        get_dalton_config.cache_clear()


def test_a_skill_directory_without_skill_md_fails_loud(tmp_path: Path):
    skills_dir = _copy_skills(tmp_path, "dalton-conventions")
    (skills_dir / "dalton-conventions").mkdir()
    with pytest.raises(FileNotFoundError, match="dalton-conventions"):
        build_dalton_skill_definitions(skills_dir)


@pytest.mark.parametrize("profile", ["core", "everflow"])
@pytest.mark.parametrize(
    ("google_on", "feishu_on", "expected_hidden"),
    [
        (False, False, True),
        (True, False, False),
        (False, True, False),
        (True, True, False),
    ],
)
def test_earnings_calendar_sync_visibility_follows_calendar_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    google_on: bool,
    feishu_on: bool,
    expected_hidden: bool,
):
    from harness.agent.middleware.skills import dalton_registry

    _set_profile(monkeypatch, profile)
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1" if google_on else "0")
    monkeypatch.setenv("DALTON_CAP_FEISHU_CALENDAR", "1" if feishu_on else "0")

    from harness.agent.middleware.skills.registry import get_skill, list_skills

    expected_enabled = not expected_hidden
    listed_names = {entry["name"] for entry in list_skills()}
    assert (get_skill("dalton-earnings-calendar-sync") is not None) is expected_enabled
    assert ("dalton-earnings-calendar-sync" in listed_names) is expected_enabled
    assert ("dalton-earnings-calendar-sync" not in dalton_registry.disabled_dalton_skills()) is expected_enabled
    meta = dalton_registry.read_skill_frontmatter("dalton-earnings-calendar-sync")
    assert meta.get("writes_tracker_calendar") is True
    assert meta.get("reads_owner_watchlist") is True
    assert meta.get("report_profiles") == ["earnings-calendar-sync"]
    assert "release" not in meta


def test_earnings_calendar_sync_disabled_without_calendar_capabilities(
    monkeypatch: pytest.MonkeyPatch,
):
    from harness.agent.middleware.skills.dalton_registry import disabled_dalton_skills
    from harness.agent.middleware.skills.registry import get_skill
    from src.config.core import clear_config_cache
    from src.dalton.profile import DeploymentProfile
    from src.dalton.settings import get_dalton_config

    clear_config_cache()
    get_dalton_config.cache_clear()
    try:
        # Core defaults: neither google_calendar nor feishu_calendar -> disabled
        _set_profile(monkeypatch, "core")
        monkeypatch.delenv("DALTON_CAP_GOOGLE_CALENDAR", raising=False)
        monkeypatch.delenv("DALTON_CAP_FEISHU_CALENDAR", raising=False)
        core_caps = effective_capabilities(
            profile=DeploymentProfile.CORE, environ={}, yaml_capabilities={}
        )
        assert "dalton-earnings-calendar-sync" in disabled_dalton_skills(capabilities=core_caps)
        assert get_skill("dalton-earnings-calendar-sync") is None

        # Core with google_calendar enabled -> enabled
        monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1")
        assert "dalton-earnings-calendar-sync" not in disabled_dalton_skills(
            capabilities=core_caps | {CapabilityId.GOOGLE_CALENDAR}
        )
        assert get_skill("dalton-earnings-calendar-sync") is not None

        # Core with feishu_calendar only -> enabled (matches dalton_calendar OR semantics)
        monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "0")
        monkeypatch.setenv("DALTON_CAP_FEISHU_CALENDAR", "1")
        assert "dalton-earnings-calendar-sync" not in disabled_dalton_skills(
            capabilities=core_caps | {CapabilityId.FEISHU_CALENDAR}
        )
        assert get_skill("dalton-earnings-calendar-sync") is not None

        # Everflow defaults: both calendars default on -> enabled
        _set_profile(monkeypatch, "everflow")
        monkeypatch.delenv("DALTON_CAP_GOOGLE_CALENDAR", raising=False)
        monkeypatch.delenv("DALTON_CAP_FEISHU_CALENDAR", raising=False)
        everflow_caps = effective_capabilities(
            profile=DeploymentProfile.EVERFLOW, environ={}, yaml_capabilities={}
        )
        assert CapabilityId.GOOGLE_CALENDAR in everflow_caps
        assert CapabilityId.FEISHU_CALENDAR in everflow_caps
        assert "dalton-earnings-calendar-sync" not in disabled_dalton_skills(
            capabilities=everflow_caps
        )
        assert get_skill("dalton-earnings-calendar-sync") is not None
    finally:
        clear_config_cache()
        get_dalton_config.cache_clear()
