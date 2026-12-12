#!/usr/bin/env python3
"""Assemble the static nulavio.net site (site/) with the brand tokens and logo.

    python3 -I scripts/site/build_site.py --out dist/site
    python3 -I scripts/site/build_site.py --release [--commit <sha>] --out dist/site

The output is plain files for Cloudflare Pages (direct upload): no build
tool, no JavaScript in the pages, no third-party resources. The pages are the
landing (index.html, en/index.html; landing.css, and inter.css for the brand's face,
served from assets/fonts/), the waitlist pages (lista/, en/waitlist/, and the link
page under each; waitlist.css) and the engineering document (engenharia/,
en/engineering/; site.css). site/_worker.js is not a page script:
Cloudflare runs it for /api/* and the two link pages only (site/_routes.json),
to store waitlist sign-ups and to remove one for whoever holds its link.

The pages carry placeholders that this script stamps (landing spec §2.3, §9):
{{commit}}, {{date_pt}}, {{date_en}}, {{firefox}} (browser/build/engine.json),
{{patches}} (browser/patches/series), {{ubo}} (browser/distribution/
extensions.lock.json), {{defaults}} (the annotated defaults of browser/config/
prefs/baseline.js), {{buildid}} and, per figure, {{onscreen:<id>}},
{{port:<id>}} and {{wh:<file>}} from site/assets/shots/manifest.json (written
by scripts/site/capture_site.py), and the two text excerpts {{e1}} (the real
output of ``prefs explain``) and {{e2}} (the header lines of site/_headers).
{{shots_firefox}} is the Firefox version the captures' build reports. The
recorded scenes of the engineering pages (site/assets/clips/, with their own
manifest.json, written by scripts/site/record_site.py) say what they are the same
way, per scene and in the page's language: {{clip:<scene>}} is the provenance line (the engine's version, the
build and the start of the WebM's SHA-256), {{clip_s:<scene>}} its length in whole
seconds, {{clip_said:<scene>}} its transcript, read from the window at capture time, and
{{clip_edits:<scene>}} what was done to it afterwards (the manifest's edits and this recording's
cuts, and which frame its still picture is, from stills.json of scripts/site/scene_stills.py).
{{shot:<file>}} is the commit a capture was taken at and {{origin}} the
commit(s) the numbers, excerpts and captures come from; outside --release
they say so when the tree had changes or the build predates the commit.
The build fails if a ``{{`` is left.
The agent instruction files of site/ (AGENT_FILES) are left out of the output.

The "What's new" pages (novidades/, en/whats-new/, an index and one page per version)
are generated from packaging/whats-new/ for the versions up to the published one
(scripts/site/whats_new_pages.py); the download pages link to the published version's page
when it has one (the release refuses a version without its record).

The fingerprinting comparison (engenharia/impressao-digital/, en/engineering/fingerprinting/) is
generated from tests/fixtures/privacytests/ by scripts/site/privacytests_pages.py (#437).

The download pages (baixar/, en/download/) describe a published release:
{{release_version}}, {{key_fpr}}, {{repo_file}} and {{key_url}} come from
packaging/release.json. Until it names a version and a key fingerprint and
site/keys/nulavio-packages.asc holds that key, the pages are left out of the
site, so nothing offers a download that does not exist. The same holds for
Ubuntu: what sits between <!--apt:on--> and <!--/apt:on--> is kept, with
{{sources_file}}, only once release.json names the APT source file (the first
release published with the APT repository sets it); until then the
<!--apt:off--> blocks are kept instead. The engineering pages (engenharia/,
en/engineering/) say whether a release is out the same way: <!--release:on-->
blocks, with {{release_version}}, once release.json names a version, and
<!--release:off--> blocks until then.

By default the site is built from the working tree (unit tests run on a
shared, possibly dirty tree). ``--release`` is how the published site is
built: it refuses a dirty tree, extracts ``--commit`` with ``git archive``
and builds from that copy only; the captures' manifest must name that
commit. Evidence mode (spec §2.2): only ``text`` (paths are references, not
links) is implemented while the repository is private.
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import hashlib
import html
import json
import math
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import privacytests_pages
import whats_new_pages
from clip_identity import checked_sha256, webm_sha256

ROOT = Path(__file__).resolve().parents[2]
ASSETS = {
    "assets/tokens.css": Path("browser/startpage/tokens.css"),
    "assets/nulavio-symbol.svg": Path("docs/brand/assets/logo/nulavio-symbol.svg"),
    "assets/nulavio-symbol-dark-on-light.svg": Path("docs/brand/assets/logo/nulavio-symbol-dark-on-light.svg"),
    "assets/nulavio-lockup-horizontal.svg": Path("docs/brand/assets/logo/nulavio-lockup-horizontal.svg"),
    "assets/nulavio-lockup-horizontal-on-dark.svg": Path("docs/brand/assets/logo/nulavio-lockup-horizontal-on-dark.svg"),
    "assets/nulavio-tile.svg": Path("docs/brand/assets/logo/nulavio-tile.svg"),
    "assets/favicon.svg": Path("docs/brand/assets/favicon/favicon.svg"),
    "favicon.ico": Path("docs/brand/assets/favicon/favicon.ico"),
}
# Page -> capture locale (manifest figures are per locale).
PAGES = {
    "index.html": "pt-BR",
    "en/index.html": "en-US",
    "lista/index.html": "pt-BR",
    "en/waitlist/index.html": "en-US",
    "lista/link/index.html": "pt-BR",
    "en/waitlist/link/index.html": "en-US",
    "engenharia/index.html": "pt-BR",
    "en/engineering/index.html": "en-US",
    "404.html": None,
}
STYLESHEETS = ("site.css", "landing.css", "inter.css", "waitlist.css")  # served from /assets/
# Instructions for agents working on site/ (site/AGENTS.md, and CLAUDE.md that imports it): kept in the
# source, never copied into the build, so the deploy does not publish them (#1261). Any directory.
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
DOWNLOAD_PAGES = {"baixar/index.html": "pt-BR", "en/download/index.html": "en-US"}
PUBLIC_KEY = Path("site/keys/nulavio-packages.asc")
REPO_FILE = Path("site/rpm/nulavio.repo")
SOURCES_FILE = Path("site/apt/nulavio.sources")
APT_BLOCK = re.compile(r"<!--apt:(on|off)-->(.*?)<!--/apt:\1-->\n?", re.S)
COMPANION_BLOCK = re.compile(r"<!--companion:(on|off)-->(.*?)<!--/companion:\1-->\n?", re.S)
# The engineering pages say whether a release is out, and which: what sits between
# <!--release:on--> and <!--/release:on--> is kept, with {{release_version}}, only when
# packaging/release.json names a published version; the <!--release:off--> blocks otherwise.
RELEASE_BLOCK = re.compile(r"<!--release:(on|off)-->(.*?)<!--/release:\1-->\n?", re.S)
ENGINEERING_PAGES = {"engenharia/index.html", "en/engineering/index.html"}
# The download pages link to what is new in the published version when it has its page.
WHATSNEW_BLOCK = re.compile(r"<!--whatsnew:(on|off)-->(.*?)<!--/whatsnew:\1-->\n?", re.S)
E1_CATEGORIES = ("tracking", "https")
SCALE = 2  # captures are taken at devPixelsPerPx=2; width/height attributes are CSS px
# Notes appended to a commit outside --release, so a development build never passes for a release.
NOTES = {
    "pt-BR": {"dirty": "árvore com alterações", "older": "build anterior ao commit",
              "numbers": "números e trechos", "shots": "capturas", "and": " e ", "then": " e do commit "},
    "en-US": {"dirty": "tree with changes", "older": "build older than the commit",
              "numbers": "numbers and excerpts", "shots": "captures", "and": " and ", "then": " and commit "},
}  # fmt: skip
REF = re.compile(r'(<code class="ref"[^>]*>)([^<]*)(</code>)')
# The link preview (#199). The landing and the fingerprinting comparison write their own; every other
# page that a search engine may list takes the site's picture in its language, with the page's own
# title, description and address (link_preview). The pictures come from scripts/site/og-template.html
# and the alternative text is what each one shows; a page behind noindex (the waitlist's link page,
# the 404) gets none, because its address is not one to share.
LINK_PREVIEW = {
    "pt-BR": {
        "image": "assets/og-pt.png",
        "locale": "pt_BR",
        "other": "en_US",
        "alt": "Nulavio. A web é sua. Seus dados também. Navegador para Linux. nulavio.net",
    },
    "en": {
        "image": "assets/og-en.png",
        "locale": "en_US",
        "other": "pt_BR",
        "alt": "Nulavio. Your web. Your rules. A browser for Linux. nulavio.net/en",
    },
}
LINK_PREVIEW_SIZE = (1200, 630)
ORIGIN = "https://nulavio.net/"


class BuildError(RuntimeError):
    pass


def git(*args: str, cwd: Path = ROOT) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


# -- values stamped into the pages --------------------------------------------------------


def patch_count(src: Path) -> int:
    lines = (src / "browser" / "patches" / "series").read_text(encoding="utf-8").splitlines()
    return sum(1 for line in lines if line.strip() and not line.lstrip().startswith("#"))


def ublock_version(src: Path) -> str:
    lock = json.loads((src / "browser" / "distribution" / "extensions.lock.json").read_text(encoding="utf-8"))
    return next(e["version"] for e in lock["extensions"] if e["key"] == "ublock-origin")


def default_count(src: Path) -> int:
    """The defaults Nulavio changes and documents: each has a @why and a @tradeoff (tests/unit/test_prefs_and_guard.py)."""
    lines = (src / "browser" / "config" / "prefs" / "baseline.js").read_text(encoding="utf-8").splitlines()
    return sum(1 for line in lines if line.startswith("user_pref("))


def firefox_version(src: Path) -> str:
    return json.loads((src / "browser" / "build" / "engine.json").read_text(encoding="utf-8"))["firefox"]


def prefs_explain(src: Path, category: str) -> str:
    """The launcher's own output, run exactly as bin/nulavio runs it (python3 -I, launcher on sys.path)."""
    result = subprocess.run(
        [
            "python3", "-I", "-B", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from nulavio_launcher.cli import main; sys.exit(main(sys.argv[2:]))",
            str(src / "launcher"), "prefs", "explain", "--category", category,
        ],
        capture_output=True, text=True, timeout=60, cwd=src,
    )  # fmt: skip
    if result.returncode != 0 or not result.stdout.strip():
        raise BuildError(f"prefs explain --category {category} failed: {result.stderr[-400:]}")
    return result.stdout.rstrip("\n")


def excerpt_e1(src: Path) -> str:
    blocks = [f"$ bin/nulavio prefs explain --category {c}\n{prefs_explain(src, c)}" for c in E1_CATEGORIES]
    return "\n".join(blocks)


def header_lines(site: Path) -> list[str]:
    """The header lines of site/_headers: no comments, no blank lines, no path patterns."""
    out = []
    for line in (site / "_headers").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and line[:1].isspace():
            out.append(line.strip())
    return out


def armored_fingerprint(path: Path) -> str | None:
    """The primary key fingerprint of an armored public key, read with gpg (no keyring is touched)."""
    with tempfile.TemporaryDirectory(prefix="nulavio-site-gpg-") as home:
        try:
            result = subprocess.run(
                ["gpg", "--homedir", home, "--quiet", "--with-colons", "--show-keys", str(path)],
                capture_output=True, text=True, timeout=30,
            )  # fmt: skip
        except FileNotFoundError:
            raise BuildError("gpg is needed to check the release key behind the download pages") from None
    fprs = [line.split(":")[9] for line in result.stdout.splitlines() if line.startswith("fpr:")]
    return fprs[0] if result.returncode == 0 and fprs else None


def release_values(src: Path, *, site: Path | None = None) -> dict[str, str] | None:
    """Values for the download pages, or None while no release is published (the pages are then left out)."""
    release = json.loads((src / "packaging" / "release.json").read_text(encoding="utf-8"))
    version, fpr = release.get("version", ""), release.get("key_fingerprint", "").replace(" ", "").upper()
    if not (version and fpr):
        return None
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)+-[0-9.]+", version):
        raise BuildError(f"packaging/release.json: version {version!r} is not <firefox>-<release> (as in the tag)")
    if site is None:
        site = src / "site"
    key = site / PUBLIC_KEY.relative_to("site")
    if not key.is_file():
        raise BuildError(f"packaging/release.json names a key but {PUBLIC_KEY} is missing")
    if armored_fingerprint(key) != fpr:
        raise BuildError(f"{PUBLIC_KEY} is not the key {fpr} that packaging/release.json names")
    # The .repo file turns dnf's signature checks on: it is served from this tree, never from the
    # package bucket, where whoever can upload packages could also turn the checks off.
    if release["repo_file"] != f"https://nulavio.net/{REPO_FILE.relative_to('site')}":
        raise BuildError(f"packaging/release.json: repo_file must be the site's own {REPO_FILE}")
    repo_file = site / REPO_FILE.relative_to("site")
    repo_lines = repo_file.read_text(encoding="utf-8").splitlines() if repo_file.is_file() else []
    if not {"gpgcheck=1", "repo_gpgcheck=1", f"gpgkey={release['key_url']}"} <= set(repo_lines):
        raise BuildError(f"{REPO_FILE} must have gpgcheck=1, repo_gpgcheck=1 and gpgkey={release['key_url']}")
    values = {
        "release_version": version,
        "key_fpr": " ".join(fpr[i : i + 4] for i in range(0, len(fpr), 4)),
        "key_fpr_plain": fpr,  # as dnf prints it when it asks to import the key
        "repo_file": release["repo_file"],
        "key_url": release["key_url"],
        "apt": "off",
        "companion": "off",
    }
    if "flatpak_bundle" in release:
        # #467: the bundle never updated itself (R75), so the pages offer no Flatpak until Flathub (#88-#91).
        raise BuildError("packaging/release.json: the download pages offer no Flatpak bundle until Flathub (#467)")
    if "companion_apk" in release:
        # The first release that carries the Companion's signed APK on (ADR 0014; release_metadata.py
        # sets the name from the published assets). The certificate is the one in this tree.
        if not re.fullmatch(r"nulavio-companion-[0-9]+(\.[0-9]+)+\.apk", release["companion_apk"]):
            raise BuildError("packaging/release.json: companion_apk must be nulavio-companion-<version>.apk")
        certificate = site / "keys" / "nulavio-companion.der"
        values.update(
            companion="on",
            companion_apk=release["companion_apk"],
            companion_fpr=hashlib.sha256(certificate.read_bytes()).hexdigest(),
        )
    if "apt_sources" in release:
        # Like the .repo file: the source file decides whether apt checks signatures, so it is
        # the site's own, and the key in it is the one the pages show.
        if release["apt_sources"] != f"https://nulavio.net/{SOURCES_FILE.relative_to('site')}":
            raise BuildError(f"packaging/release.json: apt_sources must be the site's own {SOURCES_FILE}")
        sources_file = site / SOURCES_FILE.relative_to("site")
        if sources_key(sources_file) != key.read_text(encoding="ascii").strip("\n").split("\n"):
            raise BuildError(f"{SOURCES_FILE} must carry {PUBLIC_KEY} as its Signed-By key")
        digest = hashlib.sha256(sources_file.read_bytes()).hexdigest()
        values.update(apt="on", sources_file=release["apt_sources"], sources_sha256=digest)
    return values


def sources_key(path: Path) -> list[str]:
    """The armored key in a deb822 source file's Signed-By field (continuation lines, "." for blank)."""
    lines = path.read_text(encoding="ascii").splitlines() if path.is_file() else []
    if "Signed-By:" not in lines:
        return []
    key = []
    for line in lines[lines.index("Signed-By:") + 1 :]:
        if not line.startswith(" "):
            break
        key.append("" if line == " ." else line[1:])
    return key


def choose_blocks(text: str, blocks: re.Pattern, which: str) -> str:
    """Keep the <!--name:on--> or the <!--name:off--> blocks of a page, as release.json says."""

    def keep(match: re.Match) -> str:
        if match.group(1) != which:
            return ""
        body = match.group(2)
        return body[1:] if body.startswith("\n") else body  # a block on lines of its own leaves no blank line

    return blocks.sub(keep, text)


def choose_apt_blocks(text: str, apt: str) -> str:
    """Keep the <!--apt:on--> or the <!--apt:off--> blocks of a download page, as release.json says."""
    return choose_blocks(text, APT_BLOCK, apt)


def commit_date(src_commit: str) -> dt.date:
    return dt.date.fromisoformat(git("log", "-1", "--format=%cs", src_commit))


@functools.cache
def commit_time(src_commit: str) -> dt.datetime:
    return dt.datetime.fromisoformat(git("log", "-1", "--format=%cI", src_commit))


def build_time(buildid: str) -> dt.datetime:
    """A Gecko BuildID is the UTC time the build was packaged."""
    return dt.datetime.strptime(buildid, "%Y%m%d%H%M%S").replace(tzinfo=dt.UTC)


def shot_notes(entry: dict, manifest: dict) -> list[str]:
    """What keeps a capture from being a release capture: a changed tree, or a build older than the commit."""
    notes = []
    if not entry.get("worktree_clean", manifest.get("worktree_clean", False)):
        notes.append("dirty")
    try:
        if build_time(entry["buildid"]) < commit_time(entry["commit"]):
            notes.append("older")
    except (subprocess.CalledProcessError, ValueError):
        notes.append("older")  # the commit or the build time cannot be read: do not vouch for it
    return notes


def load_manifest(site: Path) -> dict:
    path = site / "assets" / "shots" / "manifest.json"
    if not path.exists():
        return {"files": [], "figures": {}}
    manifest = json.loads(path.read_text(encoding="utf-8"))
    for shot in manifest["files"]:
        name = shot["file"]
        if Path(name).name != name:
            raise BuildError(f"invalid screenshot filename in manifest: {name!r}")
        try:
            checked_sha256(path.parent / name, shot.get("sha256"))
        except ValueError as exc:
            raise BuildError(str(exc)) from exc
    return manifest


def load_clips(site: Path, captures_buildid: str) -> dict:
    """Check each recording against the captures' build and each of its stills against the WebM being served."""
    path = site / "assets" / "clips" / "manifest.json"
    if not path.exists():
        return {}
    record = json.loads(path.read_text(encoding="utf-8"))
    clips = record["recordings"]
    stills_path = path.with_name("stills.json")
    stills = json.loads(stills_path.read_text(encoding="utf-8"))["stills"] if stills_path.exists() else {}
    expected = set()
    for key, clip in clips.items():
        buildid = clip.get("capture", {}).get("buildid")
        if not re.fullmatch(r"[0-9]{14}", captures_buildid):
            raise BuildError(f"{key}: no valid captures' BuildID to compare with recording build {buildid!r}")
        if buildid != captures_buildid:
            raise BuildError(f"{key}: recording build {buildid!r} differs from captures' build {captures_buildid!r}")
        try:
            digest = webm_sha256(path.parent, key, clip)
            for suffix in ("still", "still-narrow", "detail"):
                name = f"{key}-{suffix}.webp"
                expected.add(name)
                still = stills.get(name, {})
                if still.get("recording") != key or still.get("source_webm_sha256") != digest:
                    raise BuildError(f"{name}: stills.json must identify {key}.webm with SHA-256 {digest}")
                checked_sha256(path.parent / name, still.get("sha256"))
        except ValueError as e:
            raise BuildError(str(e)) from e
    if extra := stills.keys() - expected:
        raise BuildError(f"stills without a matching recording: {sorted(extra)}")
    return {**clips, "_edits": record.get("edits", []), "_stills": stills}


# What was done to a recording after its capture, as the page says it: one phrase for each sentence of the
# manifest's "edits", matched as a whole sentence. A sentence with no phrase here, or one that says more than
# the sentence matched here, stops the build: an edit the page does not disclose is not published.
CLIP_EDITS = (
    (
        "cursor",
        r"cursor and click ripples drawn on the frames afterwards"
        r" \(a headless window has no pointer; hover states are not shown\)",
        "cursor e cliques desenhados depois",
        "cursor and clicks drawn afterwards",
    ),
    # Said only of a recording in which something is typed, as its transcript says.
    (
        "typing",
        r"typing shown at a fixed pace of one frame per key, each key really typed into the field",
        "digitação em ritmo fixo",
        "typing at a fixed pace",
    ),
    # Said with each recording's own cuts and their seconds, below. The seconds hold more than waiting (the script
    # prepares the window, and a routed tab gets a fixed pause), so the page says only that they were cut.
    (
        "cut",
        r"the video holds the outgoing window's last frame until its final Recorder\.watch call returns\."
        r" The real seconds cut run from that return to Recorder\.cut, when the next window is ready to film\."
        r" During this interval nothing is recorded\. The cut includes either the rest of a new instance starting and"
        r" the script preparing its window \(its size, layout and fixture pages, then at least 2 s in which the content"
        r" blocker's button did not mark a tab as loaded before the blocker was ready, which does not show that the"
        r" blocker is installed\), or the rest of an instance already running opening the link, the script selecting"
        r" that tab and a fixed [0-9]+(?:\.[0-9]+)? s pause after the page loads, so the tab's loading animation is over\."
        r" The cut excludes any start-up or routing while the outgoing window was still being filmed",
        None,
        None,
    ),
    (
        "held",
        r"the last frame is held for (?P<n>[0-9]+(?:\.[0-9]+)?) s at the end",
        "último quadro mantido por {n} s",
        "last frame held for {n} s",
    ),
)
TYPED = re.compile(r"\bdigitad[ao]\b|\btyped\b")
CLIP_WORDS = {
    "pt-BR": {
        "edited": "Vídeo editado: ",
        "cut": "{n} s cortados",
        "still": "Imagem parada: o quadro dos {n} s, sem cursor.",
    },
    "en-US": {
        "edited": "Edited video: ",
        "cut": "{n} s cut",
        "still": "Still picture: the frame at {n} s, no cursor.",
    },
}


def seconds(value: float | str, locale: str, tenths: bool = False) -> str:
    """19 for 19.0 and 18.6, 0.8 (0,8 in Portuguese) below ten seconds when it is not whole. With `tenths`, a time
    that is not whole keeps its tenth at any length (10.1, not 10): a still's time, which must never be said
    earlier than the frame is on screen."""
    number = float(value)
    whole = number == round(number) or (number >= 10 and not tenths)
    text = f"{number:.0f}" if whole else f"{number:.1f}"
    return text.replace(".", ",") if locale == "pt-BR" else text


def clip_edits(clips: dict, scene: str, locale: str) -> str:
    """One line: every edit the manifest records for the recordings, this one's cuts, and which frame the still is."""
    clip, words, said = clips[f"{scene}-{locale}"], CLIP_WORDS[locale], []
    cut_sentence = False
    for sentence in clips["_edits"]:
        for kind, pattern, pt, en in CLIP_EDITS:
            match = re.fullmatch(pattern, sentence)
            if not match:
                continue
            if kind == "typing" and not TYPED.search(clip["transcript"]):
                break  # nothing is typed in this recording
            if pt is None:
                cut_sentence = True
                said += [words["cut"].format(n=seconds(c["real_seconds_cut"], locale)) for c in clip["cuts"]]
            else:
                phrase = pt if locale == "pt-BR" else en
                said.append(phrase.format(**{k: seconds(v, locale) for k, v in match.groupdict().items()}))
            break
        else:
            raise BuildError(f"the recordings' manifest records an edit the page has no words for: {sentence!r}")
    if clip["cuts"] and not cut_sentence:
        raise BuildError(f"{scene} ({locale}) has cuts and the manifest's edits do not say why")
    line = words["edited"] + " · ".join(said) + "."
    still = clips["_stills"].get(f"{scene}-{locale}-still.webp")
    if still is None:  # the still is served with the scene: which frame it is is said, or nothing is built
        raise BuildError(f"{scene} ({locale}): its still is not in stills.json, so the page cannot say which frame it is")
    return line + " " + words["still"].format(n=seconds(still_time(still), locale, tenths=True))


def still_time(still: dict) -> float:
    """The time the page gives for a still: the first tenth of a second at which the video shows it. The capture's
    own time can be before that (the video takes a capture from its next frame on), and rounded down it pointed
    at the frame before."""
    first, end = still["shown_s"]
    when = math.ceil(first * 10 - 1e-6) / 10
    if when >= end:
        raise BuildError(f"{still['frame']} of {still['recording']} is on screen for less than a tenth of a second")
    return when


def clip_stamp(clips: dict, name: str, scene: str, locale: str | None, page: str) -> str:
    """What a recorded scene says of itself on the page, from its manifest and never typed."""
    try:
        clip = clips[f"{scene}-{locale}"]
        if name == "clip_edits":
            return html.escape(clip_edits(clips, scene, locale), quote=False)
        if name == "clip_s":
            return str(round(clip["duration_s"]))
        if name == "clip_said":
            return html.escape(clip["transcript"], quote=False)
        webm = next(f for f in clip["files"] if f["file"] == f"{scene}-{locale}.webm")
        capture = clip["capture"]
        return f"Firefox {capture['firefox']} · build {capture['buildid']} · WebM sha256 {webm['sha256'][:12]}…"
    except (KeyError, StopIteration):
        raise BuildError(f"{page}: no recording of {scene} ({locale}) in the clips manifest") from None


def stamps(src: Path, commit: str, manifest: dict, site: Path) -> dict[str, str]:
    date = commit_date(commit)
    buildids = {f["buildid"] for f in manifest["files"]}
    if len(buildids) > 1:
        raise BuildError(f"the captures come from different builds: {sorted(buildids)}")
    if buildids and "buildid" in manifest and manifest["buildid"] not in buildids:
        raise BuildError(f"the captures' manifest names build {manifest['buildid']!r}, but its files name {sorted(buildids)}")
    values = {
        "commit": git("rev-parse", "--short=7", commit),
        "date_pt": date.strftime("%d/%m/%Y"),
        "date_en": date.isoformat(),
        "firefox": firefox_version(src),
        "patches": str(patch_count(src)),
        "ubo": ublock_version(src),
        "defaults": str(default_count(src)),
        "buildid": next(iter(buildids)) if buildids else "",
        "shots_firefox": manifest.get("firefox", ""),
        "e1": html.escape(excerpt_e1(src), quote=False),
        "e2": html.escape("\n".join(header_lines(site)), quote=False),
    }
    return {k: v for k, v in values.items() if v}


def describe(commit: str, notes: list[str], locale: str, what: str | None = None) -> str:
    words = NOTES[locale]
    parts = ([words[what]] if what else []) + [words[n] for n in dict.fromkeys(notes)]
    return f"{commit} ({'; '.join(parts)})" if parts else commit


def origin(values: dict[str, str], manifest: dict, locale: str) -> str:
    """The commit(s) behind the page: one commit when the tree and every capture agree, else each named."""
    source, source_notes = values["commit"], (["dirty"] if values.get("source_dirty") else [])
    shots: dict[str, list[str]] = {}
    for entry in manifest["files"]:
        shots.setdefault(entry["commit"], []).extend(shot_notes(entry, manifest))
    if not shots or set(shots) == {source}:
        return describe(source, source_notes + shots.get(source, []), locale)
    words = NOTES[locale]
    commits = words["and"].join(sorted(shots))
    notes = [n for c in sorted(shots) for n in shots[c]]
    return describe(source, source_notes, locale, "numbers") + words["then"] + describe(commits, notes, locale, "shots")


def break_points(text: str) -> str:
    """Paths and test names break after a / or _, not in the middle of a word."""
    return REF.sub(lambda m: m.group(1) + re.sub(r"([/_])", r"\1<wbr>", m.group(2)) + m.group(3), text)


def stamp_page(
    text: str, values: dict[str, str], manifest: dict, locale: str | None, page: str, clips: dict | None = None
) -> str:
    files = {f["file"]: f for f in manifest["files"]}

    def figure(key: str) -> dict:
        try:
            return manifest["figures"][key][locale]
        except KeyError:
            raise BuildError(f"{page}: no capture for {key} ({locale}) in the manifest") from None

    def replace(match: re.Match) -> str:
        name, _, arg = match.group(1).partition(":")
        if name == "onscreen":
            return html.escape(figure(arg)["transcript"], quote=False)
        if name == "port":
            return str(figure(arg)["port"])
        if name == "wh":
            entry = files.get(arg)
            if entry is None:
                raise BuildError(f"{page}: {arg} is not in the manifest")
            return f'width="{round(entry["width"] / SCALE)}" height="{round(entry["height"] / SCALE)}"'
        if name == "shot":
            entry = files.get(arg)
            if entry is None:
                raise BuildError(f"{page}: {arg} is not in the manifest")
            return describe(entry["commit"], shot_notes(entry, manifest), locale)
        if name == "origin":
            return origin(values, manifest, locale)
        if name in ("clip", "clip_s", "clip_said", "clip_edits"):
            return clip_stamp(clips or {}, name, arg, locale, page)
        if name in values:
            return values[name]
        return match.group(0)

    return keep_addresses(break_points(re.sub(r"\{\{([a-z_0-9]+(?::[A-Za-z0-9_.-]+)?)\}\}", replace, text)), page)


# Cloudflare, which serves the site, can rewrite every address in a page ("email obfuscation") and add a
# script to put them back. The site's own policy allows no script, so the security contact showed as
# "[email protected]" and the page stopped matching the build (verify_live.py). These comments are
# Cloudflare's own way for a page to opt out, so the pages do not depend on how the zone is set.
EMAIL_OFF = ("<!--email_off-->", "<!--/email_off-->")


def keep_addresses(text: str, page: str) -> str:
    if text.count("<body>") != 1 or text.count("</body>") != 1:
        raise BuildError(f"{page}: expected exactly one <body> and one </body>")
    return text.replace("<body>", f"<body>\n{EMAIL_OFF[0]}").replace("</body>", f"{EMAIL_OFF[1]}\n</body>")


# A page that writes its own preview writes all of it, none blank; a partial one would hide the site's picture.
CARD = (
    "og:type", "og:site_name", "og:locale", "og:url", "og:title", "og:description", "og:image", "og:image:type",
    "og:image:width", "og:image:height", "og:image:alt", "twitter:card", "twitter:image", "twitter:image:alt",
)  # fmt: skip


def link_preview(text: str, page: str) -> str:
    """The page with the link-preview tags in its head, when it is to have them and has none. The head
    is read as HTML (attributes in any order, comments ignored) and the tags go before its own </head>
    end tag, in any case and never one inside a comment; a page behind noindex has no preview, and a
    page that writes its own writes a whole one."""
    discovery = Discovery(text)
    shared = not discovery.noindex and bool(discovery.canonicals)
    if discovery.card:
        if not shared:
            raise BuildError(f"{page}: a page behind noindex or without a canonical address has no link preview")
        missing = [key for key in CARD if not discovery.card.get(key, "").strip()]
        if missing:
            raise BuildError(f"{page}: its own link preview lacks {', '.join(missing)}")
        return text
    if not shared:
        return text
    language, title, description = discovery.language, discovery.title.strip(), discovery.description.strip()
    if not (language in LINK_PREVIEW and title and description and len(discovery.canonicals) == 1):
        raise BuildError(f"{page}: a link preview needs a language of the site, a title, a description and one canonical address")
    preview = LINK_PREVIEW[language]
    image = ORIGIN + preview["image"]
    # Another language only when a link names it at another address: a page's link to itself is no translation.
    other = preview["other"].split("_")[0].lower()
    translated = any(
        a.get("hreflang", "").split("-")[0].lower() == other and a.get("href") != discovery.canonicals[0]
        for a in discovery.alternates
    )
    alternate = f'<meta property="og:locale:alternate" content="{preview["other"]}">\n' if translated else ""
    tags = (
        '<meta property="og:type" content="website">\n'
        '<meta property="og:site_name" content="Nulavio">\n'
        f'<meta property="og:locale" content="{preview["locale"]}">\n'
        f"{alternate}"
        f'<meta property="og:url" content="{html.escape(discovery.canonicals[0])}">\n'
        f'<meta property="og:title" content="{html.escape(" ".join(title.split()))}">\n'
        f'<meta property="og:description" content="{html.escape(description)}">\n'
        f'<meta property="og:image" content="{image}">\n'
        '<meta property="og:image:type" content="image/png">\n'
        f'<meta property="og:image:width" content="{LINK_PREVIEW_SIZE[0]}">\n'
        f'<meta property="og:image:height" content="{LINK_PREVIEW_SIZE[1]}">\n'
        f'<meta property="og:image:alt" content="{html.escape(preview["alt"])}">\n'
        '<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="twitter:image" content="{image}">\n'
        f'<meta name="twitter:image:alt" content="{html.escape(preview["alt"])}">\n'
    )
    if discovery.head_end is None:
        raise BuildError(f"{page}: a link preview goes before the head's </head>, and the page has none")
    return text[: discovery.head_end] + tags + text[discovery.head_end :]


# -- build --------------------------------------------------------------------------------


def rel_tokens(value: str) -> set[str]:
    """A rel attribute as HTML reads it: tokens split on ASCII whitespace, compared without case."""
    return {token.lower() for token in re.split(r"[\t\n\f\r ]+", value) if token}


class Discovery(HTMLParser):
    """Read discovery directives from the rendered head, including future noindex pages.

    The head is read as HTML (#900): it ends at the parser's own </head> end tag (in any case, never
    one inside a comment, a script or the title) or where the body starts, and head_end is where that
    end tag starts in the text (None when the page writes none). rel is a list of tokens, and a title
    is text: a literal < in it is part of it, also on a parser without the escapable raw text of
    Python 3.14, which not every 3.12 release has (3.12.11 does not)."""

    def __init__(self, text: str):
        super().__init__()
        self.canonicals: list[str] = []
        self.alternates: list[dict[str, str]] = []
        self.noindex = False
        # For the link preview: the page's language, title and description, and the preview tags it wrote.
        self.language = self.title = self.description = ""
        self.card: dict[str, str] = {}
        self.head_end: int | None = None
        self._in_title = self._raw_title = self._done = False
        self._lines = [0] + [match.end() for match in re.finditer("\n", text)]
        self.feed(text)
        self.close()
        if self._raw_title:
            self.title = html.unescape(self.title)

    def handle_starttag(self, tag, attrs):
        if self._done or tag == "body":
            self._done = True
            return
        attrs = {key: value or "" for key, value in attrs}
        self._in_title = tag == "title"
        if self._in_title and "title" not in getattr(self, "RCDATA_CONTENT_ELEMENTS", ()):
            # An older parser reads the title's text as markup: read it to its end tag as raw text, as
            # script is read, and resolve its character references once it is whole.
            self.set_cdata_mode("title")
            self._raw_title = True
        if tag == "html":
            self.language = attrs.get("lang", "")
        if tag == "meta":
            key = attrs.get("property") or attrs.get("name", "")
            if key.lower() == "description":
                self.description = attrs.get("content", "")
            if key.lower().startswith(("og:", "twitter:")):
                self.card[key.lower()] = attrs.get("content", "")
        if tag == "meta" and attrs.get("name", "").lower() == "robots":
            self.noindex |= bool({"noindex", "none"} & set(re.split(r"[\s,]+", attrs.get("content", "").lower())))
        rel = rel_tokens(attrs.get("rel", "")) if tag == "link" else set()
        if "canonical" in rel:
            self.canonicals.append(attrs["href"])
        # A translation; an alternate style sheet is not one.
        if "alternate" in rel and "stylesheet" not in rel and "hreflang" in attrs:
            self.alternates.append({**attrs, "rel": "alternate"})

    def handle_endtag(self, tag):
        if self._done:
            return
        self._in_title &= tag != "title"
        if tag == "head":
            line, column = self.getpos()
            self.head_end = self._lines[line - 1] + column
            self._done = True

    def handle_data(self, data):
        if self._in_title and not self._done:
            self.title += data


def write_sitemap(out: Path, pages: dict) -> None:
    """Only indexable, self-canonical HTML that this build actually publishes."""
    namespace = "http://www.sitemaps.org/schemas/sitemap/0.9"
    xhtml = "http://www.w3.org/1999/xhtml"
    ET.register_namespace("", namespace)
    ET.register_namespace("xhtml", xhtml)
    root = ET.Element(f"{{{namespace}}}urlset")
    entries = []
    for page in pages:
        discovery = Discovery((out / page).read_text(encoding="utf-8"))
        if discovery.noindex or not discovery.canonicals:
            continue
        url = "https://nulavio.net/" + page.removesuffix("index.html")
        if discovery.canonicals != [url]:
            raise BuildError(f"{page}: sitemap requires exactly one self-canonical URL ({url})")
        entries.append((url, discovery))
    published = {url for url, _ in entries}
    for url, discovery in sorted(entries, key=lambda entry: entry[0]):
        node = ET.SubElement(root, f"{{{namespace}}}url")
        ET.SubElement(node, f"{{{namespace}}}loc").text = url
        for alternate in discovery.alternates:
            if alternate["href"] not in published:
                raise BuildError(f"{url}: alternate is not an indexable published page: {alternate['href']}")
            ET.SubElement(node, f"{{{xhtml}}}link", alternate)
    # No fabricated lastmod: a build date is not the date each page's content changed.
    ET.indent(root)
    ET.ElementTree(root).write(out / "sitemap.xml", encoding="utf-8", xml_declaration=True)


def release_tree(commit: str, into: Path) -> Path:
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise BuildError("--release refuses a dirty tree: commit or set aside the changes first")
    archive = into / "src.tar"
    subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", "-o", str(archive), commit], check=True)
    src = into / "src"
    src.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(src, filter="data")
    archive.unlink()
    return src


def build(out: Path, *, release: bool = False, commit: str = "HEAD", evidence: str = "text") -> list[str]:
    if evidence != "text":
        raise BuildError(f"evidence mode {evidence!r} is not implemented; the repository is private (spec §2.2)")
    with tempfile.TemporaryDirectory(prefix="nulavio-site-") as tmp:
        src = release_tree(commit, Path(tmp)) if release else ROOT
        # A capture can be refreshed while a local build runs. Check the bytes this build will serve.
        site = Path(tmp) / "site"
        shutil.copytree(src / "site", site, ignore=shutil.ignore_patterns(*AGENT_FILES))
        manifest = load_manifest(site)
        if release and manifest["files"]:
            wanted = git("rev-parse", "--short=7", commit)
            found = {f["commit"] for f in manifest["files"]}
            if found != {wanted}:
                raise BuildError(f"the captures were taken at {sorted(found)}, not at {wanted}: capture again")
            unfit = sorted(f["file"] for f in manifest["files"] if shot_notes(f, manifest))
            if unfit:
                raise BuildError(f"captures from a changed tree or a build older than {wanted}: {unfit[:3]}…; capture again")
        values = stamps(src, commit, manifest, site)
        clips = load_clips(site, values.get("buildid", ""))
        released = release_values(src, site=site)
        values["source_dirty"] = "" if release else git("status", "--porcelain", "--untracked-files=normal")
        if out.exists():
            shutil.rmtree(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(site, out)
        (out / "assets").mkdir(exist_ok=True)
        for sheet in STYLESHEETS:
            shutil.move(out / sheet, out / "assets" / sheet)
        for relative, source in ASSETS.items():
            shutil.copyfile(src / source, out / relative)
        pages = dict(PAGES)
        if released is None:
            for page in DOWNLOAD_PAGES:
                (out / page).unlink()
                if not any((out / page).parent.iterdir()):
                    (out / page).parent.rmdir()
        else:
            pages.update(DOWNLOAD_PAGES)
        # What's new: an index and a page per published version, from packaging/whats-new/.
        try:
            generated = whats_new_pages.pages(
                src, released["release_version"] if released else None, {"pt-BR": values["date_pt"], "en-US": values["date_en"]}
            )
        except whats_new_pages.whats_new.RecordError as error:
            raise BuildError(f"what's new: {error}") from None
        has_notes = bool(released) and f"{whats_new_pages.BASE['en-US']}{released['release_version']}/index.html" in generated
        for page, locale in pages.items():
            path = out / page
            page_values = {**values, **released} if page in DOWNLOAD_PAGES else values
            text = path.read_text(encoding="utf-8")
            if "<!--flatpak:" in text:
                raise BuildError(f"{page}: no Flatpak blocks: the pages offer no bundle until Flathub (#467)")
            if page in DOWNLOAD_PAGES:
                text = choose_apt_blocks(text, released["apt"])
                text = choose_blocks(text, COMPANION_BLOCK, released["companion"])
                text = choose_blocks(text, WHATSNEW_BLOCK, "on" if has_notes else "off")
            elif "<!--whatsnew:" in text:
                raise BuildError(f"{page}: what's-new blocks belong on the download pages only")
            elif "<!--apt:" in text:
                raise BuildError(f"{page}: apt blocks belong on the download pages only")
            if page in ENGINEERING_PAGES:
                text = choose_blocks(text, RELEASE_BLOCK, "on" if released else "off")
                if released:
                    page_values = {**values, "release_version": released["release_version"]}
            elif "<!--release:" in text:
                raise BuildError(f"{page}: release blocks belong on the engineering pages only")
            text = stamp_page(text, page_values, manifest, locale, page, clips)
            if "{{" in text:
                left = sorted(set(re.findall(r"\{\{[^}]*\}\}", text)))
                raise BuildError(f"{page}: placeholders left: {left}")
            path.write_text(link_preview(text, page), encoding="utf-8")
        # The fingerprinting probes side by side (#437), from tests/fixtures/privacytests/.
        try:
            comparison = privacytests_pages.pages(src, {"pt-BR": values["date_pt"], "en-US": values["date_en"]})
        except (privacytests_pages.ComparisonError, KeyError, ValueError) as error:
            raise BuildError(f"fingerprinting comparison: {error}") from None
        generated.update(comparison)
        for page, text in generated.items():
            locale = "pt-BR" if page.startswith((whats_new_pages.BASE["pt-BR"], privacytests_pages.BASE["pt-BR"])) else "en-US"
            (out / page).parent.mkdir(parents=True, exist_ok=True)
            (out / page).write_text(link_preview(stamp_page(text, values, manifest, locale, page), page), encoding="utf-8")
            pages[page] = locale
        write_sitemap(out, pages)
    return sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "site")
    parser.add_argument("--release", action="store_true", help="refuse a dirty tree and build from git archive of --commit")
    parser.add_argument("--commit", default="HEAD", help="commit to stamp (and, with --release, to build from)")
    parser.add_argument("--evidence", default="text", choices=["text"], help="how references appear (spec §2.2)")
    args = parser.parse_args()
    try:
        files = build(args.out, release=args.release, commit=args.commit, evidence=args.evidence)
    except BuildError as e:
        parser.exit(1, f"build_site: {e}\n")
    print(f"{len(files)} files in {args.out}:", ", ".join(files))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
