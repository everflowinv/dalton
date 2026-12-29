"""Cross-user identity-gate narrowing for colleague turns.

Shared workspaces follow "workspace is shared, personal data is not": when
sender A runs a turn inside owner B's workspace, owner B's personal memory,
profile/automation/subagent files, saved workflows, chat-app channel settings,
and personal Drive are closed, while workspace memory (read-only) and built-in
workflows remain available.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from harness.agent.filesystem_routes import IdentityGates
    from src.server.services.shared_workspaces.turn import TurnIdentity

_CROSS_USER_ACTIVE_UID = "__cross_user_active__"


def is_cross_user_turn(caller_id: str | None, owner_id: str | None) -> bool:
    """Return True when a known caller differs from a known workspace owner."""
    from src.dalton.sharing import is_colleague_workspace_turn

    return is_colleague_workspace_turn(
        shared=False, sender_id=caller_id, workspace_owner_id=owner_id
    )


def colleague_sender(identity: TurnIdentity, owner_id: str | None) -> str | None:
    """The sender of a turn in someone else's personal workspace, else None."""
    from src.dalton.sharing import is_colleague_workspace_turn

    is_colleague = is_colleague_workspace_turn(
        shared=identity.shared, sender_id=identity.sender, workspace_owner_id=owner_id
    )
    return identity.sender if is_colleague else None


def narrow_gates_for_colleague(
    gates: IdentityGates, *, is_cross_user: bool
) -> IdentityGates:
    """Close every owner-personal surface on a cross-user turn.

    Keeps ``workspace_memory`` (mounted read-only by ``build_filesystem_backend``),
    built-in workflow flags (``workflow``, ``workflow_tool``), and
    ``workspace_drive`` (upstream shared-workspace knowledge bases / grants).
    """
    if not is_cross_user:
        return gates
    return replace(
        gates,
        user_memory=False,
        user_data=False,
        workflow_fs=False,
        channels=False,
        drive=False,
    )


def resolve_livefs_identity(
    owner_user_id: str,
    caller_user_id: str | None,
    force_cross_user: bool,
) -> tuple[bool, str]:
    """Return ``(is_cross_user, effective_uid)`` for ``LivefsTree._build``."""
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if not is_dalton_sharing_auth_enabled():
        return False, owner_user_id
    if is_cross_user_turn(caller_user_id, owner_user_id):
        return True, str(caller_user_id)
    if force_cross_user:
        return True, _CROSS_USER_ACTIVE_UID
    return False, owner_user_id


async def livefs_needs_narrowing(
    computer_id: str, owner_user_id: str, caller_user_id: str | None
) -> bool:
    """Whether a mount call that names no caller must be treated as a colleague's.

    True while the computer has an active cross-user run; a call that names its
    caller is decided by ``resolve_livefs_identity`` alone.
    """
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    if caller_user_id or not is_dalton_sharing_auth_enabled():
        return False
    from src.dalton.colleague_outbound_guard import computer_has_active_cross_user_run

    return await computer_has_active_cross_user_run(computer_id, owner_user_id)


def is_structural_dir_cacheable(parts: tuple[str, ...]) -> bool:
    """Whether ``Views._made`` may cache a directory listing process-wide.

    When colleague sharing auth is enabled, root (``()``) and ``user``
    (``("user",)``) differ between owner and colleague turns, so they must not
    be shared in the daemon's 300s structural cache.
    """
    if parts not in ((), ("user",)):
        return True
    from src.dalton.settings import is_dalton_sharing_auth_enabled

    return not is_dalton_sharing_auth_enabled()
