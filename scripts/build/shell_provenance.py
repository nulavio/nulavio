"""Which Shell a development package carries, for the site's captures (#895).

scripts/build/dev_sync.py writes a stamp into the omni.ja it rewrites: the commit of the checkout it ran
in, whether that tree had changes, and a digest of the Shell files it packed. The capture
(scripts/site/capture_site.py) reads the stamp from the package under test and checks the digest against
the Shell entries the package really holds; compose checks it against the Shell this checkout assembles
and stamps the commit. A release build carries no stamp (its package is unchanged by this), so a capture
needs a build synced with dev_sync.py from a Git checkout.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

import make_shell

PREFIX = f"chrome/browser/{make_shell.JAR_DIR}/"  # the Shell's entries in omni.ja
STAMP = "nulavio/dev-sync-shell.json"  # outside the Shell's own directory, which stays as assembled
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def digest(names, read) -> str:
    """The Shell's files by relative name and content, independent of zip order and compression."""
    result = hashlib.sha256()
    for name in sorted(names):
        result.update(name.encode() + b"\0" + hashlib.sha256(read(name)).digest())
    return result.hexdigest()


def source(root: Path) -> dict | None:
    """The checkout's commit and whether its tree is clean; None for a copy that is not a Git checkout."""
    if not (root / ".git").exists():
        return None
    cmd = ["git", "--no-optional-locks", "-C", str(root)]
    try:
        commit = subprocess.check_output([*cmd, "rev-parse", "--verify", "HEAD"], text=True).strip()
        status = subprocess.check_output([*cmd, "status", "--porcelain", "--untracked-files=normal"])
    except (OSError, subprocess.CalledProcessError):
        return None
    return {"commit": commit, "worktree_clean": not status}


def stamp(shell_dir: Path, files: list[str], root: Path = make_shell.ROOT) -> bytes | None:
    """The stamp of the Shell assembled in `shell_dir`, or None when `root` cannot name its commit."""
    record = source(root)
    if record is None:
        return None
    record["sha256"] = digest(files, lambda name: (shell_dir / name).read_bytes())
    return (json.dumps(record, sort_keys=True) + "\n").encode()


def validate(record: object) -> dict:
    if not (
        isinstance(record, dict)
        and set(record) == {"commit", "worktree_clean", "sha256"}
        and isinstance(record["commit"], str)
        and REVISION.fullmatch(record["commit"])
        and type(record["worktree_clean"]) is bool
        and isinstance(record["sha256"], str)
        and DIGEST.fullmatch(record["sha256"])
    ):
        raise SystemExit("missing or invalid Shell provenance: sync the build with dev_sync.py from a Git checkout")
    return record


def packaged(omni: Path) -> dict:
    """The stamp of the package, once the Shell entries it holds are the ones the stamp describes."""
    with zipfile.ZipFile(omni) as archive:
        try:
            record = validate(json.loads(archive.read(STAMP)))
        except (KeyError, ValueError) as exc:
            raise SystemExit(
                f"{omni} has no Shell provenance: sync it with scripts/build/dev_sync.py from a Git checkout first"
            ) from exc
        names = [n.removeprefix(PREFIX) for n in archive.namelist() if n.startswith(PREFIX) and not n.endswith("/")]
        if len(names) != len(set(names)):
            raise SystemExit(f"{omni} holds a Shell file twice")
        if digest(names, lambda name: archive.read(PREFIX + name)) != record["sha256"]:
            raise SystemExit(f"the Shell in {omni} differs from its stamp: sync it again with dev_sync.py")
    return record


def assembled() -> str:
    """The digest of the Shell this checkout assembles, as dev_sync.py packs it."""
    with tempfile.TemporaryDirectory(prefix="nulavio-shell-") as tmp:
        shell_dir = Path(tmp) / "shell"
        files = make_shell.assemble(shell_dir)
        return digest(files, lambda name: (shell_dir / name).read_bytes())
