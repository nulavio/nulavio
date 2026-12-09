#!/usr/bin/env python3
"""The record of which sources each committed brand picture was rendered from (#870).

A PNG cannot be compared with its SVG the way a generated SVG is compared with its generator: its
bytes depend on the host's rasteriser and fonts. So the generators that rasterise (build_icons.py,
build_social.py) write, in docs/brand/assets/rendered.json, the SHA-256 of each picture they made
and of every file it was made from, and tests/unit/test_render_record.py checks that the files in
the tree still have those hashes. A source changed without its picture being rendered again (an
ICON_SCALE change with build_logo.py run but build_icons.py not, or build_social.py --svg-only),
or a picture changed by hand, then fails a test that names the generator to run.

    python3 -I scripts/brand/render_record.py     lists what is out of date (exit 1), or says nothing is

Each generator writes only the entries of the pictures it made, and only once all of them are made.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RECORD = ROOT / "docs" / "brand" / "assets" / "rendered.json"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def relative(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def load(record: Path | None = None) -> dict[str, dict]:
    record = record or RECORD
    if not record.is_file():
        return {}
    return json.loads(record.read_text(encoding="utf-8"))


def entry(picture: Path, sources: list[Path]) -> dict:
    return {"sha256": sha256(picture), "sources": {relative(source): sha256(source) for source in sources}}


def write(renders: dict[Path, list[Path]], record: Path | None = None) -> None:
    """Record `renders` (picture -> the files it was made from), as they are now on disk, keeping the
    other entries. Written whole or not at all, sorted, so that two runs on the same files write the
    same bytes. The record's directory is locked from the read to the move, so that two generators
    run at once (build_icons.py and build_social.py) each keep the other's entries: the second waits."""
    record = record or RECORD
    held = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        data = load(record)
        for picture, sources in renders.items():
            data[relative(picture)] = entry(picture, sources)
        text = json.dumps(dict(sorted(data.items())), indent=2, sort_keys=True) + "\n"
        fd, name = tempfile.mkstemp(prefix=f".{record.name}.", suffix=".tmp", dir=record.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(text)
            os.replace(name, record)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
    finally:
        os.close(held)


def stale(expected: dict[Path, tuple[list[Path], str]], record: Path | None = None) -> list[str]:
    """What is out of date: `expected` is picture -> (its sources, the command that renders it), for
    every picture the generators make. Empty when every picture and every source has the hash recorded."""
    record = record or RECORD
    data = load(record)
    out = []
    wanted = {relative(picture): (picture, sources, command) for picture, (sources, command) in expected.items()}
    for name in sorted(set(data) - set(wanted)):
        out.append(f"{name}: recorded, but no generator makes it any more; remove its entry from {relative(record)}")
    for name, (picture, sources, command) in sorted(wanted.items()):
        recorded = data.get(name)
        if recorded is None:
            out.append(f"{name}: not recorded; run {command}")
            continue
        if not picture.is_file():
            out.append(f"{name}: missing; run {command}")
            continue
        if sha256(picture) != recorded.get("sha256"):
            out.append(f"{name}: not the picture that was recorded (changed by hand?); run {command}")
        if sorted(recorded.get("sources", {})) != sorted(relative(source) for source in sources):
            out.append(f"{name}: recorded from other sources than it is made from now; run {command}")
            continue
        for source in sources:
            if not source.is_file() or sha256(source) != recorded["sources"][relative(source)]:
                out.append(f"{name}: {relative(source)} changed since it was rendered; run {command}")
    return out


def expected() -> dict[Path, tuple[list[Path], str]]:
    """Every picture the generators make, with its sources and the command that makes it."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_icons
    import build_social

    out = {picture: (sources, "python3 -I scripts/brand/build_icons.py") for picture, sources in build_icons.renders().items()}
    out |= {picture: (sources, "python3 -I scripts/brand/build_social.py") for picture, sources in build_social.renders().items()}
    return out


def main() -> int:
    problems = stale(expected())
    for problem in problems:
        print(problem)
    if not problems:
        print(f"{relative(RECORD)}: every picture has the hashes recorded")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
