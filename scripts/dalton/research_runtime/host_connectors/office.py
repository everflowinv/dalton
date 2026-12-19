"""Commercial Office host connector (`/mcp/office`: `tmeet` 3 ops).

Excluded from Standalone Core releases. Keeps exact parameter validation, CLI execution,
and single-deadline timeouts for Tencent Meeting (`tmeet`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

from scripts.dalton import bridge_subprocess_env
from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

_RUNTIME_DIR = str(Path(__file__).resolve().parent.parent)
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

import legacy_shared as _legacy_shared  # noqa: E402

logger = logging.getLogger("dalton-research-host.office")

_SHANGHAI = _legacy_shared.TMEET_SHANGHAI

# --- tmeet constants (reused directly from legacy_shared) ---
_TMEET_ACTIONS = frozenset(_legacy_shared.TMEET_ACTIONS)
_TMEET_FILE_ID_RE = _legacy_shared.TMEET_FILE_ID_RE
_TMEET_LANG_RE = _legacy_shared.TMEET_LANG_RE
_TMEET_PID_RE = _legacy_shared.TMEET_PID_RE
_TMEET_PAGE_TOKEN_RE = _legacy_shared.TMEET_PAGE_TOKEN_RE
_TMEET_NOT_LOGGED_RE = _legacy_shared.TMEET_NOT_LOGGED_RE
_TMEET_LOGGED_IN_RE = _legacy_shared.TMEET_LOGGED_IN_RE
_TMEET_PAGE_SIZE = _legacy_shared.TMEET_PAGE_SIZE
_TMEET_PAGE_CAP = _legacy_shared.TMEET_PAGE_CAP
_TMEET_DEFAULT_LIMIT = _legacy_shared.TMEET_DEFAULT_LIMIT
_TMEET_QUERY_MAX = _legacy_shared.TMEET_QUERY_MAX

ExecRunner = Callable[[list[str], float], Awaitable[tuple[int, bytes, bytes]]]


async def _terminate_proc(proc: asyncio.subprocess.Process, grace_s: float = 2.0) -> None:
    await _legacy_shared.terminate_and_reap_process(proc, term_timeout_s=grace_s)


def _remaining_or_timeout(deadline_mono: float) -> float:
    rem = deadline_mono - time.monotonic()
    if rem <= 0:
        raise asyncio.TimeoutError()
    return rem


def _resolve_timeout_s(arguments: dict[str, Any], *, default_s: float, max_s: float) -> float:
    raw_t = arguments.get("timeout")
    eff = (
        min(max_s, max(0.05, float(raw_t)))
        if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool)
        else default_s
    )
    hdrs = CURRENT_CALLER_HEADERS.get() or {}
    raw_ms = str(hdrs.get("x-dalton-request-timeout-ms") or "").strip()
    if raw_ms:
        try:
            hdr_s = float(raw_ms) / 1000.0
            if hdr_s > 0:
                eff = min(eff, max(0.05, hdr_s))
        except ValueError:
            pass
    return eff


class OfficeConnector:
    """Host-side Office connector (`/mcp/office`: `tmeet`)."""

    route_id = "office"
    server_name = "dalton_office"
    required_capabilities = (CapabilityId.FUND_AUTOMATIONS,)
    require_all_capabilities = True
    external_readable = False
    label_zh = "办公协作（会议纪要）"
    label_en = "Office (Meeting Minutes)"
    description_zh = "腾讯会议录制纪要与转写。"
    description_en = "Tencent Meeting recorded minutes and transcripts."

    def __init__(
        self,
        *,
        data_root: Path | str,
        tmeet_bin: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        tmeet_runner: ExecRunner | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        env = os.environ if environ is None else environ
        self._env = dict(env)
        self.tmeet_bin = _legacy_shared.resolve_node_tool_bin(
            "tmeet",
            env_var="DALTON_TMEET_BIN",
            research_home=self.data_root,
            environ=env,
            explicit=tmeet_bin,
        )
        self._tmeet_runner = tmeet_runner
        self._inflight: int = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    def _build_cli_env(self, bin_path: Path) -> dict[str, str]:
        env = bridge_subprocess_env.build_nonarchive_subprocess_env(
            os.environ,
            drop_keys=(
                "DALTON_RESEARCH_HOST_TOKEN",
                "DALTON_RESEARCH_HOST_ADMIN_TOKEN",
                "DALTON_RESEARCH_TOKEN",
            ),
        )
        env = {
            k: v
            for k, v in env.items()
            if k != "CLAUDECODE" and not k.startswith("CLAUDE_CODE_")
        }
        bin_dir = str(bin_path.parent)
        current = env.get("PATH", "")
        env["PATH"] = bin_dir if not current else f"{bin_dir}{os.pathsep}{current}"
        return env

    async def _exec_tmeet(self, argv: list[str], deadline_mono: float) -> tuple[int, bytes, bytes]:
        rem = _remaining_or_timeout(deadline_mono)
        self._inflight += 1
        try:
            if self._tmeet_runner is not None:
                return await asyncio.wait_for(self._tmeet_runner(argv, rem), timeout=rem)
            env = self._build_cli_env(self.tmeet_bin)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=_remaining_or_timeout(deadline_mono))
            except BaseException:
                await _terminate_proc(proc)
                raise
            return (proc.returncode if isinstance(proc.returncode, int) else 1), out_b or b"", err_b or b""
        finally:
            self._inflight = max(0, self._inflight - 1)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "tmeet",
                "description": "Tencent Meeting CLI wrapper (`auth_status`, `record_search`, `record_content`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "enum": ["auth_status", "record_search", "record_content"],
                            "default": "auth_status",
                        },
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "record_file_id": {"type": "string"},
                        "action": {"type": "string", "enum": ["minutes", "todos", "transcript"]},
                        "lang": {"type": "string", "default": "zh"},
                        "pid": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 180},
                    },
                },
            },
        ]

    # --- tmeet handlers ---

    async def _run_tmeet(self, arguments: dict[str, Any], deadline_mono: float) -> dict[str, Any]:
        op = str(arguments.get("operation") or "auth_status").strip() or "auth_status"
        extra = _legacy_shared.tmeet_reject_extras(op, arguments)
        if extra is not None:
            return extra
        if op not in ("auth_status", "record_search", "record_content"):
            return _legacy_shared.tmeet_param_error("tmeet 只提供 auth_status、record_search、record_content。")
        if self._tmeet_runner is None and not self.tmeet_bin.is_file():
            return {"ok": False, "status": "source_missing", "error_code": "source_missing", "error": "tmeet binary missing"}
        bin_path = str(self.tmeet_bin)
        if op == "auth_status":
            _rc, out_b, err_b = await self._exec_tmeet([bin_path, "auth", "status"], deadline_mono)
            stdout_text = out_b.decode("utf-8", errors="replace")
            stderr_text = err_b.decode("utf-8", errors="replace")
            return _legacy_shared.tmeet_parse_auth_status(stdout_text, stderr_text)

        if op == "record_search":
            if not isinstance(arguments.get("start"), str) or not isinstance(arguments.get("end"), str):
                return _legacy_shared.tmeet_param_error("record_search 需要 start 和 end。")
            try:
                start_iso = _legacy_shared.tmeet_shanghai_iso(arguments.get("start"), end=False)
                end_iso = _legacy_shared.tmeet_shanghai_iso(arguments.get("end"), end=True)
            except ValueError:
                return _legacy_shared.tmeet_param_error("record_search 需要合法的 start 与 end。")
            if datetime.fromisoformat(start_iso) > datetime.fromisoformat(end_iso):
                return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_ORDER)
            query_raw = arguments.get("query")
            if query_raw is not None and not isinstance(query_raw, str):
                return _legacy_shared.tmeet_param_error("query 只能是字符串。")
            query_text = query_raw.strip() if isinstance(query_raw, str) else ""
            if len(query_text) > _TMEET_QUERY_MAX:
                return _legacy_shared.tmeet_param_error("query 最长 200 个字符。")
            try:
                limit = _legacy_shared.tmeet_limit(arguments.get("limit"), default=_TMEET_DEFAULT_LIMIT)
            except ValueError:
                return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
            if limit is None:
                return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
            collected: list[dict[str, Any]] = []
            page_token: str | None = None
            pages = 0
            truncated = False
            while pages < _TMEET_PAGE_CAP:
                _remaining_or_timeout(deadline_mono)
                argv = [
                    bin_path, "record", "search",
                    "--start", start_iso,
                    "--end", end_iso,
                    "--page-size", str(_TMEET_PAGE_SIZE),
                    "--format", "json",
                ]
                if page_token is not None:
                    argv.extend(["--page-token", page_token])
                rc, out_b, err_b = await self._exec_tmeet(argv, deadline_mono)
                stdout_text = out_b.decode("utf-8", errors="replace")
                stderr_text = err_b.decode("utf-8", errors="replace")
                parsed = _legacy_shared.tmeet_parse_json(stdout_text) if rc == 0 else None
                data = parsed.get("data") if isinstance(parsed, dict) else None
                records = data.get("records") if isinstance(data, dict) else None
                if not isinstance(records, list):
                    failure = _legacy_shared.tmeet_cli_text_failure(stdout_text, stderr_text)
                    if failure is not None:
                        return failure
                    return _legacy_shared.tmeet_failure(
                        "cli_contract_changed", "cli_contract_changed", _legacy_shared.TMEET_HINT_CONTRACT, "上游不可用"
                    )
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    copied = _legacy_shared.tmeet_copy_record(rec)
                    subject = str(copied.get("subject") or "")
                    if query_text and query_text.casefold() not in subject.casefold():
                        continue
                    collected.append(copied)
                pages += 1
                if not bool(data.get("has_more")):
                    break
                if pages >= _TMEET_PAGE_CAP:
                    truncated = True
                    break
                tok_raw = data.get("next_page_token")
                tok = tok_raw if isinstance(tok_raw, str) else ""
                if not _TMEET_PAGE_TOKEN_RE.fullmatch(tok):
                    return _legacy_shared.tmeet_failure(
                        "cli_contract_changed", "cli_contract_changed", _legacy_shared.TMEET_HINT_CONTRACT, "上游不可用"
                    )
                page_token = tok
            page_capped = truncated
            if len(collected) > limit:
                collected = collected[:limit]
                truncated = True
            search_out: dict[str, Any] = {
                "ok": True,
                "status": "ok",
                "data": {
                    "records": collected,
                    "record_count": len(collected),
                    "truncated": truncated,
                    "pages_scanned": pages,
                },
            }
            if truncated:
                search_out["hint"] = (
                    _legacy_shared.TMEET_HINT_TRUNCATED if page_capped else "结果已按 limit 截断。"
                )
            return search_out

        # record_content
        action = arguments.get("action")
        if not isinstance(action, str) or action not in _TMEET_ACTIONS:
            return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_ACTION)
        try:
            rfid = _legacy_shared.tmeet_file_id(arguments.get("record_file_id"))
        except ValueError:
            return _legacy_shared.tmeet_param_error(_legacy_shared.TMEET_HINT_FILE_ID)
        argv = [bin_path, "record", "content", "--action", action, "--record-file-id", rfid]
        if action in ("minutes", "todos"):
            lang = arguments.get("lang") if arguments.get("lang") is not None else "zh"
            if not isinstance(lang, str) or not _TMEET_LANG_RE.fullmatch(lang):
                return _legacy_shared.tmeet_param_error("lang 只能是语言代码，例如 zh。")
            argv.extend(["--lang", lang])
        elif action == "transcript":
            if arguments.get("pid") is not None:
                pid = arguments["pid"]
                if not isinstance(pid, str) or not _TMEET_PID_RE.fullmatch(pid):
                    return _legacy_shared.tmeet_param_error("pid 只能是数字字符串。")
                argv.extend(["--pid", pid])
            if arguments.get("limit") is not None:
                try:
                    t_limit = _legacy_shared.tmeet_limit(arguments.get("limit"), default=None)
                except ValueError:
                    return _legacy_shared.tmeet_param_error("limit 只能是 1 到 100 的整数。")
                if t_limit is not None:
                    argv.extend(["--limit", str(t_limit)])
        rc, out_b, err_b = await self._exec_tmeet(argv, deadline_mono)
        stdout_text = out_b.decode("utf-8", errors="replace")
        stderr_text = err_b.decode("utf-8", errors="replace")
        content_res = _legacy_shared.tmeet_parse_content_result(
            rc,
            stdout_text,
            stderr_text,
            action=action,
            record_file_id=rfid,
        )
        if not content_res.get("ok"):
            return content_res
        return {
            **content_res,
            "_sources": [
                {
                    "document_id": f"tmeet:{rfid}:{action}",
                    "identifier": f"tmeet:{rfid}:{action}",
                    "route": "tmeet",
                    "source_type": "research_doc",
                    "identity": "internal_note",
                    "detail": f"tmeet_{action}",
                    "publisher": "Tencent Meeting",
                    "provider": "dalton_office:tmeet",
                    "title": f"tmeet {action} {rfid}",
                    "private": True,
                }
            ],
        }

    def empty_result(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return a no-results payload matching real ``OfficeConnector`` shapes."""
        name = str(tool_name or "").strip().lower()
        if name == "research":
            name = str(arguments.get("route") or "").strip().lower()
        op = str(arguments.get("operation") or "").strip().lower()
        now_iso = datetime.now(timezone.utc).isoformat()
        if name == "tmeet":
            data: Any = (
                {"records": [], "record_count": 0, "truncated": False, "pages_scanned": 0}
                if op == "record_search"
                else None
            )
            return {
                "ok": True,
                "status": "empty",
                "results": [],
                "result_count": 0,
                "data": data,
                "warnings": [],
                "retrieved_at": now_iso,
            }
        return {
            "ok": True,
            "status": "empty",
            "results": [],
            "result_count": 0,
            "data": None,
            "warnings": [],
            "retrieved_at": now_iso,
        }

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        if CapabilityId.FUND_AUTOMATIONS not in active_caps:
            return {
                "ok": False,
                "status": "capability_disabled",
                "error_code": "capability_disabled",
                "http_status": 403,
                "error": "Capability 'fund_automations' is disabled.",
            }
        name = str(tool_name or "").strip().lower()
        if name == "research":
            name = str(arguments.get("route") or "").strip().lower()
        try:
            if name == "tmeet":
                t_s = _resolve_timeout_s(arguments, default_s=120.0, max_s=180.0)
                return await self._run_tmeet(arguments, time.monotonic() + t_s)
        except asyncio.TimeoutError:
            return {"ok": False, "status": "timeout", "error_code": "timeout", "error": f"office/{name} timed out"}
        except Exception as exc:
            return {"ok": False, "status": "error", "error_code": "error", "error": type(exc).__name__}
        return {"ok": False, "status": "invalid_arguments", "error_code": "invalid_arguments", "error": f"Unknown office tool: {tool_name}"}


__all__ = [
    "OfficeConnector",
]
