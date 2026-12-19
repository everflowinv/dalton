"""Dalton-specific ``CreditLease`` subclass with per-call credential-scope enforcement.

Keeps upstream ``harness.agent.middleware.credit_gate`` free of Dalton fields and
branching while supporting:
- Per-call credential ownership checks (using the actual client in ``awrap_model_call``)
  so a personal API cap denial blocks ONLY priced personal API calls, and a team cash
  denial blocks ONLY team-credential calls, even when main agent and subagents share
  one lease.
- Zero-cap personal API enforcement on the very first priced personal call.
- No 5-second background DB polling on pure-personal turns (personal OAuth, unpriced
  personal BYOK, or idle personal BYOK).
- Strictly upstream ``CreditGatePort.acquire`` protocol parameters (per-call Dalton
  mode & personal spend ride a Dalton ContextVar into ``LocalBudgetPort``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from langgraph.types import interrupt

from harness.agent.middleware.credit_gate import (
    DEFAULT_STOP_MESSAGE,
    CreditGateState,
    CreditLease,
    CreditStopError,
    LeaseVerdict,
    build_pause_payload,
)
from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.port import port_acquire_context

logger = logging.getLogger(__name__)


def _member_personal_api_usd(member: CreditGateState) -> Decimal:
    tracker = getattr(member, "tracker", None)
    fn = getattr(tracker, "personal_api_usd_total", None)
    if not callable(fn):
        return Decimal("0")
    try:
        val = fn()
        return val if isinstance(val, Decimal) else Decimal(str(val))
    except Exception:
        return Decimal("0")


@dataclass(eq=False)
class DaltonCreditLease(CreditLease):
    """Local budget lease supporting independent team-cash and personal-API enforcement."""

    credential_scope: Optional[str] = None
    enforce_team_cash: bool = True
    personal_api_denial: Optional[dict] = None
    _retired_personal_api_usd: Decimal = Decimal("0")
    _last_checked_personal_usd: Decimal = Decimal("0")
    _personal_cap_checked_once: bool = False

    def tracker_credits(self, tracker: Any) -> float:
        """Meter team cash USD (platform + team BYOK, excluding OAuth & personal) in credits."""
        return tracker.cash_usd_total() * USD_TO_CREDITS_RATE

    @property
    def defers_stop_to_model_call(self) -> bool:
        """Non-unattended Dalton runs inspect each model call's actual post-fallback client."""
        return not self.is_unattended_fallback

    def _is_pure_personal_idle(self) -> bool:
        return not self.is_unattended_fallback and (
            not self.enforce_team_cash
            or (
                self.credential_scope == "personal"
                and self.spend() <= 0.0
                and self._lease_deadline <= 0.0
                and self.denial is None
            )
        )

    def _build_pause_payload_for(self, denial: dict[str, Any]) -> dict[str, Any]:
        """Reuse upstream ``build_pause_payload`` without duplicating pause payload shape."""
        prev = self.denial
        self.denial = denial
        try:
            return build_pause_payload(self)
        finally:
            self.denial = prev

    def personal_api_spend_usd(self) -> Decimal:
        """Whole turn's cumulative priced personal BYOK spend in exact USD."""
        return self._retired_personal_api_usd + sum(
            (_member_personal_api_usd(m) for m in tuple(self._members)),
            Decimal("0"),
        )

    async def leave(self, member: CreditGateState) -> None:
        async with self._lock:
            if member in self._members:
                self._members.discard(member)
                self._retired_credits += member.spend()
                self._retired_personal_api_usd += _member_personal_api_usd(member)
            if self._members:
                return
        await super().leave(member)

    def should_stop(self, spent: float) -> bool:
        """Team stop decision for ``credit_stops()`` and unattended fallback."""
        if self.credential_scope == "personal" and not self.is_unattended_fallback:
            return False
        return super().should_stop(spent)

    def _start_refresher(self) -> None:
        if not self.enforce_team_cash and not self.is_unattended_fallback:
            return
        super()._start_refresher()

    async def _refresh_loop(self) -> None:
        if self._is_pure_personal_idle():
            await self._poll_forever(self._tick, f"lease {self.run_ref}")
            return
        await super()._refresh_loop()

    async def _tick(self) -> None:
        if self._is_pure_personal_idle():
            return
        await super()._tick()

    async def _acquire_personal_api(self, personal_usd: Decimal) -> Optional[LeaseVerdict]:
        try:
            with port_acquire_context(
                mode="personal_api",
                personal_api_spent_usd=personal_usd,
            ):
                return await self.port.acquire(
                    self.recorded_as,
                    self.run_ref,
                    0.0,
                    self.rate_multiplier(),
                    self.is_byok,
                )
        except Exception:
            logger.warning(
                "[CreditGate] personal API budget check failed for %s; failing open",
                self.run_ref,
                exc_info=True,
            )
            return None

    async def enforce_before_model_call(
        self,
        gate: CreditGateState,
        model_client: Any,
    ) -> None:
        """Check only the quota pool matching *this* call's actual post-fallback LLM client."""
        if self.dormant_until_cash_fallback and not self.is_unattended_fallback:
            return
        if self.is_unattended_fallback:
            # Checked again at the send itself (not only at the model boundary in
            # credit_gate.abefore_model): a subagent sharing this lease can push the
            # spend to the ceiling between the two, and a cash call must not go out then.
            spent = self.spend()
            if self.denial is None and (
                spent >= self.ceiling_credits or self.ceiling_credits <= 0.0
            ):
                await self.ensure_covered(spent)
                spent = self.spend()
            if not super().should_stop(spent):
                return
            denial = self.denial or {}
            raise CreditStopError(denial.get("message") or DEFAULT_STOP_MESSAGE)

        from src.dalton.budget.gate import admission_info_for_client

        call_info = admission_info_for_client(model_client)

        if call_info.credential_scope == "personal":
            # Personal OAuth and unpriced personal BYOK are exempt from all caps.
            if call_info.billing_type != "byok" or not call_info.priced:
                return
            async with self._renew_lock:
                cur_personal_usd = self.personal_api_spend_usd()
                if self.personal_api_denial is None and (
                    not self._personal_cap_checked_once
                    or cur_personal_usd > self._last_checked_personal_usd
                ):
                    self._personal_cap_checked_once = True
                    self._last_checked_personal_usd = cur_personal_usd
                    verdict = await self._acquire_personal_api(cur_personal_usd)
                    if verdict is not None and not verdict.granted:
                        self.personal_api_denial = verdict.quota or {}
            if self.personal_api_denial is not None:
                denial = self.personal_api_denial
                if gate.kind == "task":
                    raise CreditStopError(denial.get("message") or DEFAULT_STOP_MESSAGE)
                interrupt(self._build_pause_payload_for(denial))
            return

        # Team credential call: only team cash/task caps apply (never personal_api_denial).
        if not self.enforce_team_cash:
            return
        spent = self.spend()
        # A personal-primary turn skipped team admission and background priming; acquire once
        # when it first switches to a team credential (e.g. fallback or team subagent).
        # Ordinary team turns rely solely on the background refresher (no sync ensure_covered).
        if (
            self.credential_scope == "personal"
            and self._lease_deadline <= 0.0
            and self.denial is None
        ):
            await self.ensure_covered(spent)
            spent = self.spend()
        if not super().should_stop(spent):
            return
        denial = self.denial or {}
        if gate.kind == "task" or denial.get("is_unattended_fallback"):
            raise CreditStopError(denial.get("message") or DEFAULT_STOP_MESSAGE)
        logger.info(
            "[CreditGate] pausing run %s: spent=%.2f ceiling=%.2f",
            gate.run_ref,
            spent,
            self.ceiling_credits,
        )
        interrupt(build_pause_payload(self))
