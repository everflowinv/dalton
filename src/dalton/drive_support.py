"""Dalton policy for the Drive on a computer.

The Drive is served through the file tools and the web page only. No computer
mounts it, so a colleague's turn on a shared computer finds none of the
owner's Drive files on disk.
"""

from __future__ import annotations

from harness.core.sandbox.drive_mount import DriveDisk
from src.server.services.livefs.drive_mount import Belief, DriveMount, NotDue, wanted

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
