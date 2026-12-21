#!/usr/bin/env python3
"""Shared candidate SHA-256 parser for modeling Markdown reports (pure stdlib).

Single source of truth imported directly by ``model_check.py`` in the sandbox and
loaded by ``src/dalton/workflows/modeling_probe.py`` via ``load_skill_module``.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

_SHA_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_MODEL_CHECK_META_RE = re.compile(r"<!--\s*model-check-meta:\s*(\{.*?\})\s*-->")
_CANDIDATE_SHA_FIELD_RE = re.compile(
    r"(?:^|\n)\s*(?:-\s*)?\*{0,2}(?:model_sha256|candidate_sha256)\*{0,2}\s*[：:]\s*`?([0-9a-f]{12,64})`?",
    re.IGNORECASE,
)
_CANDIDATE_FILE_SHA_RE = re.compile(
    r"(?:^|\n)\s*-\s*\*{0,2}候选文件\*{0,2}\s*[：:][^\n]*?sha256\s*[：:]\s*([0-9a-f]{12,64})",
    re.IGNORECASE,
)
_CONSENSUS_MODEL_LINE_RE = re.compile(
    r"(?:^|\n)\s*-\s*\*{0,2}Model\*{0,2}\s*[：:]\s*`[^`]+`\s*[\(（]\s*`?(?:sha256\s*[：:]\s*)?([0-9a-f]{12,64})`?\s*[\)）]",
    re.IGNORECASE,
)
MODEL_REPORT_BASENAMES: frozenset[str] = frozenset(
    {
        "model-check.md",
        "model-review-pack.md",
        "model-audit.md",
        "consensus-diff.md",
    }
)


def parse_model_check_meta_comment(text: str) -> dict[str, object] | None:
    """Parse the structured ``<!-- model-check-meta: {...} -->`` JSON comment dict if valid."""
    if not text:
        return None
    m_meta = _MODEL_CHECK_META_RE.search(text)
    if not m_meta:
        return None
    try:
        parsed = json.loads(m_meta.group(1))
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_report_candidate_sha(rel_path: str, text: str) -> str | None:
    """Strictly parse the candidate/model SHA-256 metadata field from a model report Markdown file.

    NEVER performs arbitrary substring matching (so a ``baseline_sha256`` mentioning the current
    candidate in an older ``model-check.md`` can never falsely satisfy candidate binding).
    """
    if not text:
        return None
    base = Path(str(rel_path or "")).name.lower()

    # 1. model-check.md structured HTML comment meta (takes precedence; excludes baseline_sha256)
    parsed = parse_model_check_meta_comment(text)
    if parsed is not None:
        csha = str(parsed.get("candidate_sha256") or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{12,64}", csha):
            return csha

    # 2. Explicit candidate/model SHA header field (`- **model_sha256**: ...` or `- **candidate_sha256**: ...`)
    m_field = _CANDIDATE_SHA_FIELD_RE.search(text)
    if m_field:
        return m_field.group(1).strip().lower()

    # 3. `model-check.md` candidate file header line (`- **候选文件**：... (sha256: ...)`)
    m_cand = _CANDIDATE_FILE_SHA_RE.search(text)
    if m_cand:
        return m_cand.group(1).strip().lower()

    # 4. `consensus-diff.md` header line (`- Model: ... (<hex>)`)
    if base == "consensus-diff.md":
        m_cons = _CONSENSUS_MODEL_LINE_RE.search(text)
        if m_cons:
            return m_cons.group(1).strip().lower()

    return None


def report_matches_candidate_sha(rel_path: str, text: str, expected_sha: str) -> bool:
    """Return True iff the report's parsed candidate SHA field strictly matches ``expected_sha``."""
    want = str(expected_sha or "").strip().lower()
    if not _SHA_RE.match(want):
        return False
    found = extract_report_candidate_sha(rel_path, text)
    if not found:
        return False
    if len(found) == 64:
        return found == want
    base = Path(str(rel_path or "")).name.lower()
    if base == "consensus-diff.md" and len(found) >= 12:
        return want.startswith(found)
    return False
