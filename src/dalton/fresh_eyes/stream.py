"""Redis event stream and cross-worker cancel pub/sub for fresh eyes."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from src.utils.cache.redis_cache import get_cache_client
from src.utils.cache.stream_append import stream_append_with_retry
from src.utils.cache.stream_quota import StreamQuota

logger = logging.getLogger(__name__)

CANCEL_CHANNEL = "dalton:fresh_eyes:cancel"
DEFAULT_MAX_STREAM_EVENTS = 10_000
DEFAULT_MAX_STREAM_BYTES = 16 * 1024 * 1024
TERMINAL_STREAM_TTL_SECONDS = 86_400


def stream_key(attempt_id: str) -> str:
    """Canonical Redis stream key for one fresh-eyes attempt."""
    return f"fresh_eyes:stream:{attempt_id}"


def new_stream_quota() -> StreamQuota:
    return StreamQuota(
        max_events=DEFAULT_MAX_STREAM_EVENTS,
        max_bytes=DEFAULT_MAX_STREAM_BYTES,
    )


def parse_sse_frame(raw: str | bytes) -> tuple[int | None, str, dict[str, Any] | None]:
    """Parse one SSE block (``id:/event:/data:``) into ``(event_id, event_type, data)``."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    event_id: int | None = None
    event_type = ""
    data_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("id:"):
            raw_id = line[3:].strip()
            try:
                event_id = int(raw_id.split("-", 1)[0])
            except ValueError:
                pass
        elif line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    payload: dict[str, Any] | None = None
    if data_lines:
        try:
            loaded = json.loads("\n".join(data_lines))
            if isinstance(loaded, dict):
                payload = loaded
        except Exception:
            payload = None
    return event_id, event_type, payload


@dataclass
class AccumulatedOutput:
    """Live accumulator reconstructed from emitted SSE frames (shared by runner & recovery)."""

    text_parts: list[str] = field(default_factory=list)
    process_items: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    _tool_index: dict[str, int] = field(default_factory=dict)

    def apply_sse(self, raw: str | bytes) -> None:
        _, event_type, data = parse_sse_frame(raw)
        if not data or event_type == "reasoning_signal":
            return
        if event_type == "message_chunk":
            content = data.get("content")
            if not isinstance(content, str) or not content:
                return
            content_type = data.get("content_type")
            if content_type == "reasoning":
                self.process_items.append({"type": "reasoning", "content": content})
            elif content_type == "text":
                self.text_parts.append(content)
            return
        if event_type == "tool_calls":
            calls = data.get("tool_calls") or []
            for call in calls if isinstance(calls, list) else ():
                if not isinstance(call, dict):
                    continue
                call_id = str(call.get("id") or "")
                item = {
                    "type": "tool_call",
                    "id": call_id,
                    "name": str(call.get("name") or ""),
                    "args": call.get("args") or {},
                    "status": "running",
                }
                if call_id and call_id in self._tool_index:
                    self.process_items[self._tool_index[call_id]] = item
                else:
                    if call_id:
                        self._tool_index[call_id] = len(self.process_items)
                    self.process_items.append(item)
            return
        if event_type == "tool_call_result":
            call_id = str(data.get("tool_call_id") or "")
            status = "error" if data.get("status") == "error" else "done"
            content = data.get("content")
            summary = content if isinstance(content, str) else ""
            if len(summary) > 1000:
                summary = summary[:1000] + "..."
            if call_id and call_id in self._tool_index:
                existing = self.process_items[self._tool_index[call_id]]
                existing["status"] = status
                existing["result_preview"] = summary
            else:
                self.process_items.append(
                    {
                        "type": "tool_call",
                        "id": call_id,
                        "name": str(data.get("name") or ""),
                        "status": status,
                        "result_preview": summary,
                    }
                )
            return
        if event_type == "provenance":
            self.sources.append(dict(data))

    @property
    def reply_text(self) -> str:
        return "".join(self.text_parts)


async def append_frame(
    attempt_id: str,
    sse_frame: str,
    *,
    quota: StreamQuota,
) -> None:
    """Charge quota and append one producer-numbered SSE frame to Redis."""
    event_id, _, _ = parse_sse_frame(sse_frame)
    if event_id is None:
        raise ValueError(f"Fresh-eyes SSE frame missing numeric id: {sse_frame[:80]!r}")
    key = stream_key(attempt_id)
    raw = sse_frame.encode("utf-8")
    breach = quota.charge(event_id, len(raw), label=key)
    if breach is not None:
        raise RuntimeError(f"Fresh-eyes stream quota exceeded ({breach}) for {key}")
    cache = get_cache_client()
    await stream_append_with_retry(
        cache,
        key,
        event_id=event_id,
        max_size=quota.maxlen,
        stream_event=raw,
        label=key,
    )


async def append_run_end_event(
    attempt_id: str,
    payload: dict[str, Any],
    *,
    ttl_seconds: int = TERMINAL_STREAM_TTL_SECONDS,
) -> None:
    """Append the closing ``run_end`` frame via auto-ID XADD (bypasses StreamQuota)."""
    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        return
    key = stream_key(attempt_id)
    frame = f"event: run_end\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
    try:
        async with cache.client.pipeline(transaction=False) as pipe:
            pipe.xadd(
                key,
                {b"event": frame},
                maxlen=DEFAULT_MAX_STREAM_EVENTS * 2,
                approximate=True,
            )
            pipe.expire(key, ttl_seconds)
            await pipe.execute()
    except Exception as exc:
        logger.debug("[fresh_eyes] run_end append failed for %s: %s", attempt_id, exc)


async def publish_cancel(fresh_eyes_id: str, attempt_id: str) -> None:
    """Broadcast a best-effort cross-worker stop nudge for ``(fresh_eyes_id, attempt_id)``."""
    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        return
    payload = json.dumps(
        {"fresh_eyes_id": str(fresh_eyes_id), "attempt_id": str(attempt_id)}
    )
    try:
        await cache.client.publish(CANCEL_CHANNEL, payload)
    except Exception as exc:
        logger.warning(
            "[fresh_eyes] cancel publish failed for %s/%s: %s",
            fresh_eyes_id,
            attempt_id,
            exc,
        )


async def read_buffered_state(attempt_id: str) -> AccumulatedOutput:
    """Replay ``fresh_eyes:stream:{attempt_id}`` via XRANGE for crash recovery."""
    acc = AccumulatedOutput()
    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        return acc
    key = stream_key(attempt_id)
    try:
        entries = await cache.client.xrange(key, min="-", max="+")
    except Exception as exc:
        logger.warning("[fresh_eyes] xrange recovery failed for %s: %s", key, exc)
        return acc
    for _entry_id, fields in entries or ():
        if not fields:
            continue
        raw = fields.get(b"event") or fields.get("event")
        if raw is not None:
            acc.apply_sse(raw)
    return acc
