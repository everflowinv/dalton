#!/usr/bin/env python3
"""
market-digest CLI — Sales email digest + semantic search over market memory.

Commands:
  digest   --period AM|PM    Fetch new sales emails, output structured digest
  search   --query "..."     Semantic search over indexed market memory
  index    --file path.md    Manually index a daily log file
  add-note --institution X --title Y (--file F | --content @F)
                             Add a forwarded sell-side note/report to sales notes
  self-test                  Verify connectivity (Feishu dual-mailbox proxy, Gemini API)

Flags:
  --json       JSON output mode
  --verbose    Verbose logging
  --help       Show help
"""

import argparse
import email.utils
import gc
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SKILL_DIR = Path(__file__).resolve().parent.parent



# Google retired gemini-embedding-2-preview on 2026-11-19. The GA model returns the
# same vectors for the same text (cosine 1.0, checked on the sales-notes and wiki
# indexes), so stored labels and configs keep the old name and only the API call maps it.
_API_MODEL_ALIASES = {"gemini-embedding-2-preview": "gemini-embedding-2"}


def api_model(name):
    return _API_MODEL_ALIASES.get(name, name)

if str(SKILL_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR.parent.parent))
from research_roots import resolve_research_roots  # noqa: E402


def _resolve_config_path() -> Path:
    runtime_cfg = DATA_ROOT / "config" / "config.json"
    if runtime_cfg.is_file():
        return runtime_cfg
    legacy_fallback = SKILL_DIR / "config.json"
    if legacy_fallback.is_file():
        return legacy_fallback
    return runtime_cfg


CODE_ROOT, DATA_ROOT = resolve_research_roots(SKILL_DIR.parent.parent)
WORKSPACE = DATA_ROOT
CONFIG_PATH = _resolve_config_path()
CONFIG_EXAMPLE_PATH = SKILL_DIR / "config.example.json"
DB_PATH = DATA_ROOT / "skills" / "market-digest" / "vectors.db"
MARKET_MEMORY_DIR = DATA_ROOT / "market-memory"
DIGEST_OUTPUT_DIR = DATA_ROOT / "skills" / "market-digest" / "output"  # temp dir for large JSON output

# ---------------------------------------------------------------------------
# Globals
# ---------------------------------------------------------------------------
JSON_MODE = False
VERBOSE = False


def load_config():
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            return json.load(f)
    if CONFIG_EXAMPLE_PATH.exists():
        fail(
            "config.json not found",
            "Copy config.example.json to config.json and fill in your values:\n"
            f"  cp {CONFIG_EXAMPLE_PATH} {CONFIG_PATH}"
        )
    fail("No config file found", "Neither config.json nor config.example.json exists")


def log(msg):
    if VERBOSE:
        print(f"[market-digest] {msg}", file=sys.stderr)


def output(data):
    if JSON_MODE:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        if isinstance(data, dict):
            if data.get("ok"):
                for k, v in data.items():
                    if k == "ok":
                        continue
                    print(f"{k}: {v}")
            else:
                print(f"ERROR: {data.get('error', 'unknown')}")
                if data.get("hint"):
                    print(f"Hint: {data['hint']}")
        else:
            print(data)


def fail(error, hint=None):
    d = {"ok": False, "error": error}
    if hint:
        d["hint"] = hint
    output(d)
    sys.exit(1)


# ---------------------------------------------------------------------------
# HTML text helper (used by MBOX backfill)
# ---------------------------------------------------------------------------
def _html_to_text(html_str):
    """Convert HTML to readable plain text (no external deps)."""
    import html
    # Remove style/script blocks
    text = re.sub(r"<style[^>]*>.*?</style>", "", html_str, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # Convert common block elements to newlines
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<(p|div|tr|li|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    # Remove all remaining tags
    text = re.sub(r"<[^>]+>", " ", text)
    # Decode HTML entities
    text = html.unescape(text)
    # Clean up whitespace
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Embedding (Gemini)
# ---------------------------------------------------------------------------
_genai_client = None


def get_genai_client():
    global _genai_client
    if _genai_client is not None:
        return _genai_client

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        fail("GEMINI_API_KEY not set", "Export GEMINI_API_KEY in your shell profile")

    _genai_client = image_helpers().get_genai_client(api_key=api_key, timeout_ms=None)
    return _genai_client


def embed_texts(texts, config):
    """Embed a list of texts using Gemini embedding API with true batch calls."""
    client = get_genai_client()
    from google.genai import types

    model_name = config["embedding"]["model"]
    log(f"Embedding {len(texts)} chunks with {model_name}")

    embeddings = []
    # Process in batches of 100 — each batch is ONE API call (not N calls)
    BATCH_SIZE = 100
    for i in range(0, len(texts), BATCH_SIZE):
        batch = texts[i:i+BATCH_SIZE]
        import time
        for attempt in range(5):
            try:
                # One Content per text: gemini-embedding-2 folds a list of plain
                # strings into a single vector (seen 2026-11-19).
                result = client.models.embed_content(
                    model=api_model(model_name),
                    contents=[types.Content(parts=[types.Part(text=t)]) for t in batch],
                    config={"task_type": "RETRIEVAL_DOCUMENT"}
                )
                if len(result.embeddings) != len(batch):
                    raise RuntimeError(
                        f"embedding returned {len(result.embeddings)} vectors for {len(batch)} texts"
                    )
                for emb in result.embeddings:
                    embeddings.append(emb.values)
                break
            except Exception as e:
                err_str = str(e)
                if ("429" in err_str or "RESOURCE_EXHAUSTED" in err_str) and attempt < 4:
                    wait = 2 ** attempt * 5
                    log(f"Rate limited, waiting {wait}s (attempt {attempt+1}/5)")
                    time.sleep(wait)
                else:
                    raise

    return embeddings


def embed_query(text, config):
    """Embed a single query text."""
    client = get_genai_client()
    model_name = config["embedding"]["model"]

    result = client.models.embed_content(
        model=api_model(model_name),
        contents=text,
        config={"task_type": "RETRIEVAL_QUERY"}
    )
    return result.embeddings[0].values


# ---------------------------------------------------------------------------
# Vector DB (SQLite)
# ---------------------------------------------------------------------------
def init_db():
    conn = sqlite3.connect(str(DB_PATH))
    # Layer 2: digest summaries (coarse-grained)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            period TEXT,
            section_id TEXT,
            section_label TEXT,
            content TEXT NOT NULL,
            source_emails TEXT,
            embedding BLOB,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_date ON chunks(date)")
    # Layer 1: raw email chunks (fine-grained, full content)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            email_id TEXT,
            message_id TEXT,
            sender TEXT,
            subject TEXT,
            chunk_index INTEGER,
            content TEXT NOT NULL,
            embedding BLOB,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_chunks_date ON email_chunks(date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_chunks_email_id ON email_chunks(email_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_chunks_message_id ON email_chunks(message_id)")
    # Add message_id column if upgrading from older schema
    try:
        conn.execute("ALTER TABLE email_chunks ADD COLUMN message_id TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.commit()
    return conn


def init_feishu_db():
    """Initialize ``vectors.db`` plus Feishu production tables and migrations."""
    conn = init_db()
    fmi = feishu_ingest_helpers()
    fmi.ensure_batch_commit_table(conn)
    fmi.ensure_dedupe_table(conn)
    return conn


def store_chunks(conn, chunks, embeddings):
    """Store chunks with their embeddings."""
    import numpy as np

    for chunk, emb in zip(chunks, embeddings):
        emb_blob = np.array(emb, dtype=np.float32).tobytes()
        conn.execute(
            """INSERT INTO chunks (date, period, section_id, section_label, content, source_emails, embedding)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                chunk["date"],
                chunk.get("period"),
                chunk.get("section_id"),
                chunk.get("section_label"),
                chunk["content"],
                json.dumps(chunk.get("sources", []), ensure_ascii=False),
                emb_blob
            )
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Email chunking (Layer 1 — raw full-text)
# ---------------------------------------------------------------------------
def chunk_email(email, date_str, max_chunk_chars=1500):
    """Split a single email body into overlapping chunks for embedding."""
    body = email.get("body", "").strip()
    if not body:
        return []

    sender = email.get("from", "")
    subject = email.get("subject", "")
    email_id = email.get("id", "")

    # Prefix each chunk with sender/subject for context
    prefix = f"From: {sender}\nSubject: {subject}\n\n"

    # Split by double newline (paragraph boundaries), handle \r\n too
    paragraphs = re.split(r"[\r\n]{2,}", body)

    chunks = []
    current_chunk = ""
    chunk_idx = 0

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        if len(current_chunk) + len(para) + 2 > max_chunk_chars and current_chunk:
            # Save current chunk
            chunks.append({
                "date": date_str,
                "email_id": email_id,
                "sender": sender,
                "subject": subject,
                "chunk_index": chunk_idx,
                "content": prefix + current_chunk
            })
            chunk_idx += 1
            current_chunk = para
        else:
            current_chunk = current_chunk + "\n\n" + para if current_chunk else para

    # Don't forget the last chunk
    if current_chunk.strip():
        chunks.append({
            "date": date_str,
            "email_id": email_id,
            "sender": sender,
            "subject": subject,
            "chunk_index": chunk_idx,
            "content": prefix + current_chunk
        })

    return chunks


def store_email_chunks(conn, chunks, embeddings, *, batch_id=None, commit=True):
    """Store raw email chunks with embeddings into email_chunks table."""
    import numpy as np

    for chunk, emb in zip(chunks, embeddings):
        emb_blob = np.array(emb, dtype=np.float32).tobytes()
        if batch_id is None:
            conn.execute(
                """INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chunk["date"],
                    chunk.get("email_id"),
                    chunk.get("message_id"),
                    chunk.get("sender"),
                    chunk.get("subject"),
                    chunk.get("chunk_index", 0),
                    chunk["content"],
                    emb_blob,
                )
            )
        else:
            conn.execute(
                """INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content, embedding, batch_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chunk["date"],
                    chunk.get("email_id"),
                    chunk.get("message_id"),
                    chunk.get("sender"),
                    chunk.get("subject"),
                    chunk.get("chunk_index", 0),
                    chunk["content"],
                    emb_blob,
                    batch_id,
                )
            )
    if commit:
        conn.commit()


def index_raw_emails(emails, date_str, config):
    """Index raw email bodies into the vector DB (Layer 1)."""
    all_chunks = []
    for email in emails:
        chunks = chunk_email(email, date_str)
        all_chunks.extend(chunks)

    if not all_chunks:
        log("No email chunks to index")
        return 0

    log(f"Indexing {len(all_chunks)} raw email chunks from {len(emails)} emails")

    texts_to_embed = [c["content"] for c in all_chunks]
    try:
        embeddings = embed_texts(texts_to_embed, config)
        conn = init_db()
        store_email_chunks(conn, all_chunks, embeddings)
        conn.close()
    except Exception as e:
        print(f"WARNING: Failed to index raw emails (Layer 1): {e}", file=sys.stderr)

    return len(all_chunks)


# ---------------------------------------------------------------------------
# Digest: chunking for indexing (Layer 2 — summaries)
# ---------------------------------------------------------------------------
def chunk_digest(digest_text, date_str, period, config):
    """Split a digest into section-level chunks for embedding."""
    sections = config.get("sections", [])
    chunks = []

    # Split by ## headers
    section_pattern = re.compile(r"^## (.+)$", re.MULTILINE)
    splits = section_pattern.split(digest_text)

    # splits = [preamble, header1, body1, header2, body2, ...]
    if len(splits) < 3:
        # No sections found — index as one chunk
        chunks.append({
            "date": date_str,
            "period": period,
            "section_id": "full",
            "section_label": "Full Digest",
            "content": digest_text.strip()[:2000],
            "sources": []
        })
        return chunks

    for i in range(1, len(splits), 2):
        header = splits[i].strip()
        body = splits[i + 1].strip() if i + 1 < len(splits) else ""

        if not body or len(body) < 20:
            continue

        # Try to match to a known section
        section_id = "other"
        section_label = header
        for sec in sections:
            if sec["label"] in header or header in sec["label"]:
                section_id = sec["id"]
                section_label = sec["label"]
                break

        # Truncate very long sections
        content = f"## {header}\n{body}"
        if len(content) > 3000:
            content = content[:3000] + "..."

        chunks.append({
            "date": date_str,
            "period": period,
            "section_id": section_id,
            "section_label": section_label,
            "content": content,
            "sources": []
        })

    return chunks


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def feishu_ingest_helpers():
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    import feishu_mail_ingest
    return feishu_mail_ingest


def image_helpers():
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    import research_images
    return research_images


def process_image_queue(proxy_ctx=None):
    helper = image_helpers()
    sales = helper.drain("sales-notes", proxy_ctx=proxy_ctx)
    funda = helper.drain("funda-ai", proxy_ctx=proxy_ctx)
    return {"ok": sales.get("ok", False) and funda.get("ok", False),
            "status": "ok" if all(x.get("status") == "ok" for x in (sales, funda)) else "partial",
            "sources": {"sales-notes": sales, "funda-ai": funda}}


def run_funda_index_pending(config, received_count=0):
    """Run ``funda_ai.Store.index_pending(..., max_docs=20)`` whenever new docs arrived or DB exists (§3.2(3))."""
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    from funda_ai import Store, MODEL, DIMS
    store = Store(DATA_ROOT)
    if received_count <= 0 and not store.db.exists():
        return {"ok": True, "status": "empty", "received": 0}
    try:
        result = store.index_pending(
            lambda texts: embed_texts(texts, {"embedding": {"model": MODEL, "dimensions": DIMS}}),
            max_docs=20,
        )
        result["status"] = "partial" if result.get("pending_documents") or result.get("status") == "pending" else "ok"
        return {**result, "received": int(received_count)}
    except (Exception, SystemExit) as exc:
        return {"ok": False, "status": "partial", "received": int(received_count), "error": type(exc).__name__,
                "hint": "FUNDA AI 原件和正文已保存；embedding 待下次 digest 或 funda_ai.sh index 重试。"}


def ingest_funda_emails(emails, config):
    """Archive before labelling; provider failures leave a retryable local backlog."""
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    from funda_ai import Store, is_funda
    store = Store(DATA_ROOT)
    selected = [e for e in emails if is_funda(e)]
    for mail in selected:
        captured = store.capture(mail, received_at=mail.get("_mime_payload", {}).get("internalDate"))
        mail.update(source="funda-ai", document_id=captured["document_id"],
                    image_job=captured.get("image_job"), original_path=captured["original_path"],
                    research_eligible=not bool(captured.get("skipped")))
    return run_funda_index_pending(config, received_count=len(selected))


def queue_feishu_sales_images(email, date_str):
    """Persist research-images queue job for a Feishu sales-notes email with fsync (§3.2(3))."""
    if not email.get("_mime_payload"):
        return {"status": "no_images"}
    helper = image_helpers()
    from research_image_ingest import feishu_items
    mb_key = str(email.get("_feishu_mailbox_key") or email.get("mailbox_key") or "").strip()
    feishu_payload = {
        "mime_payload": email["_mime_payload"],
        "mailbox_key": mb_key,
        "feishu_message_id": email.get("_feishu_message_id", ""),
        "attachments": email.get("_feishu_attachments") or [],
    }
    meta = {
        "title": email["subject"],
        "date": date_str,
        "original_source": email["from"],
        "date_basis": "继承邮件入库批次日期",
        "mailbox_key": mb_key,
        "feishu_message_id": email.get("_feishu_message_id", ""),
    }
    if mb_key == "user":
        feishu_payload["source_channel"] = "feishu_user"
        meta["source_channel"] = "feishu_user"
    if not feishu_items(feishu_payload):
        return {"status": "no_images"}
    return helper.enqueue(
        "sales-notes",
        email["id"],
        "feishu",
        feishu_payload,
        meta,
        root=DATA_ROOT,
    )


def _read_mail_proxy_descriptor_stdin_safe(use_stdin):
    """Parse ``--mail-proxy-stdin`` without calling ``fail()``, returning ``(desc, error_code)``."""
    if not use_stdin:
        return None, None
    try:
        raw = sys.stdin.readline().strip()
    except Exception:
        return None, "malformed_mail_proxy_descriptor"
    if not raw:
        return None, "missing_mail_proxy_descriptor"
    try:
        desc = json.loads(raw)
        if not isinstance(desc, dict):
            return None, "malformed_mail_proxy_descriptor"
        if not str(desc.get("uds_socket_path") or "").strip():
            return None, "malformed_mail_proxy_descriptor"
        return desc, None
    except Exception:
        return None, "malformed_mail_proxy_descriptor"


def _read_mail_proxy_descriptor_stdin(use_stdin):
    desc, err = _read_mail_proxy_descriptor_stdin_safe(use_stdin)
    if err == "missing_mail_proxy_descriptor":
        fail("Missing mail proxy descriptor on stdin")
    if err is not None:
        fail("Malformed mail proxy descriptor on stdin")
    return desc


def _build_email_summary_entry(e):
    entry = {
        "id": e["id"],
        "from": e["from"],
        "subject": e["subject"] if e.get("research_eligible", True) else "FUNDA AI 非研究邮件（已排除）",
        "date": e["date"],
        "is_priority": bool(e.get("is_priority", False)),
        "body_length": len(e.get("body", "")),
        "image_job": e.get("image_job"),
        "source": e.get("source", "sales-notes"),
        "document_id": e.get("document_id"),
        "original_path": e.get("original_path"),
        "research_eligible": e.get("research_eligible", True),
        "body": (e.get("body", "") if e.get("source") == "funda-ai" else e.get("body", "")[:50000]) if e.get("research_eligible", True) else ""
    }
    mb = str(e.get("mailbox_key") or e.get("_mailbox_key") or "").strip()
    if mb:
        entry["mailbox_key"] = mb
        entry["source_channel"] = f"feishu_{mb}"
    return entry


def _committed_snapshot_backup_path(out_file):
    """Sidecar path preserving the last committed snapshot for ``out_file``."""
    return out_file.with_name(f".{out_file.name}.last_committed.json")


_CANDIDATE_SNAPSHOT_NAME_RE = re.compile(
    r"^\.(digest_(\d{4}-\d{2}-\d{2})_(AM|PM)\.json)\.candidate\.[^/]+\.tmp$"
)
_FORMAL_SNAPSHOT_NAME_RE = re.compile(
    r"^digest_(\d{4}-\d{2}-\d{2})_(AM|PM)\.json$"
)


def _batch_commit_info(vec_conn, batch_id):
    """Return ``(rowid, committed_at, date_str, period)`` for a committed ``batch_id``, or ``None``."""
    bid = str(batch_id or "").strip()
    if not bid or vec_conn is None:
        return None
    try:
        cols = {
            str(r[1])
            for r in vec_conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if not cols:
            return None
        row = vec_conn.execute(
            "SELECT rowid, committed_at, date_str, period FROM email_batch_commits WHERE batch_id = ?",
            (bid,),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return (
        int(row[0]),
        str(row[1] or ""),
        str(row[2] or "").strip(),
        str(row[3] or "").strip().upper(),
    )


def _batch_commit_order(vec_conn, batch_id):
    """Return monotonic ``(rowid, committed_at)`` for a committed ``batch_id``, or ``None``."""
    info = _batch_commit_info(vec_conn, batch_id)
    if info is None:
        return None
    return (info[0], info[1])


def _fsync_dir_quiet(dir_path):
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _write_merged_formal_snapshot(out_file, merged_doc):
    """Atomically write ``merged_doc`` to ``out_file`` via a hidden temp file (fsynced)."""
    tmp_path = out_file.with_name(f".{out_file.name}.merge.{os.getpid()}.tmp")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(merged_doc, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _promote_candidate_snapshot(tmp_path, out_file, result_data=merged_doc)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _promote_committed_candidates_for_file(out_file, cand_paths, vec_conn, *, expected_date="", expected_period=""):
    """Promote the newest SQLite-committed candidate for ``out_file`` when safe.

    Merges emails from older committed candidates or replaced formal snapshots (including legacy
    formal snapshots without ``mail_commit``) missing from the active formal snapshot before
    deleting covered candidates.
    """
    fmi = feishu_ingest_helpers()

    def _mark_pub(doc_obj):
        bid = str(((doc_obj or {}).get("mail_commit") or {}).get("batch_id") or "").strip()
        if vec_conn is not None and bid:
            try:
                fmi.mark_batch_snapshot_published(vec_conn, bid, commit=True)
            except Exception:
                pass

    committed_candidates = []
    for cp in cand_paths:
        try:
            with open(cp, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (json.JSONDecodeError, UnicodeError, OSError):
            continue
        if not isinstance(doc, dict):
            continue
        if expected_date and str(doc.get("date") or "").strip() != expected_date:
            continue
        if expected_period and str(doc.get("period") or "").strip().upper() != expected_period:
            continue
        commit = doc.get("mail_commit")
        info = _batch_commit_info(vec_conn, commit.get("batch_id")) if isinstance(commit, dict) else None
        if info is None:
            continue
        if (expected_date and info[2] and info[2] != expected_date) or (expected_period and info[3] and info[3] != expected_period):
            continue
        committed_candidates.append(((info[0], info[1]), cp.name, cp, doc))

    # This also runs for other dates/slots, so a write failure (restore, promotion, or the backup
    # written once after a promotion) is reported and the slot skipped; the current shift's own
    # snapshot fails hard in ``_load_committed_prior_snapshot``.
    def _skip_after_write_failure(exc):
        print(
            f"WARNING: could not restore, promote or back up {out_file.name} ({type(exc).__name__}); skipped",
            file=sys.stderr,
        )
        return False

    # An undecodable formal snapshot is only touched when a committed candidate is waiting for it.
    if committed_candidates:
        try:
            if not _restore_undecodable_formal_from_backup(out_file, vec_conn):
                return False
        except OSError as exc:
            return _skip_after_write_failure(exc)

    out_order = None
    out_doc = None
    out_doc_valid = None
    if out_file.exists():
        try:
            with open(out_file, encoding="utf-8") as fh:
                out_doc = json.load(fh)
        except (json.JSONDecodeError, UnicodeError, OSError):
            out_doc = None
        if isinstance(out_doc, dict) and fmi.formal_snapshot_shape_error(
            out_doc, date_str=expected_date, period=expected_period
        ) is None:
            if "mail_commit" in out_doc:
                out_commit = out_doc.get("mail_commit")
                if isinstance(out_commit, dict):
                    out_order = _batch_commit_order(vec_conn, out_commit.get("batch_id"))
                    if out_order is not None:
                        out_doc_valid = out_doc
            else:
                out_doc_valid = out_doc

    if not committed_candidates:
        if out_order is not None and out_doc_valid is not None:
            _mark_pub(out_doc_valid)
        return False

    committed_candidates.sort(key=lambda item: (item[0], item[1]))
    best_order, _best_name, best_cp, best_doc = committed_candidates[-1]
    needs_promote = out_order is None or best_order > out_order
    promoted = False
    used_best_via_replace = False
    active_formal_doc = out_doc_valid
    if needs_promote:
        donors = ([out_doc_valid] if out_doc_valid is not None else []) + [
            cand_doc for _o, _n, cp, cand_doc in committed_candidates if cp != best_cp
        ]
        target_doc, did_merge = fmi.merge_missing_emails_into_formal(best_doc, donors)
        try:
            if did_merge:
                _write_merged_formal_snapshot(out_file, target_doc)
            else:
                _promote_candidate_snapshot(best_cp, out_file, result_data=best_doc)
                used_best_via_replace = True
            log(f"Recovered committed candidate snapshot {best_cp.name} -> {out_file.name}")
            promoted = True
            active_formal_doc = target_doc
            _mark_pub(target_doc)
        except OSError as exc:
            return _skip_after_write_failure(exc)
    elif isinstance(out_doc, dict):
        donors = [cand_doc for order, _n, _cp, cand_doc in committed_candidates if out_order is not None and order <= out_order]
        merged_doc, did_merge = fmi.merge_missing_emails_into_formal(out_doc, donors)
        if did_merge:
            try:
                _write_merged_formal_snapshot(out_file, merged_doc)
                log(f"Merged missing candidate emails into formal snapshot {out_file.name}")
                promoted = True
                active_formal_doc = merged_doc
            except OSError as exc:
                return _skip_after_write_failure(exc)
        _mark_pub(active_formal_doc)

    for order, _name, cp, cand_doc in committed_candidates:
        if used_best_via_replace and cp == best_cp:
            continue
        if not promoted and (out_order is None or order > out_order or cp == best_cp):
            continue
        if not fmi.candidate_emails_covered_by_formal(cand_doc, active_formal_doc):
            log(f"Preserving older candidate {cp.name}: contains emails absent from {out_file.name}")
            continue
        _mark_pub(cand_doc)
        try:
            cp.unlink(missing_ok=True)
        except OSError:
            pass
    return promoted


def _read_committed_formal_doc(path, vec_conn, *, mark_published=False):
    """Read formal snapshot ``path`` if valid and committed; optionally backfill ``snapshot_published``."""
    if not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (json.JSONDecodeError, UnicodeError, OSError):
        return None
    if not isinstance(doc, dict):
        return None
    commit = doc.get("mail_commit")
    if isinstance(commit, dict):
        bid = str(commit.get("batch_id") or "").strip()
        fmi = feishu_ingest_helpers()
        rec = fmi.get_batch_commit(vec_conn, bid) if (bid and vec_conn is not None) else None
        if not bid or rec is None:
            return None
        if mark_published and not rec.get("snapshot_published"):
            try:
                fmi.mark_batch_snapshot_published(vec_conn, bid, commit=True)
            except Exception:
                pass
    return doc


def _batch_emails_in_formal_doc(vec_conn, batch_id, formal_doc):
    """Return True iff every dedupe row tagged with ``batch_id`` is present in ``formal_doc``."""
    if vec_conn is None or not isinstance(formal_doc, dict):
        return False
    formal_ids = {
        str(e.get("id") or "").strip()
        for e in (formal_doc.get("emails") or [])
        if isinstance(e, dict) and str(e.get("id") or "").strip()
    }
    if not formal_ids:
        return False
    try:
        rows = vec_conn.execute(
            "SELECT source_channel, gmail_email_id, source_msg_id "
            "FROM ingested_mail_dedupe WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()
    except Exception:
        return False
    if not rows:
        return False
    for source_channel, gmail_email_id, source_msg_id in rows:
        ch = str(source_channel or "").strip()
        gid = str(gmail_email_id or "").strip()
        smid = str(source_msg_id or "").strip()
        expected_id = f"feishu:{smid}" if (ch.startswith("feishu_") and smid) else (gid or smid)
        if not expected_id or expected_id not in formal_ids:
            return False
    return True


def _backfill_published_batches_from_formal_snapshots(output_dir, vec_conn, *, unpublished_batch_ids=()):
    """Backfill ``snapshot_published=1`` for any unpublished batch already present in its formal snapshot.

    Covers crashes between formal snapshot ``os.replace`` and ``mark_batch_snapshot_published``
    across prior dates and AM/PM slots, reusing the read-path commit verification rule.
    """
    if vec_conn is None:
        return 0
    parent = Path(output_dir)
    if not parent.is_dir():
        return 0
    try:
        cols = {
            str(r[1])
            for r in vec_conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if "snapshot_published" not in cols:
            return 0
        rows = vec_conn.execute(
            "SELECT batch_id, date_str, period FROM email_batch_commits WHERE snapshot_published = 0"
        ).fetchall()
    except Exception:
        return 0
    if not rows:
        return 0

    fmi = feishu_ingest_helpers()
    unpub = {str(b).strip() for b in (unpublished_batch_ids or ()) if str(b).strip()}
    doc_cache = {}
    marked = 0
    for bid_raw, d_raw, p_raw in rows:
        bid = str(bid_raw or "").strip()
        b_date = str(d_raw or "").strip()
        b_period = str(p_raw or "").strip().upper()
        if not bid or bid in unpub or not b_date or b_period not in ("AM", "PM"):
            continue
        slot_key = (b_date, b_period)
        if slot_key not in doc_cache:
            formal_path = parent / f"digest_{b_date}_{b_period}.json"
            doc_cache[slot_key] = _read_committed_formal_doc(formal_path, vec_conn, mark_published=True)
        doc = doc_cache[slot_key]
        if not isinstance(doc, dict):
            continue
        if str(doc.get("date") or "").strip() != b_date or str(doc.get("period") or "").strip().upper() != b_period:
            continue
        doc_bid = (
            str((doc.get("mail_commit") or {}).get("batch_id") or "").strip()
            if isinstance(doc.get("mail_commit"), dict)
            else ""
        )
        if doc_bid == bid or _batch_emails_in_formal_doc(vec_conn, bid, doc):
            try:
                fmi.mark_batch_snapshot_published(vec_conn, bid, commit=True)
                marked += 1
            except Exception:
                pass
    return marked


def _recover_all_committed_candidate_snapshots(output_dir, vec_conn):
    """Scan ``output_dir`` and promote committed candidate snapshots across ALL dates and periods.

    Because ``ingested_mail_dedupe`` spans dates and AM/PM shifts, recovering any leftover
    committed candidate to its own ``digest_<date>_<period>.json`` BEFORE applying Gmail
    dedupe guarantees that dedupe-skipped emails are never absent from formal snapshots.
    """
    parent = Path(output_dir)
    if not parent.is_dir():
        return False
    groups = {}
    for cp in sorted(parent.glob(".digest_*.json.candidate.*.tmp")):
        m = _CANDIDATE_SNAPSHOT_NAME_RE.match(cp.name)
        if not m:
            continue
        formal_name, c_date, c_period = m.group(1), m.group(2), m.group(3)
        groups.setdefault((formal_name, c_date, c_period), []).append(cp)

    any_promoted = False
    for (formal_name, c_date, c_period), cands in sorted(groups.items()):
        target_out = parent / formal_name
        if _promote_committed_candidates_for_file(
            target_out,
            cands,
            vec_conn,
            expected_date=c_date,
            expected_period=c_period,
        ):
            any_promoted = True
    _backfill_published_batches_from_formal_snapshots(parent, vec_conn)
    return any_promoted


def _recover_committed_candidate_snapshots(out_file, vec_conn, *, expected_date="", expected_period=""):
    """Promote any committed candidate snapshot left behind for ``out_file`` or sibling dates/slots."""
    parent = out_file.parent
    if not parent.is_dir():
        return False
    any_promoted = _recover_all_committed_candidate_snapshots(parent, vec_conn)
    eff_date = str(expected_date or "").strip()
    eff_period = str(expected_period or "").strip().upper()
    if not eff_date or not eff_period:
        m = _FORMAL_SNAPSHOT_NAME_RE.match(out_file.name)
        if m:
            eff_date = eff_date or m.group(1)
            eff_period = eff_period or m.group(2)
    pattern = f".{out_file.name}.candidate.*.tmp"
    remaining = sorted(parent.glob(pattern))
    if remaining:
        if _promote_committed_candidates_for_file(
            out_file,
            remaining,
            vec_conn,
            expected_date=eff_date,
            expected_period=eff_period,
        ):
            any_promoted = True
    return any_promoted


class CorruptFormalSnapshotError(RuntimeError):
    """The formal snapshot cannot be decoded and has no committed backup; it must not be overwritten."""

    code = "formal_snapshot_undecodable"


def _exit_corrupt_formal_snapshot(exc):
    log(f"Refusing to overwrite formal snapshot: {exc}")
    output({"ok": False, "code": exc.code, "error": str(exc)})
    sys.exit(1)


def _formal_snapshot_undecodable(out_file):
    if not out_file.is_file():
        return False
    try:
        with open(out_file, encoding="utf-8") as fh:
            json.load(fh)
    except (json.JSONDecodeError, UnicodeError):
        return True
    except OSError:
        return False
    return False


def _snapshot_doc_usable(out_file, doc, vec_conn):
    """Whether ``doc`` is a committed snapshot for ``out_file``'s date and slot (same check as the host)."""
    m = _FORMAL_SNAPSHOT_NAME_RE.match(out_file.name)
    if not m:
        return False
    fmi = feishu_ingest_helpers()

    def _committed(batch_id):
        if not batch_id or vec_conn is None:
            return False
        try:
            return fmi.get_batch_commit(vec_conn, batch_id) is not None
        except sqlite3.Error:
            return False

    return fmi.formal_backup_usable(doc, date_str=m.group(1), period=m.group(2), batch_committed=_committed)


def _usable_committed_backup(out_file, vec_conn):
    """The ``.last_committed.json`` doc when it may stand in for ``out_file``."""
    try:
        with open(_committed_snapshot_backup_path(out_file), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (json.JSONDecodeError, UnicodeError, OSError):
        return None
    return doc if _snapshot_doc_usable(out_file, doc, vec_conn) else None


def _restore_undecodable_formal_from_backup(out_file, vec_conn):
    """An undecodable formal snapshot is never overwritten by new data.

    With a valid committed ``.last_committed.json`` the backup becomes the formal snapshot again,
    so every later step works on readable committed content. Returns False when ``out_file`` is
    undecodable and no valid backup exists; the file is then left untouched.
    """
    if not _formal_snapshot_undecodable(out_file):
        return True
    backup_doc = _usable_committed_backup(out_file, vec_conn)
    if backup_doc is None:
        log(f"Formal snapshot {out_file.name} cannot be decoded and has no valid committed backup; left in place")
        return False
    image_helpers().atomic_json(out_file, backup_doc)
    log(f"Formal snapshot {out_file.name} could not be decoded; restored it from the committed backup")
    return True


def _preserve_committed_snapshot_backup(out_file, vec_conn):
    """Persist a durable backup of ``out_file`` if it holds a usable committed snapshot.

    An unusable formal file (``{}``, wrong slot, uncommitted batch) never replaces the backup.
    """
    if not out_file.exists():
        return
    try:
        with open(out_file, encoding="utf-8") as f:
            prior = json.load(f)
    except (json.JSONDecodeError, UnicodeError, OSError):
        return
    if _snapshot_doc_usable(out_file, prior, vec_conn):
        image_helpers().atomic_json(_committed_snapshot_backup_path(out_file), prior)


def _load_committed_prior_snapshot(
    out_file,
    vec_conn,
    *,
    expected_date="",
    expected_period="",
):
    """Load prior formal digest JSON for merge ONLY when its batch commit record exists (Feishu production modes).

    - Recovers and promotes any committed candidate snapshot left behind across dates/slots
      before replacing ``out_file`` so committed batches are never lost on rerun.
    - Pure Gmail snapshots (without ``mail_commit``) are accepted as before and never overwritten.
    - Feishu snapshots (with ``mail_commit``) are accepted ONLY when ``mail_commit.batch_id``
      is present in SQLite ``email_batch_commits``.
    - If ``out_file`` is missing, unreadable, or holds an uncommitted snapshot, falls back to
      the last committed snapshot sidecar (``_usable_committed_backup``: right date, period and
      committed batch) so previously committed emails are never lost across an interrupted incremental batch.
    - An undecodable ``out_file`` is restored from a valid committed sidecar; without one,
      raises ``CorruptFormalSnapshotError`` so the shift fails and the file stays as it is.
    - Stored sell-side emails from Feishu personal mailbox are treated identically to
      Gmail / public-mailbox research data and reused normally.
    """
    _recover_committed_candidate_snapshots(
        out_file,
        vec_conn,
        expected_date=expected_date,
        expected_period=expected_period,
    )
    if not _restore_undecodable_formal_from_backup(out_file, vec_conn):
        raise CorruptFormalSnapshotError(f"Existing formal snapshot {out_file.name} cannot be decoded; left in place")

    def _read_if_committed(path, *, mark_published=False):
        if not path.exists():
            return None, 0, None
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        except (json.JSONDecodeError, UnicodeError, OSError) as e:
            log(f"Existing {path.name} unreadable ({e}); treating as empty")
            return None, 0, "unreadable"
        if not isinstance(doc, dict):
            return None, 0, "invalid"
        commit = doc.get("mail_commit")
        if isinstance(commit, dict):
            bid = str(commit.get("batch_id") or "").strip()
            fmi = feishu_ingest_helpers()
            rec = fmi.get_batch_commit(vec_conn, bid) if bid else None
            if not bid or rec is None:
                log(f"Skipping uncommitted prior snapshot {path.name} (batch_id={bid or 'missing'})")
                return None, 0, "uncommitted_mail_batch"
            if mark_published and not rec.get("snapshot_published"):
                try:
                    fmi.mark_batch_snapshot_published(vec_conn, bid, commit=True)
                except Exception:
                    pass
        emails = [e for e in (doc.get("emails") or []) if isinstance(e, dict)]
        chunks = int(doc.get("raw_chunks_indexed") or 0)
        return emails, chunks, None

    emails, chunks, reason = _read_if_committed(out_file, mark_published=True)
    if emails is not None:
        return emails, chunks, None
    backup_doc = _usable_committed_backup(out_file, vec_conn)
    if backup_doc is not None:
        log(f"Recovered prior committed snapshot for {out_file.name} from committed backup")
        return list(backup_doc["emails"]), int(backup_doc.get("raw_chunks_indexed") or 0), None
    return [], 0, reason


def _build_digest_snapshot_payload(
    prior_emails,
    new_summaries,
    *,
    date_str,
    period,
    total_chunks,
    funda_ingestion,
    mail_fetch,
    image_ingestion=None,
    mail_commit=None,
):
    seen = set()
    merged = []
    for e in prior_emails + new_summaries:
        eid = e.get("id")
        if eid in seen:
            continue
        seen.add(eid)
        merged.append(e)
    result_data = {
        "ok": True,
        "status": "emails_fetched",
        "date": date_str,
        "period": period,
        "count": len(merged),
        "priority_count": sum(1 for e in merged if e.get("is_priority")),
        "raw_chunks_indexed": total_chunks,
        "image_ingestion": image_ingestion if image_ingestion is not None else {"status": "pending"},
        "funda_ingestion": funda_ingestion,
        "mail_fetch": mail_fetch,
        "emails": merged,
    }
    if mail_commit is not None:
        result_data["mail_commit"] = dict(mail_commit)
    return merged, result_data


def _write_candidate_snapshot(out_file, result_data, *, batch_id):
    """Write a candidate snapshot to a hidden temp file without overwriting ``out_file``."""
    safe_bid = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(batch_id or "batch"))
    cand_path = out_file.with_name(f".{out_file.name}.candidate.{safe_bid}.{os.getpid()}.tmp")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(cand_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(result_data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _fsync_dir_quiet(out_file.parent)
    except Exception:
        try:
            cand_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cand_path


def _promote_candidate_snapshot(cand_path, out_file, result_data=None):
    """Atomically replace ``out_file`` from ``cand_path`` after batch commit succeeded."""
    os.replace(cand_path, out_file)
    _fsync_dir_quiet(out_file.parent)
    if isinstance(result_data, dict):
        image_helpers().atomic_json(_committed_snapshot_backup_path(out_file), result_data)


def _merge_digest_snapshot(
    out_file,
    prior_emails,
    new_summaries,
    *,
    date_str,
    period,
    total_chunks,
    funda_ingestion,
    mail_fetch,
    image_ingestion=None,
    mail_commit=None,
):
    merged, result_data = _build_digest_snapshot_payload(
        prior_emails,
        new_summaries,
        date_str=date_str,
        period=period,
        total_chunks=total_chunks,
        funda_ingestion=funda_ingestion,
        mail_fetch=mail_fetch,
        image_ingestion=image_ingestion,
        mail_commit=mail_commit,
    )
    image_helpers().atomic_json(out_file, result_data)
    return merged, result_data


def _build_mail_commit_record(proxy, *, date_str, period, batch_id=None):
    """Build snapshot batch reference metadata (commit truth lives ONLY in SQLite ``email_batch_commits``)."""
    return {
        "ingest_backend": str(getattr(proxy, "ingest_backend", "") or ""),
        "mode": str(getattr(proxy, "mode", "") or ""),
        "run_mode": str(getattr(proxy, "run_mode", "") or ""),
        "batch_id": str(batch_id or f"{date_str}_{period}"),
    }


def _feishu_folders_for_mailbox(config, mailbox_key):
    fcfg = config.get("feishu_mail") or {}
    key = "user_folders" if mailbox_key == "user" else "public_folders"
    folders = fcfg.get(key)
    if isinstance(folders, list) and folders:
        return [str(f).strip() for f in folders if str(f).strip()]
    return ["INBOX"]


def _feishu_page_budgets(config):
    fcfg = config.get("feishu_mail") or {}
    fmi = feishu_ingest_helpers()
    max_top = int(fcfg.get("max_top_pages") or fmi.DEFAULT_MAX_TOP_PAGES)
    max_bf = int(fcfg.get("max_backfill_pages") or fmi.DEFAULT_MAX_BACKFILL_PAGES)
    return max(1, max_top), max(1, max_bf)


def _index_single_sales_email(email, date_str, config, vec_conn):
    """Deterministically clean partial chunks for ``email['id']`` then insert & commit Layer 1 chunks."""
    chunks = chunk_email(email, date_str)
    if not chunks:
        return 0
    rfc_mid = email.get("rfc_message_id") or ""
    for c in chunks:
        c["message_id"] = rfc_mid
    embeddings = embed_texts([c["content"] for c in chunks], config)
    vec_conn.execute("DELETE FROM email_chunks WHERE email_id = ?", (email["id"],))
    store_email_chunks(vec_conn, chunks, embeddings)
    return len(chunks)


def _finalize_staged_feishu_messages(staged_items, ledger, fmi):
    """Mark staged Feishu messages committed and remove staging ONLY after formal snapshot
    and all stage artifacts are durable and recoverable."""
    for item in staged_items:
        mb = item["mailbox_key"]
        fmsg_id = item["feishu_message_id"]
        ledger.mark_committed(mb, fmsg_id, stage_mask=fmi.STAGE_ALL)
        fmi.remove_staged_payload(item.get("staged_payload_path"))
        fmi.remove_staged_artifacts(DATA_ROOT, mb, fmsg_id)


def _commit_feishu_production_batch(
    prod_res,
    *,
    proxy,
    config,
    date_str,
    period,
    out_file,
    vec_conn,
    funda_ingestion=None,
    image_ingestion=None,
    write_snapshot=True,
    finalize_staging=True,
    write_batch_commit_record=True,
    inject_fault_fn=None,
):
    """Commit a staged Feishu production batch with a single durable SQLite commit record.

    Strict crash-safe ordering:
      1. Live authorization check via UDS proxy (stops & alarms if auth revoked/invalid);
      2. Write ``email_chunks`` (tagged with ``batch_id``) + ``ingested_mail_dedupe`` and commit
         SQLite data tx (chunks remain reader-invisible until step 5 writes ``email_batch_commits``);
      3. Publish ``funda-ai`` archive and live ``research-images`` queue (idempotent);
      4. Stage candidate JSON snapshot in a temporary file without overwriting the previous
         committed ``out_file`` (and back up any existing committed ``out_file``);
      5. ONLY AFTER all stage artifacts & candidate snapshot are durable, write the single
         persisted ``email_batch_commits`` record shared by readers, merge, and recovery;
      6. Atomically replace ``out_file`` from the candidate snapshot after step 5 succeeds;
      7. ONLY AFTER step 6 succeeds (when ``finalize_staging=True``), mark staged messages
         ``committed`` and remove staged payloads & artifacts.
    """
    import uuid as _uuid

    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    from funda_ai import Store as FundaStore

    fmi = feishu_ingest_helpers()
    fmi.ensure_batch_commit_table(vec_conn)
    fmi.ensure_dedupe_table(vec_conn)
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(DATA_ROOT))
    funda_store = FundaStore(DATA_ROOT)

    staged_items = list(prod_res.get("staged_items") or [])
    prior_emails = list(prod_res.get("prior_emails") or [])
    prior_chunks = int(prod_res.get("prior_chunks") or 0)

    if inject_fault_fn is not None:
        inject_fault_fn("before_batch_epoch_check")
    if proxy is not None and hasattr(proxy, "check_epoch"):
        proxy.check_epoch()

    if not staged_items:
        prod_res["committed"] = True
        return prod_res

    if inject_fault_fn is not None:
        inject_fault_fn("before_batch_commit")

    commit_batch_id = f"{date_str}_{period}_{_uuid.uuid4().hex[:8]}"
    mail_commit = _build_mail_commit_record(
        proxy,
        date_str=date_str,
        period=period,
        batch_id=commit_batch_id,
    )

    chunks_added = 0
    # Step 1: Write SQLite email_chunks ONLY (invisible until email_batch_commits).
    # Dedupe rows are NOT written here — they are committed atomically with email_batch_commits
    # in Step 4 (carrying commit_batch_id) and take effect only after formal snapshot publish.
    try:
        for item in staged_items:
            mb = item["mailbox_key"]
            fmsg_id = item["feishu_message_id"]
            stype = item["source_type"]
            m = item["mail"]
            staged_primary = fmi.load_staged_artifact(DATA_ROOT, mb, fmsg_id, "primary")
            staged_snap = fmi.load_staged_artifact(DATA_ROOT, mb, fmsg_id, "snapshot_entry")

            if stype != "funda-ai":
                if (
                    isinstance(staged_primary, dict)
                    and isinstance(staged_primary.get("chunks"), list)
                    and isinstance(staged_primary.get("embeddings"), list)
                ):
                    chunks = staged_primary["chunks"]
                    embeddings = staged_primary["embeddings"]
                    if chunks:
                        vec_conn.execute("DELETE FROM email_chunks WHERE email_id = ?", (m["id"],))
                        store_email_chunks(
                            vec_conn,
                            chunks,
                            embeddings,
                            batch_id=commit_batch_id,
                            commit=False,
                        )
                    chunks_added += len(chunks)
                else:
                    chunks = chunk_email(m, date_str)
                    rfc_mid = m.get("rfc_message_id") or ""
                    for c in chunks:
                        c["message_id"] = rfc_mid
                    embeddings = embed_texts([c["content"] for c in chunks], config) if chunks else []
                    if chunks:
                        vec_conn.execute("DELETE FROM email_chunks WHERE email_id = ?", (m["id"],))
                        store_email_chunks(
                            vec_conn,
                            chunks,
                            embeddings,
                            batch_id=commit_batch_id,
                            commit=False,
                        )
                    chunks_added += len(chunks)

            summary = (
                dict(staged_snap["summary"])
                if isinstance(staged_snap, dict) and isinstance(staged_snap.get("summary"), dict)
                else _build_email_summary_entry(m)
            )
            item["summary"] = summary

        vec_conn.commit()
    except Exception:
        try:
            vec_conn.rollback()
        except Exception:
            pass
        raise

    # Step 2: Publish funda-ai archive & live image queue BEFORE writing batch commit record
    if inject_fault_fn is not None:
        inject_fault_fn("before_stage_publish")
    for item in staged_items:
        stype = item["source_type"]
        m = item["mail"]
        if stype == "funda-ai":
            cap = funda_store.capture(
                m,
                raw=None,
                received_at=str(m.get("internal_date_ms") or ""),
                enqueue_images=False,
            )
            m.update(
                source="funda-ai",
                document_id=cap.get("document_id"),
                original_path=cap.get("original_path"),
                research_eligible=not bool(cap.get("skipped")),
            )
            if not cap.get("skipped") and cap.get("doc_id_int") is not None:
                orig_rel = cap.get("original_path")
                orig_path = (DATA_ROOT / orig_rel) if orig_rel else None
                img_job = funda_store.enqueue_images_for_doc(
                    cap["doc_id_int"],
                    {"title": m.get("subject", ""), "date": date_str},
                    m,
                    orig_path,
                    raw=None,
                )
                if img_job is not None:
                    m["image_job"] = img_job
            item["summary"] = _build_email_summary_entry(m)
        else:
            img_job = queue_feishu_sales_images(m, date_str)
            if img_job is not None:
                m["image_job"] = img_job
                item["summary"]["image_job"] = img_job

    total_chunks = prior_chunks + chunks_added
    final_summaries = [item["summary"] for item in staged_items]
    # Step 3: Stage candidate JSON snapshot in a temporary file WITHOUT overwriting any prior
    # committed ``out_file`` until ``email_batch_commits`` is durably persisted.
    cand_path = None
    if write_snapshot and out_file is not None:
        _preserve_committed_snapshot_backup(out_file, vec_conn)
        merged_emails, result_data = _build_digest_snapshot_payload(
            prior_emails,
            final_summaries,
            date_str=date_str,
            period=period,
            total_chunks=total_chunks,
            funda_ingestion=funda_ingestion or {"status": "pending"},
            mail_fetch=prod_res.get("coverage"),
            image_ingestion=image_ingestion,
            mail_commit=mail_commit,
        )
        cand_path = _write_candidate_snapshot(out_file, result_data, batch_id=commit_batch_id)
    else:
        seen_ids = set()
        merged_emails = []
        for e in prior_emails + final_summaries:
            eid = e.get("id")
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            merged_emails.append(e)
        result_data = None

    db_committed = False
    try:
        if inject_fault_fn is not None:
            if write_snapshot and cand_path is not None:
                inject_fault_fn("after_candidate_snapshot_before_batch_commit")
                inject_fault_fn("after_snapshot_rename_before_db_commit")
            if write_batch_commit_record:
                inject_fault_fn("after_db_commit_before_batch_commit_record")
                inject_fault_fn("after_stage_publish_before_batch_commit_record")

        # Step 4: Write Feishu dedupe rows (tagged with commit_batch_id) AND batch commit record
        # (with snapshot_published=False) in ONE atomic SQLite transaction ONLY AFTER email_chunks,
        # funda-ai, live image queue, and candidate JSON snapshot are ALL durably persisted!
        if write_batch_commit_record:
            for item in staged_items:
                mb = item["mailbox_key"]
                fmsg_id = item["feishu_message_id"]
                m = item["mail"]
                fmi.record_ingested_dedupe(
                    vec_conn,
                    dedupe_key=str(m["dedupe_key"]),
                    gmail_email_id=None,
                    rfc_message_id=str(m.get("rfc_message_id") or ""),
                    body_sha256=str(m.get("body_sha256") or ""),
                    source_channel=f"feishu_{mb}",
                    source_msg_id=f"{mb}:{fmsg_id}",
                    batch_id=commit_batch_id,
                    commit=False,
                )
            fmi.record_batch_commit(
                vec_conn,
                batch_id=commit_batch_id,
                ingest_backend=mail_commit["ingest_backend"],
                date_str=date_str,
                period=period,
                snapshot_published=not bool(write_snapshot and cand_path is not None),
                commit=False,
            )
            vec_conn.commit()
            db_committed = True

        if inject_fault_fn is not None and db_committed and cand_path is not None:
            inject_fault_fn("after_batch_commit_before_snapshot_replace")

        # Step 5: Atomically replace formal ``out_file`` ONLY AFTER commit record succeeded,
        # then mark ``snapshot_published=1`` so this batch's dedupe rows take effect!
        if cand_path is not None and out_file is not None:
            _promote_candidate_snapshot(cand_path, out_file, result_data=result_data)
            cand_path = None
            if db_committed:
                fmi.mark_batch_snapshot_published(vec_conn, commit_batch_id, commit=True)
    except Exception:
        if not db_committed:
            try:
                vec_conn.rollback()
            except Exception:
                pass
            if cand_path is not None:
                try:
                    cand_path.unlink(missing_ok=True)
                except OSError:
                    pass
        raise

    # Step 6: ONLY AFTER commit record & formal snapshot replace succeeded (`finalize_staging=True`),
    # finalize staging!
    if finalize_staging:
        _finalize_staged_feishu_messages(staged_items, ledger, fmi)

    prod_res["chunks_added"] = chunks_added
    prod_res["total_chunks"] = total_chunks
    prod_res["merged_summaries"] = merged_emails
    prod_res["mail_commit"] = mail_commit
    prod_res["result_data"] = result_data
    prod_res["committed"] = True
    return prod_res


def _run_feishu_production_mailboxes(
    *,
    proxy,
    mailboxes,
    config,
    date_str,
    period,
    out_file,
    prior_emails,
    prior_chunks,
    vec_conn,
    inject_fault_fn=None,
    commit_batch=True,
    write_snapshot=True,
    finalize_staging=True,
    write_batch_commit_record=True,
):
    """Scan & 3-stage stage production Feishu mailboxes using ``feishu_ledger.sqlite``.

    Personal and public Feishu mailboxes share the same recovery and commit semantics
    (stored sell-side mail is company research data).
    """
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    from funda_ai import is_funda
    from research_image_ingest import feishu_items

    fmi = feishu_ingest_helpers()
    fmi.ensure_batch_commit_table(vec_conn)
    fmi.ensure_dedupe_table(vec_conn)
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(DATA_ROOT))
    domains = config["email_sources"]["domains"]
    priority_names = [n.lower() for n in config["email_sources"]["priority_senders"]]
    max_top_pages, max_bf_pages = _feishu_page_budgets(config)

    batch_id = f"{date_str}_{period}"
    staged_emails = []
    staged_items = []
    staged_id_map = {}
    funda_received = 0
    coverage = {"pages": 0, "listed": 0, "more_unfetched": False, "failed_reads": 0, "mailboxes": {}}
    running_summaries = list(prior_emails)
    running_chunks = int(prior_chunks)

    def _run_3stage_stage_only(mail, source_type, mailbox_key, fmsg_id, cur_mask, staged_path):
        nonlocal funda_received, running_summaries

        from_lower = mail["from"].lower()
        mail["is_priority"] = any(name in from_lower for name in priority_names)
        mail["source"] = source_type
        mail.setdefault("research_eligible", True)
        mail["mailbox_key"] = mailbox_key

        def _stage_primary(m, stype):
            if stype == "funda-ai":
                fmi.write_staged_artifact(
                    DATA_ROOT,
                    mailbox_key,
                    fmsg_id,
                    "primary",
                    {
                        "source_type": "funda-ai",
                        "received_at": str(m.get("internal_date_ms") or ""),
                    },
                )
                return {"staged": True, "source_type": "funda-ai"}
            chunks = chunk_email(m, date_str)
            rfc_mid = m.get("rfc_message_id") or ""
            for c in chunks:
                c["message_id"] = rfc_mid
            embeddings = embed_texts([c["content"] for c in chunks], config) if chunks else []
            fmi.write_staged_artifact(
                DATA_ROOT,
                mailbox_key,
                fmsg_id,
                "primary",
                {
                    "source_type": "sales-notes",
                    "chunks": chunks,
                    "embeddings": [list(vec) for vec in embeddings],
                },
            )
            return {"staged": True, "chunks_count": len(chunks)}

        def _stage_images(m, stype, _primary_meta):
            feishu_payload = {
                "mime_payload": m.get("_mime_payload") or {},
                "mailbox_key": mailbox_key,
                "feishu_message_id": fmsg_id,
                "attachments": m.get("_feishu_attachments") or [],
            }
            items = feishu_items(feishu_payload)
            fmi.write_staged_artifact(
                DATA_ROOT,
                mailbox_key,
                fmsg_id,
                "image_job",
                {
                    "source_type": stype,
                    "date": date_str,
                    "image_count": len(items),
                    "has_images": bool(items),
                },
            )
            return {"staged": True, "image_count": len(items)} if items else None

        def _stage_snapshot(m, stype, _primary_meta):
            summary = _build_email_summary_entry(m)
            fmi.write_staged_artifact(
                DATA_ROOT,
                mailbox_key,
                fmsg_id,
                "snapshot_entry",
                {
                    "source_type": stype,
                    "date": date_str,
                    "period": period,
                    "summary": summary,
                },
            )

        fmi.commit_staged_message(
            mail=mail,
            source_type=source_type,
            mailbox_key=mailbox_key,
            feishu_message_id=fmsg_id,
            ledger=ledger,
            vec_conn=vec_conn,
            stage_primary_fn=_stage_primary,
            stage_image_queue_fn=_stage_images,
            stage_snapshot_fn=_stage_snapshot,
            publish_fn=None,
            data_root=DATA_ROOT,
            check_epoch_fn=None,
            stage_mask=cur_mask,
            staged_payload_path=staged_path,
            inject_fault_fn=inject_fault_fn,
            defer_batch_commit=True,
        )

        # Rebuild summary entry from persisted snapshot_entry artifact
        snap_art = fmi.load_staged_artifact(DATA_ROOT, mailbox_key, fmsg_id, "snapshot_entry")
        summary = (
            dict(snap_art["summary"])
            if isinstance(snap_art, dict) and isinstance(snap_art.get("summary"), dict)
            else _build_email_summary_entry(mail)
        )
        seen_ids_local = {e.get("id") for e in running_summaries}
        if summary.get("id") not in seen_ids_local:
            running_summaries.append(summary)

        if source_type == "funda-ai":
            funda_received += 1
        staged_emails.append(mail)
        item_rec = {
            "mail": mail,
            "source_type": source_type,
            "mailbox_key": mailbox_key,
            "feishu_message_id": fmsg_id,
            "staged_payload_path": staged_path,
            "summary": summary,
            "internal_date_ms": int(mail.get("internal_date_ms") or 0),
        }
        staged_items.append(item_rec)
        staged_id_map[(mailbox_key, fmsg_id)] = item_rec

    formal_output_dir = out_file.parent if out_file is not None else DIGEST_OUTPUT_DIR
    _backfill_published_batches_from_formal_snapshots(formal_output_dir, vec_conn)
    _replay_formal_cache = {}

    def _formal_doc_contains_feishu_msg(rec_batch_id, mb_key, msg_id):
        target_id = f"feishu:{mb_key}:{msg_id}"
        candidate_paths = []
        rb = str(rec_batch_id or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}_(AM|PM)$", rb):
            candidate_paths.append(formal_output_dir / f"digest_{rb}.json")
        if out_file is not None and out_file not in candidate_paths:
            candidate_paths.append(out_file)
        for fpath in candidate_paths:
            key = str(fpath)
            if key not in _replay_formal_cache:
                _replay_formal_cache[key] = _read_committed_formal_doc(fpath, vec_conn, mark_published=True)
            fdoc = _replay_formal_cache[key]
            if not isinstance(fdoc, dict):
                continue
            if any(
                isinstance(e, dict) and str(e.get("id") or "").strip() == target_id
                for e in (fdoc.get("emails") or [])
            ):
                doc_bid = (
                    str((fdoc.get("mail_commit") or {}).get("batch_id") or "").strip()
                    if isinstance(fdoc.get("mail_commit"), dict)
                    else ""
                )
                return True, doc_bid
        return False, ""

    def _complete_published_in_progress(
        mb_key, msg_id, spath, *, rfc_id="", body_sha="", dedupe_key="", doc_batch_id=""
    ):
        if doc_batch_id:
            try:
                fmi.mark_batch_snapshot_published(vec_conn, doc_batch_id, commit=True)
            except Exception:
                pass
        norm_rfc = fmi.normalize_rfc_message_id(rfc_id) if rfc_id else ""
        eff_dkey = dedupe_key or (f"rfc:{norm_rfc}" if norm_rfc else (f"sha256:{body_sha}" if body_sha else ""))
        if eff_dkey and (doc_batch_id or norm_rfc or body_sha):
            try:
                fmi.record_ingested_dedupe(
                    vec_conn,
                    dedupe_key=eff_dkey,
                    gmail_email_id=None,
                    rfc_message_id=norm_rfc,
                    body_sha256=body_sha,
                    source_channel=f"feishu_{mb_key}",
                    source_msg_id=f"{mb_key}:{msg_id}",
                    batch_id=doc_batch_id,
                    commit=True,
                )
            except Exception:
                pass
        ledger.mark_committed(mb_key, msg_id, stage_mask=fmi.STAGE_ALL)
        fmi.remove_staged_payload(spath)
        fmi.remove_staged_artifacts(DATA_ROOT, mb_key, msg_id)

    for mailbox_key in mailboxes:
        # Step 0: Replay in_progress and retryable_error rows uniformly for both mailboxes.
        for rec in ledger.list_incomplete_messages(mailbox_key):
            fmsg_id = str(rec["feishu_message_id"])
            status = str(rec["status"])
            staged_path = rec.get("staged_payload_path")

            if status == "in_progress":
                rec_rfc = str(rec.get("rfc_message_id") or "").strip()
                rec_sha = str(rec.get("body_sha256") or "").strip()
                rec_dkey = str(rec.get("dedupe_key") or "").strip()
                hit_ip = (
                    fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rec_rfc, body_sha256=rec_sha)
                    if (rec_rfc or rec_sha)
                    else None
                )
                if hit_ip is not None and fmi.is_dedupe_batch_published(
                    vec_conn,
                    hit_ip.get("batch_id"),
                    source_channel=str(hit_ip.get("source_channel") or ""),
                ):
                    _complete_published_in_progress(mailbox_key, fmsg_id, staged_path)
                    continue
                in_formal, formal_bid = _formal_doc_contains_feishu_msg(
                    rec.get("batch_id"), mailbox_key, fmsg_id
                )
                if in_formal:
                    _complete_published_in_progress(
                        mailbox_key,
                        fmsg_id,
                        staged_path,
                        rfc_id=rec_rfc,
                        body_sha=rec_sha,
                        dedupe_key=rec_dkey,
                        doc_batch_id=formal_bid,
                    )
                    continue
                staged_mail = fmi.load_staged_payload(staged_path) if staged_path else None
                if staged_mail is None:
                    try:
                        detail = proxy.get_message(mailbox_key, fmsg_id)
                        staged_mail = fmi.parse_feishu_message(
                            detail,
                            mailbox_key=mailbox_key,
                            feishu_message_id=fmsg_id,
                        )
                        staged_path = fmi.write_staged_payload(
                            DATA_ROOT,
                            mailbox_key,
                            fmsg_id,
                            staged_mail,
                        )
                    except fmi.RetryableMessageError as exc:
                        if exc.reason_code == "empty_body":
                            fmi.remove_staged_payload(staged_path)
                            fmi.remove_staged_artifacts(DATA_ROOT, mailbox_key, fmsg_id)
                            ledger.upsert_message(
                                mailbox_key=mailbox_key,
                                feishu_message_id=fmsg_id,
                                source_type="ignored",
                                dedupe_key=str(rec.get("dedupe_key") or ""),
                                rfc_message_id=str(rec.get("rfc_message_id") or ""),
                                internal_date_ms=int(fmi._parse_internal_date_ms(detail.get("internal_date")) or rec.get("internal_date_ms") or 0),
                                body_sha256=str(rec.get("body_sha256") or ""),
                                stage_mask=fmi.STAGE_ALL,
                                staged_payload_path=None,
                                status="committed",
                                batch_id=batch_id,
                                committed_at=fmi.utc_now_iso(),
                            )
                            continue
                        coverage["failed_reads"] += 1
                        continue
                hit_ip2 = fmi.lookup_ingested_dedupe(
                    vec_conn,
                    rfc_message_id=staged_mail.get("rfc_message_id"),
                    body_sha256=staged_mail.get("body_sha256"),
                )
                if hit_ip2 is not None and fmi.is_dedupe_batch_published(
                    vec_conn,
                    hit_ip2.get("batch_id"),
                    source_channel=str(hit_ip2.get("source_channel") or ""),
                ):
                    _complete_published_in_progress(mailbox_key, fmsg_id, staged_path)
                    continue
                # Always re-classify in_progress messages against the CURRENT whitelist and funda-ai rules;
                # never reuse a stale ledger source_type or force-fallback to "sales-notes".
                stype = fmi.classify_feishu_mail(
                    staged_mail,
                    mailbox_key=mailbox_key,
                    domains=domains,
                    is_funda_fn=is_funda,
                )
                if stype is None:
                    fmi.remove_staged_payload(staged_path)
                    fmi.remove_staged_artifacts(DATA_ROOT, mailbox_key, fmsg_id)
                    ledger.upsert_message(
                        mailbox_key=mailbox_key,
                        feishu_message_id=fmsg_id,
                        source_type="ignored",
                        dedupe_key=str(staged_mail.get("dedupe_key") or rec.get("dedupe_key") or ""),
                        rfc_message_id=str(staged_mail.get("rfc_message_id") or rec.get("rfc_message_id") or ""),
                        internal_date_ms=int(staged_mail.get("internal_date_ms") or rec.get("internal_date_ms") or 0),
                        body_sha256=str(staged_mail.get("body_sha256") or rec.get("body_sha256") or ""),
                        stage_mask=fmi.STAGE_ALL,
                        staged_payload_path=None,
                        status="committed",
                        batch_id=batch_id,
                        committed_at=fmi.utc_now_iso(),
                    )
                    continue
                old_stype = str(rec.get("source_type") or "")
                cur_mask = int(rec.get("stage_mask") or 0)
                if old_stype != stype:
                    if old_stype:
                        fmi.remove_staged_artifacts(DATA_ROOT, mailbox_key, fmsg_id)
                        cur_mask = 0
                    ledger.upsert_message(
                        mailbox_key=mailbox_key,
                        feishu_message_id=fmsg_id,
                        source_type=stype,
                        dedupe_key=str(staged_mail.get("dedupe_key") or rec.get("dedupe_key") or ""),
                        rfc_message_id=str(staged_mail.get("rfc_message_id") or rec.get("rfc_message_id") or ""),
                        internal_date_ms=int(staged_mail.get("internal_date_ms") or rec.get("internal_date_ms") or 0),
                        body_sha256=str(staged_mail.get("body_sha256") or rec.get("body_sha256") or ""),
                        stage_mask=cur_mask,
                        staged_payload_path=staged_path,
                        status="in_progress",
                        batch_id=batch_id,
                    )
                if (cur_mask & fmi.STAGE_PRIMARY_ARCHIVE) and fmi.load_staged_artifact(DATA_ROOT, mailbox_key, fmsg_id, "primary") is None:
                    cur_mask &= ~fmi.STAGE_PRIMARY_ARCHIVE
                if (cur_mask & fmi.STAGE_IMAGE_QUEUE) and fmi.load_staged_artifact(DATA_ROOT, mailbox_key, fmsg_id, "image_job") is None:
                    cur_mask &= ~fmi.STAGE_IMAGE_QUEUE
                if (cur_mask & fmi.STAGE_DIGEST_SNAPSHOT) and fmi.load_staged_artifact(DATA_ROOT, mailbox_key, fmsg_id, "snapshot_entry") is None:
                    cur_mask &= ~fmi.STAGE_DIGEST_SNAPSHOT
                _run_3stage_stage_only(staged_mail, stype, mailbox_key, fmsg_id, cur_mask, staged_path)
            elif status == "retryable_error":
                try:
                    detail = proxy.get_message(mailbox_key, fmsg_id)
                    mail = fmi.parse_feishu_message(
                        detail,
                        mailbox_key=mailbox_key,
                        feishu_message_id=fmsg_id,
                    )
                except fmi.RetryableMessageError as exc:
                    if exc.reason_code == "empty_body":
                        ledger.upsert_message(
                            mailbox_key=mailbox_key,
                            feishu_message_id=fmsg_id,
                            source_type="ignored",
                            dedupe_key=str(rec.get("dedupe_key") or ""),
                            rfc_message_id=str(rec.get("rfc_message_id") or ""),
                            internal_date_ms=int(fmi._parse_internal_date_ms(detail.get("internal_date")) or rec.get("internal_date_ms") or 0),
                            body_sha256=str(rec.get("body_sha256") or ""),
                            stage_mask=fmi.STAGE_ALL,
                            staged_payload_path=None,
                            status="committed",
                            batch_id=batch_id,
                            committed_at=fmi.utc_now_iso(),
                        )
                        continue
                    coverage["failed_reads"] += 1
                    continue
                stype = fmi.classify_feishu_mail(mail, mailbox_key=mailbox_key, domains=domains, is_funda_fn=is_funda)
                if stype is None:
                    ledger.mark_committed(mailbox_key, fmsg_id, stage_mask=fmi.STAGE_ALL)
                    continue
                hit_r = fmi.lookup_ingested_dedupe(
                    vec_conn,
                    rfc_message_id=mail["rfc_message_id"],
                    body_sha256=mail["body_sha256"],
                )
                if hit_r is not None and fmi.is_dedupe_batch_published(
                    vec_conn,
                    hit_r.get("batch_id"),
                    source_channel=str(hit_r.get("source_channel") or ""),
                ):
                    ledger.mark_committed(mailbox_key, fmsg_id, stage_mask=fmi.STAGE_ALL)
                    continue
                staged_path = fmi.write_staged_payload(
                    DATA_ROOT,
                    mailbox_key,
                    fmsg_id,
                    mail,
                )
                ledger.upsert_message(
                    mailbox_key=mailbox_key,
                    feishu_message_id=fmsg_id,
                    source_type=stype,
                    dedupe_key=mail["dedupe_key"],
                    rfc_message_id=mail["rfc_message_id"],
                    internal_date_ms=mail["internal_date_ms"],
                    body_sha256=mail["body_sha256"],
                    stage_mask=0,
                    staged_payload_path=staged_path,
                    status="in_progress",
                    batch_id=batch_id,
                )
                _run_3stage_stage_only(mail, stype, mailbox_key, fmsg_id, 0, staged_path)

        initial_wm = fmi.compute_initial_production_watermark_ms(DATA_ROOT, vec_conn, mailbox_key)
        mb_cov = {"pages": 0, "listed": 0, "more_unfetched": False}

        def _handle_one_prod_id(fmsg_id, _mb=mailbox_key):
            already = staged_id_map.get((_mb, fmsg_id))
            if already is not None:
                return int(already.get("internal_date_ms") or 0) or None
            existing_rec = ledger.get_message(_mb, fmsg_id)
            if existing_rec is not None and existing_rec.get("status") == "committed":
                return int(existing_rec.get("internal_date_ms") or 0) or None
            try:
                detail = proxy.get_message(_mb, fmsg_id)
                mail = fmi.parse_feishu_message(
                    detail,
                    mailbox_key=_mb,
                    feishu_message_id=fmsg_id,
                )
            except fmi.RetryableMessageError as exc:
                if exc.reason_code == "empty_body":
                    empty_ms = int(fmi._parse_internal_date_ms(detail.get("internal_date")) or 0)
                    ledger.upsert_message(
                        mailbox_key=_mb,
                        feishu_message_id=fmsg_id,
                        source_type="ignored",
                        dedupe_key="",
                        rfc_message_id="",
                        internal_date_ms=empty_ms,
                        stage_mask=fmi.STAGE_ALL,
                        staged_payload_path=None,
                        status="committed",
                        batch_id=batch_id,
                        committed_at=fmi.utc_now_iso(),
                    )
                    return empty_ms or None
                coverage["failed_reads"] += 1
                ledger.upsert_message(
                    mailbox_key=_mb,
                    feishu_message_id=fmsg_id,
                    source_type="",
                    dedupe_key="",
                    rfc_message_id="",
                    internal_date_ms=0,
                    stage_mask=0,
                    staged_payload_path=None,
                    status="retryable_error",
                    batch_id=batch_id,
                )
                return None

            internal_ms = int(mail["internal_date_ms"])
            stype = fmi.classify_feishu_mail(mail, mailbox_key=_mb, domains=domains, is_funda_fn=is_funda)
            if stype is None:
                ledger.upsert_message(
                    mailbox_key=_mb,
                    feishu_message_id=fmsg_id,
                    source_type="ignored",
                    dedupe_key=mail["dedupe_key"],
                    rfc_message_id=mail["rfc_message_id"],
                    internal_date_ms=internal_ms,
                    body_sha256=mail["body_sha256"],
                    stage_mask=fmi.STAGE_ALL,
                    status="committed",
                    batch_id=batch_id,
                    committed_at=fmi.utc_now_iso(),
                )
                return internal_ms

            hit_p = fmi.lookup_ingested_dedupe(
                vec_conn,
                rfc_message_id=mail["rfc_message_id"],
                body_sha256=mail["body_sha256"],
            )
            if hit_p is not None and fmi.is_dedupe_batch_published(
                vec_conn,
                hit_p.get("batch_id"),
                source_channel=str(hit_p.get("source_channel") or ""),
            ):
                ledger.upsert_message(
                    mailbox_key=_mb,
                    feishu_message_id=fmsg_id,
                    source_type=stype,
                    dedupe_key=mail["dedupe_key"],
                    rfc_message_id=mail["rfc_message_id"],
                    internal_date_ms=internal_ms,
                    body_sha256=mail["body_sha256"],
                    stage_mask=fmi.STAGE_ALL,
                    status="committed",
                    batch_id=batch_id,
                    committed_at=fmi.utc_now_iso(),
                )
                return internal_ms

            staged_path = fmi.write_staged_payload(
                DATA_ROOT,
                _mb,
                fmsg_id,
                mail,
            )
            ledger.upsert_message(
                mailbox_key=_mb,
                feishu_message_id=fmsg_id,
                source_type=stype,
                dedupe_key=mail["dedupe_key"],
                rfc_message_id=mail["rfc_message_id"],
                internal_date_ms=internal_ms,
                body_sha256=mail["body_sha256"],
                stage_mask=0,
                staged_payload_path=staged_path,
                status="in_progress",
                batch_id=batch_id,
            )
            _run_3stage_stage_only(mail, stype, _mb, fmsg_id, 0, staged_path)
            return internal_ms

        for folder_id in _feishu_folders_for_mailbox(config, mailbox_key):
            scan_res = fmi.scan_mailbox_folder(
                proxy=proxy,
                ledger=ledger,
                mailbox_key=mailbox_key,
                folder_id=folder_id,
                initial_watermark_ms=initial_wm,
                max_top_pages=max_top_pages,
                max_backfill_pages=max_bf_pages,
                on_message_id=_handle_one_prod_id,
            )
            mb_cov["pages"] += scan_res["pages"]
            mb_cov["listed"] += scan_res["listed"]
            mb_cov["more_unfetched"] = mb_cov["more_unfetched"] or bool(scan_res["more_unfetched"])

        coverage["mailboxes"][mailbox_key] = mb_cov
        coverage["pages"] += mb_cov["pages"]
        coverage["listed"] += mb_cov["listed"]
        coverage["more_unfetched"] = coverage["more_unfetched"] or mb_cov["more_unfetched"]

    prod_res = {
        "emails": staged_emails,
        "staged_items": staged_items,
        "mailboxes": list(mailboxes),
        "prior_emails": list(prior_emails),
        "prior_chunks": int(prior_chunks),
        "funda_received": funda_received,
        "chunks_added": 0,
        "coverage": coverage,
        "merged_summaries": running_summaries,
        "total_chunks": running_chunks,
        "committed": False,
    }
    if commit_batch:
        _commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config=config,
            date_str=date_str,
            period=period,
            out_file=out_file,
            vec_conn=vec_conn,
            write_snapshot=write_snapshot,
            finalize_staging=finalize_staging,
            write_batch_commit_record=write_batch_commit_record,
            inject_fault_fn=inject_fault_fn,
        )
    return prod_res


def cmd_digest(args, config, *, inject_fault_fn=None):
    """Fetch new emails from Feishu dual mailboxes (``feishu_mail``) and output structured digest data."""
    period = args.period.upper()
    if period not in ("AM", "PM"):
        fail("Period must be AM or PM")

    if not getattr(args, "mail_proxy_stdin", False):
        fail("Missing --mail-proxy-stdin", "Market digest reads exclusively from Feishu dual mailboxes.")

    proxy_desc = _read_mail_proxy_descriptor_stdin(True)
    fmi = feishu_ingest_helpers()
    proxy = fmi.FeishuMailProxyClient(proxy_desc)
    production_source = proxy.production_source
    ingest_backend = proxy.ingest_backend

    if production_source != "feishu_mail":
        fail(f"Unsupported mail ingest backend: {ingest_backend or production_source or 'unknown'}")

    hkt = timezone(timedelta(hours=8))
    now = datetime.now(hkt)
    date_str = now.strftime("%Y-%m-%d")

    log(f"Running digest for {date_str} {period} (backend={ingest_backend})")

    DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = DIGEST_OUTPUT_DIR / f"digest_{date_str}_{period}.json"

    vec_conn = init_feishu_db()
    try:
        prior_emails, prior_chunks, _prior_skip = _load_committed_prior_snapshot(
            out_file,
            vec_conn,
            expected_date=date_str,
            expected_period=period,
        )
        if prior_emails:
            log(f"Found existing committed {out_file.name} with {len(prior_emails)} email(s); will merge")

        prod_res = _run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user", "public"],
            config=config,
            date_str=date_str,
            period=period,
            out_file=out_file,
            prior_emails=prior_emails,
            prior_chunks=prior_chunks,
            vec_conn=vec_conn,
            commit_batch=False,
            inject_fault_fn=inject_fault_fn,
        )
        # Atomic batch-level auth check + SQLite commit + stage publish + durable batch commit record
        _commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config=config,
            date_str=date_str,
            period=period,
            out_file=out_file,
            vec_conn=vec_conn,
            write_snapshot=True,
            finalize_staging=True,
            write_batch_commit_record=True,
            inject_fault_fn=inject_fault_fn,
        )
        funda_ingestion = run_funda_index_pending(config, received_count=prod_res["funda_received"])
        images = process_image_queue(proxy_ctx=proxy_desc)

        if not prod_res["emails"]:
            if prior_emails:
                output({
                    "ok": True,
                    "status": "reused_existing",
                    "date": date_str,
                    "period": period,
                    "count": len(prior_emails),
                    "priority_count": sum(1 for e in prior_emails if e.get("is_priority")),
                    "raw_chunks_indexed": prior_chunks,
                    "image_ingestion": images,
                    "funda_ingestion": funda_ingestion,
                    "mail_fetch": prod_res["coverage"],
                    "output_file": str(out_file),
                    "senders": [e.get("from", "") for e in prior_emails],
                })
                return
            output({
                "ok": True,
                "status": "no_new_emails",
                "date": date_str,
                "period": period,
                "count": 0,
                "image_ingestion": images,
                "funda_ingestion": funda_ingestion,
                "mail_fetch": prod_res["coverage"],
            })
            return

        merged_emails, _result_data = _merge_digest_snapshot(
            out_file,
            prod_res["merged_summaries"],
            [],
            date_str=date_str,
            period=period,
            total_chunks=prod_res["total_chunks"],
            funda_ingestion=funda_ingestion,
            mail_fetch=prod_res["coverage"],
            image_ingestion=images,
            mail_commit=prod_res.get("mail_commit") or _build_mail_commit_record(proxy, date_str=date_str, period=period),
        )
        output({
            "ok": True,
            "status": "emails_fetched",
            "date": date_str,
            "period": period,
            "count": len(merged_emails),
            "new_count": len(prod_res["emails"]),
            "carried_over_count": len(merged_emails) - len(prod_res["emails"]),
            "priority_count": sum(1 for e in merged_emails if e.get("is_priority")),
            "raw_chunks_indexed": prod_res["total_chunks"],
            "image_ingestion": images,
            "funda_ingestion": funda_ingestion,
            "mail_fetch": prod_res["coverage"],
            "output_file": str(out_file),
            "senders": [e.get("from", "") for e in merged_emails],
        })
    except CorruptFormalSnapshotError as exc:
        _exit_corrupt_formal_snapshot(exc)
    except fmi.EpochRevokedError:
        print(
            "ALARM: Feishu mail authorization invalid, disconnected, or switched; stopping digest fetch.",
            file=sys.stderr,
        )
        output({
            "ok": False,
            "code": "integration_epoch_revoked",
            "error": "Feishu mail authorization epoch was revoked during ingestion.",
        })
        sys.exit(1)
    finally:
        vec_conn.close()


def cmd_catchup_feishu(args, config):
    """Catch up Feishu-only messages from saved ``feishu_ledger.sqlite`` watermarks after rollback (§7.4).

    Merges prior formal JSON only when its batch commit record exists in ``email_batch_commits``.
    """
    period = args.period.upper()
    if period not in ("AM", "PM"):
        fail("Period must be AM or PM")
    proxy_desc = _read_mail_proxy_descriptor_stdin(getattr(args, "mail_proxy_stdin", False))
    if proxy_desc is None:
        fail("catchup-feishu requires --mail-proxy-stdin")
    fmi = feishu_ingest_helpers()
    proxy = fmi.FeishuMailProxyClient(proxy_desc)
    mailboxes = []
    if proxy.has_user_mailbox:
        mailboxes.append("user")
    if proxy.has_public_mailbox:
        mailboxes.append("public")
    if not mailboxes:
        fail("No Feishu mailboxes enabled in proxy descriptor")
    hkt = timezone(timedelta(hours=8))
    date_str = datetime.now(hkt).strftime("%Y-%m-%d")
    DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = DIGEST_OUTPUT_DIR / f"digest_{date_str}_{period}.json"
    vec_conn = init_feishu_db()
    try:
        prior_emails, prior_chunks, prior_skip_reason = _load_committed_prior_snapshot(out_file, vec_conn)
        res = _run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=mailboxes,
            config=config,
            date_str=date_str,
            period=period,
            out_file=out_file,
            prior_emails=prior_emails,
            prior_chunks=prior_chunks,
            vec_conn=vec_conn,
        )
        funda_ingestion = run_funda_index_pending(config, received_count=res["funda_received"])
        images = process_image_queue(proxy_ctx=proxy_desc)
        out_payload = {
            "ok": True,
            "status": "catchup_complete",
            "date": date_str,
            "period": period,
            "caught_up_count": len(res["emails"]),
            "raw_chunks_indexed": res["chunks_added"],
            "funda_ingestion": funda_ingestion,
            "image_ingestion": images,
            "mail_fetch": res["coverage"],
        }
        if prior_skip_reason:
            out_payload["skipped_prior_reason"] = prior_skip_reason
        output(out_payload)
    except CorruptFormalSnapshotError as exc:
        _exit_corrupt_formal_snapshot(exc)
    except fmi.EpochRevokedError:
        print(
            "ALARM: Feishu mail authorization invalid, disconnected, or switched; stopping catchup fetch.",
            file=sys.stderr,
        )
        output({
            "ok": False,
            "code": "integration_epoch_revoked",
            "error": "Feishu mail authorization epoch was revoked during catchup.",
        })
        sys.exit(1)
    finally:
        vec_conn.close()


def cmd_search(args, config):
    """Deprecated command spelling; execute the canonical document search."""
    if not args.query:
        fail("--query is required")
    limit = args.top_k if args.top_k is not None else 10
    if not 1 <= limit <= 100:
        fail("top-k 须在 1–100", "使用新版 data_gateway.py fetch all --limit N。")
    try:
        for value in (args.date_from, args.date_to):
            if value and datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
                raise ValueError("日期须为 YYYY-MM-DD")
        if args.date_from and args.date_to and args.date_from > args.date_to:
            raise ValueError("起止日期倒置")
        if str(CODE_ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(CODE_ROOT / "scripts"))
        from research_library import Library
        result = Library(code_root=CODE_ROOT, data_root=DATA_ROOT).run("all", "search", query=args.query,
            start=args.date_from, end=args.date_to, limit=limit,
            params={"sources": ["sales-notes", "tmtb"], "layer": "all", "media": "text"})
    except (ValueError, OSError) as exc:
        fail(str(exc), "改用新版只读入口；检查来源库与日期参数，不要为检索运行 digest。")
    result["migration"] = {"deprecated_command": "market-digest search", "engine": "research_library",
        "result_format": "document_v1", "replacement": "data_gateway.py fetch all",
        "note": "旧名称只转发新版；结果用 document_id/snippet，正文通过 read 读取。"}
    output(result)
    if not result.get("ok"):
        raise SystemExit(1)


def cmd_index(args, config):
    """Index a digest text into the vector DB."""
    # Can be called with --file (path to .md) or --text (raw text) + --date + --period
    if args.file:
        fpath = Path(args.file)
        if not fpath.exists():
            fail(f"File not found: {fpath}")
        text = fpath.read_text(encoding="utf-8")
        # Infer date from filename (YYYY-MM-DD.md)
        date_match = re.search(r"(\d{4}-\d{2}-\d{2})", fpath.name)
        date_str = date_match.group(1) if date_match else args.date or "unknown"
        period = args.period or "FULL"
    elif args.text:
        text = args.text
        date_str = args.date or datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        period = args.period or "FULL"
    else:
        fail("Provide --file or --text to index")

    log(f"Indexing {len(text)} chars for {date_str} {period}")

    # Chunk
    chunks = chunk_digest(text, date_str, period, config)
    if not chunks:
        output({"ok": True, "status": "no_chunks", "message": "No indexable sections found"})
        return

    # Embed
    texts_to_embed = [c["content"] for c in chunks]
    embeddings = embed_texts(texts_to_embed, config)

    # Store
    conn = init_db()
    store_chunks(conn, chunks, embeddings)
    conn.close()

    output({
        "ok": True,
        "status": "indexed",
        "date": date_str,
        "period": period,
        "chunks_indexed": len(chunks),
        "sections": [c["section_label"] for c in chunks]
    })


NOTE_TEXT_EXTENSIONS = {".md", ".txt", ".markdown"}
NOTE_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
NOTE_EXTRACT_EXTENSIONS = {".pdf", ".docx"} | NOTE_IMAGE_EXTENSIONS


def notes_store():
    if str(CODE_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(CODE_ROOT / "scripts"))
    import sales_notes_store
    return sales_notes_store


def chunk_note(body, prefix, max_chunk_chars=1500):
    """Paragraph-packed chunks like chunk_email; overlong paragraphs (PDF text) are cut."""
    pieces = []
    for para in re.split(r"[\r\n]{2,}", body):
        para = para.strip()
        while len(para) > max_chunk_chars:
            cut = para.rfind("\n", 0, max_chunk_chars)
            if cut < max_chunk_chars // 2:
                cut = max_chunk_chars
            pieces.append(para[:cut].strip())
            para = para[cut:].strip()
        if para:
            pieces.append(para)
    chunks, current = [], ""
    for para in pieces:
        if current and len(current) + len(para) + 2 > max_chunk_chars:
            chunks.append(prefix + current)
            current = para
        else:
            current = current + "\n\n" + para if current else para
    if current:
        chunks.append(prefix + current)
    return chunks


def extract_note_file(path, ocr=False):
    """PDF/DOCX/image text via company-wiki's extractor (its venv has pymupdf/python-docx)."""
    cmd = ["bash", str(CODE_ROOT / "skills/company-wiki/run.sh"), "--json", "extract", "--file", str(path)]
    if ocr:
        cmd.append("--ocr")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        data = json.loads(p.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        fail(f"正文提取失败: {type(e).__name__}",
             "先用 MarkItDown 或读图把正文转成 .md，再用 --content @文件 --file 原件 重试")
    if not data.get("ok"):
        fail(f"正文提取失败: {data.get('error')}", data.get("hint"))
    return data


def cmd_add_note(args, config):
    """Add a forwarded sell-side note/report to the sales-notes library (email_chunks)."""
    store = notes_store()
    for name in ("date", "doc_date"):
        value = getattr(args, name)
        if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            fail(f"--{name.replace('_', '-')} 需要 YYYY-MM-DD", f"收到: {value}")
    received = args.date or datetime.now().strftime("%Y-%m-%d")
    src = Path(args.file).expanduser().resolve() if args.file else None
    if src and not src.is_file():
        fail(f"文件不存在: {src}")
    if not args.content and not src:
        fail("需要 --content 或 --file", "例: --file 报告.pdf，或 --content @temp/note.md")

    image_only = False
    if args.content:
        if args.content.startswith("@"):
            cpath = Path(args.content[1:]).expanduser()
            if not cpath.is_file():
                fail(f"正文文件不存在: {cpath}")
            body = cpath.read_text(encoding="utf-8")
        else:
            body = args.content
    elif src.suffix.lower() in NOTE_TEXT_EXTENSIONS:
        body = src.read_text(encoding="utf-8")
    elif src.suffix.lower() in NOTE_EXTRACT_EXTENSIONS:
        body = extract_note_file(src, args.ocr).get("text", "")
    else:
        fail(f"不支持的文件格式: {src.suffix}", "支持 .pdf .docx .md .txt 和常见图片")
    if not body.strip():
        if src and src.suffix.lower() in NOTE_EXTRACT_EXTENSIONS:
            image_only = True
            body = (f"图片资料：{args.institution} / {args.title} / {src.name}。\n"
                    "原图单独建立图片向量；此处未预先识别图中文字。请读图后引用内容。")
        else:
            fail("正文为空")

    doc_key = store.content_key(src.read_bytes() if image_only else body)
    sender = args.institution + (f" · {args.analyst}" if args.analyst else "")
    tickers = [t.strip() for t in (args.tickers or "").split(",") if t.strip()]
    tag = " | ".join(x for x in (args.kind, args.doc_date and f"报告日期 {args.doc_date}",
                                 tickers and "标的 " + ", ".join(tickers)) if x)
    prefix = f"From: {sender}\nSubject: {args.title}\n" + (f"【{tag}】\n" if tag else "") + "\n"
    chunks = chunk_note(body, prefix)

    stem = f"{received}-{store.slug(args.institution, 20)}-{store.slug(args.title, 40)}-{doc_key[-8:]}"
    note_rel = Path("state/sales-notes/notes") / received[:4] / received[5:7] / f"{stem}.md"
    # 纯文本原件就是正文本身，不另存副本
    orig_rel = (Path("state/sales-notes/originals") / received[:4] / received[5:7] / f"{stem}{src.suffix.lower()}"
                if src and src.suffix.lower() not in NOTE_TEXT_EXTENSIONS else None)
    plan = {"doc_key": doc_key, "sender": sender, "subject": args.title, "date": received,
            "doc_date": args.doc_date, "kind": args.kind, "tickers": tickers, "chunks": len(chunks),
            "chars": len(body), "image_only": image_only, "path": str(note_rel),
            "original": str(orig_rel) if orig_rel else None}

    conn = init_db()
    found = conn.execute("SELECT MIN(id) FROM email_chunks WHERE message_id=?", (doc_key,)).fetchone()[0]
    if found is not None:
        conn.close()
        output({"ok": True, "status": "duplicate", "document_id": f"mail:{found}", **plan,
                "hint": "同一正文已在 sales notes 里，没有重复写入"})
        return
    if args.dry_run:
        conn.close()
        output({"ok": True, "status": "dry_run", **plan, "preview": chunks[0][:600] if chunks else ""})
        return

    # 正文和原件先落盘：后面 embedding 失败时重跑同一条命令即可补索引
    meta = {"doc_key": doc_key, "institution": args.institution, "analyst": args.analyst,
            "kind": args.kind, "title": args.title, "doc_date": args.doc_date, "received_date": received,
            "tickers": tickers, "source_url": args.source_url,
            "original": str(orig_rel) if orig_rel else None}
    front = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in meta.items()
                              if v not in (None, [], "")) + "---\n"
    head = (f"# {args.title}\n\n**机构**: {sender}\n**类型**: {args.kind}\n"
            f"**报告/会议日期**: {args.doc_date or '未注明'}\n**收到日期**: {received}\n"
            + (f"**标的**: {', '.join(tickers)}\n" if tickers else "")
            + (f"**原文链接**: {args.source_url}\n" if args.source_url else "") + "\n---\n\n")
    note_path = WORKSPACE / note_rel
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(front + head + body.strip() + "\n", encoding="utf-8")
    if orig_rel:
        import shutil
        (WORKSPACE / orig_rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, WORKSPACE / orig_rel)

    try:
        embeddings = embed_texts([c for c in chunks], config)
    except Exception as e:
        conn.close()
        fail(f"embedding 失败: {type(e).__name__}: {str(e)[:200]}",
             f"正文已存 {note_rel}；重跑同一条命令即可补索引，不会重复写入")
    rows = [{"date": received, "email_id": doc_key, "message_id": doc_key, "sender": sender,
             "subject": args.title, "chunk_index": i, "content": c} for i, c in enumerate(chunks)]
    store_email_chunks(conn, rows, embeddings)
    first = conn.execute("SELECT MIN(id) FROM email_chunks WHERE message_id=?", (doc_key,)).fetchone()[0]
    conn.close()
    document_id = f"mail:{first}"

    image_result = {"ok": True, "status": "skipped", "reason": "no_original_file"}
    if orig_rel and src.suffix.lower() in ({".pdf"} | NOTE_IMAGE_EXTENSIONS):
        helper = image_helpers()
        job = helper.enqueue("sales-notes", doc_key, "file", {"path": str(WORKSPACE / orig_rel)}, {
            "title": args.title, "date": received, "parent_document_id": document_id,
            "original_source": sender, "date_basis": "手动入库收到日期"}, root=DATA_ROOT)
        drained = helper.drain("sales-notes")
        # drain 按队列顺序处理整个 sales-notes 积压，这条可能还没轮到；没轮到的下次 digest 会接着处理
        mine = next((j for j in drained.get("jobs", []) if j.get("doc_key") == doc_key), None)
        image_result = {"ok": drained.get("ok", False), "job": job.get("job"),
                        "status": (mine or {}).get("status", "queued"),
                        "queue_status": drained.get("status"), "pending_jobs": drained.get("pending_jobs")}

    store.append_manifest(WORKSPACE, {**meta, "document_id": document_id, "date": received,
                                      "sender": sender, "path": str(note_rel), "chunks": len(chunks),
                                      "embedding_model": config["embedding"]["model"], "origin": "manual",
                                      "ingested_at": store.now_iso()})
    output({"ok": True, "status": "added", "document_id": document_id, **plan,
            "embedding_model": config["embedding"]["model"], "image_ingestion": image_result,
            "read": f"dalton_sales_notes.read(document=\"{document_id}\")"})


def cmd_backfill(args, config):
    """Import historical emails from MBOX file into the vector DB."""
    mbox_path = Path(args.file)
    if not mbox_path.exists():
        fail(f"MBOX file not found: {mbox_path}")

    date_from = args.date_from
    date_to = args.date_to
    index_all = args.index_all
    domains = None
    if not index_all:
        domains = [d.lower() for d in config["email_sources"]["domains"]]
        if args.domains:
            domains = [d.strip().lower() for d in args.domains.split(",")]
    dry_run = args.dry_run
    batch_size = args.batch_size or 20

    log(f"Opening MBOX: {mbox_path}")
    log(f"Domain filter: {'ALL (no filter)' if index_all else domains}")
    log(f"Date range: {date_from} to {date_to}")

    # Get already-indexed message IDs for dedup
    conn = init_db()
    existing_msg_ids = set()
    rows = conn.execute("SELECT DISTINCT message_id FROM email_chunks WHERE message_id IS NOT NULL").fetchall()
    for row in rows:
        existing_msg_ids.add(row[0])
    log(f"Already indexed: {len(existing_msg_ids)} unique message IDs")

    # True streaming parse — read MBOX line by line, never load full file
    skipped_domain = 0
    skipped_date = 0
    skipped_dup = 0
    skipped_empty = 0
    total_messages = 0
    qualifying_count = 0
    total_chunks_stored = 0

    chunk_buffer = []
    dry_run_samples = []

    def process_raw_message(raw_bytes, msg_index):
        """Parse a single raw email message from bytes."""
        import email as email_mod
        try:
            return email_mod.message_from_bytes(raw_bytes)
        except Exception:
            return None

    def iter_mbox_messages(path):
        """Yield raw message bytes one at a time from an MBOX file, without loading all into memory."""
        current_lines = []
        with open(path, "rb") as f:
            for line in f:
                if line.startswith(b"From ") and current_lines:
                    yield b"".join(current_lines)
                    current_lines = []
                current_lines.append(line)
        if current_lines:
            yield b"".join(current_lines)

    for i, raw_bytes in enumerate(iter_mbox_messages(str(mbox_path))):
        msg = process_raw_message(raw_bytes, i)
        if msg is None:
            continue
        total_messages += 1
        # Free raw bytes immediately
        del raw_bytes

        # Extract sender
        from_header = msg.get("From", "")
        from_lower = from_header.lower()

        # Domain filter (skip if --all)
        if domains:
            matches_domain = any(d in from_lower for d in domains)
            if not matches_domain:
                skipped_domain += 1
                continue

        # Message-ID dedup
        msg_id = msg.get("Message-ID", "").strip()
        if msg_id and msg_id in existing_msg_ids:
            skipped_dup += 1
            continue

        # Date filter
        date_header = msg.get("Date", "")
        parsed_date = None
        if date_header:
            try:
                dt = email.utils.parsedate_to_datetime(date_header)
                parsed_date = dt.strftime("%Y-%m-%d")
            except Exception:
                pass

        if parsed_date:
            if date_from and parsed_date < date_from:
                skipped_date += 1
                continue
            if date_to and parsed_date > date_to:
                skipped_date += 1
                continue

        # Skip emails with no sender AND no date (junk/corrupt entries)
        if not from_header.strip() and not parsed_date:
            skipped_empty += 1
            continue

        # Extract body
        body = extract_mbox_body(msg)
        if not body or len(body.strip()) < 50:
            skipped_empty += 1
            continue

        subject = msg.get("Subject", "")

        # Skip monster emails (>50K chars = ~33 chunks) to avoid index pollution
        MAX_BODY_CHARS = 50000
        if len(body) > MAX_BODY_CHARS:
            log(f"Truncating oversized email ({len(body)} chars -> {MAX_BODY_CHARS}): {str(subject)[:60]}")
            body = body[:MAX_BODY_CHARS]
        # Decode encoded subject if needed
        try:
            from email.header import decode_header as _decode_header
            decoded_parts = _decode_header(subject)
            subject = "".join(
                part.decode(enc or "utf-8") if isinstance(part, bytes) else part
                for part, enc in decoded_parts
            )
        except Exception:
            pass

        qualifying_count += 1
        email_data = {
            "from": from_header,
            "subject": subject,
            "date": date_header,
            "date_parsed": parsed_date or "unknown",
            "body": body,
            "message_id": msg_id,
            "id": msg_id or f"mbox-{i}"
        }

        if dry_run:
            if len(dry_run_samples) < 50:
                dry_run_samples.append({
                    "from": from_header,
                    "subject": subject[:100],
                    "date": parsed_date or "unknown",
                    "body_length": len(body),
                    "message_id": msg_id[:60] if msg_id else None
                })
            continue

        # Chunk this email
        date_str = email_data["date_parsed"]
        chunks = chunk_email(email_data, date_str)
        for c in chunks:
            c["message_id"] = email_data.get("message_id", "")
        chunk_buffer.extend(chunks)

        # Flush buffer when it reaches batch_size
        while len(chunk_buffer) >= batch_size:
            batch = chunk_buffer[:batch_size]
            chunk_buffer = chunk_buffer[batch_size:]
            texts = [c["content"] for c in batch]

            try:
                embeddings = embed_texts(texts, config)
                store_email_chunks(conn, batch, embeddings)
                total_chunks_stored += len(batch)
                print(f"\r[backfill] {total_chunks_stored} chunks | {qualifying_count} emails | scanning msg #{total_messages}", end="", file=sys.stderr)
            except Exception as e:
                log(f"Batch embedding failed: {e}")
                time.sleep(3)
                try:
                    embeddings = embed_texts(texts, config)
                    store_email_chunks(conn, batch, embeddings)
                    total_chunks_stored += len(batch)
                except Exception as e2:
                    log(f"Retry failed: {e2}. Skipping {len(batch)} chunks.")

        # Release memory — clear body after chunking
        email_data["body"] = ""
        del email_data
        if total_messages % 100 == 0:
            gc.collect()

    if dry_run:
        output({
            "ok": True,
            "status": "dry_run",
            "total_in_mbox": total_messages,
            "qualifying": qualifying_count,
            "skipped": {
                "domain": skipped_domain,
                "date": skipped_date,
                "duplicate": skipped_dup,
                "empty": skipped_empty
            },
            "sample": dry_run_samples
        })
        return

    # Flush remaining chunks
    if chunk_buffer:
        texts = [c["content"] for c in chunk_buffer]
        try:
            embeddings = embed_texts(texts, config)
            store_email_chunks(conn, chunk_buffer, embeddings)
            total_chunks_stored += len(chunk_buffer)
        except Exception as e:
            log(f"Final batch failed: {e}")

    print("", file=sys.stderr)
    conn.close()

    log(f"Done. {qualifying_count} emails → {total_chunks_stored} chunks")

    output({
        "ok": True,
        "status": "backfill_complete",
        "total_in_mbox": total_messages,
        "qualifying_emails": qualifying_count,
        "chunks_indexed": total_chunks_stored,
        "skipped": {
            "domain": skipped_domain,
            "date": skipped_date,
            "duplicate": skipped_dup,
            "empty": skipped_empty
        }
    })


def extract_mbox_body(msg):
    """Extract plaintext body from a mailbox.Message. Falls back to HTML → text."""
    plain = _extract_mbox_by_type(msg, "text/plain")
    if plain:
        return plain
    html = _extract_mbox_by_type(msg, "text/html")
    if html:
        return _html_to_text(html)
    return ""


def _extract_mbox_by_type(msg, target_type):
    """Extract first part matching target content type from a mailbox.Message."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == target_type:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        return payload.decode(charset, errors="replace")
                    except (LookupError, UnicodeDecodeError):
                        return payload.decode("utf-8", errors="replace")
    else:
        if msg.get_content_type() == target_type:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                try:
                    return payload.decode(charset, errors="replace")
                except (LookupError, UnicodeDecodeError):
                    return payload.decode("utf-8", errors="replace")
    return ""


_SELF_TEST_BACKEND_SPEC = {
    "feishu_mail": ("user", "public"),
}


def _stable_self_test_error_code(exc, *, default):
    """Map an exception to a stable, non-sensitive diagnostic error code (never raw SDK text)."""
    name = type(exc).__name__.lower()
    if "epochrevoked" in name:
        return "integration_epoch_revoked"
    if "timeout" in name:
        return "timeout"
    if "filenotfound" in name:
        return "binary_not_found"
    if "permission" in name:
        return "permission_denied"
    if "connection" in name or "socket" in name:
        return "connection_error"
    return default


def _validate_self_test_config(cfg):
    if not isinstance(cfg, dict):
        return None, "config_invalid_schema"
    es = cfg.get("email_sources")
    emb = cfg.get("embedding")
    sections = cfg.get("sections", [])
    if (
        not isinstance(es, dict)
        or not isinstance(es.get("domains"), list)
        or not isinstance(es.get("priority_senders"), list)
        or not isinstance(emb, dict)
        or not isinstance(emb.get("model"), str)
        or not emb.get("model", "").strip()
        or not isinstance(sections, list)
    ):
        return None, "config_invalid_schema"
    return cfg, None


def _load_config_safe():
    """Load config.json without calling ``fail()`` or raising uncaught JSON/IO/UTF-8 errors."""
    if not CONFIG_PATH.exists():
        return None, "config_not_found"
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except UnicodeDecodeError:
        return None, "config_invalid_utf8"
    except json.JSONDecodeError:
        return None, "config_invalid_json"
    except OSError:
        return None, "config_unreadable"
    return _validate_self_test_config(cfg)


def cmd_self_test(args, config=None):
    """Verify all dependencies and connectivity for ``feishu_mail``.

    All failures (including empty/malformed proxy descriptor, corrupt config JSON, and
    unsupported backend) go through ONE unified JSON/text output and non-zero exit path.
    Outputs only check status and stable error codes — never key prefixes or raw SDK exception text.
    """
    results = {}
    proxy_desc, proxy_err = _read_mail_proxy_descriptor_stdin_safe(
        getattr(args, "mail_proxy_stdin", False)
    )
    if config is None:
        eff_config, cfg_err = _load_config_safe()
    else:
        eff_config, cfg_err = _validate_self_test_config(config)

    backend = (
        str(proxy_desc.get("ingest_backend") or "").strip().lower()
        if proxy_desc is not None
        else "feishu_mail"
    )

    if proxy_err is not None:
        results["mail_proxy_descriptor"] = {"ok": False, "error_code": proxy_err}
    if cfg_err is not None:
        results["config"] = {"ok": False, "error_code": cfg_err}

    spec = _SELF_TEST_BACKEND_SPEC.get(backend)
    if spec is None:
        results["backend"] = {"ok": False, "error_code": "unsupported_backend"}
    elif proxy_err is None:
        required_feishu_mailboxes = spec

        if required_feishu_mailboxes:
            fmi = feishu_ingest_helpers()
            if proxy_desc is None:
                for mb in required_feishu_mailboxes:
                    results[f"feishu_{mb}_mailbox"] = {
                        "ok": False,
                        "error_code": "missing_mail_proxy_descriptor",
                    }
            else:
                proxy = fmi.FeishuMailProxyClient(proxy_desc)
                for mb in required_feishu_mailboxes:
                    has_mb = proxy.has_user_mailbox if mb == "user" else proxy.has_public_mailbox
                    if not has_mb:
                        results[f"feishu_{mb}_mailbox"] = {
                            "ok": False,
                            "error_code": f"{mb}_mailbox_not_in_proxy",
                        }
                        continue
                    try:
                        folders = proxy.list_folders(mb)
                        results[f"feishu_{mb}_mailbox"] = {"ok": True, "folders": len(folders)}
                    except Exception as e:
                        results[f"feishu_{mb}_mailbox"] = {
                            "ok": False,
                            "error_code": _stable_self_test_error_code(
                                e, default=f"feishu_{mb}_mailbox_probe_failed"
                            ),
                        }
            try:
                fmi.FeishuLedger(fmi.prod_ledger_path(DATA_ROOT))
                results["feishu_ledger"] = {"ok": True}
            except Exception as e:
                results["feishu_ledger"] = {
                    "ok": False,
                    "error_code": _stable_self_test_error_code(e, default="feishu_ledger_unavailable"),
                }

        # 3. Check GEMINI_API_KEY (never emit key fragments)
        api_key = os.environ.get("GEMINI_API_KEY")
        if api_key:
            results["gemini_api_key"] = {"ok": True, "configured": True}
        else:
            results["gemini_api_key"] = {"ok": False, "error_code": "gemini_api_key_missing"}

        # 4. Check Gemini embedding (never emit raw SDK exception text)
        if api_key and eff_config is not None:
            try:
                client = get_genai_client()
                r = client.models.embed_content(
                    model=api_model(eff_config["embedding"]["model"]),
                    contents="test",
                    config={"task_type": "RETRIEVAL_QUERY"}
                )
                dim = len(r.embeddings[0].values)
                results["gemini_embedding"] = {"ok": True, "model": eff_config["embedding"]["model"], "dimensions": dim}
            except Exception as e:
                results["gemini_embedding"] = {
                    "ok": False,
                    "error_code": _stable_self_test_error_code(e, default="gemini_embedding_failed"),
                }
        elif not api_key:
            results["gemini_embedding"] = {"ok": False, "error_code": "gemini_api_key_missing"}
        else:
            results["gemini_embedding"] = {"ok": False, "error_code": cfg_err or "config_invalid_schema"}

        # 5. Check SQLite (vectors.db)
        try:
            conn = init_feishu_db()
            count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            has_dedupe = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingested_mail_dedupe'"
                ).fetchone()
                is not None
            )
            dedupe_count = (
                conn.execute("SELECT COUNT(*) FROM ingested_mail_dedupe").fetchone()[0]
                if has_dedupe
                else 0
            )
            results["vector_db"] = {"ok": True, "chunks": count, "dedupe_keys": dedupe_count}
            conn.close()
        except Exception as e:
            results["vector_db"] = {
                "ok": False,
                "error_code": _stable_self_test_error_code(e, default="vector_db_unavailable"),
            }

        # 6. Check config
        if eff_config is not None:
            results["config"] = {
                "ok": True,
                "domains": len(eff_config["email_sources"]["domains"]),
                "priority_senders": len(eff_config["email_sources"]["priority_senders"]),
                "sections": len(eff_config.get("sections", []))
            }

    all_ok = bool(results) and all(v.get("ok", False) for v in results.values())
    payload = {"ok": all_ok, "backend": backend, "checks": results}
    if JSON_MODE:
        output(payload)
    else:
        print(f"backend: {backend}")
        print(f"ok: {all_ok}")
        for name, check in results.items():
            if check.get("ok"):
                print(f"  [OK] {name}")
            else:
                code = str(check.get("error_code") or "check_failed")
                print(f"  [FAIL] {name}: {code}")
    if not all_ok:
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    global JSON_MODE, VERBOSE

    parser = argparse.ArgumentParser(
        prog="market-digest",
        description="Sales email digest + semantic search over market memory"
    )
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--verbose", action="store_true", help="Verbose logging")
    parser.add_argument("--version", action="version", version="market-digest 1.0.0")

    sub = parser.add_subparsers(dest="command")

    # digest
    p_digest = sub.add_parser("digest", help="Fetch & process new sales emails")
    p_digest.add_argument("--period", required=True, choices=["AM", "PM", "am", "pm"])
    p_digest.add_argument("--mail-proxy-stdin", action="store_true", help="Read Feishu UDS proxy descriptor JSON from stdin")

    # catchup-feishu
    p_catchup = sub.add_parser("catchup-feishu", help="Catch up Feishu-only emails from saved production watermarks")
    p_catchup.add_argument("--period", required=True, choices=["AM", "PM", "am", "pm"])
    p_catchup.add_argument("--mail-proxy-stdin", action="store_true", help="Read Feishu UDS proxy descriptor JSON from stdin")

    # search
    p_search = sub.add_parser("search", help="Semantic search market memory")
    p_search.add_argument("--query", "-q", required=True)
    p_search.add_argument("--top-k", type=int, default=10)
    p_search.add_argument("--date-from", help="YYYY-MM-DD")
    p_search.add_argument("--date-to", help="YYYY-MM-DD")

    # index
    p_index = sub.add_parser("index", help="Index a digest into vector DB")
    p_index.add_argument("--file", "-f", help="Path to .md file")
    p_index.add_argument("--text", "-t", help="Raw text to index")
    p_index.add_argument("--date", "-d", help="YYYY-MM-DD")
    p_index.add_argument("--period", "-p", help="AM|PM|FULL")

    # backfill
    p_backfill = sub.add_parser("backfill", help="Import historical emails from MBOX")
    p_backfill.add_argument("--file", "-f", required=True, help="Path to .mbox file")
    p_backfill.add_argument("--date-from", help="Only emails after YYYY-MM-DD")
    p_backfill.add_argument("--date-to", help="Only emails before YYYY-MM-DD")
    p_backfill.add_argument("--domains", help="Only emails from these domains (comma-separated)")
    p_backfill.add_argument("--all", action="store_true", dest="index_all", help="Index ALL emails (skip domain filter)")
    p_backfill.add_argument("--dry-run", action="store_true", help="Preview without indexing")
    p_backfill.add_argument("--batch-size", type=int, default=20, help="Embedding batch size")

    # add-note
    p_note = sub.add_parser("add-note", help="Add a forwarded sell-side note/report to sales notes")
    p_note.add_argument("--institution", required=True, help="机构，如 Morgan Stanley / 中金")
    p_note.add_argument("--title", required=True, help="标题")
    p_note.add_argument("--kind", default="研报", help="研报 / 点评 / 卖方电话会 / 销售观点 / 策略 等")
    p_note.add_argument("--analyst", help="分析师或销售姓名")
    p_note.add_argument("--doc-date", dest="doc_date", help="报告或会议日期 YYYY-MM-DD（写进正文头）")
    p_note.add_argument("--date", help="收到日期 YYYY-MM-DD，默认今天；检索的 start/end 按这个日期")
    p_note.add_argument("--tickers", help="涉及标的，逗号分隔")
    p_note.add_argument("--source-url", dest="source_url", help="原文链接")
    p_note.add_argument("--content", help="正文，或 @文件路径")
    p_note.add_argument("--file", help="原件 pdf/docx/md/txt/图片；不给 --content 时从原件提取正文")
    p_note.add_argument("--ocr", action="store_true", help="图片原件用视觉模型识别文字；默认只建图片向量")
    p_note.add_argument("--dry-run", action="store_true", help="只显示分块和写入位置")

    # self-test
    p_st = sub.add_parser("self-test", help="Verify connectivity")
    p_st.add_argument("--mail-proxy-stdin", action="store_true", help="Read Feishu UDS proxy descriptor JSON from stdin")

    args = parser.parse_args()
    JSON_MODE = args.json
    VERBOSE = args.verbose

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command == "self-test":
        cmd_self_test(args, None)
        return

    config = load_config()

    if args.command == "digest":
        cmd_digest(args, config)
    elif args.command == "catchup-feishu":
        cmd_catchup_feishu(args, config)
    elif args.command == "search":
        cmd_search(args, config)
    elif args.command == "index":
        cmd_index(args, config)
    elif args.command == "backfill":
        cmd_backfill(args, config)
    elif args.command == "add-note":
        cmd_add_note(args, config)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
