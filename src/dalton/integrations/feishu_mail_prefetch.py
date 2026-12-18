"""Read-only Feishu personal mail attachment prefetch for scheduled data tasks.

Prefetches matching attachments into ``$DALTON_RUN_DIR/mail/<message_id>/`` inside the
backend before host-task dispatch so OAuth tokens never leave the backend process.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import re
from typing import Any

import httpx

from src.dalton.access_tiers import get_primary_admin_user_id_strict
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.data_jobs.safe_fs import SafeFsError, safe_atomic_write_bytes
from src.dalton.integrations.feishu_mail import (
    FeishuMailAPIError,
    FeishuPersonalMailClient,
    FeishuPersonalMailClientProtocol,
    get_personal_feishu_mail_token,
)
from src.dalton.integrations.feishu_mail_codec import (
    FEISHU_MAIL_MAX_ATTACHMENT_BYTES,
    BoundedAttachmentCollector,
)
from src.dalton.integrations.google_mail import decode_b64url_bytes
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.dalton.services.user_integrations_oauth import PersonalIntegrationError

logger = logging.getLogger(__name__)

DEFAULT_PREFETCH_TIMEOUT_SECONDS = 120.0
FEISHU_MAIL_PREFETCH_MIN_TOKEN_REMAINING_SECONDS = 1800
_DOWNLOAD_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_CODE_CLEAN_RE = re.compile(r"[^a-z0-9_]+")


class FeishuMailPrefetchError(RuntimeError):
    """Structured, secret-free failure raised during mail attachment prefetch."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _stable_code_suffix(raw: object) -> str:
    cleaned = _CODE_CLEAN_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    return cleaned or "unavailable"


def _sanitize_dir_segment(raw: str, *, field_name: str) -> str:
    cleaned = str(raw or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or any(ch in cleaned for ch in ("/", "\\", "\x00", "\r", "\n"))
        or ".." in cleaned
    ):
        raise FeishuMailPrefetchError(
            "feishu_mail_invalid_identifier",
            f"飞书邮件返回了非法的 {field_name}",
        )
    return cleaned


def _sanitize_attachment_filename(raw: str) -> str:
    name = Path(str(raw or "").replace("\\", "/")).name.strip()
    if not name or name in (".", "..") or any(ch in name for ch in ("\x00", "\r", "\n")):
        raise FeishuMailPrefetchError(
            "feishu_mail_invalid_attachment_name",
            "飞书邮件返回了非法的附件文件名",
        )
    return name


def _dedupe_filename(used_names: set[str], filename: str) -> str:
    if filename not in used_names:
        used_names.add(filename)
        return filename
    p = Path(filename)
    stem, suffix = p.stem, p.suffix
    idx = 2
    while True:
        candidate = f"{stem}_{idx}{suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        idx += 1


async def _download_attachment_bytes(
    download_url: str,
    *,
    http_client: httpx.AsyncClient,
) -> bytes:
    assert_no_advisory_lock_held("feishu_mail.download_attachment")
    max_bytes = FEISHU_MAIL_MAX_ATTACHMENT_BYTES
    try:
        async with http_client.stream(
            "GET",
            download_url,
            follow_redirects=True,
            timeout=_DOWNLOAD_TIMEOUT,
        ) as resp:
            if resp.status_code != 200:
                raise FeishuMailPrefetchError(
                    "feishu_mail_attachment_download_failed",
                    f"附件下载失败（HTTP {resp.status_code}）",
                )
            collector = BoundedAttachmentCollector(
                max_bytes=max_bytes,
                content_length_header=resp.headers.get("Content-Length"),
            )
            if collector.header_exceeds_limit:
                raise FeishuMailPrefetchError(
                    "feishu_mail_attachment_too_large",
                    f"附件超过上限（{max_bytes} 字节）",
                )
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                if not collector.feed(chunk):
                    raise FeishuMailPrefetchError(
                        "feishu_mail_attachment_too_large",
                        f"附件超过上限（{max_bytes} 字节）",
                    )
            is_chunked = "chunked" in str(resp.headers.get("Transfer-Encoding") or "").lower()
            err, data = collector.finish(chunked=is_chunked)
            if err == "too_large":
                raise FeishuMailPrefetchError(
                    "feishu_mail_attachment_too_large",
                    f"附件超过上限（{max_bytes} 字节）",
                )
            if err is not None or not data:
                raise FeishuMailPrefetchError(
                    "feishu_mail_attachment_download_failed",
                    f"附件下载不完整（{err or 'empty'}）",
                )
            return data
    except FeishuMailPrefetchError:
        raise
    except httpx.HTTPError as exc:
        raise FeishuMailPrefetchError(
            "feishu_mail_attachment_download_failed",
            f"附件下载失败（{type(exc).__name__}）",
        ) from None


async def prefetch_feishu_mail_attachments(
    *,
    dest_dir: Path,
    subject_contains: str,
    filename_suffix: str,
    since_days: int,
    anchor_dir: Path | None = None,
    timeout_seconds: float = DEFAULT_PREFETCH_TIMEOUT_SECONDS,
    mail_client: FeishuPersonalMailClientProtocol | None = None,
    http_client: httpx.AsyncClient | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Scan all personal Feishu Mail folders for the primary admin and save matching attachments.

    Each matching message with at least one attachment ending in ``filename_suffix`` is written
    via ``safe_atomic_write_bytes`` (``0o600``) to ``dest_dir / <message_id>/``.
    """
    if not has_capability(CapabilityId.FEISHU_MAIL):
        raise FeishuMailPrefetchError(
            "feishu_mail_capability_disabled",
            "飞书邮箱能力未开启（CapabilityId.FEISHU_MAIL）",
        )

    subject_needle = subject_contains.strip().lower()
    suffix_needle = filename_suffix.strip().lower()
    ref_now = now_utc if now_utc is not None else datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    cutoff_ms = int((ref_now - timedelta(days=int(since_days))).timestamp() * 1000)

    written: list[dict[str, Any]] = []
    seen_message_ids: set[str] = set()
    seen_folder_ids: set[str] = set()

    try:
        async with asyncio.timeout(float(timeout_seconds)):
            try:
                admin_user_id = str((await get_primary_admin_user_id_strict()) or "").strip()
            except Exception as exc:
                raise FeishuMailPrefetchError(
                    "feishu_mail_primary_admin_unavailable",
                    f"获取主管理员身份失败（{type(exc).__name__}）",
                ) from None
            if not admin_user_id:
                raise FeishuMailPrefetchError(
                    "feishu_mail_primary_admin_unavailable",
                    "未配置主管理员，无法读取飞书邮箱",
                )

            try:
                fresh = await get_personal_feishu_mail_token(
                    admin_user_id,
                    min_remaining_seconds=FEISHU_MAIL_PREFETCH_MIN_TOKEN_REMAINING_SECONDS,
                )
            except PersonalIntegrationError as exc:
                err_suffix = _stable_code_suffix(exc.code)
                raise FeishuMailPrefetchError(
                    f"feishu_mail_auth_failed_{err_suffix}",
                    f"主管理员飞书邮箱未授权或令牌不可用（{err_suffix}）",
                ) from None
            access_token = fresh.access_token

            async with AsyncExitStack() as stack:
                if http_client is not None:
                    active_http = http_client
                else:
                    active_http = await stack.enter_async_context(
                        httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT)
                    )
                client: FeishuPersonalMailClientProtocol = (
                    mail_client
                    if mail_client is not None
                    else FeishuPersonalMailClient(http_client=active_http)
                )

                folders = await client.list_folders(access_token=access_token)
                for folder in folders:
                    if not isinstance(folder, Mapping):
                        continue
                    folder_id = str(folder.get("id") or "").strip()
                    if not folder_id or folder_id in seen_folder_ids:
                        continue
                    seen_folder_ids.add(folder_id)

                    page_token: str | None = None
                    seen_page_tokens: set[str] = set()
                    while True:
                        page = await client.list_messages(
                            access_token=access_token,
                            folder_id=folder_id,
                            only_unread=False,
                            page_size=20,
                            page_token=page_token,
                        )
                        page_mids: list[str] = []
                        for raw_mid in page.get("items") or []:
                            mid = str(raw_mid or "").strip()
                            if mid and mid not in seen_message_ids:
                                seen_message_ids.add(mid)
                                page_mids.append(mid)

                        reached_cutoff = False
                        batch_msgs = (
                            await client.batch_get_messages(
                                access_token=access_token,
                                message_ids=page_mids,
                            )
                            if page_mids
                            else []
                        )
                        if page_mids:
                            returned_ids = {
                                str(msg.get("message_id") or "").strip()
                                for msg in batch_msgs
                                if isinstance(msg, Mapping)
                                and str(msg.get("message_id") or "").strip()
                            }
                            missing_ids = [mid for mid in page_mids if mid not in returned_ids]
                            if missing_ids:
                                raise FeishuMailPrefetchError(
                                    "feishu_mail_batch_get_incomplete",
                                    f"飞书批量取信缺失 {len(missing_ids)} 封邮件",
                                )
                        for msg in batch_msgs:
                            mid = str(msg.get("message_id") or "").strip()
                            if not mid:
                                continue
                            internal_date_ms = msg.get("internal_date_ms")
                            if (
                                isinstance(internal_date_ms, int)
                                and not isinstance(internal_date_ms, bool)
                                and internal_date_ms < cutoff_ms
                            ):
                                reached_cutoff = True
                                continue

                            subject = str(msg.get("subject") or "")
                            if subject_needle not in subject.lower():
                                continue

                            raw_atts = msg.get("attachments") or []
                            matched_atts = [
                                att
                                for att in raw_atts
                                if isinstance(att, Mapping)
                                and str(att.get("filename") or "")
                                .strip()
                                .lower()
                                .endswith(suffix_needle)
                            ]
                            if not matched_atts:
                                continue

                            need_url_ids: list[str] = []
                            for att in matched_atts:
                                raw_body = att.get("body")
                                if isinstance(raw_body, str) and raw_body.strip():
                                    continue
                                att_id = str(att.get("id") or "").strip()
                                if not att_id:
                                    raise FeishuMailPrefetchError(
                                        "feishu_mail_attachment_download_failed",
                                        "匹配附件缺少 attachment_id",
                                    )
                                need_url_ids.append(att_id)

                            url_by_id: dict[str, str] = {}
                            if need_url_ids:
                                url_rows = await client.get_attachment_download_urls(
                                    access_token=access_token,
                                    message_id=mid,
                                    attachment_ids=need_url_ids,
                                )
                                for row in url_rows:
                                    if not isinstance(row, Mapping):
                                        continue
                                    aid = str(row.get("attachment_id") or "").strip()
                                    durl = str(row.get("download_url") or "").strip()
                                    if aid and durl:
                                        url_by_id[aid] = durl

                            safe_mid = _sanitize_dir_segment(mid, field_name="message_id")
                            used_names: set[str] = set()
                            saved_filenames: list[str] = []
                            for att in matched_atts:
                                safe_name = _sanitize_attachment_filename(str(att.get("filename") or ""))
                                raw_body = att.get("body")
                                if isinstance(raw_body, str) and raw_body.strip():
                                    try:
                                        data = decode_b64url_bytes(raw_body)
                                    except ValueError:
                                        raise FeishuMailPrefetchError(
                                            "feishu_mail_attachment_download_failed",
                                            "飞书附件内嵌内容解码失败",
                                        ) from None
                                    if not data:
                                        raise FeishuMailPrefetchError(
                                            "feishu_mail_attachment_download_failed",
                                            "飞书附件内嵌内容为空",
                                        )
                                    if len(data) > FEISHU_MAIL_MAX_ATTACHMENT_BYTES:
                                        raise FeishuMailPrefetchError(
                                            "feishu_mail_attachment_too_large",
                                            f"附件超过上限（{FEISHU_MAIL_MAX_ATTACHMENT_BYTES} 字节）",
                                        )
                                else:
                                    att_id = str(att.get("id") or "").strip()
                                    download_url = url_by_id.get(att_id, "")
                                    if not download_url:
                                        raise FeishuMailPrefetchError(
                                            "feishu_mail_attachment_download_failed",
                                            "飞书未返回附件下载链接",
                                        )
                                    data = await _download_attachment_bytes(
                                        download_url,
                                        http_client=active_http,
                                    )
                                final_name = _dedupe_filename(used_names, safe_name)
                                safe_atomic_write_bytes(
                                    dest_dir,
                                    (safe_mid, final_name),
                                    data,
                                    anchor_dir=anchor_dir,
                                    mode=0o600,
                                )
                                saved_filenames.append(final_name)

                            received_at = (
                                datetime.fromtimestamp(internal_date_ms / 1000, tz=UTC).isoformat(
                                    timespec="seconds"
                                )
                                if isinstance(internal_date_ms, int)
                                and not isinstance(internal_date_ms, bool)
                                and internal_date_ms > 0
                                else ""
                            )
                            meta = {
                                "message_id": mid,
                                "subject": subject,
                                "received_at": received_at,
                                "attachments": saved_filenames,
                            }
                            meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                            safe_atomic_write_bytes(
                                dest_dir,
                                (safe_mid, "meta.json"),
                                meta_bytes,
                                anchor_dir=anchor_dir,
                                mode=0o600,
                            )
                            written.append(meta)

                        if reached_cutoff:
                            break
                        next_token = str(page.get("page_token") or "").strip() or None
                        if (
                            not page.get("has_more")
                            or not next_token
                            or next_token in seen_page_tokens
                        ):
                            break
                        seen_page_tokens.add(next_token)
                        page_token = next_token
    except TimeoutError:
        raise FeishuMailPrefetchError(
            "feishu_mail_prefetch_timeout",
            f"飞书邮件附件预取超时（>{int(timeout_seconds)}s）",
        ) from None
    except FeishuMailPrefetchError:
        raise
    except FeishuMailAPIError as exc:
        raise FeishuMailPrefetchError("feishu_mail_api_error", str(exc)) from None
    except SafeFsError as exc:
        raise FeishuMailPrefetchError("feishu_mail_write_failed", f"附件落盘失败（{exc.code}）") from None

    return written


__all__ = [
    "DEFAULT_PREFETCH_TIMEOUT_SECONDS",
    "FEISHU_MAIL_PREFETCH_MIN_TOKEN_REMAINING_SECONDS",
    "FeishuMailPrefetchError",
    "prefetch_feishu_mail_attachments",
]
