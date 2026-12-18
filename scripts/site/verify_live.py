#!/usr/bin/env python3
"""Check that nulavio.net serves a given build of the site (after a deploy).

    python3 -I scripts/site/verify_live.py dist/site [--base https://nulavio.net/] [--wait 300]

The pages in CHECKED must come back byte for byte as built (so the deploy is live
and nothing on the way, such as email obfuscation, rewrote them), and the home page
must carry every header of the build's _headers. Every recording and picture the
built pages reference (MEDIA_TYPES: the clips, their captions and stills, the
captures, referenced by path, by a path relative to the page or by an https://nulavio.net/ address) must come
back with HTTP 200, its own Content-Type and X-Content-Type-Options: nosniff. A redirect is followed only on the
verified origin: the site's policy would block a file served from another. Retries until --wait seconds have passed,
because a new deployment can take a moment to reach every edge; the last try gets PASS_BUDGET seconds more at most,
and what it could not fetch by then is reported as not checked.
Exit status 0 when everything matches, 1 otherwise. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import sys
import time
import urllib.error
import urllib.parse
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
SITE = "https://nulavio.net/"  # where the built pages are served: the origin of their absolute and relative references
# Seconds the last try may run past --wait (the default 300): site.yml's job has 15 minutes for the build, its unit
# tests, the deploy and this check, and one try reads 6 pages and every media file one after another.
PASS_BUDGET = 240
TIMEOUT = 30  # seconds for each socket wait of a request
# A request that fails: network errors, and http.client's own (a reply cut short, IncompleteRead), which are not OSErrors.
UNAVAILABLE = (OSError, http.client.HTTPException)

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
    def __init__(self, page: str) -> None:
        super().__init__()
        self.page = page  # the page's own URL, which its relative references resolve against
        self.paths: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if not value or name not in ("src", "poster", "href", "srcset"):
                continue
            for candidate in value.split(",") if name == "srcset" else [value]:
                # A srcset candidate is its URL then a descriptor, after any HTML whitespace (a tab too).
                words = candidate.split() if name == "srcset" else [candidate.strip()]
                if not words or not words[0]:
                    continue
                url = urllib.parse.urljoin(self.page, words[0])
                path = urllib.parse.urlsplit(url).path  # no query or fragment
                try:
                    here = _origin(url) == _origin(SITE)  # https://NULAVIO.net:443/ is this origin too
                except ValueError:  # a port that is not a number
                    continue
                if here and Path(path).suffix in MEDIA_TYPES:
                    self.paths.add(path[1:])


def media(dist: Path) -> list[str]:
    """URL paths (no leading slash) of the files in MEDIA_TYPES that the built pages reference on this origin."""
    paths: set[str] = set()
    for page in sorted(dist.rglob("*.html")):
        links = _MediaLinks(SITE + page.relative_to(dist).as_posix())
        links.feed(page.read_text(encoding="utf-8"))
        paths |= links.paths
    return sorted(paths)


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    default = 443 if parts.scheme.lower() == "https" else None
    return parts.scheme.lower(), parts.hostname, default if parts.port is None else parts.port  # :0 is not :443


class SameOrigin(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only on the requested origin (scheme, host and port): urllib's own handler follows one to
    any host, and a file served from there would pass here while the site's policy blocks it in the browser."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            same = _origin(newurl) == _origin(req.full_url)
        except ValueError:  # a port that is not a number, say
            same = False
        if not same:
            if fp is not None:
                fp.close()
            try:
                scheme, host, _ = _origin(newurl)
                target = f"{scheme}://{host}"
            except ValueError:
                target = "an address that cannot be read"
            raise OSError(f"HTTP {code} redirects to {target}, another origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SameOrigin)


def fetch(url: str) -> tuple[int, dict[str, str], bytes]:
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})  # noqa: S310 - https only, checked above
    # A media file is judged by its status and headers only: its body is not read, so a slow download cannot hold
    # the check past its time (problems() starts no request after it; each read waits TIMEOUT at most).
    whole = Path(urllib.parse.urlsplit(url).path).suffix not in MEDIA_TYPES
    try:
        with OPENER.open(request, timeout=TIMEOUT) as response:  # https only, checked above; SameOrigin on redirects
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read() if whole else b""
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read() if whole else b""
    except ValueError as e:  # urllib could not read a redirect's address
        raise OSError(f"cannot follow the reply: {e}") from e


def problems(
    dist: Path, base: str, get: Fetch, until: float | None = None, clock: Callable[[], float] = time.monotonic
) -> list[str]:
    """What the live site does differently from the build; empty when it serves the build. No request starts once
    clock() reaches until: what is left is reported as not checked."""
    found = []
    want_headers = expected_headers(dist)

    def fetched(url: str) -> tuple[int, dict[str, str], bytes] | None:
        if until is not None and clock() >= until:
            found.append(f"{url}: not checked, out of time")
            return None
        try:
            return get(url)
        except UNAVAILABLE as e:
            found.append(f"{url}: {e}")
            return None

    for path, name in CHECKED.items():
        url = base + path
        if (reply := fetched(url)) is None:
            continue
        status, headers, body = reply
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
        if (reply := fetched(url)) is None:
            continue
        status, headers, _ = reply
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
        found = problems(args.dist, base, fetch, until=deadline + PASS_BUDGET)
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
