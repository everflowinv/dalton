"""Unit tests for `src/dalton/provenance/declared_sources.py` and Dalton skill registry."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.agent.middleware.provenance.middleware import ProvenanceMiddleware
from src.dalton.provenance.declared_sources import expand_declared_sources


class TestExpandDeclaredSources:
    def test_whitelist_enforced(self) -> None:
        body = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "wiki:1632",
                        "route": "company-wiki",
                        "identity": "expert",
                        "publisher": "专家网络访谈",
                        "title": "2026-10-08-专家访谈.md",
                        "as_of": "2026-10-08",
                    }
                ]
            }
        )
        assert expand_declared_sources("untrusted_mcp", "research", body, "tc-1") == []
        assert expand_declared_sources("price_data", "get_stock_data", body, "tc-1") == []
        assert expand_declared_sources("", "research", body, "tc-1") == []

        res_rd = expand_declared_sources("researchdata", "research", body, "tc-1")
        assert len(res_rd) == 1
        assert res_rd[0].source_type == "research_doc"
        assert res_rd[0].identifier == "wiki:1632"
        assert res_rd[0].detail == "expert"
        assert res_rd[0].provider == "company-wiki:专家网络访谈"
        assert res_rd[0].title == "2026-10-08-专家访谈.md · 2026-10-08"
        assert res_rd[0].tool_call_id == "tc-1"

        res_sec = expand_declared_sources("dalton_sec", "get_company_facts", body, "tc-2")
        assert len(res_sec) == 1

    def test_invalid_identity_and_source_type_discarded(self) -> None:
        body = json.dumps(
            {
                "_sources": [
                    {
                        "document_id": "bad:1",
                        "identity": "invalid_identity_value",
                        "title": "Should be dropped",
                    },
                    {
                        "document_id": "bad:2",
                        "identity": "filing",
                        "source_type": "arbitrary_table_injection",
                        "title": "Should also be dropped",
                    },
                    {
                        "document_id": "good:1",
                        "identity": "filing",
                        "source_type": "sec_filing",
                        "route": "sec",
                        "publisher": "SEC EDGAR",
                        "title": "META 10-Q",
                        "as_of": "2026-07-30",
                    },
                ]
            }
        )
        out = expand_declared_sources("researchdata", "finance", body, "tc-3")
        assert len(out) == 1
        assert out[0].identifier == "good:1"
        assert out[0].source_type == "sec_filing"
        assert out[0].detail == "filing"

    def test_field_truncation_and_max_50_cap(self) -> None:
        long_id = "wiki:" + ("x" * 400)
        long_title = "T" * 500
        long_pub = "P" * 300
        long_snippet = "S" * 1000
        entries = [
            {
                "document_id": f"{long_id}_{i}",
                "route": "company-wiki",
                "identity": "internal_note",
                "publisher": long_pub,
                "title": long_title,
                "as_of": "2026-10-08",
                "snippet": long_snippet,
            }
            for i in range(70)
        ]
        body = json.dumps({"_declared_sources": entries})
        out = expand_declared_sources("researchdata", "research", body, "tc-cap")
        assert len(out) == 50
        first = out[0]
        assert len(first.identifier) <= 200
        assert first.title is not None and len(first.title) <= 300
        assert first.provider is not None and len(first.provider) <= 128
        assert first.result_snippet is not None and len(first.result_snippet) <= 500

    def test_truncated_or_malformed_body_never_raises(self) -> None:
        assert expand_declared_sources("researchdata", "research", None, "tc") == []
        assert expand_declared_sources("researchdata", "research", "", "tc") == []
        assert expand_declared_sources("researchdata", "research", "not json", "tc") == []
        assert expand_declared_sources("researchdata", "research", '{"_declared_sources": [123', "tc") == []

        # Body truncated AFTER _declared_sources array closes (simulating 64 KiB cap)
        full = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "alphaengine:123",
                        "route": "alphaengine",
                        "identity": "broker_report",
                        "publisher": "Morgan Stanley",
                        "title": "Meta Note",
                        "as_of": "2026-10-14",
                    }
                ],
                "huge_text": "A" * 5000,
            }
        )
        truncated_after_sources = full[:-2000]
        recovered = expand_declared_sources("researchdata", "research", truncated_after_sources, "tc-trunc")
        assert len(recovered) == 1
        assert recovered[0].identifier == "alphaengine:123"

    def test_middleware_extract_execute_code_integration(self) -> None:
        mw = ProvenanceMiddleware()
        body = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "wiki:1632",
                        "route": "company-wiki",
                        "identity": "expert",
                        "publisher": "专家网络访谈",
                        "title": "2026-10-08-专家访谈.md",
                        "as_of": "2026-10-08",
                    }
                ],
                "ok": True,
            }
        )
        req = SimpleNamespace(tool_call={"id": "call-99"})
        res = SimpleNamespace(
            artifact={
                "mcp_trace": [
                    {
                        "server": "researchdata",
                        "tool": "research",
                        "args": {"route": "company-wiki", "operation": "search"},
                        "result_sha256": "abc123",
                        "result_size": len(body),
                        "result_snippet": body[:200],
                        "result_body": body,
                        "timestamp": "2026-10-18T12:00:00+00:00",
                    }
                ]
            }
        )
        emitted = list(mw._extract_execute_code(req, res))
        assert len(emitted) == 2
        assert emitted[0].source_type == "mcp_tool"
        assert emitted[0].identifier == "researchdata:research"
        assert emitted[1].source_type == "research_doc"
        assert emitted[1].identifier == "wiki:1632"
        assert emitted[1].detail == "expert"



class TestDaltonSkillRegistrySingleSource:
    def test_all_dalton_skills_match_skill_md_frontmatter(self) -> None:
        import yaml

        from harness.agent.middleware.skills.dalton_registry import (
            DALTON_SKILL_DEFINITIONS,
            DALTON_SKILLS_DIR,
            _DALTON_SKILL_SPECS,
        )
        from harness.agent.middleware.skills.registry import builtin_skills

        skills = builtin_skills()

        assert len(_DALTON_SKILL_SPECS) == 62
        assert len(DALTON_SKILL_DEFINITIONS) == 62

        for name, skill_def in DALTON_SKILL_DEFINITIONS.items():
            skill_md = DALTON_SKILLS_DIR / name / "SKILL.md"
            assert skill_md.is_file(), f"Missing SKILL.md for {name}"
            text = skill_md.read_text(encoding="utf-8")
            assert text.startswith("---\n")
            end_idx = text.find("\n---\n", 4)
            frontmatter = yaml.safe_load(text[4:end_idx])
            expected_desc = frontmatter["description"].strip()

            assert expected_desc, f"Empty description in {skill_md}"
            assert skill_def.description == expected_desc
            assert skills[name].description == expected_desc
            assert "触发词" not in expected_desc, f"{name} still has trigger keyword list"
            assert len(expected_desc) <= 120, f"{name} description exceeds 120 chars: {len(expected_desc)}"

    def test_dalton_onboarding_skill_and_interview_entry(self) -> None:
        from harness.agent.middleware.skills.content import (
            SkillRequest,
            build_skill_content,
            load_skill_content,
        )
        from harness.agent.middleware.skills.registry import (
            builtin_skills,
            get_command_to_skill_map,
            list_skills,
            skills_outside_sandbox,
        )

        skill = builtin_skills()["dalton-onboarding"]
        assert skill.hidden is True
        assert skill.command is None
        assert skill.requires == ()
        assert "dalton-onboarding" not in {s["name"] for s in list_skills()}
        assert "dalton-onboarding" not in get_command_to_skill_map().values()
        assert "dalton-onboarding" in skills_outside_sandbox()

        body = load_skill_content("dalton-onboarding")
        assert body is not None
        assert ".agents/user/profile/README.md" in body
        assert ".agents/user/profile/portfolio.json" in body
        assert ".agents/user/profile/watchlist.json" in body
        assert ".agents/user/profile/preference.json" in body
        assert ".agents/user/profile/user.json" in body
        assert '"onboarding_completed": true' in body
        assert "get_brokerage_status" not in body

        injected = build_skill_content(
            [SkillRequest(name="dalton-onboarding", instruction="Start the Dalton onboarding interview")]
        )
        assert injected is not None
        assert injected.loaded_skill_names == ["dalton-onboarding"]
        assert '<loaded-skill name="dalton-onboarding">' in injected.content

        interview_tsx = (
            Path(__file__).resolve().parents[3]
            / "web"
            / "src"
            / "pages"
            / "Onboarding"
            / "dalton"
            / "interview.tsx"
        ).read_text(encoding="utf-8")
        assert "name: 'dalton-onboarding'" in interview_tsx
        assert "name: 'onboarding'" not in interview_tsx

    def test_composer_drafts_thread_send_result_chain(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        chat_view = (repo_root / "web/src/pages/ChatAgent/components/ChatView.tsx").read_text(
            encoding="utf-8"
        )
        use_chat_messages = (
            repo_root / "web/src/pages/ChatAgent/hooks/useChatMessages.ts"
        ).read_text(encoding="utf-8")
        chat_drafts = (repo_root / "web/src/lib/dalton/chatDrafts.ts").read_text(
            encoding="utf-8"
        )

        assert "return stableSendMessage(" in chat_view
        assert "): Promise<boolean> => {" in use_chat_messages
        assert "(resolved) => pending.finalizeSend(resolved === true)" in chat_drafts
        assert "pending.finalizeSend(result === true);" in chat_drafts

    def test_missing_skill_md_raises_at_load(self, tmp_path: Path) -> None:
        from harness.agent.middleware.skills.dalton_registry import (
            build_dalton_skill_definitions,
            read_skill_description,
        )

        with pytest.raises(FileNotFoundError, match="Missing Dalton SKILL.md"):
            read_skill_description("dalton-nonexistent", skills_dir=tmp_path)

        (tmp_path / "dalton-nonexistent").mkdir()
        with pytest.raises(FileNotFoundError, match="Missing Dalton SKILL.md"):
            build_dalton_skill_definitions(skills_dir=tmp_path)

    def test_missing_or_empty_description_raises_at_load(self, tmp_path: Path) -> None:
        from harness.agent.middleware.skills.dalton_registry import read_skill_description

        skill_dir = tmp_path / "dalton-broken"
        skill_dir.mkdir(parents=True)
        skill_md = skill_dir / "SKILL.md"

        skill_md.write_text("# No frontmatter\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Missing YAML frontmatter"):
            read_skill_description("dalton-broken", skills_dir=tmp_path)

        skill_md.write_text("---\nname: dalton-broken\n---\nbody\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Missing or empty 'description'"):
            read_skill_description("dalton-broken", skills_dir=tmp_path)

        skill_md.write_text("---\nname: dalton-broken\ndescription: '   '\n---\nbody\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Missing or empty 'description'"):
            read_skill_description("dalton-broken", skills_dir=tmp_path)
