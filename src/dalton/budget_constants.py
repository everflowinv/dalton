"""Single source of truth for Dalton local-budget constants and cap validation.

Stdlib-only sibling of ``src.dalton.profile`` / ``src.dalton.sec_identity`` so
config loading, the budget gate, storage helpers, and standalone verification
scripts (``scripts/dalton/realrun/g1_budget.py``) read the exact same values
and validation rule without duplicating literals or importing heavy app
dependencies.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

BUDGET_RESERVE_CHUNK_USD: float = 1.00
BUDGET_ADMISSION_FLOOR_USD: float = 0.25
BUDGET_LEASE_TTL_SECONDS: int = 300

_UNSET = object()
_DAILY_CAP_QUANTUM = Decimal("0.000001")
_DAILY_CAP_MAX_EXCLUSIVE = Decimal("1000000")


class BudgetCapValidationError(ValueError):
    """Raised when a daily USD cap fails shared range or precision validation (HTTP 422)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_daily_cap_usd(
    value: Any,
    *,
    field_name: str,
    is_set: bool = True,
) -> Any:
    """Validate and quantize daily USD caps in one place.

    Distinguishes three cases:
    - Omitted (``not is_set`` or ``value is _UNSET``) -> returns ``_UNSET``
    - Explicit null (``value is None``) -> returns ``None``
    - Numeric value -> finite non-negative ``Decimal`` quantized to 6 decimal places
      (``NUMERIC(12, 6)``), strictly below 1,000,000 USD, rejecting positive values
      that underflow to 0 after quantization (e.g. ``0.0000004``).
    """
    if not is_set or value is _UNSET:
        return _UNSET
    if value is None:
        return None
    if isinstance(value, bool):
        raise BudgetCapValidationError(
            "invalid_budget_value",
            f"{field_name} must be a finite non-negative number.",
        )
    try:
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, str):
            dec = Decimal(value.strip())
        else:
            dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BudgetCapValidationError(
            "invalid_budget_value",
            f"{field_name} must be a finite non-negative number.",
        ) from exc
    if dec.is_nan() or dec.is_infinite() or dec < Decimal("0"):
        raise BudgetCapValidationError(
            "invalid_budget_value",
            f"{field_name} must be a finite non-negative number.",
        )
    if dec >= _DAILY_CAP_MAX_EXCLUSIVE:
        raise BudgetCapValidationError(
            "budget_cap_too_large",
            f"{field_name} must be less than 1,000,000 USD.",
        )
    try:
        quantized = dec.quantize(_DAILY_CAP_QUANTUM)
    except InvalidOperation as exc:
        raise BudgetCapValidationError(
            "invalid_budget_value",
            f"{field_name} must be a finite non-negative number.",
        ) from exc
    if dec > Decimal("0") and quantized == Decimal("0"):
        raise BudgetCapValidationError(
            "budget_cap_too_small",
            f"{field_name} is below the minimum of $0.000001.",
        )
    if quantized >= _DAILY_CAP_MAX_EXCLUSIVE:
        raise BudgetCapValidationError(
            "budget_cap_too_large",
            f"{field_name} must be less than 1,000,000 USD.",
        )
    return quantized
