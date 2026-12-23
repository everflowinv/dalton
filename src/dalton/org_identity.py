"""Dalton member roster mapped onto upstream organization identity.

The entire Dalton deployment acts as a single organization (``dalton-org``)
whenever multi-user auth (``supabase`` or ``local``) is active:

- ``admin`` and ``internal`` members belong to the organization.
- ``external`` members, the company system user and the deployment's own
  account (``LOCAL_DEV_USER_ID``, which scheduled market briefs run as) do not.
- Single-user OSS mode keeps the door shut with zero DB reads.

Removed users are classified strictly from ``dalton_member_removals``'s
``previous_tier`` (read from the same 5s fenced cache as the removal phase),
never from the deleted role row.
"""

from __future__ import annotations

import logging
from types import MappingProxyType
from typing import TYPE_CHECKING

from src.config.env import LOCAL_DEV_USER_ID
from src.dalton import settings as dalton_settings
from src.dalton.company_identity import is_company_system_user
from src.server.services.account_contract import NO_ORG, Account, Org

if TYPE_CHECKING:
    from src.server.services.account import Standing

logger = logging.getLogger(__name__)

DALTON_ORG_ID = "dalton-org"
_ORG_TIERS = frozenset({"admin", "internal"})


def has_no_org_account(uid: str) -> bool:
    """True for the company system user and the local machine account, which belong to no org."""
    if is_company_system_user(uid) or uid == LOCAL_DEV_USER_ID:
        return True
    return False


def is_dalton_org_identity_active() -> bool:
    """Whether Dalton's member roster provides the deployment organization."""
    return dalton_settings.is_dalton_multiuser_auth_enabled()


def _org_standing(*, suspended: bool, admin: bool = False) -> Standing:
    from src.server.services.account import Standing

    org = Org(
        id=DALTON_ORG_ID,
        name=dalton_settings.get_brand_name(),
        suspended=suspended,
        admin=admin,
    )
    account = Account(
        org=org,
        features=MappingProxyType({"teams": True, "org_library": True}),
        teams=(),
    )
    return Standing(account, account)


async def read_dalton_standing(
    user_id: str,
    *,
    recheck: bool = False,
) -> Standing:
    """Resolve ``user_id``'s upstream ``Standing`` from Dalton's roster.

    Order and failure semantics (design §2.2):
    1. Gate off (single-user OSS), company system user or the deployment's own account
       -> ``Standing(NO_ORG, NO_ORG)`` with zero DB reads.
    2. Removal ledger (single cached ``(phase, previous_tier)`` read):
       - DB error -> ``Standing(None, None)``.
       - Removed ``admin``/``internal`` -> suspended org standing (no role query).
       - Removed ``external`` (or non-internal ``previous_tier``) -> ``Standing(NO_ORG, NO_ORG)``.
    3. Active role tier:
       - ``classify_owner_tier``, skipping its cache when ``recheck=True``.
       - ``external`` -> ``Standing(NO_ORG, NO_ORG)``.
       - ``admin``/``internal`` -> active org standing (``admin=(tier == "admin")``).
       - DB error or ``unknown`` -> ``Standing(None, None)``.
    """
    from src.server.services.account import Standing

    if not is_dalton_org_identity_active():
        return Standing(NO_ORG, NO_ORG)

    uid = str(user_id or "").strip()
    if has_no_org_account(uid):
        return Standing(NO_ORG, NO_ORG)
    if not uid:
        return Standing(None, None)

    try:
        from src.dalton.services.member_removal_state import (
            get_user_active_removal_state,
        )

        phase, previous_tier = await get_user_active_removal_state(
            uid, bypass_cache=recheck
        )
    except Exception as exc:
        logger.warning(
            "[org_identity] removal ledger read failed for user_id=%s (unknown): %s",
            uid,
            type(exc).__name__,
        )
        return Standing(None, None)

    if phase is not None:
        if previous_tier in _ORG_TIERS:
            return _org_standing(suspended=True, admin=False)
        return Standing(NO_ORG, NO_ORG)

    try:
        from src.dalton.access_tiers import classify_owner_tier

        tier = await classify_owner_tier(uid, bypass_cache=recheck)
    except Exception as exc:
        logger.warning(
            "[org_identity] role lookup failed for user_id=%s (unknown): %s",
            uid,
            type(exc).__name__,
        )
        return Standing(None, None)

    if tier == "external":
        return Standing(NO_ORG, NO_ORG)
    if tier in _ORG_TIERS:
        return _org_standing(suspended=False, admin=(tier == "admin"))
    return Standing(None, None)
