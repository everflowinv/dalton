"""Core release verifier: `scripts/dalton/` is default-deny and matches the packager."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
VERIFIER = REPO_ROOT / "scripts/standalone/verify_release_tarball.py"
PACKAGER = REPO_ROOT / "scripts/standalone/package_release.sh"
EXCLUSIONS = REPO_ROOT / "scripts/standalone/release_exclusions.py"
CHECKER = REPO_ROOT / "scripts/dalton/ops/check_core_release_package.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_verifier():
    return _load("verify_release_tarball_under_test", VERIFIER)


def _packager_allowlist_scripts_dalton() -> set[str]:
    text = PACKAGER.read_text(encoding="utf-8")
    block = text.split("ALLOWLIST_CI=(")[0]
    return {m.group(1) for m in re.finditer(r'^\s*"scripts/dalton/([^"]+)"\s*$', block, re.M)}


def test_verifier_allowlist_matches_packager_allowlist() -> None:
    verifier = _load_verifier()
    assert set(verifier.CORE_SCRIPTS_DALTON_ALLOWED) == _packager_allowlist_scripts_dalton()


def test_packager_includes_cli_and_revoke_script() -> None:
    pkg_text = PACKAGER.read_text(encoding="utf-8")
    block = pkg_text.split("ALLOWLIST_OPTIONAL=(")[0]
    assert '"cli"' in block
    assert '"scripts/dalton/revoke_computer_cli_tokens.py"' in block


def test_scripts_dalton_default_deny() -> None:
    verifier = _load_verifier()
    match = verifier._matches_forbidden_subpath
    assert match(("scripts", "dalton", "log_redaction.py")) is None
    assert match(("scripts", "dalton", "seed_openclaw_data.sh")) is None
    assert match(("scripts", "dalton")) is None
    assert match(("scripts", "dalton", "data_assets")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts", "china_2c_monitor.py")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts", "nested", "helper.py")) is None
    assert match(("scripts", "dalton", "data_assets", "everflow_only.txt")) is None
    for name in ("research_runtime", "ops", "launchd", "some_new_private_tool.py"):
        assert match(("scripts", "dalton", name, "x.py")) == ("scripts", "dalton", name)
    assert match(("scripts", "dalton", "data_assets", "skills", "kweb", "run.py")) == (
        "scripts",
        "dalton",
        "data_assets",
        "skills",
    )
    assert match(("scripts", "dalton", "data_assets", "other.txt")) == (
        "scripts",
        "dalton",
        "data_assets",
        "other.txt",
    )
    assert match(("src", "dalton", "data_jobs", "manifest.yaml")) is None
    for name in ("manifest.yaml", "everflow_defaults.yaml", "workspace.dalton.yaml"):
        assert match(("plugins", "dalton_data", "data_jobs", name)) == ("plugins", "dalton_data")
    assert match(("plugins", "dalton_data", "a.py")) == ("plugins", "dalton_data")
    assert match(("scripts", "standalone", "init.sh")) is None


def test_package_release_keeps_forbidden_scan_lists_out_of_package() -> None:
    """Decision #1: proprietary scan terms and regex rules stay out of package_release.sh and the package."""
    pkg_text = PACKAGER.read_text(encoding="utf-8")
    for literal in (
        "FORBIDDEN_REGEX_PATTERNS",
        "SCAN_TERMS=",
        "everflowinv",
        "/Users/richardlu",
        "/Users/everflow",
    ):
        assert literal not in pkg_text
    assert "check_core_release_package.py" in pkg_text
    assert "--strict-scan" in pkg_text


def test_release_gates_share_one_exclusion_list() -> None:
    """package_release.sh, verify_release_tarball.py and check_core_release_package.py read one list."""
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    deny = exclusions.RELEASE_DENY_PATHS
    trimmed = exclusions.trimmed_skill_names()
    assert trimmed
    for name in trimmed:
        assert f"{exclusions.SKILLS_DIR}{name}" in deny
    assert "scripts/standalone/release_exclusions.py" in deny

    printed = subprocess.run(
        [sys.executable, str(EXCLUSIONS)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert tuple(printed) == deny
    pkg_text = PACKAGER.read_text(encoding="utf-8")
    assert '"${SCRIPT_DIR}/release_exclusions.py"' in pkg_text
    assert "plugins/dalton/skills/" not in pkg_text

    verifier = _load_verifier()
    assert verifier.FORBIDDEN_RELEASE_SUBPATHS == tuple(tuple(p.split("/")) for p in deny)
    assert verifier.FORBIDDEN_CONTENT_PATTERNS is exclusions.LEAK_REGEX_PATTERNS

    checker = _load("check_core_release_package_under_test", CHECKER)
    assert checker.EXPORT_FORBIDDEN_PATHS[: len(deny)] == deny
    assert checker.WHOLE_PACKAGE_FORBIDDEN_REGEX_PATTERNS is exclusions.LEAK_REGEX_PATTERNS
    assert checker.PROPRIETARY_SCAN_TERMS is exclusions.PROPRIETARY_SCAN_TERMS


def test_trimmed_skills_come_from_skill_declarations() -> None:
    """Skills declaring `release: everflow_only` are the ones the Core package trims."""
    from tests.unit.dalton._skill_inventory import disk_everflow_only_skills

    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    expected = disk_everflow_only_skills(REPO_ROOT / exclusions.SKILLS_DIR)
    assert expected
    assert exclusions.trimmed_skill_names() == expected
    deny_skills = tuple(
        p[len(exclusions.SKILLS_DIR):] for p in exclusions.RELEASE_DENY_PATHS
        if p.startswith(exclusions.SKILLS_DIR)
    )
    assert deny_skills == expected


def test_core_source_scan_finds_everflow_skill_names(tmp_path: Path) -> None:
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    checker = _load("check_core_release_package_under_test", CHECKER)
    assert "src/dalton" in exclusions.CORE_SOURCE_SCAN_DIRS
    assert "src/dalton" in checker.CORE_SOURCE_SCAN_DIRS
    assert checker.check_core_release_package(repo_root=REPO_ROOT).core_source_skill_name_hits == []

    (tmp_path / "src/harness").mkdir(parents=True)
    (tmp_path / "src/harness/x.py").write_text('NAME = "dalton-richard-coverage-weekly"\n', encoding="utf-8")
    (tmp_path / "web/src/__tests__").mkdir(parents=True)
    (tmp_path / "web/src/__tests__/a.test.ts").write_text("'mark-weekly-newenergy'\n", encoding="utf-8")
    hits = checker.check_core_release_package(repo_root=tmp_path).core_source_skill_name_hits
    assert [(h["path"], h["line"]) for h in hits] == [("src/harness/x.py", 1)]

    # Names come from the declarations: a trimmed skill's report profile (hyphen + underscore) is caught too.
    skill = tmp_path / "plugins/dalton/skills/dalton-ai-app-weekly-monitor"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: dalton-ai-app-weekly-monitor\nreport_profiles: [ai-app-weekly]\n"
        "release: everflow_only\n---\n",
        encoding="utf-8",
    )
    (tmp_path / "web/src/radar.ts").write_text("const p = 'ai-app-weekly';\n", encoding="utf-8")
    hits = checker.check_core_release_package(repo_root=tmp_path).core_source_skill_name_hits
    assert ("web/src/radar.ts", 1) in [(h["path"], h["line"]) for h in hits]

    # Underscore variant of trimmed skill name + full backend module stems under plugins/*/backend/
    # are caught in src/dalton (skipping __init__, extensions, settings; never splitting into stems).
    backend_tools = tmp_path / "plugins/dalton_data/backend/tools"
    backend_tools.mkdir(parents=True)
    for boilerplate in ("__init__.py", "extensions.py", "settings.py"):
        (tmp_path / "plugins/dalton_data/backend" / boilerplate).write_text("", encoding="utf-8")
    (backend_tools / "market_digest_tools.py").write_text("", encoding="utf-8")

    terms = exclusions.core_source_skill_name_terms(exclusions.trimmed_skill_names(tmp_path), tmp_path)
    assert "ai-app-weekly-monitor" in terms
    assert "ai_app_weekly_monitor" in terms
    assert "market_digest_tools" in terms
    for skipped in ("__init__", "extensions", "settings"):
        assert skipped not in terms

    repo_terms = exclusions.core_source_skill_name_terms(exclusions.trimmed_skill_names(REPO_ROOT), REPO_ROOT)
    assert "bullbear-tracker" in repo_terms
    assert "bullbear_tracker" in repo_terms
    assert "bullbear" not in repo_terms
    assert "market_digest_tools" in repo_terms

    # Positive case: writing `market_digest_tools` into a temporary `src/dalton` file fails both
    # the repo scan and the export-directory scan (via declarations_root).
    (tmp_path / "src/dalton").mkdir(parents=True)
    (tmp_path / "src/dalton/leak.py").write_text(
        "from plugins import market_digest_tools\n", encoding="utf-8"
    )
    repo_report = checker.check_core_release_package(repo_root=tmp_path)
    assert repo_report.ok is False
    assert ("src/dalton/leak.py", 1) in [
        (h["path"], h["line"]) for h in repo_report.core_source_skill_name_hits
    ]

    export_dir = tmp_path / "export"
    (export_dir / "src/dalton").mkdir(parents=True)
    (export_dir / "src/dalton/leak.py").write_text("USE = 'market_digest_tools'\n", encoding="utf-8")
    export_report = checker.check_core_release_package(
        repo_root=tmp_path, export_dir=export_dir
    )
    assert export_report.ok is False
    assert any(
        h["path"] == "src/dalton/leak.py" and "USE = 'market_digest_tools'" in str(h["snippet"])
        for h in export_report.core_source_skill_name_hits
    )


def test_core_source_scan_reads_backend_modules_from_git_ref(tmp_path: Path) -> None:
    """With git_ref, backend module terms come from `git ls-tree` of that commit, not the working tree."""
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    checker = _load("check_core_release_package_under_test", CHECKER)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=str(repo), check=True)

    # Commit 1: has v1_only_tools.py (and boilerplate files that must be skipped).
    v1_backend = repo / "plugins/dalton_data/backend/tools"
    v1_backend.mkdir(parents=True)
    (repo / "plugins/dalton_data/backend/__init__.py").write_text("", encoding="utf-8")
    (repo / "plugins/dalton_data/backend/extensions.py").write_text("", encoding="utf-8")
    (repo / "plugins/dalton_data/backend/settings.py").write_text("", encoding="utf-8")
    (v1_backend / "v1_only_tools.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=str(repo), check=True)
    ref_v1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout.strip()

    # Commit 2 (working tree): removes v1_only_tools.py and adds v2_only_tools.py.
    (v1_backend / "v1_only_tools.py").unlink()
    (v1_backend / "v2_only_tools.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v2"], cwd=str(repo), check=True)

    assert exclusions.backend_module_terms(repo) == ("v2_only_tools",)
    assert exclusions.backend_module_terms(repo, git_ref=ref_v1) == ("v1_only_tools",)

    # Export from ref_v1 containing v1_only_tools fails even though working tree removed it;
    # mentioning v2_only_tools (which only exists in working tree) does not falsely fail ref_v1.
    export_v1_clean = tmp_path / "export_v1_clean"
    (export_v1_clean / "src/dalton").mkdir(parents=True)
    (export_v1_clean / "src/dalton/note.py").write_text("X = 'v2_only_tools'\n", encoding="utf-8")
    clean_report = checker.check_core_release_package(
        repo_root=repo, export_dir=export_v1_clean, git_ref=ref_v1
    )
    assert clean_report.core_source_skill_name_hits == []

    export_v1_leak = tmp_path / "export_v1_leak"
    (export_v1_leak / "src/dalton").mkdir(parents=True)
    (export_v1_leak / "src/dalton/leak.py").write_text("X = 'v1_only_tools'\n", encoding="utf-8")
    leak_report = checker.check_core_release_package(
        repo_root=repo, export_dir=export_v1_leak, git_ref=ref_v1
    )
    assert leak_report.ok is False
    assert [(h["path"], h["line"]) for h in leak_report.core_source_skill_name_hits] == [
        ("src/dalton/leak.py", 1)
    ]


def test_core_source_skill_name_terms_includes_plugin_report_skills_yaml(tmp_path: Path) -> None:
    """Skills migrated out of plugins/dalton/skills/ stay in leak-scan terms via report_skills.yaml."""
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    decl_dir = tmp_path / "plugins" / "sample_plugin"
    decl_dir.mkdir(parents=True)
    (decl_dir / "report_skills.yaml").write_text(
        "skills:\n"
        "  dalton-personal-sample:\n"
        "    report_profiles: [sample-am, sample-pm]\n"
        "    helper_report_profiles: [sample-helper]\n",
        encoding="utf-8",
    )

    terms = exclusions.core_source_skill_name_terms((), tmp_path)
    for expected in (
        "personal-sample",
        "personal_sample",
        "sample-am",
        "sample_am",
        "sample-pm",
        "sample_pm",
        "sample-helper",
        "sample_helper",
    ):
        assert expected in terms

    # Against the real repo, migrated skills declared in plugins/dalton_data/report_skills.yaml
    # remain covered even after their built-in directories are removed.
    repo_terms = exclusions.core_source_skill_name_terms(exclusions.trimmed_skill_names(REPO_ROOT), REPO_ROOT)
    for expected in (
        "ai-app-weekly-monitor",
        "ai_app_weekly_monitor",
        "ai-app-weekly",
        "market-digest",
        "market-digest-am",
        "market_digest_pm",
        "daily-filing-alert",
        "13f-tracker",
        "13f_tracker",
    ):
        assert expected in repo_terms


def test_packaging_reads_the_exported_tree(tmp_path: Path) -> None:
    """The deny list and `.release_trimmed` come from the exported tree's own SKILL.md
    files, and the tarball gate rejects what the package's list names."""
    import io
    import tarfile

    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    skills = tmp_path / exclusions.SKILLS_DIR
    (skills / "only-here").mkdir(parents=True)
    (skills / "only-here" / "SKILL.md").write_text(
        '---\nname: only-here\n"release": "everflow_only"\n---\n', encoding="utf-8"
    )
    (skills / "kept").mkdir()
    (skills / "kept" / "SKILL.md").write_text("---\nname: kept\n---\n", encoding="utf-8")

    printed = subprocess.run(
        [sys.executable, str(EXCLUSIONS), str(tmp_path)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert [p for p in printed if p.startswith(exclusions.SKILLS_DIR)] == [
        exclusions.SKILLS_DIR + "only-here"
    ]
    subprocess.run(
        [sys.executable, str(EXCLUSIONS), "--write-trimmed-skills", str(tmp_path)], check=True
    )
    trimmed = (tmp_path / exclusions.TRIMMED_SKILLS_FILE).read_text(encoding="utf-8")
    assert trimmed == "only-here\n"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            (exclusions.TRIMMED_SKILLS_FILE, trimmed.encode()),
            (exclusions.SKILLS_DIR + "only-here/SKILL.md", b"x\n"),
            (exclusions.SKILLS_DIR + "kept/SKILL.md", b"x\n"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    buf.seek(0)
    violations = _load_verifier().inspect_tarball(fileobj=buf)
    assert [v for v in violations if "only-here" in v]
    assert not [v for v in violations if "kept" in v]


def test_core_dalton_code_names_no_person_named_task() -> None:
    """Person-named tasks are declared in the deployment's plugins; ``src/dalton`` names none."""
    checker = _load("check_core_release_package_under_test", CHECKER)
    terms = ("richard-", "mark-weekly")
    assert set(terms) <= set(checker.PROPRIETARY_SCAN_TERMS)
    hits = checker._scan_files_for_terms(
        REPO_ROOT, checker._iter_text_files(REPO_ROOT, ("src/dalton",)), terms
    )
    assert hits == []


def test_core_kept_skills_have_no_trimmed_depends_on_skills() -> None:
    """Every skill kept in Core must only depend on skills also kept in Core (single exclusion source)."""
    from harness.agent.middleware.skills.dalton_registry import (
        DALTON_SKILLS_DIR,
        loaded_dalton_skill_frontmatter,
    )

    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    trimmed = set(exclusions.trimmed_skill_names(REPO_ROOT))
    assert trimmed

    declared = loaded_dalton_skill_frontmatter(DALTON_SKILLS_DIR)
    bad: list[tuple[str, list[str]]] = []
    for name, meta in sorted(declared.items()):
        if name in trimmed:
            continue
        raw_deps = meta.get("depends_on_skills") or ()
        deps = [str(d).strip() for d in raw_deps if str(d).strip()]
        trimmed_deps = [d for d in deps if d in trimmed]
        if trimmed_deps:
            bad.append((name, trimmed_deps))
    assert bad == [], f"Core-kept skills depend on everflow_only skills: {bad}"


def test_core_kept_skill_files_auto_traverse_zero_leak() -> None:
    """Auto-traverse every Core-kept skill file using single-source exclusions and capability maps."""
    from harness.agent.middleware.skills.dalton_registry import loaded_dalton_skill_frontmatter
    from src.dalton import content_assembly as ca_mod
    from src.dalton.capabilities import (
        CapabilityId,
        effective_capabilities,
    )
    from src.dalton.plugin_loader import evaluate_declaration_switch, load_plugin_index
    from src.dalton.profile import DeploymentProfile

    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    trimmed = exclusions.trimmed_skill_names(REPO_ROOT)
    trimmed_set = set(trimmed)
    skill_name_terms = tuple(
        t.casefold() for t in exclusions.core_source_skill_name_terms(trimmed, REPO_ROOT)
    )
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    doc_suffixes = {".md", ".mdx", ".txt", ".yaml", ".yml", ".json"}

    proprietary_terms = tuple(
        dict.fromkeys(
            (*exclusions.PROPRIETARY_SCAN_TERMS, *exclusions.WHOLE_PACKAGE_FORBIDDEN_COMMERCIAL_TERMS)
        )
    )

    skills_root = REPO_ROOT / exclusions.SKILLS_DIR
    declared_frontmatter = loaded_dalton_skill_frontmatter(skills_root)
    kept_dirs = sorted(
        p
        for p in skills_root.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in trimmed_set
    )
    assert kept_dirs

    skill_name_hits: list[str] = []
    regex_hits: list[str] = []
    assembled_hits: list[str] = []

    for skill_dir in kept_dirs:
        req_caps = frozenset(
            CapabilityId(c)
            for c in (declared_frontmatter.get(skill_dir.name, {}).get("requires_capabilities") or ())
        )
        effective_skill_caps = core_caps | req_caps
        extra_plugins_dir = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
        index_env = {"DALTON_EXTRA_PLUGINS_DIR": str(extra_plugins_dir)} if extra_plugins_dir.is_dir() else {}
        plugin_idx = load_plugin_index(environ=index_env)
        skill_disabled_connectors = tuple(
            sorted(
                server
                for server, owner in plugin_idx.by_mcp_server.items()
                if owner.has_dalton_extension
                and owner.capability_declared
                and not evaluate_declaration_switch(
                    owner,
                    active_capabilities=effective_skill_caps,
                    profile=DeploymentProfile.CORE,
                    environ={},
                )
            )
        )
        for file_path in sorted(skill_dir.rglob("*")):
            if not file_path.is_file() or file_path.suffix.lower() in exclusions.BINARY_SUFFIXES:
                continue
            rel = file_path.relative_to(REPO_ROOT).as_posix()
            raw = file_path.read_text(encoding="utf-8", errors="replace")

            for lineno, line in enumerate(raw.splitlines(), 1):
                line_cf = line.casefold()
                for term in skill_name_terms:
                    if term in line_cf:
                        skill_name_hits.append(f"{rel}:{lineno} ({term})")
                for rule_name, pattern in exclusions.LEAK_REGEX_PATTERNS:
                    if pattern.search(line):
                        regex_hits.append(f"{rel}:{lineno} ({rule_name})")

            if file_path.suffix.lower() in doc_suffixes:
                rendered = ca_mod.assemble_text(
                    raw,
                    path=file_path,
                    capabilities=core_caps,
                    discovered_servers={},
                )
                assert "DALTON_CAP" not in rendered, f"{rel} left raw DALTON_CAP marker in Core"
                rendered_cf = rendered.casefold()
                for tok in (*proprietary_terms, *skill_disabled_connectors):
                    matched = (tok in rendered) if tok == "Proprietary" else (tok.casefold() in rendered_cf)
                    if matched:
                        assembled_hits.append(f"{rel} ({tok})")
                if CapabilityId.FEISHU_DOCS not in effective_skill_caps and "feishu_create_doc" in rendered_cf:
                    assembled_hits.append(f"{rel} (feishu_create_doc)")

    assert skill_name_hits == [], f"Core-kept skills leaked trimmed skill/profile names: {skill_name_hits}"
    assert regex_hits == [], f"Core-kept skills leaked forbidden regex patterns: {regex_hits}"
    assert assembled_hits == [], f"Core-assembled skill docs leaked Everflow tokens: {assembled_hits}"

    # `src/dalton/content_assembly.py` must not branch on any trimmed skill name.
    ca_text = (REPO_ROOT / "src/dalton/content_assembly.py").read_text(encoding="utf-8").casefold()
    ca_hits = [term for term in skill_name_terms if term in ca_text]
    assert ca_hits == [], f"src/dalton/content_assembly.py still mentions trimmed skill(s): {ca_hits}"

    # Core fallback for `community_sources` drops timeline-only instructions and keeps `x_search`.
    synthetic_md_path = skills_root / "synth-alert" / "SKILL.md"
    synthetic_skill_md = (
        "<!-- DALTON_CAP:community_sources -->"
        "不要传嵌套的 `params`。`x-timeline` oldest_fetched_at oldest_returned_at "
        "只调用一次 `x_search`。"
        "<!-- DALTON_CAP_ELSE -->"
        '{"type": "x_post", "source": "x_search", "has_more": true} '
        "no_evidence X 搜索返回空结果 本步只调用一次 `x_search` 做跨人物补充"
        "<!-- /DALTON_CAP -->"
    )
    core_md = ca_mod.assemble_text(
        synthetic_skill_md,
        path=synthetic_md_path,
        capabilities=core_caps,
        discovered_servers={},
    )
    assert '"type": "x_post"' in core_md
    assert '"source": "x_search"' in core_md
    assert "no_evidence" in core_md
    assert "X 搜索返回空结果" in core_md
    assert '"has_more": true' in core_md
    assert "本步只调用一次 `x_search` 做跨人物补充" in core_md
    for timeline_only in (
        "oldest_fetched_at",
        "oldest_returned_at",
        "不要传嵌套的 `params`",
        "`x-timeline`",
        "只调用一次 `x_search`。",
    ):
        assert timeline_only not in core_md, f"Core fallback leaked timeline text: {timeline_only}"
