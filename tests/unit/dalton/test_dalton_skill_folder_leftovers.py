"""A skill removed from git can leave ignored caches behind; startup must not fail on it."""

from harness.agent.middleware.skills.dalton_registry import loaded_dalton_skill_frontmatter


def test_a_folder_without_skill_md_is_skipped(tmp_path):
    kept = tmp_path / "dalton-kept"
    kept.mkdir()
    (kept / "SKILL.md").write_text("---\nname: dalton-kept\ndescription: kept\n---\nbody\n", encoding="utf-8")
    leftover = tmp_path / "dalton-removed" / "scripts" / "__pycache__"
    leftover.mkdir(parents=True)
    (leftover / "x.cpython-313.pyc").write_bytes(b"")

    declared = loaded_dalton_skill_frontmatter(skills_dir=tmp_path)

    assert list(declared) == ["dalton-kept"]
    assert declared["dalton-kept"]["description"] == "kept"
