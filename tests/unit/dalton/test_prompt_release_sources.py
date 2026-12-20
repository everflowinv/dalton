"""sync3 B5/D16①: Dalton data-map sources ride the prompt release digest.

Upstream #655 (``release.py``) decides from ``_sources()`` whether a deploy
changed the static prompt, and a pinned thread rebuilds on the next turn
when it did. The Dalton data map renders into ``system.md.j2`` and
``components/tool_guide.md.j2`` (loader.py's ``data-map`` hook), so its
render inputs are deploy state of the digest — without them a Dalton deploy
that only changed the map's sources would leave stale pins unrebuilt.
"""

from __future__ import annotations

from pathlib import Path

from harness.agent.prompts import release


def _data_map_sources() -> set[Path]:
    return {p for p in release._sources() if "dalton" in p.parts}


def test_the_data_map_render_inputs_are_registered_sources() -> None:
    """The four files the data map renders from — ``__init__.py`` (the module
    the loader imports), ``builder.py`` (renders the map), ``health.py``
    (builds the records the daily-cached map carries), ``sources.yaml`` (the
    spec) — are each in ``_sources()``, and the digest reads them all without
    a missing file."""
    names = {p.name for p in _data_map_sources()}
    assert {"__init__.py", "builder.py", "health.py", "sources.yaml"} <= names

    # Every listed source exists and the digest computes over the union.
    release._source_digest.cache_clear()
    try:
        assert release.source_digest()
    finally:
        release._source_digest.cache_clear()


def test_the_runtime_regenerated_overlay_is_not_a_prompt_source() -> None:
    """The OpenClaw broker overlay was removed in OC-5 and is not a prompt
    source. Hashing a runtime catalog file would flip the digest on deploy
    state rather than on a source change."""
    assert all("openclaw_overlay.json" not in p.parts for p in release._sources())


def test_the_bundle_files_beyond_code_are_registered_sources() -> None:
    """The non-``.py`` bundle files that write into the static prompt: the
    Dalton subagent plans (``bundled_agent_plans`` → ``format_subagent_summary``)
    and every bundle's manifests, whose server names/descriptions/instructions
    the tool summary renders (codex r2)."""
    sources = release._sources()
    names = {p.name for p in sources}
    assert {"dalton-reviewer.md", "dalton-evidence.md"} <= names

    from harness.config.plugins import BUNDLES_DIR

    for pattern in ("*/agents/*.md", "*/plugin.json", "*/mcp.json"):
        listed = {p.resolve() for p in BUNDLES_DIR.glob(pattern)}
        registered = {p.resolve() for p in sources}
        assert listed <= registered, f"{pattern} files missing from _sources()"


def test_a_reviewer_description_edit_changes_the_digest() -> None:
    """B5 r2 acceptance: 只改 ``plugins/dalton/agents/dalton-reviewer.md`` 的
    ``description`` 一行，``source_digest()`` 随之变化 — the description
    renders into the main agent's static prompt, so its deploy changes must
    read as a prompt-source change."""
    plan = next(
        p
        for p in release._sources()
        if p.name == "dalton-reviewer.md" and "agents" in p.parts
    )
    text = plan.read_text(encoding="utf-8")
    (desc_line,) = [ln for ln in text.splitlines() if ln.startswith("description:")]
    probed = text.replace(desc_line, desc_line + " (sync3 B5 r2 digest probe)", 1)

    release._source_digest.cache_clear()
    try:
        before = release.source_digest()
        try:
            plan.write_text(probed, encoding="utf-8")
            release._source_digest.cache_clear()
            assert release.source_digest() != before
        finally:
            plan.write_text(text, encoding="utf-8")
    finally:
        release._source_digest.cache_clear()


def test_sources_yaml_content_changes_the_digest() -> None:
    """B5 acceptance: 改 ``sources.yaml`` 内容后 ``source_digest()`` 变化 —
    a data-map deploy change reads as a prompt-source change."""
    yaml_path = next(
        p
        for p in release._sources()
        if p.name == "sources.yaml" and "data_map" in p.parts
    )
    release._source_digest.cache_clear()
    try:
        before = release.source_digest()
        original = yaml_path.read_bytes()
        try:
            yaml_path.write_bytes(original + b"\n# sync3 B5 digest probe\n")
            release._source_digest.cache_clear()
            assert release.source_digest() != before
        finally:
            yaml_path.write_bytes(original)
    finally:
        release._source_digest.cache_clear()


def test_extra_plugin_manifests_change_the_digest(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Extra plugin ``plugin.json`` / ``mcp.json`` (and optional ``agents/*.md``)
    ride ``source_digest()`` via ``dalton_prompt_release_sources``."""
    extra_root = tmp_path / "extra_plugins"
    bundle_dir = extra_root / "sample-extra"
    agents_dir = bundle_dir / "agents"
    agents_dir.mkdir(parents=True)
    plugin_json = bundle_dir / "plugin.json"
    mcp_json = bundle_dir / "mcp.json"
    agent_md = agents_dir / "helper.md"

    plugin_json.write_text('{"name":"sample-extra","version":"0.1.0"}\n', encoding="utf-8")
    mcp_json.write_text('{"mcpServers":{}}\n', encoding="utf-8")
    agent_md.write_text("---\ndescription: v1\n---\n", encoding="utf-8")

    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    release._source_digest.cache_clear()
    try:
        sources = {p.resolve() for p in release._sources()}
        assert {plugin_json.resolve(), mcp_json.resolve(), agent_md.resolve()} <= sources

        base = release.source_digest()

        plugin_json.write_text('{"name":"sample-extra","version":"0.1.1"}\n', encoding="utf-8")
        release._source_digest.cache_clear()
        after_plugin = release.source_digest()
        assert after_plugin != base

        mcp_json.write_text('{"mcpServers":{"s":{}}}\n', encoding="utf-8")
        release._source_digest.cache_clear()
        after_mcp = release.source_digest()
        assert after_mcp != after_plugin

        agent_md.write_text("---\ndescription: v2\n---\n", encoding="utf-8")
        release._source_digest.cache_clear()
        assert release.source_digest() != after_mcp
    finally:
        release._source_digest.cache_clear()
