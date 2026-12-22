"""Shared test helper to stub an empty ``dalton_member_removals`` ledger."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import create_autospec

import pytest


@contextmanager
def empty_member_removal_ledger_scope(request: pytest.FixtureRequest) -> Iterator[None]:
    """Stub empty removal ledger reads unless marked ``real_member_removal_ledger``."""
    from src.dalton.services import member_removal_state as removal_state

    removal_state.reset_member_removal_cache_for_test()
    with pytest.MonkeyPatch.context() as mp:
        if not request.node.get_closest_marker("real_member_removal_ledger"):
            from src.dalton.database import member_removals as member_removals_db

            mp.setattr(
                member_removals_db,
                "get_active_removal_state",
                create_autospec(
                    member_removals_db.get_active_removal_state,
                    return_value=(None, None),
                ),
            )
            mp.setattr(
                member_removals_db,
                "get_active_removal_phase",
                create_autospec(
                    member_removals_db.get_active_removal_phase,
                    return_value=None,
                ),
            )
            mp.setattr(
                member_removals_db,
                "get_active_removal_phase_by_email",
                create_autospec(
                    member_removals_db.get_active_removal_phase_by_email,
                    return_value=None,
                ),
            )
            mp.setattr(
                member_removals_db,
                "list_active_removal_identities",
                create_autospec(
                    member_removals_db.list_active_removal_identities,
                    return_value=(set(), set()),
                ),
            )
            mp.setattr(
                member_removals_db,
                "list_active_member_removals",
                create_autospec(
                    member_removals_db.list_active_member_removals,
                    return_value=[],
                ),
            )
            from contextlib import asynccontextmanager as _acm

            @_acm
            async def _noop_sync_tx(*, user_id: str, email: str | None = None):
                yield None

            mp.setattr(
                removal_state,
                "serialized_auth_sync_tx",
                create_autospec(
                    removal_state.serialized_auth_sync_tx,
                    side_effect=_noop_sync_tx,
                ),
            )
        yield
    removal_state.reset_member_removal_cache_for_test()
