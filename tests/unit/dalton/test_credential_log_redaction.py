"""Verify consolidated log redaction for share, download, WebSocket, and MCP credentials.

Covers sync20 Section 9 #13 / Section 11 Round 4:
- Upstream ``is_credential_param``, ``AccessLogQueryFilter``, and ``CredentialLogFilter``
  handle Dalton's credential parameters via ``src.dalton.log_redaction``.
- ``SensitiveQueryLogFilter`` has been removed from ``src.dalton.auth.dispatch``.
- ``http_log_filter`` remains installed on outbound HTTP client loggers.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from src.dalton.log_redaction import (
    DALTON_EXTRA_CREDENTIAL_PARAM_NAMES,
    is_download_ticket_path,
    redact_dalton_log_text,
)
from src.observability.private_query import (
    AccessLogQueryFilter,
    CredentialLogFilter,
    is_private,
    redact_credentials,
    redact_query,
)
from src.utils.error_text import is_credential_param

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def configured_root_handlers(monkeypatch: pytest.MonkeyPatch) -> list[logging.Handler]:
    """Run ``configure_logging()`` isolated so logger/handler state restores afterward."""
    from src.config import logging_config

    handlers: list[logging.Handler] = []
    monkeypatch.setattr(logging_config, "_logging_configured", False)
    monkeypatch.setattr(logging_config, "get_module_log_levels", lambda: {})
    monkeypatch.setattr(logging_config, "is_sse_event_log_enabled", lambda: False)
    monkeypatch.setattr(
        logging, "basicConfig", lambda **kw: handlers.extend(kw.get("handlers", []))
    )
    for name in ("uvicorn.access", "uvicorn.error", "httpx", "httpx2"):
        target_logger = logging.getLogger(name)
        monkeypatch.setattr(target_logger, "filters", list(target_logger.filters))
    logging_config.configure_logging()
    return handlers


def test_sensitive_query_log_filter_removed_from_dispatch() -> None:
    dispatch_tree = ast.parse(
        (REPO_ROOT / "src" / "dalton" / "auth" / "dispatch.py").read_text(encoding="utf-8")
    )
    defined_names = {
        node.name
        for node in dispatch_tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "SensitiveQueryLogFilter" not in defined_names
    assert "redact_sensitive_query_params" not in defined_names

    logging_tree = ast.parse(
        (REPO_ROOT / "src" / "config" / "logging_config.py").read_text(encoding="utf-8")
    )
    logging_src = (REPO_ROOT / "src" / "config" / "logging_config.py").read_text(encoding="utf-8")
    assert "SensitiveQueryLogFilter" not in logging_src
    assert "_SENSITIVE_QUERY_LOG_FILTER" not in logging_src
    assert "install_http_log_sanitizers" in logging_src
    assert logging_tree is not None

    dl_tree = ast.parse(
        (REPO_ROOT / "src" / "dalton" / "download_ticket.py").read_text(encoding="utf-8")
    )
    dl_defined = {
        node.name
        for node in dl_tree.body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "RedactDownloadTicketLogFilter" not in dl_defined
    assert "install_download_ticket_log_filter" not in dl_defined
    assert "build_uvicorn_log_config" not in dl_defined
    assert "build_uvicorn_log_config" not in (REPO_ROOT / "server.py").read_text(encoding="utf-8")
    assert "install_download_ticket_log_filter" not in (
        REPO_ROOT / "src" / "dalton" / "app" / "__init__.py"
    ).read_text(encoding="utf-8")


def test_http_log_filter_kept_on_configure_logging(
    configured_root_handlers: list[logging.Handler],
) -> None:
    from src.config import logging_config
    from src.dalton.deployment_credentials.http_log_filter import HttpUrlQueryStripLogFilter

    assert not hasattr(logging_config, "_SENSITIVE_QUERY_LOG_FILTER")
    for name in ("httpx", "httpx2"):
        assert any(
            isinstance(flt, HttpUrlQueryStripLogFilter)
            for flt in logging.getLogger(name).filters
        )


@pytest.mark.parametrize(
    "param",
    [
        "ticket",
        "token",
        "dl_token",
        "%64l_token",
        "share_token",
        "code",
        "state",
        "req_id",
        "%72eq_id",
        "REQ-ID",
    ],
)
def test_is_credential_param_covers_upstream_and_dalton_extra_names(param: str) -> None:
    assert "req_id" in DALTON_EXTRA_CREDENTIAL_PARAM_NAMES
    assert is_credential_param(param) is True


@pytest.mark.parametrize("param", ["symbol", "limit", "path", "interval", "foo"])
def test_is_credential_param_leaves_benign_params_alone(param: str) -> None:
    assert is_credential_param(param) is False


def test_credential_log_filter_redacts_share_download_websocket_and_mcp_credentials() -> None:
    ws_secret = "eyJ2IjoxLCJzdWIiOiJ1LTEifQ.wsSecretHMAC999"
    dl_secret = "dl1.eyJ1IjoidTEifQ.downloadSecretHMAC888"
    share_secret = "shareSecretTok777XYZ"
    req_secret = "mcpConsentReqSecret666XYZ"

    cred_flt = CredentialLogFilter()

    # 1. WebSocket ticket & token (tuple args & pre-formatted msg)
    for param in ("ticket", "token"):
        rec = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:54321", f"/ws/v1/market-data/aggregates/stock?{param}={ws_secret}&foo=bar"),
            None,
        )
        assert cred_flt.filter(rec) is True
        msg = rec.getMessage()
        assert ws_secret not in msg
        assert f"{param}=***" in msg
        assert "foo=bar" in msg

    rec_ws_pre = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        __file__,
        1,
        f"GET /ws/v1/stream?ticket={ws_secret}&token={ws_secret}",
        (),
        None,
    )
    assert cred_flt.filter(rec_ws_pre) is True
    assert ws_secret not in rec_ws_pre.getMessage()
    assert "ticket=***" in rec_ws_pre.getMessage()
    assert "token=***" in rec_ws_pre.getMessage()

    # 2. Download ticket (redemption route query drop + generic dl_token param)
    assert is_download_ticket_path("/api/v1/dalton/workspace-files/download") is True
    assert is_private("/api/v1/dalton/workspace-files/download", f"dl_token={dl_secret}") is True
    rec_dl_quote = logging.LogRecord(
        "src.server",
        logging.WARNING,
        __file__,
        1,
        'failed GET /api/v1/dalton/workspace-files/download?a=1"2&dl_token=%s',
        (dl_secret,),
        None,
    )
    assert cred_flt.filter(rec_dl_quote) is True
    assert dl_secret not in rec_dl_quote.getMessage()
    assert "?" not in rec_dl_quote.getMessage()

    assert dl_secret not in redact_query(f"dl_token={dl_secret}&foo=bar")
    assert redact_query(f"dl_token={dl_secret}&foo=bar") == "dl_token=***&foo=bar"
    assert redact_query(f"%64l_token={dl_secret}&foo=bar") == "%64l_token=***&foo=bar"

    # 3. Share tokens (API path, /s/, /a/, /og-meta?path=, and ?share_token=)
    for target in (
        f"/api/v1/public/shared/{share_secret}/files/download?path=a.csv",
        f"/s/{share_secret}",
        f"/a/{share_secret}",
        f"/api/v1/public/og-meta?path=/s/{share_secret}",
        f"/api/v1/public/export?share_token={share_secret}&view=1",
    ):
        rec_share_cred = logging.LogRecord(
            "src.server", logging.INFO, __file__, 1, "handling %s", (target,), None
        )
        assert cred_flt.filter(rec_share_cred) is True
        assert share_secret not in rec_share_cred.getMessage()

    # 4. MCP OAuth consent req_id (Dalton-unique supplementary credential param)
    assert req_secret not in redact_credentials(f"/oauth/mcp/consent?req_id={req_secret}&keep=1")
    assert "req_id=***" in redact_credentials(f"/oauth/mcp/consent?req_id={req_secret}&keep=1")
    assert req_secret not in redact_dalton_log_text(f"/api/v1/oauth/mcp/consent/{req_secret}")


def test_access_log_query_filter_redacts_share_download_websocket_and_mcp_credentials() -> None:
    ws_secret = "eyJ2IjoxLCJzdWIiOiJ1LTEifQ.wsSecretHMAC999"
    dl_secret = "dl1.eyJ1IjoidTEifQ.downloadSecretHMAC888"
    share_secret = "shareSecretTok777XYZ"
    req_secret = "mcpConsentReqSecret666XYZ"

    access_flt = AccessLogQueryFilter()

    for param in ("ticket", "token"):
        rec = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:54321", f"/ws/v1/market-data/aggregates/stock?{param}={ws_secret}&foo=bar"),
            None,
        )
        assert access_flt.filter(rec) is True
        msg = rec.getMessage()
        assert ws_secret not in msg
        assert f"{param}=***" in msg
        assert "foo=bar" in msg

    for target in (
        f"/api/v1/dalton/workspace-files/download?dl_token={dl_secret}&extra=1",
        f"/api/v1/dalton/workspace-files/download?%64l_token={dl_secret}&extra=1",
    ):
        rec_dl = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", target, "1.1", 200),
            None,
        )
        assert access_flt.filter(rec_dl) is True
        assert dl_secret not in rec_dl.getMessage()
        assert "?" not in rec_dl.args[2]

    for target in (
        f"/api/v1/public/shared/{share_secret}/files/download?path=a.csv",
        f"/s/{share_secret}",
        f"/a/{share_secret}",
        f"/api/v1/public/og-meta?path=/s/{share_secret}",
        f"/api/v1/public/export?share_token={share_secret}&view=1",
        f"/oauth/mcp/consent?req_id={req_secret}",
        f"/api/v1/oauth/mcp/consent/{req_secret}",
    ):
        rec_share_acc = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", target, "1.1", 200),
            None,
        )
        assert access_flt.filter(rec_share_acc) is True
        assert share_secret not in rec_share_acc.getMessage()
        assert req_secret not in rec_share_acc.getMessage()


def test_websocket_ticket_and_token_redacted_in_uvicorn_error(
    configured_root_handlers: list[logging.Handler],
) -> None:
    ws_secret = "eyJ2IjoxLCJzdWIiOiJ1LTEifQ.wsSecretHMAC999"
    err_logger = logging.getLogger("uvicorn.error")

    # Tuple-args WebSocket handshake line (uvicorn standard format)
    for param in ("ticket", "token"):
        rec = err_logger.makeRecord(
            err_logger.name,
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:54321", f"/ws/v1/market-data/aggregates/stock?{param}={ws_secret}&foo=bar"),
            None,
        )
        assert err_logger.filter(rec)
        msg = rec.getMessage()
        assert ws_secret not in msg
        assert f"{param}=***" in msg
        assert "foo=bar" in msg

    # Pre-formatted msg with empty args (caught by CredentialLogFilter on uvicorn.error)
    rec_msg = err_logger.makeRecord(
        err_logger.name,
        logging.INFO,
        __file__,
        1,
        f"GET /ws/v1/stream?ticket={ws_secret}&token={ws_secret}",
        (),
        None,
    )
    assert err_logger.filter(rec_msg)
    msg_pre = rec_msg.getMessage()
    assert ws_secret not in msg_pre
    assert "ticket=***" in msg_pre
    assert "token=***" in msg_pre


def test_download_ticket_redacted_in_access_and_root_logs(
    configured_root_handlers: list[logging.Handler],
) -> None:
    dl_secret = "dl1.eyJ1IjoidTEifQ.downloadSecretHMAC888"
    access_logger = logging.getLogger("uvicorn.access")
    (root_handler,) = configured_root_handlers

    # Access log on redemption route drops entire query (plain & percent-encoded)
    for target in (
        f"/api/v1/dalton/workspace-files/download?dl_token={dl_secret}&extra=1",
        f"/api/v1/dalton/workspace-files/download?%64l_token={dl_secret}&extra=1",
    ):
        rec = access_logger.makeRecord(
            access_logger.name,
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", target, "1.1", 200),
            None,
        )
        assert access_logger.filter(rec)
        assert dl_secret not in rec.getMessage()
        assert "?" not in rec.args[2]

    # Root log redacts redemption route (even with raw quotes) and generic ?dl_token=
    rec_root_redemption = logging.LogRecord(
        "src.server",
        logging.WARNING,
        __file__,
        1,
        'failed GET /api/v1/dalton/workspace-files/download?a=1"2&dl_token=%s',
        (dl_secret,),
        None,
    )
    assert root_handler.filter(rec_root_redemption)
    assert dl_secret not in rec_root_redemption.getMessage()

    rec_root_param = logging.LogRecord(
        "src.server",
        logging.INFO,
        __file__,
        1,
        "redirect https://app.example/files?dl_token=%s&foo=bar",
        (dl_secret,),
        None,
    )
    assert root_handler.filter(rec_root_param)
    msg = rec_root_param.getMessage()
    assert dl_secret not in msg
    assert "dl_token=***" in msg
    assert "foo=bar" in msg


def test_share_and_mcp_consent_credentials_redacted_in_access_and_root_logs(
    configured_root_handlers: list[logging.Handler],
) -> None:
    share_secret = "shareSecretTok777XYZ"
    req_secret = "mcpConsentReqSecret666XYZ"
    access_logger = logging.getLogger("uvicorn.access")
    (root_handler,) = configured_root_handlers

    share_targets = (
        f"/api/v1/public/shared/{share_secret}/files/download?path=a.csv",
        f"/s/{share_secret}",
        f"/a/{share_secret}",
        f"/api/v1/public/og-meta?path=/s/{share_secret}",
        f"/api/v1/public/export?share_token={share_secret}&view=1",
    )
    for target in share_targets:
        rec_access = access_logger.makeRecord(
            access_logger.name,
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:1", "GET", target, "1.1", 200),
            None,
        )
        assert access_logger.filter(rec_access)
        assert share_secret not in rec_access.getMessage()

        rec_root = logging.LogRecord(
            "src.server",
            logging.INFO,
            __file__,
            1,
            "handling %s",
            (target,),
            None,
        )
        assert root_handler.filter(rec_root)
        assert share_secret not in rec_root.getMessage()

    # Dalton-unique MCP consent req_id (both query param and path segment)
    for target in (
        f"/oauth/mcp/consent?req_id={req_secret}",
        f"/api/v1/oauth/mcp/consent/{req_secret}",
        f"https://app.example/custom?req_id={req_secret}&keep=1",
    ):
        rec_root = logging.LogRecord(
            "src.server",
            logging.INFO,
            __file__,
            1,
            "consent %s",
            (target,),
            None,
        )
        assert root_handler.filter(rec_root)
        msg = rec_root.getMessage()
        assert req_secret not in msg

    # Verify standalone upstream filters directly
    for flt in (AccessLogQueryFilter(), CredentialLogFilter()):
        rec = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:1", f"/ws/v1/stream?ticket={share_secret}&req_id={req_secret}"),
            None,
        )
        assert flt.filter(rec) is True
        out = rec.getMessage()
        assert share_secret not in out
        assert req_secret not in out
