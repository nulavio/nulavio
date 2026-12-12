"""Detaching the FUSE mounts a unit test made under its own temporary folder, and no others (#844).

The Vault's tests mount gocryptfs volumes under a folder of their own (`tempfile.mkdtemp`) and detach what is still
mounted there when they end. A mount belongs to the test only when its path is inside that folder: a sibling whose
name merely starts with it (`/tmp/nv-phone-abc-other` beside `/tmp/nv-phone-abc`) is another test's, or the user's.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path


def mounts_under(root: Path, mounted: Iterable[str]) -> list[str]:
    """The mount points in `mounted` that are `root` or inside it, sorted."""
    return [mountpoint for mountpoint in sorted(mounted) if Path(mountpoint).is_relative_to(root)]


def unmount_under(root: Path, mounted: Iterable[str], tool: str = "fusermount3") -> None:
    """Detach (lazily) every mount point in `mounted` that is `root` or inside it."""
    for mountpoint in mounts_under(root, mounted):
        subprocess.run([tool, "-u", "-z", mountpoint], check=False, capture_output=True)
