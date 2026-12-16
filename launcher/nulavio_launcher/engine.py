"""Locate the Gecko engine and build a safe command line for it.

`setup` and `run` need the Nulavio build: the preview that ran Nulavio's
profile on the distribution's unmodified Firefox (Track A) is no longer offered
(#464). The test harness still runs the distribution's Firefox in pull-request
CI and says so with HARNESS_FIREFOX_ENV. The launcher never forwards arbitrary
engine flags: only a validated URL and a fixed set of options, so
remote-control or debugging switches cannot be smuggled in through a desktop
file or a crafted link.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# Oldest engine major version the test harness runs against. Raise it when a
# new ESR becomes the floor (docs/architecture/update-policy.md).
MIN_ENGINE_MAJOR = 140
APP_ID = "nulavio-preview"
ALLOWED_URL_SCHEMES = {"http", "https", "file"}
FORBIDDEN_FLAGS = {
    "--marionette",
    "-marionette",
    "--remote-debugging-port",
    "--remote-allow-system-access",
    "--start-debugger-server",
    "-start-debugger-server",
    "--jsconsole",
    "--jsdebugger",
    "--headless",
}


class EngineError(RuntimeError):
    pass


@dataclass(frozen=True)
class Engine:
    path: Path
    version: str
    vendor: str

    @property
    def major(self) -> int:
        match = re.match(r"(\d+)", self.version)
        return int(match.group(1)) if match else 0

    @property
    def label(self) -> str:
        return f"{self.vendor} {self.version}"

    @property
    def builtin_theme(self) -> bool:
        """The Nulavio build ships its window theme (Horizon); distribution Firefox does not."""
        return self.vendor == "Nulavio"


# Real engine binaries, checked before $PATH. Distribution wrappers (e.g.
# Fedora's /usr/bin/firefox shell script) are bypassed on purpose: they write
# langpack links into the user's own Firefox config dir, force
# MOZ_APP_REMOTINGNAME=org.mozilla.firefox and set MOZ_ALLOW_DOWNGRADE=1,
# which disables the engine's profile-downgrade protection.
KNOWN_BINARIES = (
    Path("/usr/lib64/firefox/firefox"),  # Fedora RPM
    Path("/usr/lib/firefox/firefox"),  # Mozilla APT repository (.deb), Debian
    Path("/opt/firefox/firefox"),
)


def _is_script(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


TOOLS_DIR = "nulavio-tools"


def installed_tools() -> bool:
    """Whether these are the tools a Nulavio install carries (<install>/nulavio-tools), not a source checkout."""
    from . import paths

    return paths.repo_root().name == TOOLS_DIR


def bundled_engine() -> Path | None:
    """The engine of the install these tools belong to; None in a source checkout.

    A Nulavio install carries its tools at <install>/nulavio-tools, beside the engine <install>/nulavio and its
    application.ini (the RPM, the .deb, the Flatpak and the tarball alike). The installed tools use the engine of
    their own install, found from this file's own path, never from PATH or the environment. An install without
    that engine is an error, not a reason to use another browser."""
    from . import paths

    if not installed_tools():
        return None
    install = paths.repo_root().parent
    candidate = install / "nulavio"
    if candidate.is_file() and (install / "application.ini").is_file():
        return candidate
    raise EngineError(
        f"the Nulavio install in {install} is incomplete (no engine or application.ini beside {TOOLS_DIR}): "
        "reinstall the Nulavio package"
    )


def _candidates() -> list[Path]:
    explicit = os.environ.get("NULAVIO_ENGINE")
    if explicit:
        return [Path(explicit)]
    bundled = bundled_engine()
    if bundled is not None:
        return [bundled]  # the installed tools use their own engine, never another browser found on the system
    found = [p for p in KNOWN_BINARIES if p.exists()]
    on_path = shutil.which("firefox")
    if on_path:
        found.append(Path(on_path))
    return found


def find_engine() -> Engine:
    candidates = _candidates()
    if not candidates:
        raise EngineError("no Gecko engine found: install the Nulavio package, or set NULAVIO_ENGINE to a Nulavio build")
    path = None
    for candidate in candidates:
        resolved = candidate.resolve()
        if "/snap/" in str(resolved):
            raise EngineError(
                "the Snap Firefox cannot read profiles under hidden directories such as ~/.local/share; "
                "install the Nulavio package, or set NULAVIO_ENGINE to a Nulavio build"
            )
        if resolved.exists() and not _is_script(resolved):
            path = resolved
            break
    if path is None:
        path = candidates[0].resolve()
    if not os.access(path, os.X_OK):
        raise EngineError(f"engine is not executable: {path}")
    try:
        result = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "MOZ_HEADLESS": "1"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EngineError(f"could not query engine version: {exc}") from exc
    vendor, version = parse_version_output(result.stdout)
    return Engine(path=path, version=version, vendor=vendor)


# `<engine> --version` prints "<Vendor> <Name> <Version>". Track A runs
# Mozilla's Firefox; Track B builds print "Nulavio Nulavio <version>".
_VERSION_RE = re.compile(r"^(?P<product>Mozilla Firefox|Nulavio(?: Nulavio)?) (?P<version>\d+[\w.]*)\s*$", re.M)


def parse_version_output(text: str) -> tuple[str, str]:
    match = _VERSION_RE.search(text)
    if not match:
        raise EngineError(f"unrecognised engine version output: {text.strip()[:120]!r}")
    product = "Nulavio" if match.group("product").startswith("Nulavio") else match.group("product")
    return product, match.group("version")


def check_supported(engine: Engine) -> None:
    if engine.major < MIN_ENGINE_MAJOR:
        raise EngineError(f"{engine.label} is older than the supported floor ({MIN_ENGINE_MAJOR}); update the engine package")


# Set by the test harness (tests/lib/harness.py) only: pull-request CI runs the integration suite on the
# distribution's Firefox, with no Nulavio build. It is not a way to use Nulavio: the docs name it only as the
# harness's (docs/ai/compatibility.md), and the tools of an install do not read it (require_nulavio).
HARNESS_FIREFOX_ENV = "NULAVIO_TEST_DISTRIBUTION_FIREFOX"
PREVIEW_GONE = (
    "{label} is not the Nulavio build. The preview that ran Nulavio's profile on the distribution's Firefox is no "
    "longer offered: install the Nulavio package (https://nulavio.net/en/download/). Profiles made with the preview "
    "stay in {profiles}; to bring their bookmarks and passwords along, see "
    "https://github.com/nulavio/nulavio/blob/main/README.md#if-you-used-the-preview"
)


# The AI Bridge's refusal: what keeps an agent's session visible and contained lives in the Nulavio build (the window's
# band and lock, the guard that holds forms a page sends by itself, Nulavio's pages refusing permission requests).
BRIDGE_NEEDS_NULAVIO = (
    "{label} is not the Nulavio build, and the AI Bridge drives only Nulavio's own engine. Install the Nulavio "
    "package (https://nulavio.net/en/download/), or set NULAVIO_ENGINE to a Nulavio build."
)


def require_nulavio(engine: Engine, environ: Mapping[str, str] | None = None, *, refusal: str = PREVIEW_GONE) -> None:
    """Refuse an engine that is not the Nulavio build, unless the test harness asked for the distribution's Firefox
    (in a source checkout only: the tools of an install drive only the Nulavio build)."""
    environ = os.environ if environ is None else environ
    if engine.vendor == "Nulavio" or (environ.get(HARNESS_FIREFOX_ENV) == "1" and not installed_tools()):
        return
    from . import paths

    raise EngineError(refusal.format(label=engine.label, profiles=paths.profiles_root()))


def validate_url(url: str) -> str:
    if url.startswith("-"):
        raise EngineError("URL must not start with '-'")
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:  # an unclosed "[" in the host, characters NFKC turns into "/", "?", "#" or "@" (#675)
        raise EngineError("URL is malformed") from None
    if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES:
        raise EngineError(f"only {', '.join(sorted(ALLOWED_URL_SCHEMES))} URLs can be opened from the launcher")
    if parsed.scheme.lower() in {"http", "https"} and not parsed.netloc:
        raise EngineError("URL has no host")
    if any(ch in url for ch in "\r\n\x00"):
        raise EngineError("URL contains control characters")
    return url


def build_command(engine: Engine, profile_dir: Path, url: str | None = None, private: bool = False) -> list[str]:
    command = [
        str(engine.path),
        "--profile",
        str(profile_dir),
        # Wayland app_id / X11 WM_CLASS so the desktop shows the Nulavio entry.
        "--name",
        APP_ID,
        "--class",
        APP_ID,
    ]
    if private:
        command.append("--private-window")
        if url:
            command.append(validate_url(url))
    elif url:
        command.append(validate_url(url))
    leaked = FORBIDDEN_FLAGS.intersection(command)
    if leaked:
        raise EngineError(f"forbidden engine flags: {sorted(leaked)}")
    return command


# Besides MOZ_*SANDBOX*: the engine's own check for user namespaces skipped (#312); pages in the parent process,
# with no content sandbox at all; one process for several sites (review of #333).
WEAKENING = {"MOZ_ASSUME_USER_NS", "MOZ_FORCE_DISABLE_E10S", "MOZ_FORCE_DISABLE_FISSION"}


def sandbox_overrides(environ: Mapping[str, str] | None = None) -> list[str]:
    """The variables in `environ` that switch off or weaken the engine's sandboxes or its site isolation:
    MOZ_DISABLE_*SANDBOX*, MOZ_SANDBOX_* and the others of WEAKENING. Read from the 160 engine's strings;
    a knob the engine adds later is not here until it is added."""
    environ = os.environ if environ is None else environ
    return sorted(k for k in environ if (k.upper().startswith("MOZ_") and "SANDBOX" in k.upper()) or k.upper() in WEAKENING)


def launch_env() -> dict[str, str]:
    """Environment for the engine: inherit the session, drop risky knobs.

    Removes variables that disable engine sandboxes or weaken them (`sandbox_overrides`),
    enable remote control, or skip the profile-downgrade check. Sets the remoting name
    (Wayland app_id) so the desktop associates windows with nulavio-preview.desktop.
    Removes an inherited NULAVIO_AI_MIGRATION_FD too: only the AI Bridge gives an engine
    the protection's lock (engine patch 0018), and it sets its own value afterwards.
    """
    env = dict(os.environ)
    overrides = set(sandbox_overrides(env))
    for key in list(env):
        upper = key.upper()
        if (
            key in overrides
            or upper.startswith(("MOZ_MARIONETTE", "MOZ_REMOTE"))
            or upper in {"MOZ_HEADLESS", "MOZ_ALLOW_DOWNGRADE"}
            or key == "NULAVIO_AI_MIGRATION_FD"
        ):
            env.pop(key)
    env["MOZ_APP_REMOTINGNAME"] = APP_ID
    return env


def langpack(engine: Engine, locale: str) -> Path | None:
    """Distribution-provided, Mozilla-signed language pack matching the engine."""
    if not re.fullmatch(r"[a-z]{2,3}(-[A-Z]{2})?", locale):
        return None
    candidate = engine.path.parent / "langpacks" / f"langpack-{locale}@firefox.mozilla.org.xpi"
    return candidate if candidate.is_file() else None
