"""Unit tests for `src/dalton/provenance/declared_sources.py` and Dalton skill registry."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import create_autospec

from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.prebuilt import ToolRuntime
import pytest

from harness.agent.middleware.provenance.middleware import ProvenanceMiddleware
from src.dalton import capabilities as dalton_capabilities
from src.dalton.plugin_loader import clear_plugin_index_cache
from src.dalton.provenance.declared_sources import (
    expand_declared_sources,
    expand_declared_sources_for_trace_batch,
    expand_declared_sources_for_trace_entry,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EXTRA_PLUGINS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"


class TestExpandDeclaredSources:
    def test_whitelist_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "true")
        clear_plugin_index_cache()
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
        # Retired bridge server name is no longer trusted.
        assert expand_declared_sources("researchdata", "research", body, "tc-1") == []

        res_wiki = expand_declared_sources("dalton_company_wiki", "search", body, "tc-1")
        assert len(res_wiki) == 1
        assert res_wiki[0].source_type == "research_doc"
        assert res_wiki[0].identifier == "wiki:1632"
        assert res_wiki[0].detail == "expert"
        assert res_wiki[0].provider == "company-wiki:专家网络访谈"
        assert res_wiki[0].title == "2026-10-08-专家访谈.md · 2026-10-08"
        assert res_wiki[0].tool_call_id == "tc-1"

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
        out = expand_declared_sources("dalton_sec", "list_filings", body, "tc-3")
        assert len(out) == 1
        assert out[0].identifier == "good:1"
        assert out[0].source_type == "sec_filing"
        assert out[0].detail == "filing"

    def test_field_truncation_and_max_50_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        clear_plugin_index_cache()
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
        out = expand_declared_sources("dalton_macro", "get_fred_series", body, "tc-cap")
        assert len(out) == 50
        first = out[0]
        assert len(first.identifier) <= 200
        assert first.title is not None and len(first.title) <= 300
        assert first.provider is not None and len(first.provider) <= 128
        assert first.result_snippet is not None and len(first.result_snippet) <= 500

    def test_truncated_or_malformed_body_never_raises(self) -> None:
        assert expand_declared_sources("dalton_sec", "list_filings", None, "tc") == []
        assert expand_declared_sources("dalton_sec", "list_filings", "", "tc") == []
        assert expand_declared_sources("dalton_sec", "list_filings", "not json", "tc") == []
        assert expand_declared_sources("dalton_sec", "list_filings", '{"_declared_sources": [123', "tc") == []

        # Body truncated AFTER _declared_sources array closes (simulating 64 KiB cap)
        full = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "sec:0001",
                        "route": "sec",
                        "identity": "filing",
                        "publisher": "SEC EDGAR",
                        "title": "Meta Note",
                        "as_of": "2026-10-14",
                    }
                ],
                "huge_text": "A" * 5000,
            }
        )
        truncated_after_sources = full[:-2000]
        recovered = expand_declared_sources("dalton_sec", "list_filings", truncated_after_sources, "tc-trunc")
        assert len(recovered) == 1
        assert recovered[0].identifier == "sec:0001"

    def test_middleware_extract_execute_code_integration(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        clear_plugin_index_cache()
        mw = ProvenanceMiddleware()
        body_1 = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "sec:101",
                        "route": "sec",
                        "identity": "filing",
                        "publisher": "SEC EDGAR",
                        "title": "10-Q",
                        "as_of": "2026-10-08",
                    }
                ],
                "ok": True,
            }
        )
        body_2 = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "macro:202",
                        "route": "fred",
                        "identity": "official_data",
                        "publisher": "FRED",
                        "title": "DGS10",
                        "as_of": "2026-10-09",
                    }
                ],
                "ok": True,
            }
        )
        req = ToolCallRequest(
            tool_call={"name": "ExecuteCode", "args": {}, "id": "call-99"},
            tool=None,
            state={},
            runtime=create_autospec(ToolRuntime, instance=True),
        )
        res = ToolMessage(
            content="ok",
            tool_call_id="call-99",
            artifact={
                "mcp_trace": [
                    {
                        "server": "dalton_sec",
                        "tool": "list_filings",
                        "args": {"ticker": "NVDA"},
                        "result_sha256": "abc123",
                        "result_size": len(body_1),
                        "result_snippet": body_1[:200],
                        "result_body": body_1,
                        "timestamp": "2026-10-18T12:00:00+00:00",
                    },
                    {
                        "server": "dalton_macro",
                        "tool": "get_fred_series",
                        "args": {"series": "DGS10"},
                        "result_sha256": "def456",
                        "result_size": len(body_2),
                        "result_snippet": body_2[:200],
                        "result_body": body_2,
                        "timestamp": "2026-10-18T12:01:00+00:00",
                    },
                ]
            },
        )
        # Live ExecuteCode interleaves each call with its own expanded records.
        emitted = list(mw._extract_execute_code(req, res))
        assert [item.identifier for item in emitted] == [
            "dalton_sec:list_filings",
            "sec:101",
            "dalton_macro:get_fred_series",
            "macro:202",
        ]
        assert [item.source_type for item in emitted] == [
            "mcp_tool",
            "research_doc",
            "mcp_tool",
            "research_doc",
        ]
        assert emitted[1].detail == "filing"
        assert emitted[1].tool_call_id == "call-99"
        assert emitted[1].timestamp == "2026-10-18T12:00:00+00:00"
        assert emitted[3].detail == "official_data"
        assert emitted[3].tool_call_id == "call-99"
        assert emitted[3].timestamp == "2026-10-18T12:01:00+00:00"

        # Background command batch evaluates trusted servers once and emits all originals first.
        orig_trusted_fn = dalton_capabilities.enabled_trusted_provenance_servers
        trusted_spy = create_autospec(orig_trusted_fn, side_effect=orig_trusted_fn)
        monkeypatch.setattr(dalton_capabilities, "enabled_trusted_provenance_servers", trusted_spy)
        originals = [emitted[0], emitted[2]]
        batch_declared = expand_declared_sources_for_trace_batch(originals)
        assert trusted_spy.call_count == 1
        assert [item.identifier for item in [*originals, *batch_declared]] == [
            "dalton_sec:list_filings",
            "dalton_macro:get_fred_series",
            "sec:101",
            "macro:202",
        ]
        assert [item.tool_call_id for item in batch_declared] == ["call-99", "call-99"]
        assert [item.timestamp for item in batch_declared] == [
            "2026-10-18T12:00:00+00:00",
            "2026-10-18T12:01:00+00:00",
        ]

    def test_disabled_plugin_replay_does_not_expand_declared_sources(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mw = ProvenanceMiddleware()
        body = json.dumps(
            {
                "_declared_sources": [
                    {
                        "document_id": "wiki:999",
                        "route": "company-wiki",
                        "identity": "internal_note",
                        "publisher": "Company Wiki",
                        "title": "Historical Memo",
                        "as_of": "2026-10-01",
                    }
                ]
            }
        )
        req = ToolCallRequest(
            tool_call={"name": "ExecuteCode", "args": {}, "id": "call-replay"},
            tool=None,
            state={},
            runtime=create_autospec(ToolRuntime, instance=True),
        )
        res = ToolMessage(
            content=body,
            tool_call_id="call-replay",
            artifact={
                "mcp_trace": [
                    {
                        "server": "dalton_company_wiki",
                        "tool": "search",
                        "args": {"query": "NVDA"},
                        "result_sha256": "abc123",
                        "result_size": len(body),
                        "result_snippet": body[:200],
                        "result_body": body,
                        "timestamp": "2026-10-18T12:00:00+00:00",
                    }
                ]
            },
        )

        # Enabled: expands `_declared_sources`.
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "true")
        clear_plugin_index_cache()
        enabled_out = list(mw._extract_execute_code(req, res))
        assert [item.identifier for item in enabled_out] == [
            "dalton_company_wiki:search",
            "wiki:999",
        ]
        assert enabled_out[1].tool_call_id == "call-replay"
        assert enabled_out[1].timestamp == "2026-10-18T12:00:00+00:00"
        assert len(expand_declared_sources_for_trace_entry(enabled_out[0])) == 1
        assert len(expand_declared_sources_for_trace_batch([enabled_out[0]])) == 1

        # Disabled later: replaying the historical trace keeps the raw tool record only.
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "false")
        clear_plugin_index_cache()
        disabled_out = list(mw._extract_execute_code(req, res))
        assert [item.identifier for item in disabled_out] == ["dalton_company_wiki:search"]
        assert expand_declared_sources_for_trace_entry(disabled_out[0]) == []
        assert expand_declared_sources_for_trace_batch([disabled_out[0]]) == []

    def test_everflow_production_trusted_provenance_servers_exact_set(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if not EXTRA_PLUGINS_DIR.is_dir():
            pytest.skip("commercial extra_plugins not present")
        for key in list(os.environ.keys()):
            if key.startswith("DALTON_") or key in (
                "APP_ENV",
                "SEARCH_API",
                "XAI_API_KEY",
                "CHANNEL_GATEWAY_URL",
                "LANGALPHA_CONFIG_FILE",
                "PTC_CONFIG_FILE",
            ):
                monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
        monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
        monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
        monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "http://127.0.0.1:8952/mcp")
        monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
        monkeypatch.setenv("DALTON_CAP_COMPANY_WIKI", "true")
        clear_plugin_index_cache()

        assert dalton_capabilities.enabled_trusted_provenance_servers() == frozenset(
            {
                "dalton_alphaengine",
                "dalton_bbg",
                "dalton_cnhk",
                "dalton_community",
                "dalton_company_signals",
                "dalton_company_wiki",
                "dalton_dev_ecosystem",
                "dalton_discord_history",
                "dalton_estimates",
                "dalton_funda_ai",
                "dalton_guidepoint",
                "dalton_macro",
                "dalton_market_regime",
                "dalton_office",
                "dalton_research_all",
                "dalton_sales_notes",
                "dalton_sec",
                "dalton_tmtb",
                "dalton_wechat_mp",
            }
        )



class TestDaltonSkillRegistrySingleSource:
    def test_all_dalton_skills_match_skill_md_frontmatter(self) -> None:
        import yaml

        from harness.agent.middleware.skills.dalton_registry import (
            DALTON_SKILL_DEFINITIONS,
            DALTON_SKILLS_DIR,
            _DALTON_SKILL_SPECS,
        )
        from harness.agent.middleware.skills.registry import builtin_skills
        from tests.unit.dalton._skill_inventory import disk_skill_names, disk_skill_specs

        skills = builtin_skills()
        expected_specs = disk_skill_specs(DALTON_SKILLS_DIR)
        expected_names = disk_skill_names(DALTON_SKILLS_DIR)

        assert expected_specs
        assert list(_DALTON_SKILL_SPECS) == expected_specs
        assert sorted(DALTON_SKILL_DEFINITIONS) == expected_names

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


def test_batch_expansion_skips_declared_sources_when_trust_lookup_fails(monkeypatch):
    from src.dalton import capabilities
    from src.dalton.provenance import declared_sources

    failing = create_autospec(
        capabilities.enabled_trusted_provenance_servers,
        side_effect=ValueError("broken plugin index"),
    )
    monkeypatch.setattr(capabilities, "enabled_trusted_provenance_servers", failing)
    from harness.agent.provenance.types import ProvenanceSource

    src = ProvenanceSource(
        record_id="rec-1",
        timestamp="2026-11-20T00:00:00Z",
        source_type="mcp_tool",
        identifier="dalton_sec:get_filings",
        provider="mcp:dalton_sec",
        result_body='{"_sources": []}',
        tool_call_id="call-1",
    )
    assert declared_sources.expand_declared_sources_for_trace_batch([src]) == []
    assert failing.call_count == 1
