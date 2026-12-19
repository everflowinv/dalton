"""Single-source schema, bounded reader, and entry-level mutators for price catalog overrides.

Shared by:
- ``scripts/dalton/data_assets/skills/model-usage-cost/scripts/model_usage_cost_cli.py``
- ``plugins/dalton_data/data_jobs/override_validators.py`` (backend override service)

Keep this module stdlib-only so both the weekly report runner and backend can load it directly.
"""

from __future__ import annotations

import collections
from collections.abc import Mapping
import datetime as dt
import errno
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any

DEFAULT_SCHEMA_VERSION = 1
MAX_PRICE_OVERRIDE_BYTES = 256 * 1024  # 256 KiB
PRICES_REL_ASSET_PATH = "skills/model-usage-cost/references/prices.json"
OVERRIDES_REL_DIR = "config/overrides"
PRICES_OVERRIDE_REL_PATH = f"{OVERRIDES_REL_DIR}/{PRICES_REL_ASSET_PATH}"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RATE_KEYS: tuple[str, ...] = ("input", "cacheWrite", "cacheRead", "output")
_SYMLINK_ERRNOS: tuple[int, ...] = tuple(
    code
    for code in (
        getattr(errno, "ELOOP", None),
        getattr(errno, "EMLINK", None),
        getattr(errno, "ENOTDIR", None),
    )
    if code is not None
)


class CorruptOverrideFileError(ValueError):
    """Raised when an existing override file on disk cannot be parsed or validated."""

    code = "override_file_corrupt"


def resolve_prices_override_path(workspace: Path | str) -> Path:
    """Return the override file path under ``workspace`` for the price catalog."""
    return Path(workspace) / PRICES_OVERRIDE_REL_PATH


def _validate_non_neg_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid numeric value for {label}")
    try:
        num = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid numeric value for {label}") from exc
    if not math.isfinite(num) or num < 0:
        raise ValueError(f"invalid numeric value for {label}")
    return num


def _normalize_effective_from(raw: Any, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"invalid effective_from for {label}: expected YYYY-MM-DD")
    text = raw.strip()
    if not text:
        return None
    if not _DATE_RE.match(text):
        raise ValueError(f"invalid effective_from for {label}: expected YYYY-MM-DD")
    try:
        dt.date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid effective_from date for {label}: {text}") from exc
    return text


def _parse_tier(tier: Any, base_rate: Mapping[str, float | None], idx: int) -> dict[str, Any]:
    if not isinstance(tier, Mapping):
        raise ValueError(f"invalid tier entry at index {idx}")
    bound = tier.get("from")
    if bound is None:
        bound = tier.get("min_prompt_tokens")
    if bound is None and isinstance(tier.get("range"), list) and tier["range"]:
        bound = tier["range"][0]
    try:
        _validate_non_neg_number(bound, f"tier[{idx}].from")
    except ValueError as exc:
        raise ValueError(f"invalid tier threshold at index {idx}") from exc
    item: dict[str, Any] = {}
    for k in _RATE_KEYS:
        raw_val = tier.get(k)
        val = base_rate[k] if raw_val is None else _validate_non_neg_number(raw_val, f"tier[{idx}].{k}")
        item[k] = val
    item["from"] = bound
    return item


def parse_price_entry(entry: Any, idx: int = 0) -> tuple[str, str, dict[str, Any]]:
    """Strictly validate and parse a single price catalog entry."""
    if not isinstance(entry, Mapping):
        raise ValueError(f"invalid price entry at index {idx}")

    raw_provider = entry.get("provider")
    raw_model = entry.get("model")
    if not isinstance(raw_provider, str) or not raw_provider.strip():
        raise ValueError(f"missing provider at price index {idx}")
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise ValueError(f"missing model at price index {idx}")
    provider = raw_provider.strip()
    model = raw_model.strip()
    label = f"{provider}/{model}"

    effective_from = _normalize_effective_from(entry.get("effective_from"), label)

    raw_note = entry.get("note")
    if raw_note is None:
        note_str = None
    elif isinstance(raw_note, str):
        note_str = raw_note.strip() or None
    else:
        raise ValueError(f"invalid note for {label}")

    ref_spec = None
    if "reference_only" in entry and entry.get("reference_only") is not None:
        raw_ref = entry["reference_only"]
        if not isinstance(raw_ref, Mapping):
            raise ValueError(f"invalid reference_only for {label}")
        ref_rates: dict[str, float] = {}
        for k in _RATE_KEYS:
            raw_val = raw_ref.get(k)
            ref_rates[k] = 0.0 if raw_val is None else _validate_non_neg_number(raw_val, f"reference_only.{k} for {label}")
        raw_ref_model = raw_ref.get("model")
        if raw_ref_model is None:
            ref_model = None
        elif isinstance(raw_ref_model, str):
            ref_model = raw_ref_model.strip() or None
        else:
            raise ValueError(f"invalid reference_only.model for {label}")
        ref_spec = {**ref_rates, "model": ref_model}

    if "input" not in entry:
        raise ValueError(f"missing required field 'input' for {label}")

    is_public = entry["input"] is not None
    if is_public:
        rate: dict[str, float | None] = {
            "input": _validate_non_neg_number(entry["input"], f"input for {label}"),
        }
        for k in ("cacheWrite", "cacheRead", "output"):
            raw_val = entry.get(k)
            rate[k] = 0.0 if raw_val is None else _validate_non_neg_number(raw_val, f"{k} for {label}")
    else:
        rate = {"input": None}
        for k in ("cacheWrite", "cacheRead", "output"):
            raw_val = entry.get(k)
            rate[k] = None if raw_val is None else _validate_non_neg_number(raw_val, f"{k} for {label}")

    raw_tiers = entry.get("tiers")
    if raw_tiers is None:
        tiers: list[dict[str, Any]] = []
    elif isinstance(raw_tiers, list):
        tiers = [_parse_tier(t, rate, tidx) for tidx, t in enumerate(raw_tiers)]
    else:
        raise ValueError(f"invalid tiers for {label}")

    out: dict[str, Any] = {
        **rate,
        "effective_from": effective_from,
        "public_price": is_public,
        "note": note_str,
    }
    if tiers:
        out["tiers"] = sorted(tiers, key=lambda x: x["from"])
    if ref_spec is not None or not is_public:
        out["reference_only"] = ref_spec
    return provider, model, out


def _normalize_entry_for_storage(entry: Mapping[str, Any]) -> dict[str, Any]:
    provider, model, parsed = parse_price_entry(entry, 0)
    stored: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "effective_from": parsed["effective_from"],
        "input": parsed["input"],
        "cacheWrite": parsed["cacheWrite"],
        "cacheRead": parsed["cacheRead"],
        "output": parsed["output"],
    }
    if parsed.get("tiers"):
        stored["tiers"] = parsed["tiers"]
    if parsed.get("reference_only") is not None:
        stored["reference_only"] = parsed["reference_only"]
    if parsed.get("note") is not None:
        stored["note"] = parsed["note"]
    return stored


def parse_price_catalog_bytes(
    raw_bytes: bytes,
    *,
    allow_empty: bool = False,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], dict[str, Any]]:
    """Decode, bound-check, and strictly validate a price catalog JSON payload."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError("price catalog payload must be bytes")
    if len(raw_bytes) > MAX_PRICE_OVERRIDE_BYTES:
        raise ValueError(f"price catalog exceeds {MAX_PRICE_OVERRIDE_BYTES} bytes")
    try:
        cfg = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid UTF-8 JSON: {exc}") from exc

    if not isinstance(cfg, dict) or not isinstance(cfg.get("prices"), list):
        raise ValueError("prices.json must contain a top-level prices list")

    raw_schema_version = cfg.get("schema_version")
    if raw_schema_version is None:
        schema_version = DEFAULT_SCHEMA_VERSION
    elif isinstance(raw_schema_version, bool) or not isinstance(raw_schema_version, int) or raw_schema_version < 1:
        raise ValueError(f"invalid schema_version: {raw_schema_version!r}")
    else:
        schema_version = raw_schema_version

    grouped: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = collections.defaultdict(list)
    effective_notes: list[str] = []
    seen_notes: set[str] = set()
    for idx, entry in enumerate(cfg["prices"]):
        provider, model, parsed = parse_price_entry(entry, idx)
        grouped[(provider, model)].append((idx, parsed))
        if parsed.get("effective_from") and parsed.get("note"):
            label = f"{model} ({parsed['effective_from']} 起): {parsed['note']}"
            if label not in seen_notes:
                seen_notes.add(label)
                effective_notes.append(label)

    prices: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for key, items in grouped.items():
        items.sort(key=lambda pair: (pair[1].get("effective_from") or "", pair[0]))
        prices[key] = [pair[1] for pair in items]
    if not prices and not allow_empty:
        raise ValueError("no model prices in price catalog")

    meta = {
        "schema_version": schema_version,
        "generated": str(cfg.get("generated") or ""),
        "currency": str(cfg.get("currency") or "USD"),
        "unit": str(cfg.get("unit") or "per_1m_tokens"),
        "note": str(cfg.get("note") or ""),
        "effective_notes": effective_notes,
        "entry_count": len(cfg["prices"]),
    }
    return prices, meta


def _safe_read_regular_file_bounded(
    root: Path,
    rel_parts: tuple[str, ...],
    max_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Read a bounded regular file under ``root`` refusing symlinks at every step below ``root``."""
    cloexec = getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | cloexec

    try:
        root_fd = os.open(str(root), dir_flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot open workspace root: {exc}"

    fds: list[int] = [root_fd]
    try:
        parent_fd = root_fd
        for part in rel_parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags | nofollow, dir_fd=parent_fd)
            except FileNotFoundError:
                try:
                    l_st = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None, None
                if stat.S_ISLNK(l_st.st_mode):
                    return None, f"symlink rejected at {part!r}"
                return None, None
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS:
                    return None, f"symlink or non-directory rejected at {part!r}"
                return None, f"cannot open directory {part!r}: {exc}"
            fds.append(next_fd)
            parent_fd = next_fd

        leaf = rel_parts[-1]
        try:
            file_fd = os.open(leaf, os.O_RDONLY | nofollow | nonblock | cloexec, dir_fd=parent_fd)
        except FileNotFoundError:
            try:
                l_st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None, None
            if stat.S_ISLNK(l_st.st_mode):
                return None, "symlink rejected"
            return None, None
        except OSError as exc:
            if exc.errno in (*_SYMLINK_ERRNOS, errno.EISDIR):
                return None, "symlink or directory rejected"
            return None, f"cannot open file: {exc}"

        try:
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode):
                return None, "target is not a regular file"
            if st.st_size > max_bytes:
                return None, f"file exceeds maximum size ({max_bytes} bytes)"
            if nonblock and hasattr(os, "set_blocking"):
                os.set_blocking(file_fd, True)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(file_fd, min(65536, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    return None, f"file exceeds maximum size ({max_bytes} bytes)"
            return b"".join(chunks), None
        finally:
            os.close(file_fd)
    finally:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass


def load_prices_override(
    workspace: Path | str,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]] | None, dict[str, Any]]:
    """Safely load the optional price catalog override under ``workspace`` for runtime reporting.

    Never raises on corrupt, oversized, or symlinked override files; returns ``(None, info)``
    with ``override_warning`` populated so the report can fall back to the bundled catalog.
    """
    ws = Path(workspace)
    override_path = resolve_prices_override_path(ws)
    base_info: dict[str, Any] = {
        "override_applied": False,
        "override_warning": None,
        "override_path": str(override_path),
        "override_rel_path": PRICES_OVERRIDE_REL_PATH,
        "entry_count": 0,
        "effective_notes": [],
    }
    rel_parts = tuple(PRICES_OVERRIDE_REL_PATH.split("/"))
    raw_bytes, read_err = _safe_read_regular_file_bounded(ws, rel_parts, MAX_PRICE_OVERRIDE_BYTES)
    if read_err is not None:
        base_info["override_warning"] = f"{PRICES_OVERRIDE_REL_PATH}: {read_err}"
        return None, base_info
    if raw_bytes is None:
        return None, base_info
    try:
        prices, meta = parse_price_catalog_bytes(raw_bytes, allow_empty=True)
    except Exception as exc:
        base_info["override_warning"] = f"{PRICES_OVERRIDE_REL_PATH}: {exc}"
        return None, base_info
    if not prices:
        return None, base_info
    base_info.update(
        {
            "override_applied": True,
            "entry_count": meta["entry_count"],
            "effective_notes": list(meta.get("effective_notes") or []),
        }
    )
    return prices, base_info


def _entry_locator_key(provider: str, model: str, effective_from: str | None) -> tuple[str, str, str]:
    return (provider.strip(), model.strip(), (effective_from or "").strip())


def _summarize_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    provider, model, parsed = parse_price_entry(entry, 0)
    summary: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "effective_from": parsed["effective_from"],
        "public_price": parsed["public_price"],
        "input": parsed["input"],
        "output": parsed["output"],
    }
    if parsed.get("cacheWrite") is not None:
        summary["cacheWrite"] = parsed["cacheWrite"]
    if parsed.get("cacheRead") is not None:
        summary["cacheRead"] = parsed["cacheRead"]
    if parsed.get("tiers"):
        summary["tier_count"] = len(parsed["tiers"])
    if parsed.get("reference_only") is not None:
        summary["reference_model"] = parsed["reference_only"].get("model")
    if parsed.get("note") is not None:
        summary["note"] = parsed["note"]
    return summary


def _load_existing_entries_for_mutation(
    existing_bytes: bytes | None,
    *,
    file_location: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if existing_bytes is None:
        return {"schema_version": DEFAULT_SCHEMA_VERSION, "currency": "USD", "unit": "per_1m_tokens", "prices": []}, []
    loc = str(file_location or PRICES_OVERRIDE_REL_PATH)
    try:
        parse_price_catalog_bytes(existing_bytes, allow_empty=True)
        doc = json.loads(existing_bytes.decode("utf-8"))
        entries = [_normalize_entry_for_storage(item) for item in doc["prices"]]
    except (ValueError, TypeError, OverflowError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CorruptOverrideFileError(
            f"覆盖文件已损坏（{exc}），为避免丢失其他条目已中止修改；请手工修复或删除文件后重试：{loc}"
        ) from exc
    return doc, entries


def _serialize_override_doc(doc: Mapping[str, Any], entries: list[dict[str, Any]]) -> bytes:
    raw_sv = doc.get("schema_version")
    payload: dict[str, Any] = {
        "schema_version": DEFAULT_SCHEMA_VERSION if raw_sv is None else raw_sv,
        "currency": str(doc.get("currency") or "USD"),
        "unit": str(doc.get("unit") or "per_1m_tokens"),
    }
    if doc.get("note"):
        payload["note"] = str(doc["note"])
    payload["prices"] = entries
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_PRICE_OVERRIDE_BYTES:
        raise ValueError(f"override file exceeds maximum size ({MAX_PRICE_OVERRIDE_BYTES} bytes)")
    # Full-table validation on the exact bytes to be written.
    parse_price_catalog_bytes(encoded, allow_empty=False)
    return encoded


def summarize_price_override_bytes(raw_bytes: bytes | None) -> dict[str, Any]:
    """Build a compact summary of an override file without returning raw file text."""
    if raw_bytes is None:
        return {
            "override_exists": False,
            "valid": True,
            "entry_count": 0,
            "entries_summary": [],
            "validation_error": None,
        }
    try:
        parse_price_catalog_bytes(raw_bytes, allow_empty=True)
        doc = json.loads(raw_bytes.decode("utf-8"))
        entries = [_summarize_entry(item) for item in doc["prices"]]
    except (ValueError, TypeError, OverflowError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "override_exists": True,
            "valid": False,
            "entry_count": 0,
            "entries_summary": [],
            "validation_error": str(exc),
        }
    return {
        "override_exists": True,
        "valid": True,
        "entry_count": len(entries),
        "entries_summary": entries,
        "validation_error": None,
    }


def upsert_price_override_entry(
    existing_bytes: bytes | None,
    entry: Mapping[str, Any],
    *,
    file_location: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Validate and insert or replace a single entry by ``(provider, model, effective_from)``."""
    doc, entries = _load_existing_entries_for_mutation(existing_bytes, file_location=file_location)
    normalized = _normalize_entry_for_storage(entry)
    target_key = _entry_locator_key(
        normalized["provider"],
        normalized["model"],
        normalized["effective_from"],
    )

    replaced = False
    new_entries: list[dict[str, Any]] = []
    for item in entries:
        item_key = _entry_locator_key(item["provider"], item["model"], item.get("effective_from"))
        if item_key == target_key:
            if not replaced:
                new_entries.append(normalized)
                replaced = True
        else:
            new_entries.append(item)
    if not replaced:
        new_entries.append(normalized)

    new_bytes = _serialize_override_doc(doc, new_entries)
    summary = summarize_price_override_bytes(new_bytes)
    summary["mutation"] = "updated" if replaced else "inserted"
    summary["entry"] = _summarize_entry(normalized)
    return new_bytes, summary


def delete_price_override_entry(
    existing_bytes: bytes | None,
    selector: Mapping[str, Any],
    *,
    file_location: str | None = None,
) -> tuple[bytes | None, dict[str, Any]]:
    """Delete a single entry by ``(provider, model, effective_from)``; return ``None`` bytes when emptied."""
    if not isinstance(selector, Mapping):
        raise ValueError("selector must be an object with provider and model")
    raw_provider = selector.get("provider")
    raw_model = selector.get("model")
    if not isinstance(raw_provider, str) or not raw_provider.strip():
        raise ValueError("missing provider in delete selector")
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise ValueError("missing model in delete selector")
    provider = raw_provider.strip()
    model = raw_model.strip()
    effective_from = _normalize_effective_from(selector.get("effective_from"), f"{provider}/{model}")
    target_key = _entry_locator_key(provider, model, effective_from)

    if existing_bytes is None:
        return None, {
            "deleted": False,
            "changed": False,
            "file_removed": False,
            "override_exists": False,
            "valid": True,
            "entry_count": 0,
            "entries_summary": [],
            "validation_error": None,
        }

    doc, entries = _load_existing_entries_for_mutation(existing_bytes, file_location=file_location)
    kept = [
        item
        for item in entries
        if _entry_locator_key(item["provider"], item["model"], item.get("effective_from")) != target_key
    ]
    if len(kept) == len(entries):
        summary = summarize_price_override_bytes(existing_bytes)
        summary.update({"deleted": False, "changed": False, "file_removed": False})
        return existing_bytes, summary

    if not kept:
        return None, {
            "deleted": True,
            "changed": True,
            "file_removed": True,
            "override_exists": False,
            "valid": True,
            "entry_count": 0,
            "entries_summary": [],
            "validation_error": None,
        }

    new_bytes = _serialize_override_doc(doc, kept)
    summary = summarize_price_override_bytes(new_bytes)
    summary.update({"deleted": True, "changed": True, "file_removed": False})
    return new_bytes, summary
