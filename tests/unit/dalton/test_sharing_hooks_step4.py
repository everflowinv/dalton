"""Step 4 regression tests for ``sharing_hooks.authorize_colleague_workspace_write``."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks


def _set_profile_mode(
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: str = "core",
    auth_mode: str = "local",
    colleague_sharing: bool = False,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", profile)
    monkeypatch.setenv("APP_ENV", "" if profile == "everflow" else profile)
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "1" if colleague_sharing else "0")


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_owner_fast_path_skips_require_workspace_access(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=True)
    ws = {"workspace_id": "ws-a", "user_id": "owner-a"}
    rwa_stub = create_autospec(dalton_sharing.require_workspace_access, return_value=ws)
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", rwa_stub)

    await sharing_hooks.authorize_colleague_workspace_write(ws, "ws-a", "owner-a")
    await sharing_hooks.authorize_colleague_workspace_write(
        ws, "ws-a", "owner-a", wrap_as_value_error=True
    )
    rwa_stub.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
@pytest.mark.parametrize(
    "shared,caller_tier,expected_status",
    [
        (True, "internal", None),
        (False, "internal", 404),
        (True, "external", 404),
    ],
)
async def test_sharing_on_colleague_write_matrix(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
    shared: bool,
    caller_tier: str,
    expected_status: int | None,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=True)
    ws = {"workspace_id": "ws-b", "user_id": "owner-b", "status": "running", "config": {}}
    monkeypatch.setattr(
        dalton_sharing,
        "require_team_reader",
        create_autospec(dalton_sharing.require_team_reader, return_value="caller-a"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value=caller_tier),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "classify_owner_tier",
        create_autospec(dalton_sharing.classify_owner_tier, return_value="internal"),
    )
    level = "rw" if shared else "hidden"
    monkeypatch.setattr(
        dalton_sharing,
        "get_workspace_sharing",
        create_autospec(
            dalton_sharing.get_workspace_sharing,
            return_value={"shared": shared, "web_access": level, "cos_access": level},
        ),
    )

    if expected_status is None:
        await sharing_hooks.authorize_colleague_workspace_write(ws, "ws-b", "caller-a")
        await sharing_hooks.authorize_colleague_workspace_write(
            ws, "ws-b", "caller-a", wrap_as_value_error=True
        )
    else:
        with pytest.raises(HTTPException) as exc:
            await sharing_hooks.authorize_colleague_workspace_write(ws, "ws-b", "caller-a")
        assert exc.value.status_code == expected_status

        with pytest.raises(
            ValueError, match="The automation's workspace does not belong to the automation owner:"
        ):
            await sharing_hooks.authorize_colleague_workspace_write(
                ws, "ws-b", "caller-a", wrap_as_value_error=True
            )


@pytest.mark.asyncio
async def test_revoked_access_maps_to_403_or_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode="local", colleague_sharing=True)
    ws = {"workspace_id": "ws-b", "user_id": "owner-b"}
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=dalton_sharing.ColleagueAccessRevokedError("revoked"),
        ),
    )

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_colleague_workspace_write(ws, "ws-b", "caller-a")
    assert exc.value.status_code == 403
    assert "revoked" in str(exc.value.detail)

    with pytest.raises(
        ValueError,
        match="The automation's workspace does not belong to the automation owner: revoked",
    ):
        await sharing_hooks.authorize_colleague_workspace_write(
            ws, "ws-b", "caller-a", wrap_as_value_error=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["supabase", "local"])
async def test_sharing_off_rejects_non_owner_and_preserves_empty_owner_contract(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=False)
    ws = {"workspace_id": "ws-b", "user_id": "owner-b"}

    with pytest.raises(HTTPException) as exc:
        await sharing_hooks.authorize_colleague_workspace_write(ws, "ws-b", "caller-a")
    assert exc.value.status_code == 403

    with pytest.raises(
        ValueError,
        match="^The automation's workspace does not belong to the automation owner$",
    ):
        await sharing_hooks.authorize_colleague_workspace_write(
            ws, "ws-b", "caller-a", wrap_as_value_error=True
        )

    # Missing workspace raises 404 when not wrapping as ValueError.
    with pytest.raises(HTTPException) as exc_none:
        await sharing_hooks.authorize_colleague_workspace_write(None, "ws-x", "caller-a")
    assert exc_none.value.status_code == 404

    # HTTP path preserves raw owner equality (trailing whitespace must be rejected when sharing is off).
    with pytest.raises(HTTPException) as exc_ws_mismatch:
        await sharing_hooks.authorize_colleague_workspace_write(
            {"workspace_id": "ws-b", "user_id": "owner-b"}, "ws-b", "owner-b "
        )
    assert exc_ws_mismatch.value.status_code == 403

    # Executor empty-owner contract: sharing off -> no-op; sharing on -> ValueError.
    await sharing_hooks.authorize_colleague_workspace_write(
        {"workspace_id": "ws-b", "user_id": ""}, "ws-b", "caller-a", wrap_as_value_error=True
    )
    await sharing_hooks.authorize_colleague_workspace_write(
        ws, "ws-b", "", wrap_as_value_error=True
    )

    _set_profile_mode(monkeypatch, profile="core", auth_mode=auth_mode, colleague_sharing=True)
    with pytest.raises(
        ValueError,
        match="^The automation's workspace does not belong to the automation owner$",
    ):
        await sharing_hooks.authorize_colleague_workspace_write(
            {"workspace_id": "ws-b", "user_id": ""}, "ws-b", "caller-a", wrap_as_value_error=True
        )
    with pytest.raises(
        ValueError,
        match="^The automation's workspace does not belong to the automation owner$",
    ):
        await sharing_hooks.authorize_colleague_workspace_write(
            ws, "ws-b", "", wrap_as_value_error=True
        )
