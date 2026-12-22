"""Dalton Web Push notifications (iPhone Home Screen PWA & desktop browsers)."""

from __future__ import annotations

DALTON_WEB_PUSH_HOOK = "dalton_web_push"


def register_outbox_executor() -> None:
    from src.dalton.web_push import notify

    notify.register_outbox_executors()


__all__ = ["DALTON_WEB_PUSH_HOOK", "register_outbox_executor"]
