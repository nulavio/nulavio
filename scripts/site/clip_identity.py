"""Check the files that tie a scene's stills to its recording."""

import hashlib
from pathlib import Path


def checked_sha256(path: Path, expected: str | None) -> str:
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror}") from e
    if digest != expected:
        raise ValueError(f"{path.name}: SHA-256 {digest} does not match the manifest ({expected})")
    return digest


def webm_sha256(directory: Path, key: str, clip: dict) -> str:
    name = f"{key}.webm"
    if Path(name).name != name or key != f"{clip.get('scene')}-{clip.get('locale')}":
        raise ValueError(f"{key}: recording key does not match its scene and language")
    entries = [f for f in clip.get("files", []) if f.get("file") == name]
    if len(entries) != 1:
        raise ValueError(f"{name}: expected one entry in the recordings manifest, found {len(entries)}")
    return checked_sha256(directory / name, entries[0].get("sha256"))
