from __future__ import annotations

from pathlib import Path

import pytest

from src.dalton.data_jobs.safe_fs import SafeFsError, safe_rmtree_under


def test_removes_a_directory_tree_under_the_base(tmp_path: Path) -> None:
    (tmp_path / "mail" / "nested").mkdir(parents=True)
    (tmp_path / "mail" / "nested" / "a.txt").write_text("x")
    safe_rmtree_under(tmp_path, "mail")
    assert not (tmp_path / "mail").exists()


def test_missing_leaf_is_a_no_op(tmp_path: Path) -> None:
    safe_rmtree_under(tmp_path, "mail")


@pytest.mark.parametrize("leaf", ["../outside", "a/b", "/abs", ".."])
def test_rejects_anything_but_one_relative_segment(tmp_path: Path, leaf: str) -> None:
    (tmp_path / "keep").mkdir()
    with pytest.raises(SafeFsError):
        safe_rmtree_under(tmp_path / "keep", leaf)
    assert (tmp_path / "keep").is_dir()
