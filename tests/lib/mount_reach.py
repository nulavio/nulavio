"""What a handle on a profile's folder reaches, in a test that fakes the mount table (#992).

Since #992 the Vault compares the mount a handle on the profile's folder P reaches (`storage.reached_mount_id`, the
handle's `mnt_id` in /proc/self/fdinfo) with the row of the mount table visible at P. A test that fakes the table
(`storage.mountinfo_lines`) has rows with ids of its own, while the handle reaches the real mount of the temporary
folder, whose id is the host's and may even be one of the faked ones. `faked_reach()` makes the two agree: while the
table is faked, a handle reaches the mount the faked table shows visible at P, as the kernel's lookup does when
nothing is mounted over a folder above P; with the real table it reads the real id. It never reads the table itself,
so a test that counts the table's reads, or gives each read its own answer, sees the same reads as before. A test of
#992 itself patches `storage.reached_mount_id` over this.
"""

from __future__ import annotations

from unittest import mock


class VisibleMount(bytes):
    """A mount id equal to any other: the id of whichever row the faked table shows visible at P."""

    def __eq__(self, other):
        return isinstance(other, bytes)

    def __ne__(self, other):
        return not isinstance(other, bytes)

    __hash__ = bytes.__hash__


def faked_reach(storage):
    """A patcher for `storage.reached_mount_id`: VisibleMount while `storage.mountinfo_lines` is a mock, else the real
    id."""
    real = getattr(storage, "reached_mount_id", None)  # absent before #992: the tests of #992 then fail, not error

    def reached(handle: int):
        if isinstance(storage.mountinfo_lines, mock.Mock) or real is None:
            return VisibleMount(b"0")
        return real(handle)

    return mock.patch.object(storage, "reached_mount_id", side_effect=reached, create=True)
