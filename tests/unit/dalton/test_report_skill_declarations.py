"""Report skills declare their report profiles in their own SKILL.md frontmatter.

Core code builds the skill -> profile mapping from those declarations, so a
skill stripped from the core release package is simply absent.
"""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from harness.agent.middleware.skills import dalton_registry
from src.dalton.database.automation_reports import (
    GENERAL_CARD_REPORT_PROFILE,
    REPORT_PROFILES,
    validate_report_profile_metadata_for_rest,
)
from src.dalton.report_skills import clear_report_skills_cache, report_skills
from src.dalton.services import report_delivery as rd
from src.dalton.watchlist import task_owner
from tests.unit.dalton._skill_inventory import disk_skill_frontmatter


def _use_synthetic_skills_dir(monkeypatch: pytest.MonkeyPatch, skills_dir: Path) -> None:
    declared = dalton_registry.loaded_dalton_skill_frontmatter(skills_dir)
    cap_map = {
        name: dalton_registry._capability_requirement(
            dalton_registry._capabilities(meta.get("requires_capabilities"))
        )
        for name, meta in declared.items()
    }
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(dalton_registry, "_DECLARED", declared)
    monkeypatch.setattr(dalton_registry, "DALTON_SKILL_CAPABILITY_MAP", cap_map)
    clear_report_skills_cache()


def _write_skill(skills_dir: Path, name: str, frontmatter: dict) -> Path:
    import yaml

    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).rstrip()
    (skill_dir / "SKILL.md").write_text(f"---\n{header}\n---\n# {name}\n", encoding="utf-8")
    return skill_dir


def _declared_report_expectations() -> dict[str, object]:
    from src.dalton.capabilities import effective_capabilities, has_capability
    from src.dalton.report_skills import _load_plugin_report_skills

    fm = dict(disk_skill_frontmatter(dalton_registry.DALTON_SKILLS_DIR))
    active_caps = effective_capabilities()
    for name, meta in _load_plugin_report_skills(dalton_registry.DALTON_SKILLS_DIR.parents[1]).items():
        if name in fm:
            continue
        reqs = tuple(str(c).strip() for c in (meta.get("requires_capabilities") or ()) if str(c).strip())
        if all(has_capability(cap, capabilities=active_caps) for cap in reqs):
            fm[name] = meta
    exact_skill_to_profile: dict[str, str] = {}
    multi_skills: set[str] = set()
    static_profiles: set[str] = set()
    labels: dict[str, tuple[str, str]] = {}
    owner_skills: set[str] = set()
    owner_profiles: set[str] = set()
    industry_skills: set[str] = set()
    industry_profiles: set[str] = set()
    inferences: dict[str, str] = {}
    skill_static_profiles: dict[str, tuple[str, ...]] = {}

    for name, meta in fm.items():
        rp = tuple(str(p).strip() for p in (meta.get("report_profiles") or ()) if str(p).strip())
        hp = tuple(str(p).strip() for p in (meta.get("helper_report_profiles") or ()) if str(p).strip())
        provider = meta.get("report_profiles_provider")
        inference = meta.get("report_profile_inference")
        if rp and not provider and not inference and len(rp) == 1:
            exact_skill_to_profile[name] = rp[0]
        elif provider or inference or len(rp) > 1:
            multi_skills.add(name)
        if not provider and rp:
            skill_static_profiles[name] = rp
        if inference:
            inferences[name] = str(inference)
        static_profiles.update(rp)
        static_profiles.update(hp)
        for profile, lbl in (meta.get("report_profile_labels") or {}).items():
            labels[str(profile)] = (lbl["zh-CN"], lbl["en-US"])
        if meta.get("reads_owner_watchlist"):
            owner_skills.add(name)
            owner_profiles.update(rp)
        if meta.get("report_radar") == "industry_weekly":
            industry_skills.add(name)
            industry_profiles.update(rp)

    assert static_profiles
    assert labels
    return {
        "exact": exact_skill_to_profile,
        "multi": multi_skills,
        "static_skill_profiles": skill_static_profiles,
        "inferences": inferences,
        "static_profiles": static_profiles,
        "labels": labels,
        "owner_skills": owner_skills,
        "owner_profiles": owner_profiles,
        "industry_skills": industry_skills,
        "industry_profiles": industry_profiles,
    }


_AUTO_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _fresh_declarations():
    clear_report_skills_cache()
    yield
    clear_report_skills_cache()


def _tracker_config():
    from src.dalton.report_skills import load_skill_module

    return load_skill_module(
        "scripts/tracker_config.py",
        skill_dir=report_skills()["dalton-bullbear-tracker"].skill_dir,
    )


def test_declared_mapping_matches_skill_frontmatter() -> None:
    expected = _declared_report_expectations()
    declared = report_skills()

    assert set(declared) == set(expected["exact"]) | set(expected["multi"])
    for skill, profile in expected["exact"].items():
        assert declared[skill].profiles() == (profile,)
    for skill, profiles in expected["static_skill_profiles"].items():
        assert declared[skill].profiles() == profiles
    for skill, inference in expected["inferences"].items():
        assert declared[skill].inference == inference

    owner = [s for s in declared.values() if s.reads_owner_watchlist]
    assert {s.name for s in owner} == expected["owner_skills"]
    assert {p for s in owner for p in s.profiles()} == expected["owner_profiles"]


def test_report_profiles_match_skill_frontmatter_in_everflow() -> None:
    bullbear_report_profiles = _tracker_config().bullbear_report_profiles
    expected = _declared_report_expectations()

    assert set(REPORT_PROFILES) == (
        expected["static_profiles"]
        | set(bullbear_report_profiles())
        | {GENERAL_CARD_REPORT_PROFILE}
    )


def test_ticker_inference_stays_within_declared_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import create_autospec

    tracker_cfg = _tracker_config()

    monkeypatch.setattr(
        tracker_cfg,
        "bullbear_report_profiles",
        create_autospec(
            tracker_cfg.bullbear_report_profiles,
            return_value=("msft-tracker", "amzn-tracker"),
        ),
    )
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    assert rd.infer_report_profile(inst, metadata={"ticker": "META"})[0] is None
    assert rd.infer_report_profile(f"{inst}（跟踪 META）")[0] is None
    assert rd.infer_report_profile(inst, metadata={"ticker": "MSFT"})[0] == "msft-tracker"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"


def test_single_candidate_still_checks_explicit_ticker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import create_autospec

    tracker_cfg = _tracker_config()

    monkeypatch.setattr(
        tracker_cfg,
        "bullbear_report_profiles",
        create_autospec(
            tracker_cfg.bullbear_report_profiles,
            return_value=("msft-tracker",),
        ),
    )
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    assert rd.infer_report_profile(inst, metadata={"ticker": "META"})[0] is None
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(f"{inst}（跟踪 META）", metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"
    assert rd.resolve_report_profile_id(f"{inst}（跟踪 MSFT）") == "msft-tracker"


def test_ticker_inference_uses_each_skill_own_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.report_skills import ReportSkill

    other = ReportSkill(
        name="acme-ibm-tracker",
        static_profiles=("ibm-tracker",),
        profiles_provider=None,
        inference="ticker",
        reads_owner_watchlist=False,
        shared_helper_scripts=(),
        helper_report_profiles=(),
    )
    real = dict(report_skills())
    monkeypatch.setattr(rd, "report_skills", lambda: {**real, other.name: other})

    inst = "按 acme-ibm-tracker 执行"
    assert rd.extract_report_skills(inst) == ["acme-ibm-tracker"]
    assert rd.infer_report_profile(inst, metadata={"ticker": "IBM"})[0] == "ibm-tracker"
    assert rd.resolve_report_profile_id(inst, metadata={"ticker": "IBM"}) == "ibm-tracker"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "MSFT"})
    assert exc_info.value.code == "unsupported_ticker"


def test_am_pm_inference_reads_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-ampm-digest",
        {
            "name": "synth-ampm-digest",
            "description": "Synthetic AM/PM digest",
            "report_profiles": ["synth-digest-am", "synth-digest-pm"],
            "report_profile_inference": "am_pm",
        },
    )
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    clear_report_skills_cache()

    inst = "完整读取并执行 synth-ampm-digest/SKILL.md"
    assert rd.infer_report_profile(f"{inst} 晨报")[0] == "synth-digest-am"
    assert rd.infer_report_profile(f"{inst} 晚报")[0] == "synth-digest-pm"
    assert rd.infer_report_profile(inst)[0] is None


def test_only_declared_shared_helper_path_is_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-helper-owner",
        {
            "name": "synth-helper-owner",
            "description": "Owns shared helper",
            "report_profiles": ["synth-owner"],
            "shared_helper_scripts": ["scripts/md_to_report_cards.py"],
        },
    )
    _write_skill(
        skills_dir,
        "synth-other-report",
        {
            "name": "synth-other-report",
            "description": "Other report skill",
            "report_profiles": ["synth-other"],
        },
    )
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    clear_report_skills_cache()

    inst = "python synth-helper-owner/scripts/md_to_report_cards.py --in x.md"
    assert rd.extract_report_skills(inst) == []
    other = "python synth-other-report/scripts/md_to_report_cards.py --in x.md"
    assert rd.extract_report_skills(other) == ["synth-other-report"]


@pytest.mark.asyncio
async def test_core_package_without_skill_does_not_reject_route_for_task_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.llm import model_prefs as model_prefs_mod
    from src.server.database import automation as auto_db

    _core_profile(monkeypatch)
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-kept",
        {"name": "synth-kept", "description": "Kept report", "report_profiles": ["synth-kept"]},
    )
    stripped_name = "synth-stripped-report"
    stripped_dir = _write_skill(
        skills_dir,
        stripped_name,
        {
            "name": stripped_name,
            "description": "Stripped report",
            "release": "everflow_only",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-stripped"],
        },
    )
    shutil.rmtree(stripped_dir)
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    clear_report_skills_cache()

    instruction = f"按 {stripped_name} 的步骤整理本周变化"
    assert stripped_name not in report_skills()
    assert rd.extract_report_skills(instruction) == []
    assert rd.instruction_uses_report_skill(instruction) is False

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(
            auto_db.get_automation,
            return_value={
                "automation_id": _AUTO_UUID,
                "user_id": "user-1",
                "instruction": instruction,
                "metadata": {},
            },
        ),
    )
    result = await model_prefs_mod._validate_report_automation_route_entries(
        "user-1",
        {f"automation:{_AUTO_UUID}": ["discord:user:424242424242424242"]},
        {},
        via_rest=True,
        user_confirmed=False,
    )
    assert result == []


def _core_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_PROFILE", "core")


@pytest.mark.asyncio
async def test_capability_off_skill_does_not_reject_route_for_task_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.llm import model_prefs as model_prefs_mod
    from src.server.database import automation as auto_db

    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-gated-digest",
        {
            "name": "synth-gated-digest",
            "description": "Gated digest",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-digest-am"],
        },
    )
    _use_synthetic_skills_dir(monkeypatch, skills_dir)

    instruction = "完整读取并执行 synth-gated-digest/SKILL.md，定时摘要"
    assert "synth-gated-digest" not in report_skills()
    assert rd.instruction_uses_report_skill(instruction) is False
    assert "synth-digest-am" not in REPORT_PROFILES

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(
            auto_db.get_automation,
            return_value={
                "automation_id": _AUTO_UUID,
                "user_id": "user-1",
                "instruction": instruction,
                "metadata": {},
            },
        ),
    )
    result = await model_prefs_mod._validate_report_automation_route_entries(
        "user-1",
        {f"automation:{_AUTO_UUID}": ["discord:user:424242424242424242"]},
        {},
        via_rest=True,
        user_confirmed=False,
    )
    assert result == []


def test_core_package_rejects_profile_of_stripped_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-kept-report",
        {
            "name": "synth-kept-report",
            "description": "Kept report",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-kept-profile"],
        },
    )
    stripped_dir = _write_skill(
        skills_dir,
        "synth-stripped-owner",
        {
            "name": "synth-stripped-owner",
            "description": "Stripped owner report",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-stripped-profile"],
        },
    )
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    clear_report_skills_cache()
    assert "synth-stripped-profile" in REPORT_PROFILES

    shutil.rmtree(stripped_dir)
    clear_report_skills_cache()
    assert "synth-stripped-profile" not in REPORT_PROFILES
    assert "synth-kept-profile" in REPORT_PROFILES


def test_owner_watchlist_follows_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_dir = tmp_path / "skills"
    _write_skill(
        skills_dir,
        "synth-owner-skill",
        {
            "name": "synth-owner-skill",
            "description": "Reads owner watchlist",
            "report_profiles": ["synth-owner-profile"],
            "reads_owner_watchlist": True,
        },
    )
    _write_skill(
        skills_dir,
        "synth-plain-report",
        {
            "name": "synth-plain-report",
            "description": "Plain report",
            "report_profiles": ["synth-plain-profile"],
        },
    )
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    clear_report_skills_cache()

    base = {"scope": "company", "user_id": "company"}
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {"report_profile": {"profile": "synth-owner-profile"}}}
    )
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {}, "instruction": "run synth-owner-skill"}
    )
    assert not task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {"report_profile": {"profile": "synth-plain-profile"}}}
    )


def _radar(catalog: dict, kind: str) -> tuple[set[str], set[str]]:
    return (
        {p["profile"] for p in catalog["profiles"] if p["radar"] == kind},
        {s["skill"] for s in catalog["radar_skills"] if s["radar"] == kind},
    )


def test_catalog_matches_skill_frontmatter_in_everflow() -> None:
    from src.dalton.report_skills import report_profile_catalog

    expected = _declared_report_expectations()
    catalog = report_profile_catalog()
    profiles = {p["profile"]: p for p in catalog["profiles"]}
    assert len(profiles) == len(catalog["profiles"])
    # Provider profiles (one per configured ticker) come on top of the declared static profiles.
    provided = {
        name for skill in report_skills().values() if skill.profiles_provider for name in skill.profiles()
    }
    assert provided and all(name.endswith("-tracker") for name in provided)
    assert all(profiles[name]["radar"] is None for name in provided)
    profiles = {name: entry for name, entry in profiles.items() if name not in provided}
    assert set(profiles) == expected["static_profiles"]
    assert {
        name: (entry["label"]["zh-CN"], entry["label"]["en-US"]) for name, entry in profiles.items()
    } == expected["labels"]
    assert _radar(catalog, "industry_weekly") == (
        expected["industry_profiles"],
        expected["industry_skills"],
    )
    assert _radar(catalog, "owner_watchlist") == (
        expected["owner_profiles"],
        expected["owner_skills"],
    )


def test_catalog_leaves_out_trimmed_and_disabled_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.report_skills import report_profile_catalog

    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir = tmp_path / "skills"
    stripped_dir = _write_skill(
        skills_dir,
        "synth-stripped-radar",
        {
            "name": "synth-stripped-radar",
            "description": "Stripped radar skill",
            "release": "everflow_only",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-stripped-radar-p"],
            "report_radar": "industry_weekly",
        },
    )
    _write_skill(
        skills_dir,
        "synth-kept-gated",
        {
            "name": "synth-kept-gated",
            "description": "Kept gated skill",
            "requires_capabilities": ["fund_automations"],
            "report_profiles": ["synth-kept-gated-p"],
        },
    )
    shutil.rmtree(stripped_dir)
    _use_synthetic_skills_dir(monkeypatch, skills_dir)

    catalog = report_profile_catalog()
    assert "synth-stripped-radar-p" not in {p["profile"] for p in catalog["profiles"]}
    assert "synth-stripped-radar" not in {s["skill"] for s in catalog["radar_skills"]}
    assert "synth-kept-gated-p" in {p["profile"] for p in catalog["profiles"]}

    clear_report_skills_cache()
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    assert "synth-kept-gated" not in {p["skill"] for p in report_profile_catalog()["profiles"]}


def test_report_profiles_route_returns_catalog() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton.app.report_profiles_router import router
    from src.dalton.report_skills import report_profile_catalog
    from src.server.utils.api import get_current_user_id

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    response = TestClient(app).get("/api/v1/dalton/report-profiles")
    assert response.status_code == 200
    assert response.json() == report_profile_catalog()


def test_catalog_lists_provider_profiles_and_skips_a_failing_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    def skill(name: str, provider: str) -> rs.ReportSkill:
        return rs.ReportSkill(
            name=name,
            static_profiles=(),
            profiles_provider=provider,
            inference="ticker",
            reads_owner_watchlist=False,
            shared_helper_scripts=(),
            helper_report_profiles=(),
        )

    ok = skill("acme-tracker", "acme_tracker_mod:profiles")
    broken = skill("broken-tracker", "acme_tracker_mod:boom")
    def boom() -> tuple[str, ...]:
        raise RuntimeError("config missing")

    module = types.ModuleType("acme_tracker_mod")
    module.profiles = lambda: ("ibm-tracker",)
    module.boom = boom
    monkeypatch.setitem(sys.modules, "acme_tracker_mod", module)
    monkeypatch.setattr(rs, "_enabled_declarations", lambda: [broken, ok])

    assert rs.report_profile_catalog()["profiles"] == [
        {"profile": "ibm-tracker", "skill": "acme-tracker", "label": None, "radar": None}
    ]



def _failing_bullbear_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import create_autospec

    tracker_cfg = _tracker_config()
    monkeypatch.setattr(
        tracker_cfg,
        "bullbear_report_profiles",
        create_autospec(
            tracker_cfg.bullbear_report_profiles,
            side_effect=RuntimeError("tracker config unreadable"),
        ),
    )


def test_failing_provider_is_unavailable_not_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.dalton import report_skills as rs

    _failing_bullbear_provider(monkeypatch)
    with (
        caplog.at_level("WARNING", logger=rs.__name__),
        pytest.raises(rs.ReportProfilesUnavailable),
    ):
        report_skills()["dalton-bullbear-tracker"].profiles()
    assert "dalton-bullbear-tracker" in caplog.text

    # Other skills' profiles stay known; the provider's own may not be judged invalid.
    static_skill = next(s for s in report_skills().values() if not s.profiles_provider and s.profiles())
    static_profile = static_skill.profiles()[0]
    assert static_profile in rs.declared_report_profiles()
    assert static_profile in REPORT_PROFILES
    with pytest.raises(rs.ReportProfilesUnavailable):
        "msft-tracker" in REPORT_PROFILES  # noqa: B015
    assert any(p["skill"] == static_skill.name for p in rs.report_profile_catalog()["profiles"])


def test_failing_provider_never_switches_the_inferred_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing_bullbear_provider(monkeypatch)
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md（跟踪 MSFT）"
    for kwargs in ({}, {"requested_profile": "msft-tracker"}, {"metadata": {"ticker": "MSFT"}}):
        with pytest.raises(rd.ReportDeliveryError) as exc_info:
            rd.resolve_report_profile_id(inst, **kwargs)
        assert exc_info.value.code == "profiles_unavailable"

    # A task on another skill still resolves and validates.
    static_skill = next(
        s for s in report_skills().values() if not s.profiles_provider and len(s.profiles()) == 1
    )
    assert rd.resolve_report_profile_id(f"完整读取并执行 {static_skill.name}/SKILL.md") == static_skill.profiles()[0]
    with pytest.raises(ValueError, match="retry"):
        validate_report_profile_metadata_for_rest(
            {"report_profile": {"profile": "msft-tracker", "report_targets": ["feishu:chat:oc_abc"]}}
        )


def test_failing_ticker_explainer_falls_back_to_generic_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import create_autospec

    tracker_cfg = _tracker_config()
    monkeypatch.setattr(
        tracker_cfg,
        "bullbear_report_profiles",
        create_autospec(
            tracker_cfg.bullbear_report_profiles,
            return_value=("msft-tracker",),
        ),
    )
    monkeypatch.setattr(
        tracker_cfg,
        "explain_unsupported_ticker",
        create_autospec(
            tracker_cfg.explain_unsupported_ticker,
            side_effect=RuntimeError("tracker config unreadable"),
        ),
    )
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"
    assert "META" in exc_info.value.message


def test_real_provider_raises_when_config_is_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness.agent.middleware.skills import dalton_registry

    orig_skills_dir = dalton_registry.DALTON_SKILLS_DIR
    fake_skills = tmp_path / "skills"
    fake_bb = fake_skills / "dalton-bullbear-tracker"
    fake_bb.mkdir(parents=True)
    real_bb = orig_skills_dir / "dalton-bullbear-tracker" / "SKILL.md"
    (fake_bb / "SKILL.md").write_text(real_bb.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", fake_skills)
    clear_report_skills_cache()

    with pytest.raises(Exception):
        report_skills()["dalton-bullbear-tracker"].profiles()

    # Tracker + one static report skill: the static profile must not be picked instead.
    _write_skill(
        fake_skills,
        "synth-static-report",
        {
            "name": "synth-static-report",
            "description": "Synthetic static report",
            "report_profiles": ["synth-static-profile"],
        },
    )
    clear_report_skills_cache()

    mixed = (
        "完整读取并执行 dalton-bullbear-tracker/SKILL.md（跟踪 MSFT），"
        "再按 synth-static-report/SKILL.md 运行。"
    )
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(mixed)
    assert exc_info.value.code == "profiles_unavailable"


def test_read_path_warnings_survive_a_failing_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from src.dalton.services.company_automations import populate_report_and_route_warnings

    static_skill = next(s for s in report_skills().values() if not s.profiles_provider and s.profiles())
    _failing_bullbear_provider(monkeypatch)
    dynamic_meta = {
        "report_profile": {"profile": "msft-tracker", "report_targets": ["feishu:chat:oc_abc"]}
    }
    assert rd.report_profile_route_targets(dynamic_meta) == []
    assert (
        rd.build_missing_report_profile_warning(
            "完整读取并执行 dalton-bullbear-tracker/SKILL.md", dynamic_meta
        )
        is None
    )

    def item(instruction: str, metadata: dict) -> SimpleNamespace:
        return SimpleNamespace(
            engine_kind="agent",
            instruction=instruction,
            metadata=metadata,
            report_delivery_warning=None,
            route_warning=None,
            user_id="",
            scope="personal",
            automation_id=None,
            name="t",
        )

    dynamic = item("完整读取并执行 dalton-bullbear-tracker/SKILL.md", dynamic_meta)
    static = item(f"按 {static_skill.name}/SKILL.md 运行。", {})
    asyncio.run(populate_report_and_route_warnings([dynamic, static]))
    assert dynamic.report_delivery_warning is None
    assert static.report_delivery_warning == rd.MISSING_REPORT_PROFILE_WARNING


def test_load_skill_module_evicts_failed_module_from_sys_modules(tmp_path: Path) -> None:
    import sys

    from src.dalton.report_skills import load_skill_module

    skill_dir = tmp_path / "broken-skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "boom.py").write_text("raise RuntimeError('import boom')\n", encoding="utf-8")
    mod_name = "_dalton_skill_script_broken_skill_boom"

    with pytest.raises(RuntimeError, match="import boom"):
        load_skill_module("scripts/boom.py", skill_dir=skill_dir)
    assert mod_name not in sys.modules


def test_writes_tracker_calendar_declaration_and_automation_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.report_skills import (
        automation_writes_tracker_calendar,
        tracker_calendar_write_skills,
    )

    skills_dir = tmp_path / "skills"
    (skills_dir / "dalton-earnings-calendar-sync").mkdir(parents=True)
    (skills_dir / "dalton-earnings-calendar-sync" / "SKILL.md").write_text(
        "---\n"
        "name: dalton-earnings-calendar-sync\n"
        "description: personal earnings sync\n"
        "report_profiles: [earnings-calendar-sync]\n"
        "writes_tracker_calendar: true\n"
        "---\n",
        encoding="utf-8",
    )
    (skills_dir / "dalton-earnings-calendar").mkdir(parents=True)
    (skills_dir / "dalton-earnings-calendar" / "SKILL.md").write_text(
        "---\n"
        "name: dalton-earnings-calendar\n"
        "description: internal coverage calendar\n"
        "---\n",
        encoding="utf-8",
    )

    real_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(real_disabled, return_value=frozenset()),
    )
    clear_report_skills_cache()

    declared = tracker_calendar_write_skills()
    assert set(declared) == {"dalton-earnings-calendar-sync"}
    assert declared["dalton-earnings-calendar-sync"].writes_tracker_calendar is True

    # Matches by declared skill token in instruction
    assert (
        automation_writes_tracker_calendar(
            {
                "name": "dalton-my-earnings-calendar",
                "instruction": "读取并执行 dalton-earnings-calendar-sync 技能",
                "metadata": {},
            }
        )
        is True
    )
    # Matches by declared report_profile
    assert (
        automation_writes_tracker_calendar(
            {
                "name": "any",
                "instruction": "run",
                "metadata": {"report_profile": {"profile": "earnings-calendar-sync"}},
            }
        )
        is True
    )
    # Prefix-only skill name does NOT match
    assert (
        automation_writes_tracker_calendar(
            {
                "name": "dalton-earnings-calendar-sync",
                "instruction": "读取并执行 dalton-earnings-calendar 技能",
                "metadata": {},
            }
        )
        is False
    )
    # Disabled skill is refused
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(
            real_disabled,
            return_value=frozenset({"dalton-earnings-calendar-sync"}),
        ),
    )
    assert tracker_calendar_write_skills() == {}
    assert (
        automation_writes_tracker_calendar(
            {
                "instruction": "读取并执行 dalton-earnings-calendar-sync 技能",
                "metadata": {"report_profile": "earnings-calendar-sync"},
            }
        )
        is False
    )


def _write_plugin_layout(tmp_path: Path, plugin_yaml: str) -> tuple[Path, Path]:
    skills_dir = tmp_path / "plugins" / "builtin" / "skills"
    skills_dir.mkdir(parents=True)
    plugin_dir = tmp_path / "plugins" / "sample_plugin"
    plugin_dir.mkdir(parents=True)
    decl_file = plugin_dir / "report_skills.yaml"
    decl_file.write_text(plugin_yaml, encoding="utf-8")
    return skills_dir, decl_file


def test_plugin_declaration_applies_when_skill_absent_from_builtin_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir, _ = _write_plugin_layout(
        tmp_path,
        """
skills:
  sample-weekly-digest:
    report_profiles: [sample-weekly]
    report_profile_labels:
      sample-weekly:
        zh-CN: "示例周报"
        en-US: "Sample Weekly"
    report_radar: industry_weekly
    requires_capabilities: [fund_automations]
  sample-owner-digest:
    report_profiles: [sample-owner]
    reads_owner_watchlist: true
""",
    )
    real_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(real_disabled, return_value=frozenset()),
    )

    declared = rs.report_skills()
    assert set(declared) == {"sample-weekly-digest", "sample-owner-digest"}
    assert "sample-weekly" in REPORT_PROFILES
    assert "sample-owner" in REPORT_PROFILES

    catalog = rs.report_profile_catalog()
    profiles = {entry["profile"]: entry for entry in catalog["profiles"]}
    assert profiles["sample-weekly"] == {
        "profile": "sample-weekly",
        "skill": "sample-weekly-digest",
        "label": {"zh-CN": "示例周报", "en-US": "Sample Weekly"},
        "radar": "industry_weekly",
    }
    assert profiles["sample-owner"]["radar"] == "owner_watchlist"
    assert {"skill": "sample-weekly-digest", "radar": "industry_weekly"} in catalog["radar_skills"]
    assert rs.is_industry_weekly_radar_enabled() is True
    assert rs.declared_report_radars() == frozenset({"industry_weekly", "owner_watchlist"})

    base = {"scope": "company", "user_id": "company"}
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {"report_profile": {"profile": "sample-owner"}}}
    )
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {}, "instruction": "run sample-owner-digest"}
    )


def test_builtin_frontmatter_wins_over_plugin_declaration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    skills_dir, _ = _write_plugin_layout(
        tmp_path,
        """
skills:
  sample-overlap:
    report_profiles: [from-plugin]
    report_radar: industry_weekly
""",
    )
    skill_dir = skills_dir / "sample-overlap"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: sample-overlap\n"
        "description: builtin version\n"
        "report_profiles: [from-builtin]\n"
        "---\n",
        encoding="utf-8",
    )
    real_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(real_disabled, return_value=frozenset()),
    )

    declared = rs.report_skills()
    assert declared["sample-overlap"].profiles() == ("from-builtin",)
    assert declared["sample-overlap"].radar is None
    assert "from-builtin" in REPORT_PROFILES
    assert "from-plugin" not in REPORT_PROFILES


def test_plugin_declaration_respects_requires_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    skills_dir, _ = _write_plugin_layout(
        tmp_path,
        """
skills:
  sample-gated:
    report_profiles: [sample-gated-profile]
    requires_capabilities: [fund_automations, feishu_docs]
""",
    )
    real_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(real_disabled, return_value=frozenset()),
    )

    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    monkeypatch.setenv("DALTON_CAP_FEISHU_DOCS", "false")
    assert rs.report_skills() == {}
    assert "sample-gated-profile" not in REPORT_PROFILES

    monkeypatch.setenv("DALTON_CAP_FEISHU_DOCS", "true")
    assert "sample-gated" in rs.report_skills()
    assert "sample-gated-profile" in REPORT_PROFILES


def test_core_profile_ignores_plugin_declarations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir, _ = _write_plugin_layout(
        tmp_path,
        """
skills:
  sample-plugin-only:
    report_profiles: [sample-plugin-profile]
    requires_capabilities: [fund_automations]
""",
    )
    real_disabled = dalton_registry.disabled_dalton_skills
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        dalton_registry,
        "disabled_dalton_skills",
        create_autospec(real_disabled, return_value=frozenset()),
    )

    assert rs.report_skills() == {}
    assert "sample-plugin-profile" not in REPORT_PROFILES


def test_repo_dalton_data_report_skills_yaml_matches_skill_frontmatter() -> None:
    import yaml

    repo_root = dalton_registry.DALTON_SKILLS_DIR.parents[2]
    decl_path = repo_root / "plugins" / "dalton_data" / "report_skills.yaml"
    data = yaml.safe_load(decl_path.read_text(encoding="utf-8"))
    skills = data["skills"]
    assert len(skills) == 18
    assert "dalton-13f-tracker" not in skills

    checked_fields = (
        "report_profiles",
        "report_profiles_provider",
        "report_profile_inference",
        "reads_owner_watchlist",
        "shared_helper_scripts",
        "helper_report_profiles",
        "unsupported_ticker_explainer",
        "report_profile_labels",
        "report_radar",
        "journal_cross_workspace",
        "writes_tracker_calendar",
        "tool_grants",
        "requires_capabilities",
    )
    for skill_name, declared in skills.items():
        if not (dalton_registry.DALTON_SKILLS_DIR / skill_name).is_dir():
            continue
        skill_meta = dalton_registry.read_skill_frontmatter(skill_name)
        for field in checked_fields:
            assert declared.get(field) == skill_meta.get(field), f"{skill_name}.{field}"
