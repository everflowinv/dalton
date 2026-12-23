"""Dalton policy for the Drive on a computer.

The Drive is served through the file tools, ``la drive`` and the web page. No computer
mounts it, so a colleague's turn on a shared computer finds none of the
owner's Drive files on disk.
"""

from __future__ import annotations

from harness.core.sandbox.drive_mount import DriveDisk
from src.dalton.download_ticket import has_browser_endpoint_url
from src.server.services.drive import service as drive
from src.server.services.livefs.drive_mount import Belief, DriveMount, NotDue, wanted
from src.utils.storage import browser_uploads_enabled

DRIVE_COMPUTER_MOUNT_ENABLED = False


class UnmountedDriveMount(DriveMount):
    """A handle that never starts, stops or waits for a mount."""

    def converge_soon(self, *, force: bool = False) -> None:
        return None

    async def on_disk(self, wait_s: float = 0.0) -> DriveDisk:
        # As the native handle answers on a computer that takes no mounts.
        if self.belief is Belief.UNKNOWN:
            off = await wanted(self.user_id) is NotDue.OFF
            self.belief = Belief.OFF if off else Belief.UNAVAILABLE
        return self.belief.disk


def drive_mount_class() -> type[DriveMount]:
    """The Drive handle class a sandbox is given."""
    return DriveMount if DRIVE_COMPUTER_MOUNT_ENABLED else UnmountedDriveMount


def sends_parts_to_store(*, browser: bool) -> bool:
    """Whether an upload's parts go straight to the store: only one with an address
    outside the server's own network, and from a browser only when that is on."""
    return has_browser_endpoint_url() and (not browser or browser_uploads_enabled())


async def reachable_signed_url(found: drive.Content, *, disposition: str) -> str | None:
    """The store's signed address for ``found``, or None while only the server
    reaches the store, when the caller hands out this API's own route instead."""
    if not has_browser_endpoint_url():
        return None
    return await drive.signed_url(found, disposition=disposition)
