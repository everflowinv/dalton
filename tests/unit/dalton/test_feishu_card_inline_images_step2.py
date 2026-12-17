"""Unit tests for Step 2 (backend Python): Feishu card image preservation, 64B probe, and run images."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton import card_media
from src.dalton.channels.feishu import SENDER as FEISHU_SENDER
from src.dalton.channels.feishu.cards import (
    FEISHU_CARD_MAX_BYTES,
    _GATEWAY_IMG_KEY_PROBE,
    feishu_card_gateway_utf8_bytes,
    feishu_card_serialized_utf8_bytes,
    fit_feishu_card_to_gateway_budget,
)
from src.dalton.database import automation_reports as reports
from src.dalton.database import channel_gateway as cg_db
from src.dalton.log_redaction import DALTON_EXTRA_CREDENTIAL_PARAM_NAMES
from src.dalton.notify import card_validate
from src.dalton.notify import dispatch
from src.dalton.services import card_push, report_delivery
from src.utils.error_text import (
    _CREDENTIAL_NAMES,
    _CREDENTIAL_PARTS,
    is_credential_param,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CREDENTIAL_PARAMS_FIXTURE = (
    REPO_ROOT
    / "integrations"
    / "dalton-channel-gateway"
    / "src"
    / "shared"
    / "credential-params.json"
)

THREAD_UUID = "77777777-7777-4777-8777-777777777777"
RUN_UUID = "11111111-1111-4111-8111-111111111111"
WS_UUID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
AUTO_UUID = "33333333-3333-4333-8333-333333333333"
RESP_IMG = f"private-media/response-images/{THREAD_UUID}/abcdef0123456789/chart.png"


def _make_card(markdown: str, *, title: str = "测试卡片") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "blue",
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": markdown},
            ]
        },
    }


def test_preserve_image_syntax_only_in_feishu_card_paths_not_other_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default rewrite strips `!` (Discord/Weixin/text unchanged); Feishu card path keeps `!` and response-images."""
    monkeypatch.setattr(
        "src.dalton.settings.get_dalton_public_app_url",
        lambda: "https://app.example.com",
    )
    src_md = f"![营收图](charts/rev.png)\n![会话图]({RESP_IMG})\n[普通链接](charts/doc.pdf)"

    # Default (non-Feishu): strips `!` on workspace image and rewrites response-image as workspace file
    default_out = dispatch.rewrite_workspace_links_for_external(
        src_md,
        public_base="https://app.example.com",
        thread_id=THREAD_UUID,
        workspace_id=WS_UUID,
    )
    assert f"[营收图](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Frev.png)" in default_out
    assert "![营收图]" not in default_out
    assert f"![会话图]({RESP_IMG})" not in default_out

    # Feishu card path (preserve_image_syntax=True): keeps `!` and preserves response-image key
    feishu_out = dispatch.rewrite_workspace_links_for_external(
        src_md,
        public_base="https://app.example.com",
        thread_id=THREAD_UUID,
        workspace_id=WS_UUID,
        preserve_image_syntax=True,
    )
    assert f"![营收图](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Frev.png)" in feishu_out
    assert f"![会话图]({RESP_IMG})" in feishu_out
    assert f"[普通链接](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Fdoc.pdf)" in feishu_out
    assert "![普通链接]" not in feishu_out

    # extract_card_sections preserves `!` and response-images, while extract_summary_lines keeps old behavior
    sections = dispatch.extract_card_sections(
        f"## 结论\n{src_md}",
        thread_id=THREAD_UUID,
        workspace_id=WS_UUID,
        public_base="https://app.example.com",
    )
    joined_card = "\n".join(body for _, body in sections)
    assert f"![营收图](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Frev.png)" in joined_card
    assert f"![会话图]({RESP_IMG})" in joined_card

    summary_lines = dispatch.extract_summary_lines(
        f"## 结论\n{src_md}",
        thread_id=THREAD_UUID,
        workspace_id=WS_UUID,
        public_base="https://app.example.com",
    )
    joined_summary = "\n".join(summary_lines)
    assert "![营收图]" not in joined_summary
    assert f"![会话图]({RESP_IMG})" not in joined_summary


def test_scan_string_allows_response_images_only_in_feishu_card_markdown_nodes() -> None:
    """Plain text report, failure_text, and non-markdown card fields still reject response-images."""
    # Plain text & failure_text reject response-images
    assert reports._scan_string(f"![图]({RESP_IMG})", url_key=False) == "invalid_card"

    # Feishu card markdown node allows response-images
    ok_card = _make_card(f"![图]({RESP_IMG})")
    assert reports._validate_card(ok_card, FEISHU_SENDER) is None

    # Non-markdown node (header title / div lark_md) still rejects response-images
    bad_header_card = _make_card("正文", title=f"![图]({RESP_IMG})")
    assert reports._validate_card(bad_header_card, FEISHU_SENDER) == "invalid_card"

    bad_div_card = _make_card("正文")
    bad_div_card["body"]["elements"].append(
        {"tag": "div", "text": {"tag": "lark_md", "content": f"![图]({RESP_IMG})"}}
    )
    assert reports._validate_card(bad_div_card, FEISHU_SENDER) == "invalid_card"

    # Raw local workspace paths are still rejected even in markdown nodes
    bad_local_card = _make_card("![图](charts/raw.png)")
    assert reports._validate_card(bad_local_card, FEISHU_SENDER) == "invalid_card"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["regular", "home", "origin_automation"])
async def test_check_card_push_preserves_workspace_and_response_images_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Real card_push.check_card_push accepts both response-images and rewritten workspace images."""
    monkeypatch.setattr(
        "src.dalton.settings.get_dalton_public_app_url",
        lambda: "https://app.example.com",
    )
    monkeypatch.setattr(
        card_push,
        "card_sender_for",
        create_autospec(card_push.card_sender_for, return_value=FEISHU_SENDER),
    )
    monkeypatch.setattr(
        report_delivery,
        "_require_internal_or_admin",
        create_autospec(report_delivery._require_internal_or_admin, return_value="internal"),
    )
    monkeypatch.setattr(
        report_delivery,
        "load_target_check_context",
        create_autospec(report_delivery.load_target_check_context, return_value=object()),
    )
    checked_target = report_delivery.CheckedTarget(
        canonical="feishu:chat:oc_grp_1",
        kind="group",
        label="投研群",
    )
    monkeypatch.setattr(
        report_delivery,
        "check_target_for_sender",
        create_autospec(report_delivery.check_target_for_sender, return_value=checked_target),
    )
    if case == "origin_automation":
        monkeypatch.setattr(
            report_delivery,
            "_load_automation_for_actor",
            create_autospec(
                report_delivery._load_automation_for_actor,
                return_value={
                    "automation_id": AUTO_UUID,
                    "user_id": "user-alice",
                    "scope": "personal",
                    "report_targets": ["feishu:chat:oc_grp_1"],
                },
            ),
        )

    card = _make_card(
        f"分析结论\n\n![会话图]({RESP_IMG})\n\n![沙箱图](charts/a.png)"
    )
    res = await card_push.check_card_push(
        sender_user_id="user-alice",
        thread_id=THREAD_UUID,
        targets=["feishu:chat:oc_grp_1"],
        cards=[card],
        workspace_id=None if case == "home" else WS_UUID,
        origin_automation_id=AUTO_UUID if case == "origin_automation" else None,
    )
    assert isinstance(res, card_push.CheckedCardPush)
    saved_md = res.cards[0]["body"]["elements"][0]["content"]
    assert f"![会话图]({RESP_IMG})" in saved_md
    assert f"![沙箱图](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Fa.png)" in saved_md


def test_unified_64_byte_probe_in_card_validate_prepare_batch_and_summary_budget() -> None:
    """64-byte probe reserves space in card_validate, prepare_card_batch, and dispatch summary card."""
    assert len(_GATEWAY_IMG_KEY_PROBE.encode("utf-8")) == 64

    # Build a card whose raw JSON is under 30,720 bytes, but with 30 short-path images
    # expanding to 64-byte img_keys pushes it over FEISHU_CARD_MAX_BYTES.
    imgs = "\n".join(f"![i{idx}](a.png)" for idx in range(30))
    # Fill padding so raw JSON is ~29,800 bytes (< 30,720) while probed JSON is > 31,000 (> 30,720)
    filler = "x" * 28_900
    over_card = _make_card(f"{filler}\n\n{imgs}")
    raw_bytes = feishu_card_serialized_utf8_bytes(over_card)
    probed_bytes = feishu_card_gateway_utf8_bytes(over_card)
    assert raw_bytes < FEISHU_CARD_MAX_BYTES
    assert probed_bytes > FEISHU_CARD_MAX_BYTES

    # card_validate catches it using the 64-byte probe
    errs = card_validate.validate_feishu_card(over_card, normalize=False)
    assert any(e.issue == "card_too_large" for e in errs)

    # A card that passes the 64-byte probe stays <= 30,720 bytes after replacing with
    # either a real ~52-byte img_key or a <=64-byte fallback string.
    safe_filler = "x" * 27_500
    safe_card = _make_card(f"{safe_filler}\n\n{imgs}")
    assert feishu_card_gateway_utf8_bytes(safe_card) <= FEISHU_CARD_MAX_BYTES
    assert card_validate.validate_feishu_card(safe_card, normalize=False) == []

    real_img_key = "img_v3_0293_4a8b1c2d-9e8f-4a1b-8c2d-0123456789ab"
    assert len(real_img_key.encode("utf-8")) <= 64
    replaced_md = safe_card["body"]["elements"][0]["content"]
    for idx in range(30):
        replaced_md = replaced_md.replace(f"![i{idx}](a.png)", f"![i{idx}]({real_img_key})")
    sent_card = _make_card(replaced_md)
    assert len(json.dumps(sent_card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= FEISHU_CARD_MAX_BYTES

    # fit_feishu_card_to_gateway_budget trims an oversized summary card
    fitted = fit_feishu_card_to_gateway_budget(over_card)
    assert feishu_card_gateway_utf8_bytes(fitted) <= FEISHU_CARD_MAX_BYTES

    # prepare_card_batch splits multi-element cards whose probed size exceeds FEISHU_CARD_MAX_BYTES
    split_card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": "分卡测试"}, "template": "blue"},
        "body": {
            "elements": [
                {"tag": "markdown", "content": "a" * 14_500 + "\n" + "\n".join(f"![p{i}](https://app.example.com/a.png)" for i in range(15))},
                {"tag": "hr"},
                {"tag": "markdown", "content": "b" * 14_500 + "\n" + "\n".join(f"![q{i}](https://app.example.com/b.png)" for i in range(15))},
            ]
        },
    }
    assert feishu_card_gateway_utf8_bytes(split_card) > FEISHU_CARD_MAX_BYTES
    stored, err = reports.prepare_card_batch([split_card], FEISHU_SENDER)
    assert err is None and stored is not None
    assert len(stored) >= 2
    assert all(feishu_card_gateway_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES for c in stored)


@pytest.mark.asyncio
async def test_update_inbound_progress_returns_resolved_run_images_even_without_unresolved() -> None:
    """update_inbound_progress returns replay_facts images for every run with effective_run_id."""
    class _FakeCursor:
        def __init__(self) -> None:
            self._last_sql = ""

        async def __aenter__(self) -> "_FakeCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            self._last_sql = " ".join(str(sql).split())

        async def fetchone(self) -> dict[str, Any] | None:
            s = self._last_sql
            if "AS in_flight" in s:
                return {"in_flight": False}
            if "AS has_unknown_text" in s:
                return {"has_unknown_text": False}
            if "AS cnt" in s:
                return {"cnt": 1}
            if "AS unresolved_current_agent_sends" in s:
                return {
                    "has_delivered_current_agent_send": True,
                    "has_delivered_current_files_only": False,
                    "has_failed_current_agent_send": False,
                    "has_unresolved_current_agent_send_images": False,
                    "unresolved_current_agent_sends": [],
                }
            if "replay_facts -> 'images'" in s:
                return {
                    "images": {"charts/a.png": RESP_IMG},
                    "images_by_message": {"msg-1": {"charts/a.png": RESP_IMG}},
                }
            if "subscription_fallback" in s:
                return {"subscription_fallback": None}
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _FakeConn:
        def cursor(self, **kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield self

    res = await cg_db.update_inbound_progress(
        run_id=RUN_UUID,
        conn=_FakeConn(),
    )
    assert res["ok"] is True
    assert res["has_unresolved_current_agent_send_images"] is False
    assert res["resolved_run_images"] == {"charts/a.png": RESP_IMG}
    assert res["resolved_run_images_by_message"] == {"msg-1": {"charts/a.png": RESP_IMG}}


def test_reference_style_images_stay_plain_text_without_probe() -> None:
    """Reference-style images (`![a][r]` + `[b][r]`) are never probed or promoted to inline images."""
    md = "![a][r] 与 [b][r]\n\n[r]: https://app.example.com/chat/t/tid?file=charts%2Fref.png"
    card = _make_card(md)
    # No inline image -> probed byte size equals raw serialized byte size (no 64B probe applied)
    assert feishu_card_gateway_utf8_bytes(card) == feishu_card_serialized_utf8_bytes(card)

    # Sandbox link rewriting with preserve_image_syntax=True does not promote `![a][r]` to inline `![...](...)`
    rewritten = dispatch.rewrite_workspace_links_for_external(
        "![a][r] 与 [b][r]\n\n[r]: charts/ref.png",
        public_base="https://app.example.com",
        thread_id=THREAD_UUID,
        workspace_id=WS_UUID,
        preserve_image_syntax=True,
    )
    assert "![a](" not in rewritten
    assert f"[a](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Fref.png)" in rewritten
    assert f"[b](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Fref.png)" in rewritten


def test_link_b_owner_dm_summary_card_uses_canonical_thread_uuid_for_images_and_handle_for_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner DM summary cards emit canonical thread UUID on image refs so card_media accepts them."""
    monkeypatch.setattr(
        "src.dalton.settings.get_dalton_public_app_url",
        lambda: "https://app.example.com",
    )
    classification = dispatch.NotifyClassification(
        category="daily_summary",
        label_zh="每日总结",
        scope="Home",
    )
    dm_card = dispatch.build_feishu_notify_card(
        classification,
        final_text="## 结论\n详见 [完整报告](results/report.md)\n\n![营收图](charts/rev.png)",
        thread_id=THREAD_UUID,
        thread_handle="daily-brief-handle",
        workspace_id=WS_UUID,
        frontend_base_url="https://app.example.com",
    )
    serialized = json.dumps(dm_card, ensure_ascii=False)
    # Ordinary prose link keeps the owner DM thread handle
    assert (
        "[完整报告](https://app.example.com/chat/t/daily-brief-handle?file=results%2Freport.md)"
        in serialized
    )
    # Preserved image ref uses canonical thread UUID so Step 1 card_media allows it
    assert (
        f"![营收图](https://app.example.com/chat/t/{THREAD_UUID}?file=charts%2Frev.png)"
        in serialized
    )
    ws_paths, _resp_keys = card_media.extract_card_image_refs(
        dm_card,
        bound_thread_id=THREAD_UUID,
        bound_workspace_id=WS_UUID,
    )
    assert "charts/rev.png" in ws_paths


def test_credential_params_shared_fixture_matches_python_truth() -> None:
    """Shared JSON fixture matches src/utils/error_text.py and src/dalton/log_redaction.py."""
    fixture = json.loads(CREDENTIAL_PARAMS_FIXTURE.read_text(encoding="utf-8"))
    expected_names = set(_CREDENTIAL_NAMES) | set(DALTON_EXTRA_CREDENTIAL_PARAM_NAMES)
    assert set(fixture["credential_names"]) == expected_names
    assert list(fixture["credential_parts"]) == list(_CREDENTIAL_PARTS)
    for param_name, expected in fixture["cases"]:
        assert is_credential_param(param_name) is expected, (
            f"Mismatch for {param_name!r}: expected {expected}"
        )
