"""Shared workspace path checks, atomic file writes, and Card Schema 2.0 writer.

The card builder is ``markdown_to_card_chunks`` from sibling ``render_card.py`` in
``dalton-conventions``. This module does not reimplement rendering; it validates
workspace paths, rejects symlinks and recipient/local-path leaks, and writes
Card Schema 2.0 JSON files.
"""

from __future__ import annotations

from collections.abc import Collection
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

_FORBIDDEN_KEYS = frozenset(
    {
        "chat" + "_id",
        "open_id",
        "receive_id",
        "union_id",
        "user_id",
        "email",
    }
)
_NEEDLES = (
    "o" + "c_",
    "disc" + "ord:user",
    "/Users" + "/",
    "file:" + "//",
)
_PATH_LEAKS = ("/Users/", "/private/", "/home/")
_DEFAULT_CONFLICT_HINT = "existing card differs; left the file unchanged"
_TEMP_CONFLICT_HINT = "existing file differs outside temp card json; left unchanged"


def find_renderer() -> Path:
    """Return the shared ``render_card.py``. Raises ``FileNotFoundError`` if it is absent."""
    here = Path(__file__).resolve()
    skill_rel = Path("dalton-conventions") / "scripts" / "render_card.py"
    candidates = [here.parent / "render_card.py"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / skill_rel)
    for parent in here.parents:
        candidates.append(parent / "plugins" / "dalton" / "skills" / skill_rel)
        candidates.append(parent / "skills" / skill_rel)
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    raise FileNotFoundError("shared card renderer is not available")


def load_renderer_module() -> Any:
    path = find_renderer()
    name = "dalton_markdown_card_" + Path(__file__).resolve().parents[1].name.replace("-", "_")
    cached = sys.modules.get(name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise FileNotFoundError("shared card renderer is not available")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def require_workspace(value: str | None) -> Path:
    """Validate ``--workspace-dir`` as an existing non-symlink directory."""
    if not value:
        raise ValueError("missing --workspace-dir")
    path = Path(value)
    if path.is_symlink():
        raise ValueError("path must stay inside the workspace")
    if not path.is_dir():
        raise ValueError("workspace not found")
    return path


def looks_like_path_leak(text: str) -> bool:
    """Return True when ``text`` contains a local host path prefix."""
    return any(marker in text for marker in _PATH_LEAKS)


def public_error(exc: BaseException) -> str:
    """Return error text with local host path leaks replaced by the exception class name."""
    text = str(exc)
    if looks_like_path_leak(text):
        return exc.__class__.__name__
    return text


def workspace_file(
    workspace: Path,
    relative: str,
    *,
    reject_parent_symlinks: bool = False,
) -> Path:
    """Resolve a workspace-relative file and reject links and path escape."""
    raw = Path(relative)
    if raw.is_absolute() or not raw.parts or any(part in ("", ".", "..") for part in raw.parts):
        raise ValueError("path must stay inside the workspace")
    root = workspace.resolve()
    if reject_parent_symlinks:
        current = workspace
        for part in raw.parts:
            current = current / part
            if current.is_symlink():
                resolved = current.resolve()
                if resolved != root and root not in resolved.parents:
                    raise ValueError("path must stay inside the workspace")
                raise ValueError("refusing symlink")
        path = workspace.joinpath(*raw.parts)
    else:
        path = workspace.joinpath(*raw.parts)
        if path.is_symlink():
            raise ValueError("refusing symlink")
    parent = path.parent.resolve()
    if parent != root and root not in parent.parents:
        raise ValueError("path must stay inside the workspace")
    return path


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("incomplete write")
        view = view[written:]


def write_bytes_exclusive(path: Path, payload: bytes) -> None:
    """Replace ``path`` via a new temp file so an existing symlink is not followed."""
    if path.is_symlink():
        raise ValueError("refusing symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            _write_all(fd, payload)
        finally:
            os.close(fd)
        os.replace(name, path)
    except OSError:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def write_bytes_new(path: Path, payload: bytes) -> bool:
    """Create ``path`` atomically, never replacing an existing file.

    Returns False when the file already exists (another run created it first).
    """
    if path.is_symlink():
        raise ValueError("refusing symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            _write_all(fd, payload)
        finally:
            os.close(fd)
        try:
            os.link(name, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def append_bytes_nofollow(path: Path, payload: bytes) -> None:
    """Append without following a symlink at the final path component.

    When appending a newline-terminated record to an existing non-empty file
    that does not end with ``b'\\n'``, prepends ``b'\\n'`` under the exclusive
    lock so records never merge onto the previous line.
    """
    if path.is_symlink():
        raise ValueError("refusing symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o644)
    try:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            to_write = payload
            if payload.endswith(b"\n") and not payload.startswith(b"\n"):
                size = os.fstat(fd).st_size
                if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                    to_write = b"\n" + payload
            _write_all(fd, to_write)
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _scan(value: Any) -> None:
    if isinstance(value, str):
        for needle in _NEEDLES:
            if needle in value:
                raise ValueError("card failed content check")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("card failed content check")
            if key.casefold() in _FORBIDDEN_KEYS:
                raise ValueError("card failed content check")
            _scan(item)
        return
    if isinstance(value, list):
        for item in value:
            _scan(item)
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise TypeError("card failed content check")


def _is_temp_card_json(relative: str, temp_card_dirs: Collection[str]) -> bool:
    parts = Path(relative).parts
    return (
        len(parts) == 3
        and parts[0] == "temp"
        and parts[1] in temp_card_dirs
        and parts[2].endswith("-card.json")
    )


def render_markdown(
    *,
    workspace: Path,
    markdown_rel: str,
    output_rel: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    always_list: bool = False,
    overwrite_temp_dirs: Collection[str] | None = None,
    atomic_create: bool = False,
    conflict_hint: str | None = None,
) -> dict[str, Any]:
    """Write a Card Schema 2.0 file. Identical bytes are reused; different bytes are kept unless allowed."""
    if not title.strip():
        raise ValueError("title is empty")
    source = workspace_file(workspace, markdown_rel)
    output = workspace_file(workspace, output_rel)
    if source == output:
        raise ValueError("card output must differ from the markdown file")
    if not source.is_file():
        raise ValueError("markdown file not found")
    markdown = source.read_text(encoding="utf-8")
    module = load_renderer_module()
    if hasattr(module, "card_markdown"):
        markdown = module.card_markdown(markdown)
    builder = getattr(module, "markdown_to_card_chunks", None)
    if builder is None:
        builder = module.markdown_to_card_elements
    built = builder(
        markdown=markdown,
        title=title,
        subtitle=subtitle,
        header_template=header_template,
    )
    cards = built if isinstance(built, list) else [built]
    if not cards:
        raise ValueError("card body is empty")
    for card in cards:
        if not isinstance(card, dict):
            raise TypeError("card schema is not 2.0")
        if card.get("schema") != "2.0":
            raise ValueError("card schema is not 2.0")
        elements = (card.get("body") or {}).get("elements") if isinstance(card.get("body"), dict) else None
        if not isinstance(elements, list):
            raise TypeError("card body is empty")
        if not elements:
            raise ValueError("card body is empty")
        _scan(card)
    payload_obj: Any = cards if always_list else (cards[0] if len(cards) == 1 else cards)
    if hasattr(module, "dump_card"):
        text = module.dump_card(payload_obj)
    else:
        text = json.dumps(payload_obj, ensure_ascii=False, indent=2) + "\n"
    encoded = text.encode("utf-8")
    temp_dirs = frozenset(overwrite_temp_dirs) if overwrite_temp_dirs else frozenset()
    if atomic_create:
        if not output.exists() and write_bytes_new(output, encoded):
            reused = False
        else:
            if output.is_symlink():
                raise ValueError("refusing symlink")
            if output.read_bytes() != encoded:
                return {
                    "ok": False,
                    "error": "card_conflict",
                    "hint": conflict_hint or _DEFAULT_CONFLICT_HINT,
                    "path": output_rel,
                }
            reused = True
    else:
        reused = False
        if output.exists():
            if output.is_symlink():
                raise ValueError("refusing symlink")
            if output.read_bytes() == encoded:
                reused = True
            elif (
                temp_dirs
                and _is_temp_card_json(output_rel, temp_dirs)
                and output.resolve().parent == workspace.resolve() / "temp" / Path(output_rel).parts[1]
            ):
                write_bytes_exclusive(output, encoded)
            else:
                hint = conflict_hint or (_TEMP_CONFLICT_HINT if temp_dirs else _DEFAULT_CONFLICT_HINT)
                return {
                    "ok": False,
                    "error": "card_conflict",
                    "hint": hint,
                    "path": output_rel,
                }
        else:
            write_bytes_exclusive(output, encoded)
    res: dict[str, Any] = {
        "ok": True,
        "reused": reused,
        "path": output_rel,
        "cards": cards,
        "chunk_count": len(cards),
    }
    if len(cards) == 1:
        res["card"] = cards[0]
    return res
