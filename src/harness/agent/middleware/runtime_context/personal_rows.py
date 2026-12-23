"""Keep one person's profile and memory out of a request several people read.

Rows a thread wrote while only its owner spoke stay in its history as they were;
only the copy a model is sent loses them.
"""

from __future__ import annotations

import re

from harness.core.paths import MEMORY_INDEX_FILENAME, MEMORY_USER_DIR

_PERSONAL_UPDATE_KINDS = frozenset({"profile_changed", "memory_changed:user"})
_USER_PROFILE_TAG_RE = re.compile(r"<user_profile\b[^>]*>.*?</user_profile>", re.DOTALL)
_USER_IDENTITY_TAG_RE = re.compile(r"<user_identity\b[^>]*>(.*?)</user_identity>", re.DOTALL)
_MEMORY_TAG_RE = re.compile(r'<memory\s+path="([^"]*)"[^>]*>.*?</memory>', re.DOTALL)
_XML_SECTION_RE = re.compile(r"<[a-zA-Z][\w:-]*(?:\s[^>]*)?>")
_USER_MEMORY_PATH_SUFFIX = f"{MEMORY_USER_DIR}/{MEMORY_INDEX_FILENAME}"


def _is_user_memory_path(path: str) -> bool:
    norm = path.strip().replace("\\", "/")
    return (
        norm == "user"
        or f"/{MEMORY_USER_DIR}/" in norm
        or norm.endswith(_USER_MEMORY_PATH_SUFFIX)
        or norm.startswith(f"{MEMORY_USER_DIR}/")
    )


def strip_personal_update_text(kind: str | None, text: str, *, has_note: bool = False) -> str:
    """Return ``text`` with personal profile/memory sections removed for request-time views.

    Does not mutate persisted checkpoint or database messages.
    """
    if not text:
        return text
    if kind in _PERSONAL_UPDATE_KINDS:
        return ""
    if kind != "baseline_restated":
        return text
    stripped = _USER_PROFILE_TAG_RE.sub("", text)
    stripped = _USER_IDENTITY_TAG_RE.sub(
        lambda m: m.group(0) if "Shared workspace:" in m.group(1) else "",
        stripped,
    )
    stripped = _MEMORY_TAG_RE.sub(
        lambda m: "" if _is_user_memory_path(m.group(1)) else m.group(0),
        stripped,
    )
    if stripped == text:
        return text
    # If every restated section was personal and no note/section body remains, drop the row.
    cleaned = re.sub(r"\n{3,}", "\n\n", stripped).strip()
    if not has_note and not _XML_SECTION_RE.search(cleaned):
        return ""
    return cleaned
