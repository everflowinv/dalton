"""What a share token authorizes: a thread, a workspace folder, and a subtree.

The file routes and the replay routes both start here, and neither of them
decides any of it for itself. A file or app link resolves here too
(``resolve_link``): a shared file opens its published versions to anyone,
never the workspace's folder. A shared Drive file's does the same, and takes
whoever reaches the file to it in their Drive while it is not shared; a
shared workspace's file does so for the people in the workspace.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

# DALTON-HOOK(monitors): enforce admin-only file sharing for public shared threads
from src.dalton.access_tiers import get_user_tier as _default_get_user_tier
from src.server.app.drive_http import http_error
from src.server.app.workspace_files._shared import work_dir_for
from src.server.database.conversation import get_thread_by_share_token
from src.server.database.drive.records import DriveError
from src.server.database.share_codes import is_share_code
from src.server.database.share_links import KIND_DRIVE, KIND_FILE, ShareLink, get_link
from src.server.database.workspace import get_workspace as db_get_workspace
from src.server.services.member_grants import (
    MemberGrantError,
    can_hold,
    is_thread_grant,
    # DALTON-HOOK(external-share-guard): verify file-serve-only member grant separately from thread grant
    is_thread_serve_grant,
    verify_thread_grant,
    verify_thread_serve_grant,
)
from src.server.services.account import AccountUnknown, serves_public_links
from src.server.services.artifacts import drive_links
from src.server.services.share_audience import (
    LINK_NOT_FOUND,
    ORGANIZATION,
    admits_member,
    link_audience,
    members_only,
    thread_audience,
)
from src.server.services.served_paths import ShareScope, shared_path_visible
from src.server.services.shared_workspaces.access import verdict, workspace_access
from src.server.services.workspace_file_containment import contained_relative_path
from src.server.services.workspace_files import previous_dir_names_of
from src.server.ports.workspace_layout import WorkspaceLayoutUnavailable
from src.utils.error_text import single_line

logger = logging.getLogger(__name__)

# The share permission that narrows a token to part of the workspace. A token
# minted without it opens the whole workspace, which is what every token minted
# so far carries and what the shared-thread file panel browses.
SHARE_ROOT_PATH_KEY = "root_path"


async def get_shared_thread(
    share_token: str,
    *,
    # DALTON-HOOK(external-share-guard): verify current member session on organization routes and isolate HTML-preview serve grants
    viewer_id: str | None = None,
    require_session: bool | None = None,
    allow_serve_grant: bool = False,
) -> dict[str, Any]:
    """Fetch shared thread or raise 404.

    Every route a thread token opens starts here, and none of them knows its
    viewer, so a thread whose owner may not keep public links answers as an
    unshared one, to the owner too, who reads it in the app.

    A members-only thread opens only under a member grant standing in the
    token's place (``member_grants``), which the metadata route hands a
    member; the link's own token opens nothing then, and a grant opens
    nothing once the link opens to anyone, so either change ends the other's
    access on its next request.
    """
    grant = None
    is_serve_grant = False
    if is_thread_grant(share_token):
        try:
            grant = await verify_thread_grant(share_token)
        except MemberGrantError as e:
            logger.info("Refusing shared thread request: %s", e)
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND) from None
        share_token = grant.share_token
    # DALTON-HOOK(external-share-guard): accept file-serve-only grant (`tf1.`) strictly on HTML preview serve routes
    elif allow_serve_grant and is_thread_serve_grant(share_token):
        try:
            grant = await verify_thread_serve_grant(share_token)
        except MemberGrantError as e:
            logger.info("Refusing shared thread serve request: %s", e)
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND) from None
        share_token = grant.share_token
        is_serve_grant = True
    thread = await get_thread_by_share_token(share_token)
    if not thread:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    owner_id = thread.get("owner_id")
    if thread_audience(get_permissions(thread)) == ORGANIZATION:
        # DALTON-HOOK(external-share-guard): require current authenticated internal member session on organization share requests
        from src.dalton.settings import is_dalton_multiuser_auth_enabled

        session_required = (
            (not is_serve_grant and is_dalton_multiuser_auth_enabled())
            if require_session is None
            else require_session
        )
        if grant is None or not await admits_member(grant.viewer_id, owner_id):
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
        if session_required:
            if (
                viewer_id is None
                or viewer_id != grant.viewer_id
                or not await admits_member(viewer_id, owner_id)
            ):
                raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
        elif viewer_id is not None:
            if viewer_id != grant.viewer_id or not await admits_member(viewer_id, owner_id):
                raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    elif grant is not None or not await serves_public_links(owner_id):
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    return thread


def get_permissions(thread: dict[str, Any]) -> dict[str, Any]:
    """Extract permissions dict from thread record."""
    perms = thread.get("share_permissions") or {}
    if isinstance(perms, str):
        perms = json.loads(perms)
    return perms


get_user_tier = _default_get_user_tier


# DALTON-HOOK(external-share-guard): allow workspace file access only on organization-audience
# shared threads owned by internal/admin members; public shares never expose files (including legacy rows).
async def shared_thread_allows_files(
    thread: dict[str, Any], workspace: dict[str, Any] | None = None
) -> bool:
    """Return True if a shared thread satisfies organization-audience internal-member file-share policy."""
    # DALTON-HOOK(external-share-guard): reject public/missing-audience shares before single-user shortcut
    if thread_audience(get_permissions(thread)) != ORGANIZATION:
        return False

    from src.dalton import access_tiers as _access_tiers
    from src.dalton import sharing as _dalton_sharing

    if get_user_tier is not _default_get_user_tier:
        tier_fn = get_user_tier
    elif _access_tiers.get_user_tier is not _default_get_user_tier:
        tier_fn = _access_tiers.get_user_tier
    elif _dalton_sharing.get_user_tier is not _default_get_user_tier:
        tier_fn = _dalton_sharing.get_user_tier
    else:
        tier_fn = _default_get_user_tier

    # DALTON-HOOK(colleague-access): separate multi-user auth check from colleague sharing switch.
    from src.dalton.settings import is_dalton_multiuser_auth_enabled

    if not is_dalton_multiuser_auth_enabled() and tier_fn is _default_get_user_tier:
        return True

    owner_candidates: list[str] = []
    for raw in (
        thread.get("user_id"),
        thread.get("owner_user_id"),
        thread.get("owner_id"),
        workspace.get("user_id") if workspace else None,
    ):
        val = str(raw or "").strip()
        if val and val not in owner_candidates:
            owner_candidates.append(val)
    if not owner_candidates:
        return False
    for uid in owner_candidates:
        if await tier_fn(uid) not in ("admin", "internal"):
            return False
    return True


def require_permission(perms: dict[str, Any], key: str) -> None:
    """Raise 403 if a specific permission is not granted."""
    if not perms.get(key):
        raise HTTPException(
            status_code=403,
            detail=f"Permission '{key}' not granted for this shared thread",
        )


@dataclass(frozen=True)
class SharedFileTarget:
    """One resolution of a token for the file routes, read once per request."""

    workspace: dict[str, Any]
    scope: ShareScope
    work_dir: str
    # DALTON-HOOK(share-redaction): optional allowlist restricting organization-shared thread files to links in the conversation
    allowed_paths: frozenset[str] | None = None
    # DALTON-HOOK(external-share-guard): optional directory scope carried by a `tf1.` HTML preview serve grant
    serve_scope_dir: str | None = None

    @property
    def workspace_id(self) -> str:
        return self.scope.workspace_id

    def visible(self, client_path: str) -> bool:
        if not shared_path_visible(self.scope, client_path):
            return False
        # DALTON-HOOK(external-share-guard): restrict `tf1.` preview grants to the HTML file's directory and subdirectories
        if self.serve_scope_dir is not None and self.serve_scope_dir:
            if client_path != self.serve_scope_dir and not client_path.startswith(
                f"{self.serve_scope_dir}/"
            ):
                return False
        # DALTON-HOOK(share-redaction): enforce thread-referenced file allowlist when present
        if self.allowed_paths is not None:
            return client_path in self.allowed_paths
        return True


async def _serving_workspace(workspace_id: str) -> tuple[dict[str, Any], str]:
    """The workspace row and its serve root, or this route's uniform 404.

    A workspace whose folder cannot be established answers like a missing
    file: the caller holds no credential but the URL, and the computer root
    is not a fallback for a folder nobody could read.
    """
    try:
        workspace = await db_get_workspace(workspace_id)
    except Exception as e:
        logger.warning(
            f"Workspace read failed for shared workspace {workspace_id}: "
            f"{single_line(str(e))}"
        )
        raise HTTPException(status_code=404, detail="File not found") from None
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")
    try:
        work_dir = work_dir_for(workspace)
    except WorkspaceLayoutUnavailable as e:
        logger.warning(
            f"Refusing file access to shared workspace {workspace_id}: "
            f"{single_line(str(e))}"
        )
        raise HTTPException(status_code=404, detail="File not found") from None
    return workspace, work_dir


async def resolve_shared_files(
    share_token: str,
    *,
    require_files: bool = False,
    require_download: bool = False,
    # DALTON-HOOK(external-share-guard): forward authenticated viewer session and serve-grant scope to get_shared_thread
    viewer_id: str | None = None,
    require_session: bool | None = None,
    allow_serve_grant: bool = False,
) -> SharedFileTarget:
    """Resolve a share token to the thread, workspace, scope and serve root.

    The four come back together because none of them is usable alone: the
    scope is relative to the folder, and the folder comes off the workspace row
    that the response bodies already need.

    A stored root path that does not normalise is a malformed token rather than
    a missing file, and a workspace whose folder cannot be established is
    neither, but all three answer 404: this route never tells an anonymous
    caller which of its checks failed, and the computer root is not a fallback
    for a folder nobody could read.
    """
    serve_scope_dir: str | None = None
    # DALTON-HOOK(external-share-guard): extract directory scope from verified `tf1.` preview serve grants
    if allow_serve_grant and is_thread_serve_grant(share_token):
        try:
            serve_scope_dir = (await verify_thread_serve_grant(share_token)).scope_dir
        except MemberGrantError as e:
            logger.info("Refusing shared thread serve request: %s", e)
            raise HTTPException(status_code=404, detail=LINK_NOT_FOUND) from None

    thread = await get_shared_thread(
        share_token,
        viewer_id=viewer_id,
        require_session=require_session,
        allow_serve_grant=allow_serve_grant,
    )
    perms = get_permissions(thread)

    # DALTON-HOOK(share-redaction): enforce effective allow_files/allow_download before file access
    from src.dalton.share_redaction import enforce_shared_file_permissions

    await enforce_shared_file_permissions(thread, require_files=require_files, require_download=require_download)

    workspace_id = str(thread["workspace_id"])
    workspace, work_dir = await _serving_workspace(workspace_id)

    # DALTON-HOOK(share-redaction): re-verify effective permissions with resolved workspace owner
    await enforce_shared_file_permissions(thread, workspace, require_files=require_files, require_download=require_download)

    # DALTON-HOOK(share-redaction): restrict organization-shared thread file access to links present in the thread
    from src.dalton.share_referenced_files import resolve_thread_allowed_paths

    allowed_paths = await resolve_thread_allowed_paths(thread, workspace, work_dir)

    raw_root = perms.get(SHARE_ROOT_PATH_KEY) or ""
    if not raw_root:
        return SharedFileTarget(
            workspace,
            ShareScope(workspace_id, ""),
            work_dir,
            allowed_paths=allowed_paths,
            serve_scope_dir=serve_scope_dir,
        )
    root_path = contained_relative_path(
        str(raw_root), work_dir, previous_dir_names_of(workspace)
    )
    if root_path is None:
        logger.warning(
            f"Share token for workspace {workspace_id} carries an unusable "
            f"{SHARE_ROOT_PATH_KEY}; refusing file access"
        )
        raise HTTPException(status_code=404, detail="File not found")
    return SharedFileTarget(
        workspace,
        ShareScope(workspace_id, root_path),
        work_dir,
        allowed_paths=allowed_paths,
        serve_scope_dir=serve_scope_dir,
    )


@dataclass(frozen=True)
class DriveAt:
    """A file as its viewer opens it in their Drive: the space's folder and
    name (None for their own) and the path in it."""

    folder: str
    path: str
    name: str | None


@dataclass(frozen=True)
class WorkspaceAt:
    """A shared workspace's file as the people in the workspace open it."""

    id: str
    path: str
    name: str | None


@dataclass(frozen=True)
class LinkAccess:
    """A link this viewer may open."""

    link: ShareLink
    #: The viewer reads the live file rather than its shared version: the
    #: workspace's owner, or for a file that is not shared to them whoever
    #: reaches it (``place``).
    owner: bool
    #: Not the owner: a member of the owner's organization, on a link that
    #: opens to members only.
    member: bool = False
    #: Where a viewer who reaches the file themselves has it, whichever of the
    #: two they read here. None for one who does not, and for the owner of a
    #: workspace of their own, who reads it at the link.
    place: DriveAt | WorkspaceAt | None = None


async def _link_workspace(workspace_id: str) -> dict[str, Any]:
    """The workspace row a link is judged by, or ``LINK_NOT_FOUND``.

    Whose it is and that it is not deleted, nothing about its folder: a
    visitor sees a published version, which opens however its computer
    stands, and the owner's own routes judge the folder for themselves.
    """
    try:
        workspace = await db_get_workspace(workspace_id)
    except Exception as e:
        logger.warning(
            f"Workspace read failed for shared link in {workspace_id}: "
            f"{single_line(str(e))}"
        )
        workspace = None
    if not workspace:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    return workspace


async def resolve_link(token: str, *, user_id: str | None = None) -> LinkAccess | None:
    """The one rule for who may open a file or app link.

    None when the token is not a link at all, so the caller falls through to
    the thread rules. A private link, which an app link always is, opens for
    the workspace's owner alone, and a shared workspace's file for the people
    in it, who are taken to it there; everyone else gets ``LINK_NOT_FOUND``, as
    they do for a shared one while its owner may not keep public links. A
    members-only link opens for a member of the owner's organization, asks a
    signed-out visitor to sign in (401 ``members_only``) and is not found by
    anyone else. Ownership is judged on the workspace row, never on the link.
    A Drive file's link is ``_resolve_drive_link``'s.
    """
    if not is_share_code(token):
        return None
    link = await get_link(token)
    if link is None:
        return None
    if user_id is None and not link.shared:
        # DALTON-HOOK(monitors): prompt sign-in for colleague/team shared non-HTML documents of a workspace
        if link.workspace_id is not None:
            from src.dalton.monitors.shared_documents import authorize_unshared_link_via_dalton_document

            await authorize_unshared_link_via_dalton_document(link.artifact_id, None, path=link.path)
        # No viewer whose ownership could open it, so no workspace read.
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    if link.kind == KIND_DRIVE:
        return await _resolve_drive_link(link, user_id)
    if link.workspace_id is None:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    workspace = await _link_workspace(link.workspace_id)
    owner_id = workspace.get("user_id")
    if user_id is not None and owner_id == user_id:
        return LinkAccess(link, owner=True)
    if not link.shared:
        # DALTON-HOOK(monitors): admit signed-in viewers authorized by Dalton shared-document ACL
        from src.dalton.monitors.shared_documents import authorize_unshared_link_via_dalton_document

        if await authorize_unshared_link_via_dalton_document(link.artifact_id, user_id, path=link.path):
            return LinkAccess(link, owner=False, member=True)
    place = unknown = None
    if user_id is not None and link.kind == KIND_FILE:
        inside = await verdict(workspace_access(workspace, user_id))
        if inside == "member":
            place = WorkspaceAt(link.workspace_id, link.path or "", workspace.get("name"))
        elif inside == "unknown":
            unknown = AccountUnknown()
    return await _opened(link, owner_id, user_id, place, unknown)


async def _opened(
    link: ShareLink,
    owner_id: str | None,
    user_id: str | None,
    place: DriveAt | WorkspaceAt | None,
    unknown: HTTPException | None,
) -> LinkAccess:
    """What a link is to anyone but the owner of the workspace its file is in.
    While it is shared with them they see the published version, the people
    who have the file (``place``) included, so all of them talk about one
    page. Whoever has it and is not admitted (it is not shared, or to a team
    they are not in) is taken to the file. ``unknown``, where it could not be
    told whether they have it, is raised in place of a refusal that may be
    wrong."""
    try:
        member = await _admitted(link, owner_id, user_id)
    except HTTPException as e:
        if e.status_code != 404:
            raise
        if unknown is not None:
            raise unknown from e
        if place is None:
            raise
        return LinkAccess(link, owner=True, place=place)
    return LinkAccess(link, owner=False, member=member, place=place)


async def _admitted(link: ShareLink, owner_id: str | None, user_id: str | None) -> bool:
    """Whether a visitor opens a shared link as a member (its audience is the
    organization, or one team of it) rather than as anyone; refused with the
    answer they get when it does not open for them."""
    if not link.shared:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    artifact = link.artifact
    member = link_audience(artifact.audience if artifact else None) == ORGANIZATION
    if member:
        if user_id is None:
            raise members_only()
        team_id = artifact.audience_team_id if artifact else None
        opens = can_hold(user_id) and await admits_member(user_id, owner_id, team_id)
    else:
        opens = await serves_public_links(owner_id)
    if not opens or (
        link.kind == KIND_DRIVE and not await drive_links.drive_on(owner_id, user_id)
    ):
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    return member


async def _resolve_drive_link(link: ShareLink, user_id: str | None) -> LinkAccess:
    """A Drive file's link, which has no owner but the space it is in
    (``_opened``). Not found with the file in the trash (``owner_id`` None) or
    the Drive off."""
    if link.owner_id is None:
        raise HTTPException(status_code=404, detail=LINK_NOT_FOUND)
    place = unknown = None
    if user_id is not None and link.artifact is not None:
        try:
            space = await drive_links.space_of(link.artifact, user_id)
        except DriveError as e:
            unknown = http_error(e)
        else:
            place = DriveAt(space.folder, link.artifact.path, space.name) if space else None
    return await _opened(link, link.owner_id, user_id, place, unknown)
