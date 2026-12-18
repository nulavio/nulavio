#!/usr/bin/env python3
"""Check that nulavio.net serves a given build of the site (after a deploy).

    python3 -I scripts/site/verify_live.py dist/site [--base https://nulavio.net/] [--wait 300]

The pages in CHECKED must come back byte for byte as built (so the deploy is live
and nothing on the way, such as email obfuscation, rewrote them), and the home page
must carry every header of the build's _headers. Every recording and picture the
built pages reference (MEDIA_TYPES: the clips, their captions and stills, the
captures) must come back with HTTP 200, its own Content-Type and
X-Content-Type-Options: nosniff. Retries until --wait seconds have passed,
because a new deployment can take a moment to reach every edge.
Exit status 0 when everything matches, 1 otherwise. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path

# URL path -> file in the build.
CHECKED = {
    "": "index.html",
    "en/": "en/index.html",
    "lista/": "lista/index.html",  # a page next to /api/* and /lista/link/: static files must not go through site/_worker.js
    ".well-known/security.txt": ".well-known/security.txt",
    # The files that turn the package managers' signature checks on: served as reviewed, byte for byte.
    "rpm/nulavio.repo": "rpm/nulavio.repo",
    "apt/nulavio.sources": "apt/nulavio.sources",
}
# Extension -> the media type the host must send for it (docs/design/site-redesign.md, "Hosting and the policy"): a browser
# told nosniff plays or shows a file only under its own type.
MEDIA_TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".vtt": "text/vtt", ".webp": "image/webp"}
USER_AGENT = "nulavio-site-verify (+https://nulavio.net/)"

Fetch = Callable[[str], tuple[int, dict[str, str], bytes]]


def expected_headers(dist: Path) -> dict[str, str]:
    """Header name (lowercase) -> value, from the "/*" rule of the build's _headers."""
    headers: dict[str, str] = {}
    rule = None
    for line in (dist / "_headers").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():
            rule = line.strip()
        elif rule == "/*":
            name, _, value = line.strip().partition(":")
            headers[name.strip().lower()] = value.strip()
    if not headers:
        raise SystemExit("verify_live: no headers for /* in _headers")
    return headers


class _MediaLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.paths: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if not value or name not in ("src", "poster", "href", "srcset"):
                continue
            for candidate in value.split(",") if name == "srcset" else [value]:
                path = candidate.strip().split(" ")[0].split("#")[0].split("?")[0]
                if path.startswith("/") and not path.startswith("//") and Path(path).suffix in MEDIA_TYPES:
                    self.paths.add(path[1:])


def media(dist: Path) -> list[str]:
    """URL paths (no leading slash) of the files in MEDIA_TYPES that the built pages reference on this origin."""
    links = _MediaLinks()
    for page in sorted(dist.rglob("*.html")):
        links.feed(page.read_text(encoding="utf-8"))
    return sorted(links.paths)


def fetch(url: str) -> tuple[int, dict[str, str], bytes]:
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})  # noqa: S310 - https only, checked above
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https only, checked above
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def problems(dist: Path, base: str, get: Fetch) -> list[str]:
    """What the live site does differently from the build; empty when it serves the build."""
    found = []
    want_headers = expected_headers(dist)
    for path, name in CHECKED.items():
        url = base + path
        try:
            status, headers, body = get(url)
        except OSError as e:
            found.append(f"{url}: {e}")
            continue
        want = (dist / name).read_bytes()
        if status != 200:
            found.append(f"{url}: HTTP {status}")
        elif body != want:
            got, exp = hashlib.sha256(body).hexdigest()[:12], hashlib.sha256(want).hexdigest()[:12]
            found.append(f"{url}: {len(body)} bytes (sha256 {got}), the build has {len(want)} (sha256 {exp})")
        if path == "":
            for header, value in want_headers.items():
                if headers.get(header) != value:
                    found.append(f"{url}: {header} is {headers.get(header)!r}, _headers says {value!r}")
    for path in media(dist):
        url = base + path
        try:
            status, headers, _ = get(url)
        except OSError as e:
            found.append(f"{url}: {e}")
            continue
        if status != 200:
            found.append(f"{url}: HTTP {status}")
            continue
        want = MEDIA_TYPES[Path(path).suffix]
        got = headers.get("content-type")
        if (got or "").partition(";")[0].strip().lower() != want:
            found.append(f"{url}: content-type is {got!r}, {want!r} expected")
        if headers.get("x-content-type-options") != "nosniff":
            found.append(f"{url}: x-content-type-options is {headers.get('x-content-type-options')!r}, 'nosniff' expected")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dist", type=Path, help="the build that was deployed (scripts/site/build_site.py --out)")
    parser.add_argument("--base", default="https://nulavio.net/")
    parser.add_argument("--wait", type=int, default=300, help="seconds to keep retrying")
    args = parser.parse_args()
    base = args.base if args.base.endswith("/") else args.base + "/"
    if not base.startswith("https://"):
        parser.error("--base must be an https URL")
    deadline = time.monotonic() + args.wait
    while True:
        found = problems(args.dist, base, fetch)
        if not found:
            pages = ", ".join(base + p for p in CHECKED)
            print(f"{base} serves this build: {pages}, the _headers headers and {len(media(args.dist))} media files")
            return 0
        if time.monotonic() >= deadline:
            print("\n".join(f"verify_live: {p}" for p in found), file=sys.stderr)
            return 1
        time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
