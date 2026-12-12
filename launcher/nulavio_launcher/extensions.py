"""Pinned extension sources: fetch with integrity checks, install into a profile.

Trust chain for an extension installed by Nulavio:

1. ``browser/distribution/extensions.lock.json`` pins id, version, URL,
   size and SHA-256 (reviewed in git).
2. Downloads are HTTPS-only, restricted to addons.mozilla.org, size-capped
   and hash-verified before they are cached.
3. The engine verifies the Mozilla (AMO) signature when it loads the XPI;
   unsigned or tampered files are refused by Firefox itself.
4. After install, the engine's normal extension updates apply (security
   fixes keep flowing); the pin only governs the *first* install.

Installation copies ``<id>.xpi`` into ``<profile>/extensions/``. What the
engine does next depends on its build: Fedora's package sets
``extensions.autoDisableScopes=0`` and enables the file at next start;
Mozilla's own builds (default 15) keep it disabled until the user approves
it from the menu. Nulavio never bypasses that prompt. The launcher only
places files on an explicit user action and the CLI says so.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import log, paths

ALLOWED_HOSTS = {"addons.mozilla.org"}
_CHUNK = 1 << 16


class IntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class LockedExtension:
    key: str
    id: str
    name: str
    role: str
    default_install: bool
    version: str
    url: str
    sha256: str
    size: int
    license: str

    @property
    def xpi_name(self) -> str:
        return f"{self.id}.xpi"


def load_lock(path: Path | None = None) -> dict[str, LockedExtension]:
    path = path or paths.repo_root() / "browser" / "distribution" / "extensions.lock.json"
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = {}
    for raw in data["extensions"]:
        entry = LockedExtension(
            key=raw["key"],
            id=raw["id"],
            name=raw["name"],
            role=raw["role"],
            default_install=bool(raw.get("default_install", False)),
            version=raw["version"],
            url=raw["url"],
            sha256=raw["sha256"].lower(),
            size=int(raw["size"]),
            license=raw.get("license", ""),
        )
        validate_entry(entry)
        entries[entry.key] = entry
    return entries


def validate_entry(entry: LockedExtension) -> None:
    parsed = urllib.parse.urlparse(entry.url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise IntegrityError(f"{entry.key}: URL must be https on {sorted(ALLOWED_HOSTS)}")
    if len(entry.sha256) != 64 or any(c not in "0123456789abcdef" for c in entry.sha256):
        raise IntegrityError(f"{entry.key}: sha256 must be 64 hex characters")
    if not 0 < entry.size <= 64 * 1024 * 1024:
        raise IntegrityError(f"{entry.key}: implausible size {entry.size}")
    if "/" in entry.id or entry.id.startswith("."):
        raise IntegrityError(f"{entry.key}: invalid extension id")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cached_path(entry: LockedExtension) -> Path:
    return paths.cache_home() / "xpi" / f"{entry.sha256}.xpi"


class _NoCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise IntegrityError(f"refusing redirect to {parsed.scheme}://{parsed.hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(entry: LockedExtension, timeout: float = 60.0) -> Path:
    """Return a verified cached XPI, downloading it if needed."""
    validate_entry(entry)
    target = cached_path(entry)
    if target.exists():
        if sha256_file(target) == entry.sha256:
            return target
        target.unlink()  # corrupted or tampered cache entry; refetch
    paths.ensure_private_dir(target.parent)
    partial = target.with_suffix(".part")
    opener = urllib.request.build_opener(_NoCrossHostRedirect())
    request = urllib.request.Request(entry.url, headers={"User-Agent": "nulavio-launcher/0 (+preview)"})
    digest = hashlib.sha256()
    received = 0
    partial.unlink(missing_ok=True)  # left by an interrupted download; a new one is created exclusively below
    exclusive = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with (
        opener.open(request, timeout=timeout) as response,
        os.fdopen(os.open(partial, exclusive, paths.PRIVATE_FILE_MODE), "wb") as out,
    ):
        final = urllib.parse.urlparse(response.geturl())
        if final.scheme != "https" or final.hostname not in ALLOWED_HOSTS:
            raise IntegrityError(f"unexpected final URL host {final.hostname}")
        for chunk in iter(lambda: response.read(_CHUNK), b""):
            received += len(chunk)
            if received > entry.size:
                raise IntegrityError(f"{entry.key}: download larger than pinned size")
            digest.update(chunk)
            out.write(chunk)
    if received != entry.size or digest.hexdigest() != entry.sha256:
        partial.unlink(missing_ok=True)
        raise IntegrityError(f"{entry.key}: integrity mismatch (size {received}/{entry.size}, sha256 {digest.hexdigest()})")
    partial.chmod(paths.PRIVATE_FILE_MODE)
    partial.replace(target)
    log.event("extension.fetch", key=entry.key, version=entry.version, sha256=entry.sha256)
    return target


def install(entry: LockedExtension, profile_dir: Path) -> Path:
    """Copy the verified XPI into the profile; the engine activates it at start."""
    source = fetch(entry)
    if sha256_file(source) != entry.sha256:
        raise IntegrityError(f"{entry.key}: cache changed during install")
    ext_dir = paths.ensure_private_dir(Path(profile_dir) / "extensions")
    destination = ext_dir / entry.xpi_name
    # A new file opened exclusively and without following a symlink, then renamed over the destination: nothing
    # the browser left in its extensions folder is written through.
    paths.write_private_file(destination, source.read_bytes())
    log.event("extension.install", key=entry.key, version=entry.version, profile=Path(profile_dir).name)
    return destination


def state_of(ext: dict) -> str:
    """One of: active, pending (not started yet), approval (engine asks the user), disabled."""
    if not ext.get("registered"):
        return "pending"
    if ext.get("active"):
        return "active"
    return "approval" if ext.get("awaiting_approval") else "disabled"


def installed_in_profile(profile_dir: Path) -> list[dict]:
    """Describe extensions the engine registered (extensions.json) or that wait in extensions/."""
    profile_dir = Path(profile_dir)
    found: dict[str, dict] = {}
    registry = profile_dir / "extensions.json"
    try:
        there = registry.exists()
    except OSError:
        # Python 3.12 raises PermissionError in a folder that cannot be entered (mode 0600 or 0400), where later
        # Pythons return False (#1293): such a folder is read as an unreadable registry, and nothing raises.
        there = False
    if there:
        try:
            data = json.loads(paths.read_private_file(registry).decode("utf-8"))
        except (OSError, ValueError, RecursionError, paths.UnsafePathError):  # RecursionError: nested too deep
            data = {}
        # A registry, or an entry, of another shape is read as unreadable, like a registry that is not JSON.
        addons = data.get("addons") if isinstance(data, dict) else None
        for addon in addons if isinstance(addons, list) else []:
            if not isinstance(addon, dict) or not paths.is_text(addon.get("id")):
                continue
            if addon.get("type") != "extension" or addon.get("location") != "app-profile":
                continue
            locale = addon.get("defaultLocale")
            name = locale.get("name") if isinstance(locale, dict) else None
            version = addon.get("version")
            # A key that is there is damaged unless its value is text: an explicit null too, not only a number (#947).
            present = ([name] if isinstance(locale, dict) and "name" in locale else []) + (
                [version] if "version" in addon else []
            )
            found[addon["id"]] = {
                "id": addon["id"],
                "name": name if paths.is_text(name) else addon["id"],
                # A version of another type, or one that cannot be printed, is unknown, as for an extension not
                # registered yet (#675).
                "version": version if paths.is_text(version) else None,
                # A name or version present but not text is a damaged entry: `extensions list` says so and exits 1.
                "malformed": not all(paths.is_text(value) for value in present),
                "active": bool(addon.get("active")),
                "registered": True,
                # Engines with autoDisableScopes covering the profile (Mozilla's own builds)
                # keep sideloaded extensions off until the user approves them.
                "awaiting_approval": bool(addon.get("userDisabled")) and not addon.get("seen", True),
            }
    ext_dir = profile_dir / "extensions"
    try:
        waiting = sorted(ext_dir.glob("*.xpi")) if ext_dir.is_dir() else []
    except OSError:  # is_dir() raises there as exists() does (#1293): nothing is seen waiting
        waiting = []
    for xpi in waiting:
        ext_id = xpi.name[: -len(".xpi")]
        if ext_id.startswith("langpack-"):
            continue  # language packs are engine resources, not extensions
        found.setdefault(
            ext_id,
            {
                "id": ext_id,
                "name": ext_id,
                "version": None,
                "malformed": False,
                "active": None,
                "registered": False,
                "awaiting_approval": False,
            },
        )
    return sorted(found.values(), key=lambda item: item["id"])
