"""Feishu dual-mailbox ingest, production ledger, dedupe, and 3-stage commit.

Used by ``market_digest_cli.py`` for Feishu dual-mailbox ingest (``feishu_mail``)
(both personal and public Feishu mailboxes -> ``feishu_ledger.sqlite``).

Never logs access tokens, refresh tokens, signed URLs, or mail bodies.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from email import utils as email_utils
import hashlib
import html as html_mod
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import time
from typing import Any

from feishu_mail_proxy_codes import (
    is_proxy_reason_code as _is_proxy_reason_code,
    load_feishu_mail_codec as _load_feishu_mail_codec,
)

_FEISHU_MAIL_CODEC = _load_feishu_mail_codec()
_pad_b64url = _FEISHU_MAIL_CODEC.pad_b64url
_decode_feishu_b64_text = _FEISHU_MAIL_CODEC.decode_feishu_b64_text
_format_feishu_address = _FEISHU_MAIL_CODEC.format_feishu_address
_format_feishu_address_list = _FEISHU_MAIL_CODEC.format_feishu_address_list

logger = logging.getLogger(__name__)

STAGE_PRIMARY_ARCHIVE = 1  # STAGE_FUNDA_CAPTURE (funda-ai) or STAGE_EMAIL_CHUNKS (sales-notes)
STAGE_FUNDA_CAPTURE = STAGE_PRIMARY_ARCHIVE
STAGE_EMAIL_CHUNKS = STAGE_PRIMARY_ARCHIVE
STAGE_IMAGE_QUEUE = 2
STAGE_DIGEST_SNAPSHOT = 4
STAGE_ALL = STAGE_PRIMARY_ARCHIVE | STAGE_IMAGE_QUEUE | STAGE_DIGEST_SNAPSHOT

OVERLAP_48H_MS = 48 * 3600 * 1000
SHADOW_ONLY_LOOKBACK_1H_MS = 1 * 3600 * 1000
TOP_JUNCTION_OVERLAP_10M_MS = 10 * 60 * 1000
DEFAULT_MAX_TOP_PAGES = 25
DEFAULT_MAX_BACKFILL_PAGES = 25
_MAX_READ_ERROR_CODES = 10
DEFAULT_MAX_EXPIRED_PAGE_TOKEN_RETRIES = 3

# Feishu cursor/page_token expiration codes (plus generic invalid page_token detection)
_EXPIRED_PAGE_TOKEN_CODES: frozenset[int] = frozenset({1230005, 1230010, 99992402})


class EpochRevokedError(RuntimeError):
    """Raised immediately when the backend reports ``integration_epoch_revoked``."""


_SAFE_REASON_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_EMPTY_BODY_DIAG_MAX_FIELDS = 64
_EMPTY_BODY_DIAG_MAX_ATTACHMENTS = 20
_ATTACHMENT_MIME_KIND: dict[str, str] = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "text",
    "text/markdown": "text",
    "text/csv": "text",
    "application/pdf": "pdf",
    "text/calendar": "calendar",
    "application/ics": "calendar",
    "application/msword": "office",
    "application/vnd.ms-excel": "office",
    "application/vnd.ms-powerpoint": "office",
    "application/rtf": "office",
    "text/rtf": "office",
}


def _safe_reason_token(value: Any) -> str | None:
    """Return ``value`` as a short identifier-like token, or None (never mail content or tokens)."""
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    return text if _SAFE_REASON_TOKEN_RE.match(text) else None


class ProxyCallError(RuntimeError):
    """Non-success reply from the read-only mail proxy.

    ``reason_code`` (the proxy's code) and ``reason_note`` (HTTP status, Feishu code,
    transport error type) are identifier-only so callers can persist them with the shift.
    """

    def __init__(
        self,
        code: Any,
        *,
        action: str = "",
        status: Any = None,
        feishu_code: Any = None,
        detail: Any = None,
    ) -> None:
        self.reason_code = _safe_reason_token(code) or "unknown"
        notes = []
        for key, val in (("status", status), ("feishu_code", feishu_code), ("detail", detail)):
            tok = _safe_reason_token(val)
            if tok is not None:
                notes.append(f"{key}={tok}")
        self.reason_note = ";".join(notes)
        prefix = f"{action} failed: " if action else ""
        suffix = f" ({self.reason_note})" if self.reason_note else ""
        super().__init__(f"{prefix}{self.reason_code}{suffix}")

    @classmethod
    def from_response(cls, action: str, resp: Mapping[str, Any], *, default_code: str) -> ProxyCallError:
        return cls(
            _safe_reason_token(resp.get("code")) or default_code,
            action=action,
            status=resp.get("status"),
            feishu_code=resp.get("feishu_code"),
            detail=resp.get("detail"),
        )


_MAIL_READ_PARSER_CODES: frozenset[str] = frozenset(
    {
        "missing_internal_date",
        "empty_body",
    }
)
_MAIL_READ_ALLOWED_EXTRA_CODES: frozenset[str] = _MAIL_READ_PARSER_CODES | frozenset(
    {"get_message_failed", "read_failed"}
)


def _is_allowed_read_error_code(code: Any) -> bool:
    return isinstance(code, str) and (
        _is_proxy_reason_code(code) or code in _MAIL_READ_ALLOWED_EXTRA_CODES
    )


class RetryableMessageError(RuntimeError):
    """Raised when a single Feishu message fetch fails or lacks internal_date or body."""

    def __init__(
        self,
        message: str = "",
        *,
        reason_code: str | None = None,
        diagnostic: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code: str | None = (
            reason_code if _is_allowed_read_error_code(reason_code) else None
        )
        self.diagnostic: dict[str, Any] | None = (
            dict(diagnostic) if isinstance(diagnostic, Mapping) else None
        )


def _extract_read_error_code_from_response(resp: Mapping[str, Any]) -> str:
    """Return an allowlisted reason code for a failed ``get_message`` proxy reply."""
    fcode = resp.get("feishu_code")
    if isinstance(fcode, int) and not isinstance(fcode, bool) and fcode > 0:
        candidate = f"feishu_{fcode}"
        if _is_proxy_reason_code(candidate):
            return candidate
    raw_code = resp.get("code")
    if isinstance(raw_code, str) and raw_code != "feishu_upstream_error":
        return raw_code if _is_proxy_reason_code(raw_code) else "get_message_failed"
    status = resp.get("status")
    if isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599:
        candidate = f"http_{status}"
        if _is_proxy_reason_code(candidate):
            return candidate
    if isinstance(raw_code, str) and _is_proxy_reason_code(raw_code):
        return raw_code
    return "get_message_failed"


def read_error_code_for_exception(exc: BaseException) -> str:
    """Return an allowlisted reason code for a per-message read/parse failure."""
    code = getattr(exc, "reason_code", None)
    return code if _is_allowed_read_error_code(code) else "read_failed"


def top_read_error_codes(
    counts: Any,
    *,
    limit: int = _MAX_READ_ERROR_CODES,
) -> dict[str, int]:
    """Sanitize a ``{code: count}`` map to at most ``limit`` allowlisted reason codes ordered by count."""
    if not isinstance(counts, Mapping):
        return {}
    merged: dict[str, int] = {}
    for raw_code, raw_cnt in counts.items():
        if isinstance(raw_cnt, bool) or not isinstance(raw_cnt, int) or raw_cnt <= 0:
            continue
        tok = raw_code if _is_allowed_read_error_code(raw_code) else "read_failed"
        merged[tok] = merged.get(tok, 0) + raw_cnt
    ranked = sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))[: max(1, int(limit))]
    return dict(ranked)


def _safe_field_length(value: Any) -> int:
    """Return a non-negative integer length for a Feishu detail field without exposing its value."""
    if value is None:
        return 0
    if isinstance(value, (str, bytes, bytearray, Mapping, Sequence)):
        return len(value)
    return len(str(value))


def _classify_attachment_kind(raw_mime: Any) -> str:
    """Map a MIME type to a fixed attachment kind without inspecting filenames."""
    mime = str(raw_mime or "").split(";", 1)[0].strip().lower()
    if not mime:
        return "other"
    mapped = _ATTACHMENT_MIME_KIND.get(mime)
    if mapped is not None:
        return mapped
    if mime.startswith("image/"):
        return "image"
    if mime.startswith(("application/vnd.openxmlformats-officedocument.", "application/vnd.oasis.opendocument.")):
        return "office"
    return "other"


def summarize_empty_body_detail(
    detail: Mapping[str, Any],
    *,
    mailbox_key: str = "",
    plain_text: str = "",
    html_text: str = "",
) -> dict[str, Any]:
    """Build a content-free diagnostic summary of a Feishu message detail that produced ``empty_body``.

    Records only field names, integer lengths, decoded body lengths, and attachment count/kind
    (never body content, sender, subject, message IDs, raw MIME strings, or attachment filenames).
    """
    fields: dict[str, int] = {}
    for raw_k in sorted(detail.keys(), key=lambda k: str(k)):
        tok = _safe_reason_token(raw_k)
        if tok is None:
            continue
        fields[tok] = _safe_field_length(detail.get(raw_k))
        if len(fields) >= _EMPTY_BODY_DIAG_MAX_FIELDS:
            break

    raw_atts = detail.get("attachments")
    att_list = raw_atts if isinstance(raw_atts, list) else []
    att_types: list[dict[str, Any]] = []
    for att in att_list[:_EMPTY_BODY_DIAG_MAX_ATTACHMENTS]:
        if not isinstance(att, Mapping):
            continue
        entry: dict[str, Any] = {"kind": _classify_attachment_kind(att.get("mime_type"))}
        raw_atype = att.get("attachment_type")
        if isinstance(raw_atype, int) and not isinstance(raw_atype, bool):
            entry["attachment_type"] = raw_atype
        if "is_large" in att:
            entry["is_large"] = bool(att.get("is_large"))
        if "is_inline" in att:
            entry["is_inline"] = bool(att.get("is_inline"))
        raw_body = att.get("body")
        entry["body_len"] = len(raw_body) if isinstance(raw_body, (str, bytes, bytearray)) else 0
        att_types.append(entry)

    diag: dict[str, Any] = {}
    clean_mb = str(mailbox_key or "").strip().lower()
    if clean_mb in ("user", "public"):
        diag["mailbox_key"] = clean_mb
    diag["fields"] = fields
    diag["decoded_lengths"] = {
        "body_plain_text": len(plain_text),
        "body_html": len(html_text),
    }
    diag["attachment_count"] = len(att_list)
    diag["attachment_types"] = att_types
    return diag


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_rfc_message_id(raw_mid: str | None) -> str:
    """Normalize RFC 2822 Message-ID (strip whitespace and outer angle brackets, lowercase)."""
    text = str(raw_mid or "").strip()
    if not text:
        return ""
    while text.startswith("<") and text.endswith(">") and len(text) >= 2:
        text = text[1:-1].strip()
    return text.lower()


def html_to_text_canonical(html_str: str) -> str:
    """Identical HTML-to-text & whitespace folding shared by Gmail and Feishu paths (§3.2(3))."""
    text = re.sub(r"<style[^>]*>.*?</style>", "", html_str, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<(p|div|tr|li|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def canonicalize_body_for_hash(body_text: str) -> str:
    """Canonicalize email body text for cross-channel SHA-256 fallback deduplication."""
    text = str(body_text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def canonical_body_sha256(body_text: str) -> str:
    return hashlib.sha256(canonicalize_body_for_hash(body_text).encode("utf-8")).hexdigest()


def compute_mail_dedupe_key(
    rfc_message_id: str | None, body_text: str
) -> tuple[str, str, str]:
    """Return ``(dedupe_key, normalized_rfc_id, body_sha256)`` per §3.2(3) item 2."""
    norm_rfc = normalize_rfc_message_id(rfc_message_id)
    body_sha = canonical_body_sha256(body_text)
    if norm_rfc:
        return f"rfc:{norm_rfc}", norm_rfc, body_sha
    return f"sha256:{body_sha}", "", body_sha


def strip_chunk_email_prefix(chunk_content: str) -> str:
    """Strip ``chunk_email``'s ``From: ...\\nSubject: ...\\n\\n`` prefix to recover raw body text."""
    return re.sub(r"^From: [^\n]*\nSubject: [^\n]*\n\n", "", str(chunk_content or ""), count=1)


# ---------------------------------------------------------------------------
# Cross-channel deduplication table in vectors.db
# ---------------------------------------------------------------------------


def ensure_batch_commit_table(conn: sqlite3.Connection) -> None:
    """Ensure ``email_batch_commits`` table and ``email_chunks.batch_id`` column exist.

    Reader queries and recovery BOTH rely exclusively on ``email_batch_commits`` (written
    only after the SQLite data transaction commits) as the single persisted batch commit record.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS email_batch_commits (
            batch_id TEXT PRIMARY KEY,
            ingest_backend TEXT NOT NULL,
            bound_provider_account_id TEXT NOT NULL DEFAULT '',
            bound_auth_epoch INTEGER NOT NULL DEFAULT 0,
            execution_id TEXT NOT NULL DEFAULT '',
            date_str TEXT NOT NULL DEFAULT '',
            period TEXT NOT NULL DEFAULT '',
            committed_at TEXT NOT NULL,
            snapshot_published INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    try:
        commit_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if commit_cols and "execution_id" not in commit_cols:
            conn.execute(
                "ALTER TABLE email_batch_commits ADD COLUMN execution_id TEXT NOT NULL DEFAULT ''"
            )
        if commit_cols and "snapshot_published" not in commit_cols:
            conn.execute(
                "ALTER TABLE email_batch_commits ADD COLUMN snapshot_published INTEGER NOT NULL DEFAULT 1"
            )
    except sqlite3.Error:
        pass
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_chunks)").fetchall()
        }
        if cols and "batch_id" not in cols:
            conn.execute("ALTER TABLE email_chunks ADD COLUMN batch_id TEXT")
    except sqlite3.Error:
        pass
    conn.commit()


def record_batch_commit(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    ingest_backend: str,
    bound_provider_account_id: str = "",
    bound_auth_epoch: int = 0,
    execution_id: str = "",
    date_str: str = "",
    period: str = "",
    snapshot_published: bool | int = True,
    commit: bool = True,
) -> None:
    """Persist the single durable batch commit record in ``email_batch_commits``."""
    pub_flag = 1 if snapshot_published else 0
    conn.execute(
        """
        INSERT INTO email_batch_commits (
            batch_id, ingest_backend, bound_provider_account_id,
            bound_auth_epoch, execution_id, date_str, period, committed_at, snapshot_published
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id) DO UPDATE SET
            ingest_backend = excluded.ingest_backend,
            bound_provider_account_id = excluded.bound_provider_account_id,
            bound_auth_epoch = excluded.bound_auth_epoch,
            execution_id = excluded.execution_id,
            date_str = excluded.date_str,
            period = excluded.period,
            committed_at = excluded.committed_at,
            snapshot_published = MAX(email_batch_commits.snapshot_published, excluded.snapshot_published)
        """,
        (
            str(batch_id),
            str(ingest_backend),
            str(bound_provider_account_id or ""),
            int(bound_auth_epoch or 0),
            str(execution_id or ""),
            str(date_str or ""),
            str(period or ""),
            utc_now_iso(),
            pub_flag,
        ),
    )
    if commit:
        conn.commit()


def mark_batch_snapshot_published(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    commit: bool = True,
) -> None:
    """Mark a committed batch's formal snapshot as published so its dedupe rows take effect."""
    bid = str(batch_id or "").strip()
    if not bid:
        return
    ensure_batch_commit_table(conn)
    conn.execute(
        "UPDATE email_batch_commits SET snapshot_published = 1 WHERE batch_id = ?",
        (bid,),
    )
    if commit:
        conn.commit()


def get_batch_commit(
    conn: sqlite3.Connection,
    batch_id: str,
) -> dict[str, Any] | None:
    """Read a persisted batch commit record from ``email_batch_commits``."""
    bid = str(batch_id or "").strip()
    if not bid:
        return None
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if not cols:
            return None
        exec_expr = "execution_id" if "execution_id" in cols else "'' AS execution_id"
        pub_expr = "snapshot_published" if "snapshot_published" in cols else "1 AS snapshot_published"
        row = conn.execute(
            f"""
            SELECT batch_id, ingest_backend, bound_provider_account_id,
                   bound_auth_epoch, {exec_expr}, date_str, period, committed_at, {pub_expr}
            FROM email_batch_commits
            WHERE batch_id = ?
            """,
            (bid,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "batch_id": str(row[0] or ""),
        "ingest_backend": str(row[1] or ""),
        "bound_provider_account_id": str(row[2] or ""),
        "bound_auth_epoch": int(row[3] or 0),
        "execution_id": str(row[4] or ""),
        "date_str": str(row[5] or ""),
        "period": str(row[6] or ""),
        "committed_at": str(row[7] or ""),
        "snapshot_published": bool(row[8]),
    }


def is_dedupe_batch_published(
    conn: sqlite3.Connection,
    batch_id: str | None,
    *,
    source_channel: str = "",
    unpublished_batch_ids: Sequence[str] | set[str] | frozenset[str] = (),
) -> bool:
    """Return True iff a dedupe row is eligible to suppress cross-channel ingest/relabel.

    Rows tagged with a ``batch_id`` take effect ONLY when:
      1. ``batch_id`` is NOT in ``unpublished_batch_ids`` (surviving unpromoted candidate), AND
      2. ``email_batch_commits`` contains ``batch_id`` with ``snapshot_published == True``.
    Legacy rows without ``batch_id`` (e.g. historical ``legacy_gws_backfill``) stay effective.
    """
    _ = source_channel
    bid = str(batch_id or "").strip()
    if not bid:
        return True
    unpub = {str(b).strip() for b in (unpublished_batch_ids or ()) if str(b).strip()}
    if bid in unpub:
        return False
    rec = get_batch_commit(conn, bid)
    if rec is None:
        return False
    return bool(rec.get("snapshot_published"))


def ensure_dedupe_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ingested_mail_dedupe (
            dedupe_key TEXT PRIMARY KEY,
            gmail_email_id TEXT,
            rfc_message_id TEXT,
            body_sha256 TEXT,
            source_channel TEXT NOT NULL,
            source_msg_id TEXT,
            ingested_at TEXT NOT NULL,
            batch_id TEXT DEFAULT ''
        )
        """
    )
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ingested_mail_dedupe)").fetchall()}
    if "batch_id" not in cols:
        conn.execute("ALTER TABLE ingested_mail_dedupe ADD COLUMN batch_id TEXT DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_rfc ON ingested_mail_dedupe(rfc_message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_sha ON ingested_mail_dedupe(body_sha256)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_gmail ON ingested_mail_dedupe(gmail_email_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_batch ON ingested_mail_dedupe(batch_id)"
    )
    conn.commit()


def lookup_ingested_dedupe(
    conn: sqlite3.Connection,
    *,
    rfc_message_id: str | None,
    body_sha256: str,
) -> dict[str, Any] | None:
    """Look up cross-channel dedupe entry: prefer ``rfc:<id>``, fall back to ``sha256:<hex>``."""
    ensure_dedupe_table(conn)
    norm_rfc = normalize_rfc_message_id(rfc_message_id)
    if norm_rfc:
        row = conn.execute(
            "SELECT dedupe_key, gmail_email_id, rfc_message_id, body_sha256, source_channel, source_msg_id, batch_id "
            "FROM ingested_mail_dedupe WHERE dedupe_key = ?",
            (f"rfc:{norm_rfc}",),
        ).fetchone()
        if row is not None:
            return {
                "dedupe_key": row[0],
                "gmail_email_id": row[1],
                "rfc_message_id": row[2],
                "body_sha256": row[3],
                "source_channel": row[4],
                "source_msg_id": row[5],
                "batch_id": str(row[6] or ""),
            }
    if body_sha256:
        row = conn.execute(
            "SELECT dedupe_key, gmail_email_id, rfc_message_id, body_sha256, source_channel, source_msg_id, batch_id "
            "FROM ingested_mail_dedupe WHERE dedupe_key = ? OR (rfc_message_id = '' AND body_sha256 = ?)",
            (f"sha256:{body_sha256}", body_sha256),
        ).fetchone()
        if row is not None:
            return {
                "dedupe_key": row[0],
                "gmail_email_id": row[1],
                "rfc_message_id": row[2],
                "body_sha256": row[3],
                "source_channel": row[4],
                "source_msg_id": row[5],
                "batch_id": str(row[6] or ""),
            }
    return None


def record_ingested_dedupe(
    conn: sqlite3.Connection,
    *,
    dedupe_key: str,
    gmail_email_id: str | None,
    rfc_message_id: str,
    body_sha256: str,
    source_channel: str,
    source_msg_id: str,
    batch_id: str = "",
    commit: bool = True,
) -> None:
    if commit:
        ensure_dedupe_table(conn)
    clean_bid = str(batch_id or "").strip()
    vals = (
        gmail_email_id,
        rfc_message_id,
        body_sha256,
        source_channel,
        source_msg_id,
        utc_now_iso(),
        clean_bid,
    )
    row = conn.execute(
        "SELECT batch_id, source_channel FROM ingested_mail_dedupe WHERE dedupe_key = ?",
        (dedupe_key,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO ingested_mail_dedupe (dedupe_key, gmail_email_id, rfc_message_id, "
            "body_sha256, source_channel, source_msg_id, ingested_at, batch_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (dedupe_key, *vals),
        )
    elif str(row[0] or "").strip() and not is_dedupe_batch_published(
        conn, str(row[0]), source_channel=str(row[1] or "")
    ):
        conn.execute(
            "UPDATE ingested_mail_dedupe SET gmail_email_id = ?, rfc_message_id = ?, "
            "body_sha256 = ?, source_channel = ?, source_msg_id = ?, ingested_at = ?, "
            "batch_id = ? WHERE dedupe_key = ?",
            (*vals, dedupe_key),
        )
    if commit:
        conn.commit()
# ---------------------------------------------------------------------------
# Feishu Production Ledger
# ---------------------------------------------------------------------------


def mail_ingest_state_dir(data_root: Path) -> Path:
    return Path(data_root) / "state" / "mail-ingest"


def prod_ledger_path(data_root: Path) -> Path:
    return mail_ingest_state_dir(data_root) / "feishu_ledger.sqlite"


def shadow_ledger_path(data_root: Path) -> Path:
    return mail_ingest_state_dir(data_root) / "feishu_shadow_ledger.sqlite"


class FeishuLedger:
    """SQLite ledger for Feishu production ingest (``feishu_ledger.sqlite``)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.db_path.parent, 0o700)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS feishu_ingested_messages (
                    mailbox_key TEXT NOT NULL,
                    feishu_message_id TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    internal_date_ms INTEGER NOT NULL DEFAULT 0,
                    body_sha256 TEXT NOT NULL DEFAULT '',
                    image_count INTEGER NOT NULL DEFAULT 0,
                    stage_mask INTEGER NOT NULL DEFAULT 0,
                    staged_payload_path TEXT,
                    status TEXT NOT NULL DEFAULT 'in_progress',
                    batch_id TEXT,
                    execution_id TEXT NOT NULL DEFAULT '',
                    bound_provider_account_id TEXT NOT NULL DEFAULT '',
                    bound_auth_epoch INTEGER NOT NULL DEFAULT 0,
                    committed_at TEXT,
                    PRIMARY KEY (mailbox_key, feishu_message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_feishu_ingested_status
                    ON feishu_ingested_messages(mailbox_key, status);
                CREATE INDEX IF NOT EXISTS idx_feishu_ingested_dedupe
                    ON feishu_ingested_messages(dedupe_key);

                CREATE TABLE IF NOT EXISTS feishu_folder_cursors (
                    mailbox_key TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    watermark_internal_date_ms INTEGER NOT NULL,
                    top_resume_page_token TEXT,
                    top_target_floor_ms INTEGER,
                    backfill_page_token TEXT,
                    backfill_target_floor_ms INTEGER,
                    candidate_new_watermark_ms INTEGER,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (mailbox_key, folder_id)
                );
                """
            )
            msg_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(feishu_ingested_messages)").fetchall()
            }
            if "execution_id" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN execution_id TEXT NOT NULL DEFAULT ''"
                )
            if "bound_provider_account_id" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN bound_provider_account_id TEXT NOT NULL DEFAULT ''"
                )
            if "bound_auth_epoch" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN bound_auth_epoch INTEGER NOT NULL DEFAULT 0"
                )
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(feishu_folder_cursors)").fetchall()
            }
            if "top_target_floor_ms" not in cols:
                conn.execute("ALTER TABLE feishu_folder_cursors ADD COLUMN top_target_floor_ms INTEGER")
            conn.commit()
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def get_cursor(self, mailbox_key: str, folder_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feishu_folder_cursors WHERE mailbox_key = ? AND folder_id = ?",
                (mailbox_key, folder_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def upsert_cursor(
        self,
        mailbox_key: str,
        folder_id: str,
        *,
        watermark_internal_date_ms: int,
        top_resume_page_token: str | None = None,
        top_target_floor_ms: int | None = None,
        backfill_page_token: str | None = None,
        backfill_target_floor_ms: int | None = None,
        candidate_new_watermark_ms: int | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_folder_cursors (
                    mailbox_key, folder_id, watermark_internal_date_ms,
                    top_resume_page_token, top_target_floor_ms, backfill_page_token,
                    backfill_target_floor_ms, candidate_new_watermark_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox_key, folder_id) DO UPDATE SET
                    watermark_internal_date_ms = excluded.watermark_internal_date_ms,
                    top_resume_page_token = excluded.top_resume_page_token,
                    top_target_floor_ms = excluded.top_target_floor_ms,
                    backfill_page_token = excluded.backfill_page_token,
                    backfill_target_floor_ms = excluded.backfill_target_floor_ms,
                    candidate_new_watermark_ms = excluded.candidate_new_watermark_ms,
                    updated_at = excluded.updated_at
                """,
                (
                    mailbox_key,
                    folder_id,
                    int(watermark_internal_date_ms),
                    top_resume_page_token,
                    int(top_target_floor_ms) if top_target_floor_ms is not None else None,
                    backfill_page_token,
                    int(backfill_target_floor_ms) if backfill_target_floor_ms is not None else None,
                    int(candidate_new_watermark_ms) if candidate_new_watermark_ms is not None else None,
                    now,
                ),
            )
            conn.commit()
        return {
            "mailbox_key": mailbox_key,
            "folder_id": folder_id,
            "watermark_internal_date_ms": int(watermark_internal_date_ms),
            "top_resume_page_token": top_resume_page_token,
            "top_target_floor_ms": top_target_floor_ms,
            "backfill_page_token": backfill_page_token,
            "backfill_target_floor_ms": backfill_target_floor_ms,
            "candidate_new_watermark_ms": candidate_new_watermark_ms,
            "updated_at": now,
        }

    def get_message(self, mailbox_key: str, feishu_message_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feishu_ingested_messages WHERE mailbox_key = ? AND feishu_message_id = ?",
                (mailbox_key, feishu_message_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def is_committed(self, mailbox_key: str, feishu_message_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM feishu_ingested_messages WHERE mailbox_key = ? AND feishu_message_id = ?",
                (mailbox_key, feishu_message_id),
            ).fetchone()
            return row is not None and row["status"] == "committed"

    def list_incomplete_messages(self, mailbox_key: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM feishu_ingested_messages
                WHERE mailbox_key = ? AND status IN ('in_progress', 'retryable_error')
                ORDER BY internal_date_ms ASC, feishu_message_id ASC
                """,
                (mailbox_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_message(
        self,
        *,
        mailbox_key: str,
        feishu_message_id: str,
        source_type: str,
        dedupe_key: str,
        rfc_message_id: str,
        internal_date_ms: int,
        body_sha256: str = "",
        image_count: int = 0,
        stage_mask: int = 0,
        staged_payload_path: str | None = None,
        status: str = "in_progress",
        batch_id: str | None = None,
        execution_id: str = "",
        bound_provider_account_id: str = "",
        bound_auth_epoch: int = 0,
        committed_at: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_ingested_messages (
                    mailbox_key, feishu_message_id, source_type, dedupe_key, rfc_message_id,
                    internal_date_ms, body_sha256, image_count, stage_mask,
                    staged_payload_path, status, batch_id, execution_id,
                    bound_provider_account_id, bound_auth_epoch, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox_key, feishu_message_id) DO UPDATE SET
                    source_type = excluded.source_type,
                    dedupe_key = excluded.dedupe_key,
                    rfc_message_id = excluded.rfc_message_id,
                    internal_date_ms = excluded.internal_date_ms,
                    body_sha256 = excluded.body_sha256,
                    image_count = excluded.image_count,
                    stage_mask = excluded.stage_mask,
                    staged_payload_path = excluded.staged_payload_path,
                    status = excluded.status,
                    batch_id = excluded.batch_id,
                    execution_id = excluded.execution_id,
                    bound_provider_account_id = excluded.bound_provider_account_id,
                    bound_auth_epoch = excluded.bound_auth_epoch,
                    committed_at = excluded.committed_at
                """,
                (
                    mailbox_key,
                    feishu_message_id,
                    source_type,
                    dedupe_key,
                    rfc_message_id,
                    int(internal_date_ms),
                    body_sha256,
                    int(image_count),
                    int(stage_mask),
                    staged_payload_path,
                    status,
                    batch_id,
                    str(execution_id or ""),
                    str(bound_provider_account_id or ""),
                    int(bound_auth_epoch or 0),
                    committed_at,
                ),
            )
            conn.commit()

    def update_stage_mask(self, mailbox_key: str, feishu_message_id: str, stage_mask: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE feishu_ingested_messages SET stage_mask = ? WHERE mailbox_key = ? AND feishu_message_id = ?",
                (int(stage_mask), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def mark_rejected(
        self,
        mailbox_key: str,
        feishu_message_id: str,
        *,
        status: str = "epoch_mismatch_rejected",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE feishu_ingested_messages
                SET status = ?, staged_payload_path = NULL
                WHERE mailbox_key = ? AND feishu_message_id = ?
                """,
                (str(status), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def mark_committed(self, mailbox_key: str, feishu_message_id: str, *, stage_mask: int = STAGE_ALL) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE feishu_ingested_messages
                SET stage_mask = ?, status = 'committed', staged_payload_path = NULL, committed_at = ?
                WHERE mailbox_key = ? AND feishu_message_id = ?
                """,
                (int(stage_mask), utc_now_iso(), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def earliest_unmerged_internal_date_ms(
        self,
        mailbox_key: str,
        *,
        existing_dedupe_keys: set[str],
    ) -> int | None:
        """Return earliest ``internal_date_ms`` recorded in this ledger not yet in production."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT dedupe_key, internal_date_ms
                FROM feishu_ingested_messages
                WHERE mailbox_key = ? AND internal_date_ms > 0 AND dedupe_key <> ''
                ORDER BY internal_date_ms ASC
                """,
                (mailbox_key,),
            ).fetchall()
        for row in rows:
            if str(row["dedupe_key"]) not in existing_dedupe_keys:
                return int(row["internal_date_ms"])
        return None



def _iso_or_date_to_ms(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def compute_initial_production_watermark_ms(
    data_root: Path,
    vec_conn: sqlite3.Connection,
    mailbox_key: str,
    *,
    now_ms: int | None = None,
) -> int:
    """Compute initial production watermark via the Min-of-3 rule (§3.2(3), §7.4, §7.6).

    ``MIN(
        last_verified_prod_batch_start_ms - 48h,
        earliest_unmerged_shadow_feishu_only_internal_date_ms - 1h,   # when any exist
        cutover_now_ms - 48h,
    )``
    """
    ref_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    candidates: list[int] = [ref_now_ms - OVERLAP_48H_MS]

    # 1. Last verified production output timestamp from vectors.db and state/funda-ai/index.sqlite
    prod_timestamps: list[int] = []
    try:
        row = vec_conn.execute(
            "SELECT MAX(created_at), MAX(date) FROM email_chunks"
        ).fetchone()
        if row is not None:
            ts = _iso_or_date_to_ms(row[0]) or _iso_or_date_to_ms(row[1])
            if ts is not None:
                prod_timestamps.append(ts)
    except sqlite3.Error:
        pass

    funda_db = Path(data_root) / "state" / "funda-ai" / "index.sqlite"
    if funda_db.is_file():
        try:
            with sqlite3.connect(str(funda_db), timeout=15) as fconn:
                row = fconn.execute(
                    "SELECT MAX(created_at), MAX(published_at) FROM documents"
                ).fetchone()
                if row is not None:
                    ts = _iso_or_date_to_ms(row[0]) or _iso_or_date_to_ms(row[1])
                    if ts is not None:
                        prod_timestamps.append(ts)
        except sqlite3.Error:
            pass

    if prod_timestamps:
        candidates.append(max(prod_timestamps) - OVERLAP_48H_MS)

    # 2. Earliest unmerged Feishu-only message from feishu_shadow_ledger.sqlite or shadow_reports
    shadow_db = shadow_ledger_path(data_root)
    rep_dir = mail_ingest_state_dir(data_root) / "shadow_reports"
    has_rep_dir = rep_dir.is_dir()
    if shadow_db.is_file() or has_rep_dir:
        ensure_dedupe_table(vec_conn)
        existing_keys = {
            str(r[0])
            for r in vec_conn.execute("SELECT dedupe_key FROM ingested_mail_dedupe").fetchall()
            if r[0]
        }
        if funda_db.is_file():
            try:
                with sqlite3.connect(str(funda_db), timeout=15) as fconn:
                    for (alias_key,) in fconn.execute("SELECT key FROM aliases").fetchall():
                        ak = str(alias_key or "")
                        if ak.startswith("message:"):
                            norm = normalize_rfc_message_id(ak[len("message:"):])
                            if norm:
                                existing_keys.add(f"rfc:{norm}")
                        elif ak.startswith("body:"):
                            existing_keys.add(f"sha256:{ak[len('body:'):]}")
            except sqlite3.Error:
                pass
        if shadow_db.is_file():
            shadow_ledger = FeishuLedger(shadow_db)
            earliest_shadow = shadow_ledger.earliest_unmerged_internal_date_ms(
                mailbox_key,
                existing_dedupe_keys=existing_keys,
            )
            if earliest_shadow is not None:
                candidates.append(earliest_shadow - SHADOW_ONLY_LOOKBACK_1H_MS)
        if has_rep_dir:
            earliest_rep_ms: int | None = None
            try:
                rep_paths = sorted(rep_dir.glob("shadow_*.json"))
            except OSError:
                rep_paths = []
            for rp in rep_paths:
                try:
                    rdoc = json.loads(rp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(rdoc, Mapping) or rdoc.get("shift_succeeded") is not True:
                    continue
                for item in rdoc.get("feishu_only_messages") or ():
                    if not isinstance(item, Mapping):
                        continue
                    if str(item.get("mailbox_key") or "").strip() != mailbox_key:
                        continue
                    dkey = str(item.get("dedupe_key") or "").strip()
                    if not dkey or dkey in existing_keys:
                        continue
                    ts_ms = int(item.get("internal_date_ms") or 0)
                    if ts_ms > 0 and (earliest_rep_ms is None or ts_ms < earliest_rep_ms):
                        earliest_rep_ms = ts_ms
            if earliest_rep_ms is not None:
                candidates.append(earliest_rep_ms - SHADOW_ONLY_LOOKBACK_1H_MS)

    return max(0, min(candidates))


# ---------------------------------------------------------------------------
# UDS Proxy Client wrapper for market_digest_cli.py
# ---------------------------------------------------------------------------


class FeishuMailProxyClient:
    """Thin client talking to the parent's 0600 UDS read-only proxy."""

    def __init__(self, descriptor: Mapping[str, Any]) -> None:
        self.descriptor = dict(descriptor)
        self.execution_id = str(descriptor.get("execution_id") or "").strip()
        self.socket_path = str(descriptor.get("uds_socket_path") or "").strip()
        self.session_secret = str(descriptor.get("session_secret") or "").strip()
        self.ingest_backend = str(descriptor.get("ingest_backend") or "").strip()
        self.mode = str(descriptor.get("mode") or "").strip()
        self.run_mode = str(descriptor.get("run_mode") or "").strip()
        self.production_source = str(descriptor.get("production_source") or "").strip()
        raw_shadow = descriptor.get("shadow_source")
        self.shadow_source = (
            str(raw_shadow).strip() if isinstance(raw_shadow, str) and raw_shadow.strip() else None
        )
        self.has_user_mailbox = bool(descriptor.get("has_user_mailbox"))
        self.has_public_mailbox = bool(descriptor.get("has_public_mailbox"))
        try:
            self.bound_auth_epoch = int(descriptor.get("bound_auth_epoch") or 0)
        except (TypeError, ValueError):
            self.bound_auth_epoch = 0
        self.bound_provider_account_id = str(descriptor.get("bound_provider_account_id") or "").strip()

    def call(
        self,
        *,
        action: str,
        mailbox: str = "",
        params: Mapping[str, Any] | None = None,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        req = {
            "session_secret": self.session_secret,
            "action": action,
            "mailbox": mailbox,
            "params": dict(params) if params is not None else {},
        }
        raw_req = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(float(timeout))
        try:
            sock.connect(self.socket_path)
            sock.sendall(raw_req)
            buf = bytearray()
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
        finally:
            sock.close()
        raw_line = bytes(buf).split(b"\n", 1)[0]
        resp = json.loads(raw_line.decode("utf-8"))
        if not isinstance(resp, dict):
            raise RuntimeError("Invalid UDS proxy response")
        if resp.get("code") == "integration_epoch_revoked":
            raise EpochRevokedError("integration_epoch_revoked")
        return resp

    def check_epoch(self) -> None:
        if not self.has_user_mailbox:
            return
        resp = self.call(action="check_epoch")
        if resp.get("ok") is not True:
            if resp.get("code") == "integration_epoch_revoked":
                raise EpochRevokedError("integration_epoch_revoked")
            raise ProxyCallError.from_response("check_epoch", resp, default_code="epoch_check_failed")

    def list_folders(self, mailbox: str) -> list[dict[str, Any]]:
        resp = self.call(action="list_folders", mailbox=mailbox)
        if resp.get("ok") is not True:
            raise ProxyCallError.from_response("list_folders", resp, default_code="list_folders_failed")
        items = (resp.get("data") or {}).get("items") or []
        return [i for i in items if isinstance(i, dict)]

    def list_messages(
        self,
        mailbox: str,
        *,
        folder_id: str = "INBOX",
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"folder_id": folder_id, "page_size": page_size}
        if page_token:
            params["page_token"] = page_token
        resp = self.call(action="list_messages", mailbox=mailbox, params=params)
        if resp.get("ok") is not True:
            fcode = resp.get("feishu_code")
            if fcode in _EXPIRED_PAGE_TOKEN_CODES:
                return {"_expired_page_token": True, "items": [], "has_more": False}
            raise ProxyCallError.from_response("list_messages", resp, default_code="list_messages_failed")
        return dict(resp.get("data") or {})

    def get_message(self, mailbox: str, message_id: str) -> dict[str, Any]:
        resp = self.call(
            action="get_message",
            mailbox=mailbox,
            params={"message_id": message_id},
        )
        if resp.get("ok") is not True:
            rc = _extract_read_error_code_from_response(resp)
            raise RetryableMessageError(f"get_message failed ({rc})", reason_code=rc)
        data = resp.get("data") or {}
        if isinstance(data.get("message"), dict):
            return dict(data["message"])
        return dict(data)


# ---------------------------------------------------------------------------
# Structured Feishu message parsing & mail classification
# ---------------------------------------------------------------------------

_IMAGE_EXT_TO_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _encode_b64url_text(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _infer_image_mime_type(filename: str, raw_mime: str) -> str:
    mime = raw_mime.strip().lower()
    if mime.startswith("image/"):
        return mime
    return _IMAGE_EXT_TO_MIME.get(Path(filename).suffix.lower(), "image/png")


def _parse_internal_date_ms(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val * 1000 if val < 10_000_000_000 else val


def parse_feishu_message(
    detail: Mapping[str, Any],
    *,
    mailbox_key: str,
    feishu_message_id: str,
) -> dict[str, Any]:
    """Build ``mail`` dict + isomorphic ``_mime_payload`` from Feishu structured message fields."""
    internal_date_ms = _parse_internal_date_ms(detail.get("internal_date"))
    if internal_date_ms is None:
        raise RetryableMessageError("missing_internal_date", reason_code="missing_internal_date")

    plain_text = _decode_feishu_b64_text(detail.get("body_plain_text"), is_html=False)
    html_text = _decode_feishu_b64_text(detail.get("body_html"), is_html=True)

    if plain_text.strip():
        body = plain_text
    elif html_text.strip():
        body = html_to_text_canonical(html_text)
    else:
        body = ""

    if not body.strip():
        diag = summarize_empty_body_detail(
            detail,
            mailbox_key=mailbox_key,
            plain_text=plain_text,
            html_text=html_text,
        )
        logger.warning(
            "feishu_mail empty_body diagnostic: %s",
            json.dumps(diag, ensure_ascii=False, sort_keys=True),
        )
        raise RetryableMessageError("empty_body", reason_code="empty_body", diagnostic=diag)

    from_addr, _ = _format_feishu_address(detail.get("head_from"))
    to_header = _format_feishu_address_list(detail.get("to"))
    reply_to_header = _format_feishu_address_list(detail.get("reply_to"))
    subject = str(detail.get("subject") or "").strip()
    date_header = email_utils.format_datetime(
        datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc)
    )

    raw_smtp_mid = str(detail.get("smtp_message_id") or "").strip()
    stripped_mid = raw_smtp_mid.strip("<>").strip() if raw_smtp_mid else ""
    bracketed_mid = f"<{stripped_mid}>" if stripped_mid else ""

    dedupe_key, norm_rfc, body_sha = compute_mail_dedupe_key(bracketed_mid, body)

    headers: list[dict[str, str]] = []
    for name, value in (
        ("From", from_addr),
        ("To", to_header),
        ("Reply-To", reply_to_header),
        ("Subject", subject),
        ("Date", date_header),
        ("Message-ID", bracketed_mid),
    ):
        if value:
            headers.append({"name": name, "value": value})

    parts: list[dict[str, Any]] = []
    if plain_text.strip():
        parts.append(
            {
                "mimeType": "text/plain",
                "filename": "",
                "headers": [],
                "body": {"data": _encode_b64url_text(plain_text)},
            }
        )
    if html_text.strip():
        parts.append(
            {
                "mimeType": "text/html",
                "filename": "",
                "headers": [],
                "body": {"data": _encode_b64url_text(html_text)},
            }
        )

    raw_atts = detail.get("attachments")
    remaining_attachments: list[dict[str, Any]] = []
    if isinstance(raw_atts, list):
        for att in raw_atts:
            if not isinstance(att, Mapping):
                continue
            att_id = str(att.get("id") or att.get("attachment_id") or "").strip()
            filename = str(att.get("filename") or "")
            cid = str(att.get("cid") or "").strip().strip("<>")
            mime_type = str(att.get("mime_type") or "").strip().lower()
            raw_att_body = att.get("body")
            padded_att_body = _pad_b64url(raw_att_body) if isinstance(raw_att_body, str) else ""

            is_img = (
                (bool(cid) and not Path(filename).suffix)
                or Path(filename).suffix.lower() in _IMAGE_EXT_TO_MIME
                or mime_type.startswith("image/")
            )
            if is_img and (padded_att_body or att_id):
                att_headers = [{"name": "Content-ID", "value": f"<{cid}>"}] if cid else []
                att_body: dict[str, str] = (
                    {"data": padded_att_body} if padded_att_body else {"attachmentId": att_id}
                )
                parts.append(
                    {
                        "mimeType": _infer_image_mime_type(filename, mime_type),
                        "filename": filename,
                        "headers": att_headers,
                        "body": att_body,
                    }
                )
            else:
                remaining_attachments.append(
                    {
                        "id": att_id,
                        "filename": filename,
                        "cid": cid,
                        "mime_type": mime_type,
                        "is_inline": bool(att.get("is_inline", False)),
                    }
                )

    mail_id = f"feishu:{mailbox_key}:{feishu_message_id}"
    mime_wrapper = {
        "id": mail_id,
        "internalDate": str(internal_date_ms),
        "payload": {
            "mimeType": "multipart/mixed",
            "filename": "",
            "headers": headers,
            "body": {},
            "parts": parts,
        },
    }

    return {
        "id": mail_id,
        "from": from_addr,
        "subject": subject,
        "date": date_header,
        "body": body,
        "rfc_message_id": norm_rfc,
        "dedupe_key": dedupe_key,
        "body_sha256": body_sha,
        "internal_date_ms": internal_date_ms,
        "_mime_payload": mime_wrapper,
        "_feishu_mailbox_key": mailbox_key,
        "_feishu_message_id": feishu_message_id,
        "_feishu_attachments": remaining_attachments,
        "_x_original_from": "",
        "_reply_to": reply_to_header,
    }


_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _normalize_whitelist_domain(raw: object) -> str | None:
    dom = str(raw or "").strip().lower()
    if dom.startswith("@"):
        dom = dom[1:].strip()
    dom = dom.rstrip(".")
    if not dom or dom.startswith(".") or "@" in dom or any(ch.isspace() for ch in dom):
        return None
    labels = dom.split(".")
    if any(not _DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return None
    return dom


def _extract_header_email_domains(header_values: Sequence[str]) -> list[str]:
    out: list[str] = []
    non_empty = [v for v in header_values if isinstance(v, str) and v.strip()]
    if not non_empty:
        return out
    for _display, addr in email_utils.getaddresses(non_empty):
        cleaned = str(addr or "").strip().lower()
        if cleaned.count("@") != 1:
            continue
        local, host = cleaned.split("@", 1)
        if not local or any(ch.isspace() for ch in local):
            continue
        host = host.rstrip(".")
        if not host or host.startswith(".") or any(ch.isspace() for ch in host):
            continue
        labels = host.split(".")
        if any(not _DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
            continue
        out.append(host)
    return out


def matches_sales_domains(mail: Mapping[str, Any], domains: Sequence[str]) -> bool:
    """Match sell-side whitelist domains across ``From``, ``X-Original-From``, and ``Reply-To`` (§3.2(3)).

    Parses RFC 5322 email addresses from the three headers and enforces exact domain-boundary
    matching (``@example.com`` or subdomain ``@sub.example.com``; never substring matching).
    Returns ``False`` when the configured whitelist is empty.
    """
    normalized_domains: list[str] = []
    for d in domains:
        norm = _normalize_whitelist_domain(d)
        if norm is not None:
            normalized_domains.append(norm)
    if not normalized_domains:
        return False
    header_values = [
        str(mail.get("from") or ""),
        str(mail.get("_x_original_from") or ""),
        str(mail.get("_reply_to") or ""),
    ]
    addr_domains = _extract_header_email_domains(header_values)
    if not addr_domains:
        return False
    for host in addr_domains:
        for dom in normalized_domains:
            if host == dom or host.endswith("." + dom):
                return True
    return False


def classify_feishu_mail(
    mail: Mapping[str, Any],
    *,
    mailbox_key: str,
    domains: Sequence[str],
    is_funda_fn: Callable[[Mapping[str, Any]], bool],
) -> str | None:
    """Return ``'funda-ai'``, ``'sales-notes'``, or ``None`` (ignore non-matching mail)."""
    if is_funda_fn(mail):
        return "funda-ai"
    if mailbox_key == "user":
        return "sales-notes" if matches_sales_domains(mail, domains) else None
    # Public mailbox: accept funda-ai (handled above) or configured research domains if forwarded
    if matches_sales_domains(mail, domains):
        return "sales-notes"
    return None


# ---------------------------------------------------------------------------
# Two-Segment Independent Page-Budget Resumable Scan (§3.2(3) item 1, §7.6)
# ---------------------------------------------------------------------------


def _extract_list_items(
    page: Mapping[str, Any],
) -> tuple[list[str], str | None, bool, bool]:
    """Parse a Feishu list_messages page non-strictly.

    Returns ``(msg_ids, next_token, has_more, pagination_incomplete)``:
    - An empty/non-mapping response cannot prove the scan completed.
    - Claiming ``has_more=True`` without a usable continuation token leaves the scan incomplete.
    """
    if not isinstance(page, Mapping) or not page:
        return [], None, False, True
    raw_items = page.get("items") or []
    msg_ids: list[str] = []
    if isinstance(raw_items, (list, tuple)):
        for item in raw_items:
            if isinstance(item, str) and item.strip():
                msg_ids.append(item.strip())
            elif isinstance(item, Mapping):
                mid = str(item.get("message_id") or item.get("id") or "").strip()
                if mid:
                    msg_ids.append(mid)
    next_token = str(page.get("page_token") or "").strip() or None
    claimed_more = bool(page.get("has_more"))
    missing_token = claimed_more and not next_token
    has_more = claimed_more and bool(next_token)
    return msg_ids, next_token, has_more, missing_token


def scan_mailbox_folder(
    *,
    proxy: FeishuMailProxyClient,
    ledger: FeishuLedger,
    mailbox_key: str,
    folder_id: str,
    initial_watermark_ms: int,
    initial_floor_ms: int | None = None,
    should_continue_past_floor: Callable[[], bool] | None = None,
    max_top_pages: int = DEFAULT_MAX_TOP_PAGES,
    max_backfill_pages: int = DEFAULT_MAX_BACKFILL_PAGES,
    on_message_id: Callable[[str], int | None],
    max_expired_token_retries: int = DEFAULT_MAX_EXPIRED_PAGE_TOKEN_RETRIES,
) -> dict[str, Any]:
    """Run Segment 1 (top new mail) and Segment 2 (deep backfill) with independent page budgets.

    ``on_message_id(feishu_message_id)`` processes one message and returns its authoritative
    ``internal_date_ms`` (or ``None`` if fetch failed/retryable).
    When ``should_continue_past_floor`` is provided and returns ``True`` after ``floor_ms`` is
    crossed, scanning continues past ``floor_ms`` (within existing page budgets) until
    it returns ``False`` or pages run out.
    """
    expired_token_limit = max(1, int(max_expired_token_retries))
    top_pages_used = 0
    backfill_pages_used = 0
    listed_count = 0
    more_unfetched = False
    needs_fresh_page1_sweep = False
    seen_ids: set[str] = set()
    seen_ts: dict[str, int] = {}

    def _timeout_progress(*, more_unfetched_flag: bool = True) -> dict[str, Any]:
        return {
            "mailbox_key": mailbox_key,
            "folder_id": folder_id,
            "top_pages": top_pages_used,
            "backfill_pages": backfill_pages_used,
            "pages": top_pages_used + backfill_pages_used,
            "listed": listed_count,
            "more_unfetched": bool(more_unfetched_flag),
        }

    def _attach_progress(exc: BaseException, *, more_unfetched_flag: bool = True) -> None:
        if getattr(exc, "progress", None) is None:
            try:
                setattr(exc, "progress", _timeout_progress(more_unfetched_flag=more_unfetched_flag))
            except Exception:
                pass

    def _raise_expired_token_retries() -> None:
        exc = ProxyCallError("expired_page_token_retries_exhausted")
        _attach_progress(exc, more_unfetched_flag=True)
        raise exc

    def _list_page(tok: str | None) -> dict[str, Any]:
        try:
            return proxy.list_messages(
                mailbox_key,
                folder_id=folder_id,
                page_size=20,
                page_token=tok,
            )
        except Exception as exc:
            _attach_progress(exc, more_unfetched_flag=True)
            raise

    def _page_finishes_listing(
        *,
        reached: bool,
        has_more_pages: bool,
        page_incomplete_flag: bool,
        check_match_continuation: bool = False,
    ) -> bool:
        """Single end-of-listing decision for a finished page."""
        if page_incomplete_flag:
            return False
        need_more_for_match = (
            check_match_continuation
            and reached
            and should_continue_past_floor is not None
            and bool(should_continue_past_floor())
        )
        return (reached and not need_more_for_match) or (not has_more_pages)

    def _backfill_more_unfetched(bf_finished: bool) -> bool:
        return not (
            bf_finished
            and top_resume_tok is None
            and not needs_fresh_page1_sweep
            and not top_incomplete
        )

    def _handle_mid(mid: str) -> int | None:
        try:
            return on_message_id(mid)
        except Exception as exc:
            _attach_progress(exc, more_unfetched_flag=True)
            raise

    cursor = ledger.get_cursor(mailbox_key, folder_id)
    has_restored_cursor = cursor is not None
    if cursor is None:
        watermark_ms = int(initial_watermark_ms)
        top_resume_tok: str | None = None
        top_floor_ms: int | None = None
        backfill_tok: str | None = None
        backfill_floor_ms: int | None = None
        candidate_wm_ms: int | None = None
    else:
        watermark_ms = int(cursor["watermark_internal_date_ms"])
        top_resume_tok = cursor.get("top_resume_page_token") or None
        top_floor_ms = (
            int(cursor["top_target_floor_ms"])
            if cursor.get("top_target_floor_ms") is not None
            else None
        )
        backfill_tok = cursor.get("backfill_page_token") or None
        backfill_floor_ms = (
            int(cursor["backfill_target_floor_ms"])
            if cursor.get("backfill_target_floor_ms") is not None
            else None
        )
        candidate_wm_ms = (
            int(cursor["candidate_new_watermark_ms"])
            if cursor.get("candidate_new_watermark_ms") is not None
            else None
        )

    case_a_reached_floor = False
    top_incomplete = False

    # ---- Segment 1: Top New Mail Scan (independent budget = max_top_pages) ----
    if backfill_tok is None and top_resume_tok is None and top_floor_ms is None:
        # Case A: Clean steady-state scan from page 1 down to floor_ms
        if not has_restored_cursor and initial_floor_ms is not None:
            floor_ms = int(initial_floor_ms)
        else:
            floor_ms = watermark_ms - OVERLAP_48H_MS
        page_tok: str | None = None
        reached_floor = False
        scan_done = False
        last_next_tok: str | None = None
        last_has_more = False
        expired_retries = 0

        while top_pages_used < max_top_pages:
            page = _list_page(page_tok)
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                expired_retries += 1
                if expired_retries > expired_token_limit:
                    _raise_expired_token_retries()
                page_tok = None
                continue
            expired_retries = 0
            top_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)
            last_next_tok = next_tok
            last_has_more = has_more

            for mid in msg_ids:
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                if msg_ts is not None:
                    if candidate_wm_ms is None or msg_ts > candidate_wm_ms:
                        candidate_wm_ms = msg_ts
                    if msg_ts < floor_ms:
                        reached_floor = True

            if page_incomplete:
                top_incomplete = True
                more_unfetched = True
                break
            if _page_finishes_listing(
                reached=reached_floor,
                has_more_pages=has_more,
                page_incomplete_flag=page_incomplete,
                check_match_continuation=True,
            ):
                scan_done = True
                break
            page_tok = next_tok

        case_a_reached_floor = reached_floor
        if scan_done:
            if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                watermark_ms = candidate_wm_ms
            candidate_wm_ms = None
            top_resume_tok = None
            top_floor_ms = None
            ledger.upsert_cursor(
                mailbox_key,
                folder_id,
                watermark_internal_date_ms=watermark_ms,
                top_resume_page_token=None,
                top_target_floor_ms=None,
                backfill_page_token=None,
                backfill_target_floor_ms=None,
                candidate_new_watermark_ms=None,
            )
        else:
            # Exhausted max_top_pages before completing scan -> initialize deep backfill!
            backfill_tok = last_next_tok if last_has_more else None
            backfill_floor_ms = floor_ms if backfill_tok else None
            top_resume_tok = None
            top_floor_ms = None
            more_unfetched = more_unfetched or bool(backfill_tok)
            ledger.upsert_cursor(
                mailbox_key,
                folder_id,
                watermark_internal_date_ms=watermark_ms,
                top_resume_page_token=None,
                top_target_floor_ms=None,
                backfill_page_token=backfill_tok,
                backfill_target_floor_ms=backfill_floor_ms,
                candidate_new_watermark_ms=candidate_wm_ms,
            )
    else:
        # Case B: Active deep backfill cursor OR unfinished top-resume debt exists.
        # Persist & preserve a FIXED junction lower bound (`top_target_floor_ms`) for the
        # active top wave until that lower bound is actually reached; never replace it with
        # a higher timestamp from an incomplete sweep.
        started_from_resume = top_resume_tok is not None
        if top_floor_ms is None:
            junction_base = candidate_wm_ms if candidate_wm_ms is not None else watermark_ms
            top_floor_ms = junction_base - TOP_JUNCTION_OVERLAP_10M_MS
        page_tok = top_resume_tok
        sweeping_from_page_one = page_tok is None
        top_reached_junction = False
        wave_top_max = candidate_wm_ms
        last_next_tok = None
        last_has_more = False
        expired_retries = 0

        while top_pages_used < max_top_pages:
            page = _list_page(page_tok)
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                expired_retries += 1
                if expired_retries > expired_token_limit:
                    _raise_expired_token_retries()
                # Expired top cursor -> restart from page 1 with the SAME fixed top_floor_ms
                page_tok = None
                sweeping_from_page_one = True
                continue
            expired_retries = 0
            top_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)
            last_next_tok = next_tok
            last_has_more = has_more

            for mid in msg_ids:
                if mid in seen_ids:
                    known_ts = seen_ts.get(mid)
                    if known_ts is not None and known_ts < top_floor_ms:
                        top_reached_junction = True
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                if msg_ts is not None:
                    seen_ts[mid] = msg_ts
                    # Only raise candidate ceiling from page-1 sweeps; resuming an older
                    # mid-wave cursor must not advance past unseen mail arriving above it.
                    if sweeping_from_page_one and (wave_top_max is None or msg_ts > wave_top_max):
                        wave_top_max = msg_ts
                    if msg_ts < top_floor_ms:
                        top_reached_junction = True

            if page_incomplete:
                top_incomplete = True
                more_unfetched = True
                break
            if _page_finishes_listing(
                reached=top_reached_junction,
                has_more_pages=has_more,
                page_incomplete_flag=page_incomplete,
            ):
                top_reached_junction = True
                break
            page_tok = next_tok

        candidate_wm_ms = wave_top_max
        if top_reached_junction:
            # Current top wave reached its fixed junction lower bound -> clear old top resume token.
            top_resume_tok = None
            top_floor_ms = None
            # If we started from an old mid-wave resume cursor (never touched page 1 yet), new mail
            # may have arrived at the top while resuming. Sweep from page 1 using any remaining top
            # budget regardless of whether deep backfill is still active; if no budget remains,
            # retain an explicit uncovered state (`needs_fresh_page1_sweep` + persisted
            # `top_target_floor_ms`) so even if deep backfill finishes in this same shift, coverage
            # is NOT reported complete until the page-1 sweep actually completes.
            if started_from_resume and not sweeping_from_page_one:
                covered_ceiling = max(
                    watermark_ms,
                    candidate_wm_ms if candidate_wm_ms is not None else watermark_ms,
                )
                fresh_floor_ms = covered_ceiling - TOP_JUNCTION_OVERLAP_10M_MS
                if top_pages_used < max_top_pages:
                    fresh_tok: str | None = None
                    fresh_reached = False
                    fresh_max = covered_ceiling
                    fresh_last_tok: str | None = None
                    fresh_has_more = False
                    fresh_expired_retries = 0
                    while top_pages_used < max_top_pages:
                        fpage = _list_page(fresh_tok)
                        if isinstance(fpage, Mapping) and fpage.get("_expired_page_token"):
                            fresh_expired_retries += 1
                            if fresh_expired_retries > expired_token_limit:
                                _raise_expired_token_retries()
                            fresh_tok = None
                            continue
                        fresh_expired_retries = 0
                        top_pages_used += 1
                        f_ids, f_next, f_more, f_incomplete = _extract_list_items(fpage)
                        fresh_last_tok = f_next
                        fresh_has_more = f_more
                        for mid in f_ids:
                            if mid in seen_ids:
                                known_ts = seen_ts.get(mid)
                                if known_ts is not None:
                                    if known_ts > fresh_max:
                                        fresh_max = known_ts
                                    if known_ts < fresh_floor_ms:
                                        fresh_reached = True
                                continue
                            seen_ids.add(mid)
                            listed_count += 1
                            msg_ts = _handle_mid(mid)
                            if msg_ts is not None:
                                seen_ts[mid] = msg_ts
                                if msg_ts > fresh_max:
                                    fresh_max = msg_ts
                                if msg_ts < fresh_floor_ms:
                                    fresh_reached = True
                        if f_incomplete:
                            top_incomplete = True
                            more_unfetched = True
                            break
                        if _page_finishes_listing(
                            reached=fresh_reached,
                            has_more_pages=f_more,
                            page_incomplete_flag=f_incomplete,
                        ):
                            fresh_reached = True
                            break
                        fresh_tok = f_next
                    if fresh_reached:
                        if backfill_tok is None:
                            watermark_ms = max(watermark_ms, fresh_max)
                            candidate_wm_ms = None
                        else:
                            candidate_wm_ms = max(covered_ceiling, fresh_max)
                    else:
                        top_resume_tok = fresh_last_tok if fresh_has_more else None
                        top_floor_ms = fresh_floor_ms if top_resume_tok else None
                        candidate_wm_ms = fresh_max
                        more_unfetched = more_unfetched or bool(top_resume_tok)
                else:
                    # Zero top-page budget left to sweep from page 1 this shift:
                    # preserve uncovered state explicitly even if backfill also finishes this shift!
                    needs_fresh_page1_sweep = True
                    top_floor_ms = fresh_floor_ms
                    candidate_wm_ms = covered_ceiling
                    if backfill_tok is None:
                        watermark_ms = max(watermark_ms, covered_ceiling)
                    more_unfetched = True
            elif backfill_tok is None:
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                candidate_wm_ms = None
        else:
            top_resume_tok = last_next_tok if last_has_more else None
            if top_resume_tok is None:
                top_floor_ms = None
            else:
                more_unfetched = True

        # Preserve backfill_tok & backfill_floor_ms untouched!
        ledger.upsert_cursor(
            mailbox_key,
            folder_id,
            watermark_internal_date_ms=watermark_ms,
            top_resume_page_token=top_resume_tok,
            top_target_floor_ms=top_floor_ms,
            backfill_page_token=backfill_tok,
            backfill_target_floor_ms=backfill_floor_ms,
            candidate_new_watermark_ms=candidate_wm_ms,
        )

    # ---- Segment 2: Deep Backfill Scan (independent budget = max_backfill_pages) ----
    if backfill_tok is not None:
        effective_floor = (
            backfill_floor_ms if backfill_floor_ms is not None else (watermark_ms - OVERLAP_48H_MS)
        )
        page_tok = backfill_tok
        bf_reached_floor = case_a_reached_floor
        bf_done = False
        fast_forward_mode = False
        bf_expired_retries = 0

        while backfill_pages_used < max_backfill_pages and page_tok is not None:
            page = _list_page(
                None if (fast_forward_mode and page_tok == "__FAST_FORWARD_START__") else page_tok
            )
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                bf_expired_retries += 1
                if bf_expired_retries > expired_token_limit:
                    _raise_expired_token_retries()
                # Expired cursor -> fast-forward from page 1 skipping committed message IDs.
                # The rescan starts above the floor again, so re-detect it from the new pages.
                fast_forward_mode = True
                bf_reached_floor = False
                page_tok = "__FAST_FORWARD_START__"
                continue
            bf_expired_retries = 0
            backfill_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)

            for mid in msg_ids:
                if mid in seen_ids:
                    continue
                if fast_forward_mode and ledger.is_committed(mailbox_key, mid):
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                if msg_ts is not None and msg_ts < effective_floor:
                    bf_reached_floor = True
                if (
                    not page_incomplete
                    and bf_reached_floor
                    and should_continue_past_floor is not None
                    and not bool(should_continue_past_floor())
                ):
                    bf_done = True
                    backfill_tok = None
                    break

            if page_incomplete:
                more_unfetched = True
                break
            if bf_done:
                break
            if _page_finishes_listing(
                reached=bf_reached_floor,
                has_more_pages=has_more,
                page_incomplete_flag=page_incomplete,
                check_match_continuation=True,
            ):
                bf_done = True
                backfill_tok = None
                break

            page_tok = next_tok
            backfill_tok = next_tok
            # Persist backfill cursor after each durably processed page
            ledger.upsert_cursor(
                mailbox_key,
                folder_id,
                watermark_internal_date_ms=watermark_ms,
                top_resume_page_token=top_resume_tok,
                top_target_floor_ms=top_floor_ms,
                backfill_page_token=backfill_tok,
                backfill_target_floor_ms=effective_floor,
                candidate_new_watermark_ms=candidate_wm_ms,
            )

        if bf_done:
            more_unfetched = _backfill_more_unfetched(True)
            if top_resume_tok is None and not needs_fresh_page1_sweep:
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=None,
                    top_target_floor_ms=None,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=None,
                )
            elif needs_fresh_page1_sweep:
                # Deep backfill finished in the same shift as an old mid-wave top resume,
                # but this shift never swept from page 1! Advance watermark ONLY to the covered
                # ceiling and persist `top_target_floor_ms` as uncovered state until page 1 runs.
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=None,
                    top_target_floor_ms=top_floor_ms,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )
            else:
                # Top resume still pending; clear backfill cursor and HOLD watermark & fixed
                # top_target_floor_ms until the uncovered top gap is closed.
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=top_resume_tok,
                    top_target_floor_ms=top_floor_ms,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )
        else:
            more_unfetched = _backfill_more_unfetched(False)

    return {
        "mailbox_key": mailbox_key,
        "folder_id": folder_id,
        "top_pages": top_pages_used,
        "backfill_pages": backfill_pages_used,
        "pages": top_pages_used + backfill_pages_used,
        "listed": listed_count,
        "more_unfetched": more_unfetched,
        "cursor": ledger.get_cursor(mailbox_key, folder_id),
    }


# ---------------------------------------------------------------------------
# Staged payload persistence & 3-stage idempotent commit (§3.2(3) item 3)
# ---------------------------------------------------------------------------


def _staged_dir(data_root: Path) -> Path:
    d = mail_ingest_state_dir(data_root) / "staged"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_staged_payload(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    mail: Mapping[str, Any],
) -> str:
    """Persist staged message payload (0600, fsynced) tagged with mailbox."""
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    path = _staged_dir(data_root) / f"{key_hash}.json"
    serializable = dict(mail)
    serializable["_mailbox_key"] = str(mailbox_key or "").strip()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(serializable, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return str(path)


def load_staged_payload(path_str: str) -> dict[str, Any] | None:
    p = Path(path_str)
    if not p.is_file():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    for legacy_key in [k for k in data if k.startswith("_raw_eml_")]:
        data.pop(legacy_key, None)
    return data


def remove_staged_payload(path_str: str | None) -> None:
    if not path_str:
        return
    try:
        Path(path_str).unlink(missing_ok=True)
    except OSError:
        pass


def _staged_artifacts_dir(data_root: Path, mailbox_key: str, feishu_message_id: str) -> Path:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    base = mail_ingest_state_dir(data_root) / "staged_artifacts"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(base, 0o700)
    d = base / key_hash
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_staged_artifact(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    name: str,
    payload: Mapping[str, Any],
) -> Path:
    """Persist one reader-invisible, replayable stage artifact (0600, fsynced)."""
    d = _staged_artifacts_dir(data_root, mailbox_key, feishu_message_id)
    path = d / f"{name}.json"
    data = dict(payload)
    data["mailbox_key"] = str(mailbox_key or "").strip()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def load_staged_artifact(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    name: str,
) -> dict[str, Any] | None:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    path = mail_ingest_state_dir(data_root) / "staged_artifacts" / key_hash / f"{name}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def remove_staged_artifacts(data_root: Path, mailbox_key: str, feishu_message_id: str) -> None:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    d = mail_ingest_state_dir(data_root) / "staged_artifacts" / key_hash
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


def commit_staged_message(
    *,
    mail: dict[str, Any],
    source_type: str,
    mailbox_key: str,
    feishu_message_id: str,
    ledger: FeishuLedger,
    vec_conn: sqlite3.Connection,
    stage_primary_fn: Callable[[dict[str, Any], str], dict[str, Any]],
    stage_image_queue_fn: Callable[[dict[str, Any], str, dict[str, Any]], Any],
    stage_snapshot_fn: Callable[[dict[str, Any], str, dict[str, Any]], None],
    publish_fn: Callable[[dict[str, Any], str, dict[str, Any]], Any] | None = None,
    data_root: Path | None = None,
    check_epoch_fn: Callable[[], None] | None = None,
    stage_mask: int = 0,
    staged_payload_path: str | None = None,
    inject_fault_fn: Callable[[str], None] | None = None,
    defer_batch_commit: bool = False,
) -> dict[str, Any]:
    """Execute per-source 3-stage idempotent staging + epoch-gated atomic publish.

    When ``defer_batch_commit=True``, all three stages persist reader-invisible
    artifacts and leave the message ``in_progress`` (NOT ``committed``) with staged
    files intact until the batch-level epoch-bound commit succeeds.
    """
    cur_mask = int(stage_mask)
    primary_meta: dict[str, Any] = {}

    # Stage 1: STAGE_FUNDA_CAPTURE (funda-ai) or STAGE_EMAIL_CHUNKS (sales-notes) -> staged only
    if not (cur_mask & STAGE_PRIMARY_ARCHIVE):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_primary")
        primary_meta = stage_primary_fn(mail, source_type) or {}
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_primary")
        cur_mask |= STAGE_PRIMARY_ARCHIVE
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    # Stage 2: STAGE_IMAGE_QUEUE -> staged image job only (invisible to live queue)
    if not (cur_mask & STAGE_IMAGE_QUEUE):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_image_queue")
        img_job = stage_image_queue_fn(mail, source_type, primary_meta)
        if img_job is not None:
            mail["image_job"] = img_job
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_image_queue")
        cur_mask |= STAGE_IMAGE_QUEUE
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    # Stage 3: STAGE_DIGEST_SNAPSHOT -> staged snapshot entry only (invisible to formal digest file)
    if not (cur_mask & STAGE_DIGEST_SNAPSHOT):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_snapshot")
        stage_snapshot_fn(mail, source_type, primary_meta)
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_snapshot")
        cur_mask |= STAGE_DIGEST_SNAPSHOT
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    if defer_batch_commit:
        assert (cur_mask & STAGE_ALL) == STAGE_ALL
        return {
            "ok": True,
            "stage_mask": cur_mask,
            "primary_meta": primary_meta,
            "deferred_to_batch_commit": True,
        }

    # Final pre-commit epoch check (§4.1(2) item 5) BEFORE publishing to ANY reader-visible store!
    if inject_fault_fn is not None:
        inject_fault_fn("before_epoch_check")
    if check_epoch_fn is not None:
        check_epoch_fn()

    # Final idempotent publish + atomic commit: ONLY when all 3 stage bits are set and epoch valid!
    assert (cur_mask & STAGE_ALL) == STAGE_ALL
    if publish_fn is not None:
        publish_fn(mail, source_type, primary_meta)
    record_ingested_dedupe(
        vec_conn,
        dedupe_key=str(mail["dedupe_key"]),
        gmail_email_id=None,
        rfc_message_id=str(mail.get("rfc_message_id") or ""),
        body_sha256=str(mail.get("body_sha256") or ""),
        source_channel=f"feishu_{mailbox_key}",
        source_msg_id=f"{mailbox_key}:{feishu_message_id}",
    )
    ledger.mark_committed(mailbox_key, feishu_message_id, stage_mask=STAGE_ALL)
    remove_staged_payload(staged_payload_path)
    if data_root is not None:
        remove_staged_artifacts(data_root, mailbox_key, feishu_message_id)
    return {"ok": True, "stage_mask": cur_mask, "primary_meta": primary_meta}


def candidate_emails_covered_by_formal(
    cand_doc: Mapping[str, Any] | None,
    formal_doc: Mapping[str, Any] | None,
) -> bool:
    """Return True iff every email in ``cand_doc`` is present by non-empty ID in ``formal_doc``."""
    if not isinstance(cand_doc, Mapping) or not isinstance(formal_doc, Mapping):
        return False
    cand_emails, formal_emails = cand_doc.get("emails"), formal_doc.get("emails")
    if not isinstance(cand_emails, list) or not isinstance(formal_emails, list):
        return False
    formal_ids = {
        e["id"].strip() for e in formal_emails
        if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip()
    }
    return all(
        isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip() in formal_ids
        for e in cand_emails
    )


def formal_snapshot_shape_error(doc: Mapping[str, Any], *, date_str: str, period: str) -> str | None:
    """Why a digest snapshot doc does not fit ``(date_str, period)``, or None when it does.

    Shared by the digest CLI and the prepare host: right date and period and an ``emails`` list
    of objects.
    """
    if doc.get("date") != date_str:
        return "date_mismatch"
    if doc.get("period") != period:
        return "period_mismatch"
    emails = doc.get("emails")
    if not isinstance(emails, list):
        return "emails_missing"
    if any(not isinstance(e, Mapping) for e in emails):
        return "emails_invalid"
    return None


def formal_backup_usable(
    doc: Any,
    *,
    date_str: str,
    period: str,
    batch_committed: Callable[[str], bool],
) -> bool:
    """Whether a ``.last_committed.json`` doc may stand in for an undecodable formal snapshot.

    Shared by the digest CLI and the prepare host: ``formal_snapshot_shape_error`` passes and,
    for a Feishu batch, ``mail_commit.batch_id`` is committed. Only a doc without the
    ``mail_commit`` key counts as a Gmail snapshot.
    """
    if not isinstance(doc, Mapping) or formal_snapshot_shape_error(doc, date_str=date_str, period=period):
        return False
    if "mail_commit" not in doc:
        return True
    commit = doc["mail_commit"]
    if not isinstance(commit, Mapping):
        return False
    return bool(batch_committed(str(commit.get("batch_id") or "").strip()))


def merge_missing_emails_into_formal(
    base_doc: Mapping[str, Any] | None,
    donor_docs: Sequence[Mapping[str, Any] | None],
) -> tuple[dict[str, Any] | None, bool]:
    """Merge emails from ``donor_docs`` missing in ``base_doc``; return ``(doc, changed)``."""
    if not isinstance(base_doc, Mapping):
        return None, False
    base_emails = base_doc.get("emails")
    if not isinstance(base_emails, list):
        return dict(base_doc), False
    seen = {
        e["id"].strip() for e in base_emails
        if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip()
    }
    extra: list[Any] = []
    for donor in donor_docs:
        if not isinstance(donor, Mapping) or not isinstance(donor.get("emails"), list):
            continue
        for e in donor["emails"]:
            if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip():
                eid = e["id"].strip()
                if eid not in seen:
                    seen.add(eid)
                    extra.append(e)
    if not extra:
        return dict(base_doc), False
    merged_emails = list(base_emails) + extra
    merged = {
        **base_doc,
        "emails": merged_emails,
        "count": len(merged_emails),
        "priority_count": sum(1 for e in merged_emails if isinstance(e, Mapping) and e.get("is_priority")),
    }
    return merged, True
