"""Feishu mail proxy reason-code allowlist and RetryableMessageError tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts"


def _load_module(name: str, path: Path) -> Any:
    if path.parent == RUNTIME_SCRIPTS_DIR and str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("proxy_reply", "expected_code"),
    [
        ({"ok": False, "status": 403, "feishu_code": 99991672, "code": "feishu_upstream_error"}, "feishu_99991672"),
        ({"ok": False, "status": 403, "feishu_code": None, "code": "feishu_upstream_error"}, "http_403"),
        ({"ok": False, "status": 403, "feishu_code": -1, "code": "feishu_upstream_error"}, "http_403"),
        (
            {"ok": False, "status": 502, "feishu_code": -1, "code": "feishu_upstream_error", "detail": "URLError"},
            "http_502",
        ),
        ({"ok": False, "status": 400, "code": "invalid_params"}, "invalid_params"),
        ({"ok": False, "status": 403, "code": "mailbox_not_allowed"}, "mailbox_not_allowed"),
        ({"ok": False, "status": 401, "code": "feishu_20024"}, "feishu_20024"),
        ({"ok": False, "code": "fm-secret-id-1"}, "get_message_failed"),
        ({"ok": False, "status": 403, "code": "fm-secret-id-1"}, "get_message_failed"),
        ({"ok": False, "code": "bad subject SECRET body"}, "get_message_failed"),
    ],
)
def test_proxy_client_get_message_uses_proxy_reason_allowlist(
    proxy_reply: dict[str, Any], expected_code: str
) -> None:
    fmi = _load_module("test_fmi_l602_rc", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    codes_mod = _load_module("test_codes_l602_rc", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    assert (
        Path(fmi._is_proxy_reason_code.__code__.co_filename).resolve()
        == Path(codes_mod.is_proxy_reason_code.__code__.co_filename).resolve()
    )

    client = fmi.FeishuMailProxyClient({"has_user_mailbox": True, "uds_socket_path": "/nonexistent"})
    client.call = create_autospec(client.call, return_value=proxy_reply)

    with pytest.raises(fmi.RetryableMessageError) as ei:
        client.get_message("user", "fm-secret-id-1")

    assert ei.value.reason_code == expected_code
    assert fmi.read_error_code_for_exception(ei.value) == expected_code
    assert "SECRET" not in str(ei.value)
    assert "fm-secret-id-1" not in str(ei.value)


def test_retryable_message_error_does_not_turn_exception_text_into_reason_code() -> None:
    fmi = _load_module("test_fmi_l602_exc", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    exc_text_only = fmi.RetryableMessageError("fm-secret-id-1")
    assert exc_text_only.reason_code is None
    assert fmi.read_error_code_for_exception(exc_text_only) == "read_failed"

    exc_bad_code = fmi.RetryableMessageError("err", reason_code="fm-secret-id-1")
    assert exc_bad_code.reason_code is None
    assert fmi.read_error_code_for_exception(exc_bad_code) == "read_failed"

    for parser_code in (
        "missing_internal_date",
        "empty_body",
    ):
        exc_ok = fmi.RetryableMessageError(parser_code, reason_code=parser_code)
        assert exc_ok.reason_code == parser_code
        assert fmi.read_error_code_for_exception(exc_ok) == parser_code
