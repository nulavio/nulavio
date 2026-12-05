#!/usr/bin/env python3
"""Generate release notes from public history, or validate a squash PR title (stdlib only)."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import subprocess
import sys
from pathlib import Path

# Also accept established historical commit types. New squash titles use this same grammar.
CONVENTIONAL = re.compile(
    r"(feat|fix|security|docs|test|chore|build|ci|perf|refactor|style|revert)"
    r"(?:\(([^()\r\n]+)\))?(!)?: (\S[^\r\n]*)"
)
TAG = re.compile(r"v([0-9]+(?:\.[0-9]+)+)-([0-9]+(?:\.[0-9]+)*)")
GROUPS = {"feat": "Features", "fix": "Fixes", "security": "Security-related changes", "perf": "Performance",
          "docs": "Documentation", "test": "Tests", "chore": "Maintenance", "build": "Build and CI", "ci": "Build and CI",
          "refactor": "Maintenance", "style": "Maintenance", "revert": "Reverts"}  # fmt: skip
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import whats_new  # noqa: E402


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def version_key(tag: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    match = TAG.fullmatch(tag)
    if not match:
        raise ValueError("tag must be v<firefox>-<revision>")
    return tuple(int(n) for n in match[1].split(".")), tuple(int(n) for n in match[2].split("."))


# "@name" or "@org/team" where GitHub would read a mention, with the author's own backticks around it. Not
# next to a "$" or a stray backtick: GitHub reads "$`...`$" as math (even with "\$") and links a name in it.
# A team handle that fails this never shrinks to its org: "@org" before a "/team" is not a match.
HANDLE = re.compile(
    r"(?<![$`])(`?)(?<![A-Za-z0-9_])(@[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)(?![A-Za-z0-9_-]|/[A-Za-z0-9_-])\1(?![$`])"
)


# Where a bare URL GitHub links by itself starts, as test renders through its markdown API read them on
# 2026-11-30 (#1088). "http(s)://" in any ASCII case: GitHub looks back over ASCII letters only for the scheme,
# so "xhttps://" is no link while "1https://", "_https://" and "éhttps://" link from "https". "www." in lowercase
# only, at the start or after a space or "*_~(". "ftp://" is not linked. No re.IGNORECASE: it folds the long s
# into "s" and the Kelvin sign into "k", and GitHub links neither "httpſ://" nor "WWW.".
# Here the first character after either must be a letter or digit ("https://éx" too). GitHub is wider: after
# "://" it also takes a symbol outside ASCII or a mark ("https://☃x", "https://" + U+0300; no punctuation or
# space), and after "www." also "www.-x", "www.!x", "www.¿x", even U+00A0 or U+3000, unless the host has "_" in
# its last two labels. Those are left as text here, as on main.
URL = re.compile(r"(?:(?<![A-Za-z])[Hh][Tt][Tt][Pp][Ss]?://|(?<![^\s*_~(])www\.)[^\W_]")
ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")


def _url_end(text: str, start: int) -> int:
    # The URL ends before a space, "<" or ">", and trailing punctuation, an entity or an unmatched ")" stays
    # outside, as on GitHub. Unlike GitHub, it also ends before a backtick, which here is the author's code
    # span around the URL, and at the first unmatched "]": "[url]" is not linked there, "[url]/[url]" would
    # become one link to both, and a "]" with no "[" is not part of the address the author meant. Brackets
    # that match stay in. One pass forward and one back, so a long run of either stays linear.
    end, depth, unmatched = start, 0, 0
    while end < len(text) and not text[end].isspace() and text[end] not in "<>`":
        if text[end] == "]":
            if not depth:
                break
            depth -= 1
        depth += text[end] == "["
        unmatched += (text[end] == ")") - (text[end] == "(")
        end += 1
    while True:
        last = name = end - 1
        while text[last] == ";" and name > start and text[name - 1] in ALNUM:  # "&name;": walk back over the name
            name -= 1
        if name < last and text[name - 1] == "&":
            end = name - 1
        elif text[last] in "?!.,:;*_~'\"" or (text[last] == ")" and unmatched > 0):
            unmatched -= text[last] == ")"
            end = last
        else:
            return end


def safe_text(text: str) -> str:
    # A bare URL is written as an explicit link: its destination is the URL as written, while its label
    # gets the treatment of any other text. Escaped in place, the "\_" or code span inside it went into
    # the autolinked destination and sent the reader elsewhere (#1088).
    parts, start = [], 0
    while match := URL.search(text, start):
        url = text[match.start() : _url_end(text, match.end())]
        target = f"http://{url}" if url.startswith("www.") else url  # as GitHub links it
        # In a "<...>" destination only a backslash escape and an entity are read: "&amp;" keeps an "&"
        # as typed (a bare link does not decode "&amp;" either), "\\" a backslash.
        target = target.replace("\\", "\\\\").replace("&", "&amp;")
        before = _safe_words(text[start : match.start()])
        if before.endswith("!"):  # "![...](...)" would embed the URL as an image
            before = before[:-1] + "\\!"
        # A bare link shows its "~" as typed; in a label "~~b~~" or "~b~" would be struck through. The label
        # has no "~" in a code span ("@" handles hold only name characters), so each one can be escaped.
        label = _safe_words(url).replace("~", "\\~")
        parts += [before, f"[{label}](<{target}>)"]
        start = match.start() + len(url)
    parts.append(_safe_words(text[start:]))
    return "".join(parts)


def _safe_words(text: str) -> str:
    # GitHub links "@name", "@org/team" and the entity "&#64;name" as mentions, notifies the account and
    # lists it under the release's Contributors (v161.0-0.1). Such a word goes in a code span, which is
    # not linked and copies as written (the assistant's "@ia" keyword is looked up exactly as typed). Any
    # other "@" gets a word joiner (U+2060) after it, invisible and not linked either. Both checked with
    # test renders through GitHub's markdown API (2026-11-30).
    # Handles with nothing between them ("@a-@b") share one span: two spans side by side would leave a
    # double backtick that Markdown shows as text inside a single span.
    parts, run = [], ""
    pieces = HANDLE.split(text)
    for index, part in enumerate(pieces):
        if index % 3 == 2:
            run += part
        elif index % 3 == 0 and (part or index == len(pieces) - 1):
            if run:
                parts.append(f"`{run}`")  # only "@", "/" and name characters: nothing needs escaping
                run = ""
            part = html.escape(part, quote=False).replace("@", "@\u2060")
            parts.append(re.sub(r"([\\`*_[\]<>])", r"\\\1", part))
    return "".join(parts)


def changes(repo: Path, commit: str, tag: str, repository: str) -> str:
    target_key = version_key(tag)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("release commit must be a full SHA-1")
    git(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    # Only tags on this commit's first-parent line: a tag on a merged topic is not a release boundary.
    line = set(git(repo, "rev-list", "--first-parent", commit).splitlines())
    candidates = []
    for candidate in git(repo, "tag", "--merged", commit, "--list", "v*").splitlines():
        if (
            TAG.fullmatch(candidate)
            and version_key(candidate) < target_key
            and git(repo, "rev-parse", f"refs/tags/{candidate}^{{commit}}") in line
        ):
            candidates.append(candidate)
    previous = max(candidates, key=version_key) if candidates else None
    revision = f"refs/tags/{previous}..{commit}" if previous else commit
    log = git(repo, "log", "--first-parent", "--reverse", "--format=%H%x09%s", revision)
    groups: dict[str, list[str]] = {}
    url = f"https://github.com/{repository}"
    for row in log.splitlines():
        sha, subject = row.split("\t", 1)
        match = CONVENTIONAL.fullmatch(subject)
        heading = "Other changes"
        if match:
            kind, scope, breaking, message = match.groups()
            heading = "Breaking changes" if breaking else GROUPS[kind]
            subject = f"{scope}: {message}" if scope else message
        groups.setdefault(heading, []).append(f"- {safe_text(subject)} ([{sha[:12]}]({url}/commit/{sha}))")
    sections = []
    for heading in dict.fromkeys(["Breaking changes", *GROUPS.values(), "Other changes"]):
        if heading in groups:
            sections.append(f"## {heading}\n\n" + "\n".join(groups[heading]))
    if not sections:
        sections.append("No source commits since the previous release (package rebuild).")
    if previous:
        sections.append(f"[Full changelog]({url}/compare/{previous}...{commit})")
    else:
        sections.append(f"[Initial release history]({url}/commits/{commit})")
    return "\n\n".join(sections)


def notes(
    info: dict, repo: Path, repository: str, fingerprint: str, run_url: str, flatpak: str | None, companion: str | None = None
) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid GitHub repository")
    version_key(info["tag"])
    if info["tag"].split("-")[0] != f"v{info['firefox']}":
        raise ValueError("tag and Firefox version disagree")
    if not re.fullmatch(r"[0-9A-F]{40}", fingerprint):
        raise ValueError("invalid signing fingerprint")
    if not re.fullmatch(rf"https://github\.com/{re.escape(repository)}/actions/runs/[0-9]+", run_url):
        raise ValueError("invalid provenance run URL")
    body = changes(repo, info["commit"], info["tag"], repository)
    # What is new for people, from the reviewed record committed with the release (#198): the same
    # text as the site and the browser. A release without one stops here, before anything is signed.
    record = whats_new.require(info["tag"][1:], repo, at=info["commit"])
    english = record["en-US"]
    lists = [
        ("Changes that need your attention", "breaking"),
        ("What to do", "action"),
        ("What is new", "new"),
        ("Fixes", "fixed"),
    ]
    summary = [safe_text(english["summary"])]
    for heading, key in lists:
        if english.get(key):
            summary.append(f"### {heading}\n\n" + "\n".join(f"- {safe_text(item)}" for item in english[key]))
    version = info["tag"][1:]
    summary.append(
        f"In Portuguese and English: https://nulavio.net/novidades/{version}/ and https://nulavio.net/en/whats-new/{version}/"
    )
    systems = "Fedora or Ubuntu" if info.get("debs") else "Fedora"
    install = f"Install or upgrade on {systems}: https://nulavio.net/en/download/"
    if info.get("debs"):
        # The download page asks Ubuntu users to compare the source file with this hash: a second place
        # to read it, outside the site.
        # The file as of the release's commit, which is what the site served when it was published.
        shown = subprocess.run(["git", "-C", str(repo), "show", f"{info['commit']}:site/apt/nulavio.sources"],
                               capture_output=True, check=True).stdout  # fmt: skip
        sources = hashlib.sha256(shown).hexdigest()
        install += f"\n\nOn Ubuntu, `nulavio.sources` from the download page has the SHA-256 `{sources}`."
    if flatpak:
        if flatpak != f"nulavio-{info['tag'][1:]}.x86_64.flatpak":
            raise ValueError("unexpected Flatpak bundle name")
        install += f"\n\nOther distributions, with Flatpak:\n\n```sh\nflatpak install --user {flatpak}\n```"
    if companion:
        if not re.fullmatch(r"nulavio-companion-[0-9]+(?:\.[0-9]+)+\.apk", companion):
            raise ValueError("unexpected Companion APK name")
        certificate = hashlib.sha256((ROOT / "site" / "keys" / "nulavio-companion.der").read_bytes()).hexdigest()
        install += (
            f"\n\nNulavio Companion, the Android app for phone unlock: `{companion}`. Its signing certificate's "
            f"SHA-256 is `{certificate}` (`apksigner verify --print-certs {companion}` prints it)."
        )
    return (
        f"Nulavio {info['tag'][1:]}, built from Firefox {info['firefox']} (commit {info['commit'][:12]}).\n\n"
        "## What's new\n\n" + "\n\n".join(summary) + "\n\n"
        f"{body}\n\n## Install and verify\n\n{install}\n\n"
        "`SHA256SUMS` lists every release asset except itself and its detached signature, `SHA256SUMS.asc`. "
        f"First verify the signature with key `{fingerprint}` as shown on the download page. "
        "Every release asset also has a GitHub build-provenance attestation from the release workflow on `main`. "
        "Verify it with both options below.\n\n"
        f"```sh\n{attestation_check(repository)}\n```\n\n"
        f"[Build and test run]({run_url}).\n\n"
        f"[Security changelog](https://github.com/{repository}/blob/main/docs/security/changelog.md) "
        "and [published advisories](https://github.com/" + repository + "/security/advisories). "
        "Commit categories are not a vulnerability assessment.\n"
    )


def attestation_check(repository: str) -> str:
    """The command the notes print: it names the workflow and branch an attestation must come from, not only the repository."""
    return (
        f"gh attestation verify <file> --repo {repository} \\\n"
        f"  --signer-workflow {repository}/.github/workflows/release.yml --source-ref refs/heads/main"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-title", help="read the title from GITHUB_EVENT_PATH")
    generate = sub.add_parser("notes")
    generate.add_argument("--repo", type=Path, default=ROOT)
    generate.add_argument("--release", type=Path, required=True)
    generate.add_argument("--repository", required=True)
    generate.add_argument("--fingerprint", required=True)
    generate.add_argument("--run-url", required=True)
    generate.add_argument("--flatpak")
    generate.add_argument("--companion", help="the signed Companion APK's file name")
    args = parser.parse_args()
    try:
        if args.command == "check-title":
            import os

            title = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["title"]
            if not CONVENTIONAL.fullmatch(title):
                raise ValueError("PR title must be a Conventional Commit, e.g. fix(shell): preserve the selected tab")
        else:
            print(notes(json.loads(args.release.read_text()), args.repo, args.repository,
                        args.fingerprint, args.run_url, args.flatpak, args.companion), end="")  # fmt: skip
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        print(f"release_notes: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
