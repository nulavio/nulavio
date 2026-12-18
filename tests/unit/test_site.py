"""nulavio.net: static pages with no scripts or third parties, strict headers, honest copy, and the waitlist."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import itertools
import html as html_module
import inspect
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "site"))
sys.path.insert(0, str(ROOT / "scripts" / "brand"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import build_site  # noqa: E402
from capture_manifest import personal_values  # noqa: E402
import verify_live  # noqa: E402
import waitlist_remove  # noqa: E402
from child_env import child_env  # noqa: E402
from contrast import ratio  # noqa: E402
from gpg_tool import gnupg_base, requires_gpg  # noqa: E402
from node_tool import requires_node  # noqa: E402
from path_filter import path_filter_matches  # noqa: E402
from pillow_tool import requires_pillow  # noqa: E402

# The landing (what Nulavio is at launch, the comparison, the waitlist form), the waitlist pages, the
# link page a sign-up is answered with (site/_worker.js serves it with the key in its address) and
# the engineering document ("Recibo": what is ready today, with captures and excerpts from the tree).
LANDING = {"index.html": "pt-BR", "en/index.html": "en-US"}
WAITLIST = {"lista/index.html": "pt-BR", "en/waitlist/index.html": "en-US"}
LINK = {"lista/link/index.html": "pt-BR", "en/waitlist/link/index.html": "en-US"}
DOCUMENT = {"engenharia/index.html": "pt-BR", "en/engineering/index.html": "en-US"}
# PrivacyTests.org's fingerprinting probes side by side, generated from tests/fixtures/privacytests/ (#437).
COMPARISON = {"engenharia/impressao-digital/index.html": "pt-BR", "en/engineering/fingerprinting/index.html": "en-US"}
PAGES = [*LANDING, *WAITLIST, *LINK, *DOCUMENT, *COMPARISON, "404.html"]
FORM_LANG = {"pt-BR": "pt-BR", "en-US": "en"}  # the page's locale -> the form's "lang" field
WORKER = ROOT / "site" / "_worker.js"
SAME_SITE = "https://nulavio.net/"
SHOTS = ROOT / "site" / "assets" / "shots"
# The recorded scenes (scripts/site/record_site.py), on the engineering pages since the landing became short
# (#173, the maintainer's decision of 2026-11-28): per scene and language a still frame, a loop that plays
# once, the whole scene as WebM and MP4, and its captions; manifest.json says what each one is.
CLIPS = ROOT / "site" / "assets" / "clips"
CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; media-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
FONTS = ROOT / "site" / "assets" / "fonts"
# What the landing may not show since the redesign (#173): where a capture comes from is on the engineering
# pages, and so are versions. A commit, a build, a hash, a loopback address, a version of the engine.
TECHNICAL = re.compile(
    r"(?i)\bcommit\b|\bbuild\b|buildid|sha-?256|127\.0\.0\.1|localhost|\b1[5-9]\d\.\d|\b20\d{12}\b"
    r"|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
)
PAGE_LANG = {"pt-BR": "pt-BR", "en-US": "en"}  # the page's locale -> the language its captions are marked with
# The latest real-site regression run (tests/regression/run_sites.py), behind the landing's compatibility figure.
SITE_RUN = ROOT / "docs" / "research" / "evidence" / "site-regression-2026-11-20.json"
MONTHS = {
    "pt": [
        "janeiro",
        "fevereiro",
        "março",
        "abril",
        "maio",
        "junho",
        "julho",
        "agosto",
        "setembro",
        "outubro",
        "novembro",
        "dezembro",
    ],
    "en": [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ],
}
# A sentence that denies a Nulavio server, or data sent to one (#872). The project runs servers (the
# waitlist's worker, the package repository), so such a sentence says it of the browser, and of the
# browser on its own: docs/security/new-profile-connections.md tests a new profile left alone.
# "No server is needed" says what a feature needs, not that the project runs none (#904).
_NOT_NEEDED = r"(?!\s+(is |are )?(needed|required))"
_NAO_PRECISA = r"(?!\s+(é (necessári|exigid)|precis))"
_SERVER = rf"servers?(?![\w-]){_NOT_NEEDED}"
_SERVIDOR = rf"servidor(es)?(?![\w-]){_NAO_PRECISA}"
NO_NULAVIO_SERVER = re.compile(
    rf"(?i)\b(no (nulavio )?{_SERVER}|there (is|are) no (nulavio )?{_SERVER}|has no {_SERVER}"
    rf"|sem {_SERVIDOR}|não (existe|há|tem) (nenhum )?{_SERVIDOR}|nenhum {_SERVIDOR})"
)
# The passive forms take "ever"/"nunca", "gets", "no data"/"nenhum dado" and "para o"/"aos servidores do", in the
# past and the future too, and "goes"/"vai" or "mandado" for "sent" (#1276); the closing \b keeps "nothing to
# users" or "sent to user accounts" out, and the place after the verb keeps "nothing goes to a search engine" out.
NO_DATA_TO_NULAVIO = re.compile(
    r"(?i)\b(no data to nulavio|não \w+ dados a servidores do nulavio|no service that receives data|nothing to us|nada para nós"
    r"|(nothing|no data) (ever )?((is|was|gets|got) (ever )?sent|will (ever )?be sent|goes) to (the )?(nulavio|us)"
    r"|(nada|nenhum dado) (jamais |nunca )?((é|foi|será|vai ser) (enviado|mandado)|vai)"
    r" (a|ao|aos|para|para o|para os) (servidores do )?(nulavio|nós))\b"
)
THE_BROWSER = re.compile(r"(?i)\b(browser|navegador)")
ON_ITS_OWN = re.compile(r"(?i)\b(on its own|by itself|sozinho)\b")
# Where a sentence's clauses part: the qualifier must stand in the clause that makes the denial (#904).
# A colon or semicolon parts clauses only before a space, so an address or a time stays whole. A dash or a
# parenthesis parts them too, so an aside is its own clause: "There is no Nulavio server (on its own, the
# browser contacts Mozilla)." is refused. So is any sentence with an aside, a dash or "since" between the
# qualifier and the denial, such as "The browser (on its own) contacts no Nulavio server." or "On its own,
# the browser (a new profile left alone) contacts no Nulavio server.": the site keeps them in one clause.
# "So" and "então" part clauses with or without a comma, "and" and "e" after a comma only, and "as" not at
# all: "The browser, as shipped and on its own, contacts no Nulavio server." would be refused (#1276).
# ", e" is not "e.g.": "On its own, e.g. in a new profile, the browser contacts no Nulavio server." stays whole.
# A clause opened by "because", "while", "uma vez que" and the like ends at its first comma, so a leading one
# is a clause of its own: "Because there is no Nulavio server, the browser on its own contacts Mozilla." is
# refused. The commas of "the browser, on its own," do not end it, so "Since the browser, on its own, contacts
# no Nulavio server, nothing is collected." is accepted. The text up to that comma is the group that re.split keeps.
# Every other join ends it before the comma: " - ", "so"/"então" or a second "because"/"pois" and the like, so
# "Because the browser on its own contacts Mozilla since there is no Nulavio server, nothing is collected." is
# refused (#1276); the leading word then stands alone and the join splits the rest as it would anywhere.
_SUBORDINATE = r"\b(?:because|since|while|porque|pois|já que|uma vez que|visto que|enquanto)\b"
_BROWSER_ASIDE = r"(?:(?<=browser)|(?<=navegador)),\s*(?:on its own|by itself|sozinho),"
_OTHER_JOIN = rf"\s-\s|\b(?:so|então)\b|{_SUBORDINATE}"
CLAUSE = re.compile(
    rf"(?i)[;:](?=\s)|[()—–]|\s-\s|,\s*(?:and|e)\b(?!\.)|\b(?:so|então)\b"
    rf"|{_SUBORDINATE}((?:(?!{_OTHER_JOIN})[^,;:()—–]|{_BROWSER_ASIDE})*),|{_SUBORDINATE}"
)


def home_in(text: str) -> list[str]:
    """This machine's home directory, if a media manifest (`text`, as written) holds it, looked for as the capture
    tools do before they write one (capture_manifest.personal_values): with HOME=/ every path starts there, and
    the root is nobody's (#908)."""
    return personal_values(text, [], str(Path.home()), "", "localhost")


def unqualified_server_claim(sentence: str) -> bool:
    """True when a clause of the sentence denies a Nulavio server or data sent to one without saying, in that same
    clause, "the browser, on its own"."""
    for clause in filter(None, CLAUSE.split(sentence)):
        if NO_NULAVIO_SERVER.search(clause) and not THE_BROWSER.search(clause):
            return True
        if (NO_NULAVIO_SERVER.search(clause) or NO_DATA_TO_NULAVIO.search(clause)) and not ON_ITS_OWN.search(clause):
            return True
    return False


# A figure whose label counts Nulavio servers and whose value is none: the label, read with its value,
# makes the same claim, so it says "the browser, on its own" too.
NULAVIO_SERVERS = re.compile(r"(?i)\b(nulavio servers?|servidor(es)? do nulavio)(?![\w-])")
NONE = re.compile(r"(?i)^\s*(0|zero|none|nenhum|nenhuma)\s*$")


def unqualified_server_figure(label: str, value: str) -> bool:
    """True when a "Nulavio servers: none" figure does not say it of the browser on its own."""
    if not (NULAVIO_SERVERS.search(label) and NONE.match(value)):
        return False
    return not (THE_BROWSER.search(label) and ON_ITS_OWN.search(label))


VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children, self.data = tag, dict(attrs), parent, [], []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def text(self) -> str:
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)

    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())


class Tree(HTMLParser):
    """A small DOM: enough to check structure (headings, figures, tables, alt text) without a browser."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", [], None)
        self.current = self.root
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(Node(tag, attrs, self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.current = node.parent

    def handle_data(self, data):
        self.current.children.append(data)

    def all(self, tag=None):
        return [n for n in self.root.walk() if tag is None or n.tag == tag]


def iter_parents(node: Node):
    """The node's ancestors, nearest first."""
    while node.parent is not None:
        node = node.parent
        yield node


def webp_animation(data: bytes) -> tuple[int, int, int]:
    """(times it plays, frames, total milliseconds) of an animated WebP; plays 0 means for ever."""
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", "not a WebP file"
    plays, frames, total, at = -1, 0, 0, 12
    while at + 8 <= len(data):
        kind, size = data[at : at + 4], int.from_bytes(data[at + 4 : at + 8], "little")
        body = data[at + 8 : at + 8 + size]
        if kind == b"ANIM":
            plays = int.from_bytes(body[4:6], "little")
        elif kind == b"ANMF":
            frames, total = frames + 1, total + int.from_bytes(body[12:15], "little")
        at += 8 + size + (size & 1)
    return plays, frames, total


def without_blocks(css: str, opening: str) -> str:
    """The style sheet without the blocks that start with ``opening`` (an at-rule's prelude), nested ones included."""
    out, at = [], 0
    while (start := css.find(opening, at)) != -1:
        out.append(css[at:start])
        depth, at = 0, css.index("{", start)
        while True:
            depth += {"{": 1, "}": -1}.get(css[at], 0)
            at += 1
            if depth == 0:
                break
    return "".join(out) + css[at:]


def css_rules(css: str) -> list[tuple[str, str, dict[str, str]]]:
    """Each style rule of a sheet as (the @media prelude it sits in, or "", its selector, its declarations)."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules, media, at = [], [], 0
    for match in re.finditer(r"[{}]", css):
        if match.group() == "{":
            prelude = " ".join(css[at : match.start()].split())
            media.append(prelude if prelude.startswith("@") else None)
            if not prelude.startswith("@"):
                end = css.index("}", match.end())
                body = css[match.end() : end]
                decls = dict((k.strip(), v.strip()) for k, _, v in (d.partition(":") for d in body.split(";")) if v.strip())
                outer = next((m for m in reversed(media[:-1]) if m), "")
                rules.append((outer, prelude, decls))
        else:
            media.pop()
        at = match.end()
    return rules


def css_px_bound(value: str) -> float | None:
    """The largest width in css px a width or max-width value can give, when the value itself bounds it: a length
    in px, or a min() whose last argument is one. A percentage, a calc() or `none` give no bound of their own."""
    if match := re.fullmatch(r"(\d+(?:\.\d+)?)px", value):
        return float(match.group(1))
    if value.startswith("min(") and (match := re.search(r",\s*(\d+(?:\.\d+)?)px\)$", value)):
        return float(match.group(1))
    return None


def compound_matches(compound: str, node: Node) -> bool:
    """Whether a node can match a compound selector, read by its tag, id and classes (attributes and pseudo-classes
    are taken as matching: enough to find the rules that may reach a node, which is what the header check needs)."""
    compound = re.sub(r"::?[\w-]+(\([^)]*\))?|\[[^\]]*\]", "", compound)
    tag = re.match(r"[a-z][\w-]*", compound)
    ids = set(re.findall(r"#([\w-]+)", compound))
    return (
        (not tag or tag.group() == node.tag)
        and ids <= {node.attrs.get("id")}
        and set(re.findall(r"\.([\w-]+)", compound)) <= node.classes()
    )


def selector_matches(selector: str, node: Node) -> bool:
    """Whether a selector of descendant or child combinators can reach the node itself (not a pseudo-element of it,
    not only in a state such as :hover)."""
    parts = selector.replace(">", " ").split()
    if not parts or ":" in parts[-1] or not compound_matches(parts[-1], node):
        return False
    ancestors = iter_parents(node)
    return all(any(compound_matches(part, a) for a in ancestors) for part in reversed(parts[:-1]))


# Forced colours keep only these (CSS Color 4's system colours that a drawn mark may wear).
SYSTEM_COLOUR = re.compile(r"(Canvas|CanvasText|GrayText|LinkText|Highlight|HighlightText|ButtonText|ButtonBorder|AccentColor)")


# The blocks of prose the server-claim check reads, one by one: text() joins neighbouring cells with no
# space between them, so a page's text is not read as one string.
PROSE = {"p", "li", "td", "th", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "figcaption", "blockquote", "title", "caption"}
# The attributes a screen reader says in place of, or besides, what is drawn (#904).
ACCESSIBLE_TEXT = ("aria-label", "alt")


def prose_blocks(tree: Tree) -> list[str]:
    """The text of each block of prose on the page, each meta element's content and each accessible label or alt text."""
    return (
        [n.text() for n in tree.all() if n.tag in PROSE]
        + [n.attrs.get("content") or "" for n in tree.all("meta")]
        + [n.attrs[name] or "" for n in tree.all() for name in ACCESSIBLE_TEXT if name in n.attrs]
    )


def figures(tree: Tree) -> list[tuple[str, str]]:
    """Each (dt, dd) pair of the page's definition lists: a term with the values that follow it, up to the next term."""
    pairs = []
    for term in tree.all("dt"):
        siblings = [n for n in term.parent.children if isinstance(n, Node)]
        after = itertools.takewhile(lambda n: n.tag != "dt", siblings[siblings.index(term) + 1 :])
        pairs += [(term.text(), n.text()) for n in after if n.tag == "dd"]
    return pairs


def tokens(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """Light (:root) and dark (prefers-color-scheme: dark) values of the colour tokens in tokens.css."""
    light = dict(re.findall(r"(--nv-color-[\w-]+):\s*(#[0-9A-Fa-f]{6})", css.split("@media")[0]))
    dark_block = re.search(r"@media \(prefers-color-scheme: dark\)\s*\{(.*?)\n\}", css, re.S).group(1)
    dark = {**light, **dict(re.findall(r"(--nv-color-[\w-]+):\s*(#[0-9A-Fa-f]{6})", dark_block))}
    return light, dark


class SiteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.out = cls.tmp / "site"
        cls.files = set(build_site.build(cls.out))
        cls.clips = build_site.load_clips(cls.out, build_site.load_manifest(cls.out)["buildid"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_pages_are_static_and_first_party(self):
        for page in PAGES:
            html = (self.out / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertRegex(html, r'<html lang="(pt-BR|en)"')
                self.assertIn("<title>", html)
                self.assertNotIn("<script", html)
                self.assertNotIn("style=", html)
                self.assertNotRegex(html, r"\bon[a-z]+=", "inline event handler")
                for url in re.findall(r'(?:src|href|srcset)="(https?://[^"]+)"', html):
                    self.assertTrue(url.startswith(SAME_SITE), f"third-party resource {url}")

    def test_addresses_are_kept_from_email_obfuscation(self):
        """Every page opts out of Cloudflare's address rewriting, which adds a script the site's policy blocks."""
        opened, closed = build_site.EMAIL_OFF
        for page in sorted(f for f in self.files if f.endswith(".html")):
            html = (self.out / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertEqual((html.count(opened), html.count(closed)), (1, 1))
                self.assertIn(f"<body>\n{opened}\n", html)
                self.assertIn(f"\n{closed}\n</body>", html)
                inside = html[html.index(opened) : html.index(closed)]
                self.assertEqual(html.count("@nulavio.net"), inside.count("@nulavio.net"), "an address outside the opt-out")
        # The security address is on the engineering pages since the landing (#16); it must reach them intact.
        for page in ("engenharia/index.html", "en/engineering/index.html"):
            self.assertIn("mailto:security@nulavio.net", (self.out / page).read_text(encoding="utf-8"))

    def test_local_references_resolve(self):
        for page in sorted(f for f in self.files if f.endswith(".html")):
            html = (self.out / page).read_text(encoding="utf-8")
            for ref in re.findall(r'(?:src|href|srcset|poster)="(/[^"]*)"', html):
                target, _, fragment = ref.lstrip("/").partition("#")
                with self.subTest(page=page, ref=ref):
                    if not target or target.endswith("/"):
                        target = f"{target}index.html"
                    self.assertIn(target, self.files)
                    if fragment:  # a link to a place in a page names a place that page has
                        ids = {n.attrs.get("id") for n in self.tree(target).all()}
                        self.assertIn(fragment, ids, f"{target} has no #{fragment}")
        # A style sheet's own references (the landing's font) resolve too.
        for sheet in build_site.STYLESHEETS:
            css = (self.out / "assets" / sheet).read_text(encoding="utf-8")
            for ref in re.findall(r'url\("?([^")]+)"?\)', css):
                with self.subTest(sheet=sheet, ref=ref):
                    self.assertTrue(ref.startswith("/"), "from this origin, by an absolute path")
                    self.assertIn(ref.lstrip("/"), self.files)

    def test_agent_instructions_stay_out_of_the_build(self):
        """site/AGENTS.md and site/CLAUDE.md are for agents working on the source, not pages to publish (#1261)."""
        for name in ("AGENTS.md", "CLAUDE.md"):
            self.assertTrue((ROOT / "site" / name).is_file(), f"site/{name} is kept in the source")
        names = {"agents.md", "claude.md"}
        published = sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.name.lower() in names)
        self.assertEqual(published, [], "agent instruction files in the built site, in any directory")

    def test_every_page_uses_the_multisize_brand_favicon(self):
        expected = [{"rel": "icon", "href": "/favicon.ico"}]
        self.assertIn("favicon.ico", self.files)
        for page in sorted(f for f in self.files if f.endswith(".html")):
            with self.subTest(page=page):
                icons = [node.attrs for node in self.tree(page).all("link") if "icon" in (node.attrs.get("rel") or "").split()]
                self.assertEqual(icons, expected)

    def test_security_headers(self):
        headers = (self.out / "_headers").read_text(encoding="utf-8")
        csp = re.search(r"Content-Security-Policy: (.+)", headers).group(1)
        # The whole policy, so that a directive is never added by the way. The redesign (#173) changed it twice:
        # media-src 'self' for the recorded scenes, and font-src 'self' for the brand's face on the landing,
        # one file from this origin (the maintainer's decision of 2026-11-28).
        self.assertEqual(csp, CSP)
        self.assertIn(f'"{CSP}"', WORKER.read_text(encoding="utf-8"), "the link page the worker serves carries the same policy")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe", csp)
        self.assertNotIn("script-src", csp, "the site has no scripts to allow")
        self.assertIn("form-action 'self'", csp, "the waitlist forms post to this origin and nowhere else")
        self.assertIn("Referrer-Policy: no-referrer", headers)
        self.assertIn("X-Content-Type-Options: nosniff", headers)
        self.assertRegex(headers, r"Strict-Transport-Security: max-age=\d+")
        self.assertNotIn("preload", headers, "HSTS preload is hard to undo; decide it explicitly")

    def test_security_txt(self):
        import datetime as dt

        self.assertIn(".well-known/security.txt", self.files)
        fields = {}
        for line in (self.out / ".well-known" / "security.txt").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                key, _, value = line.partition(": ")
                fields[key] = value
        self.assertEqual(fields["Contact"], "mailto:security@nulavio.net")
        self.assertEqual(fields["Canonical"], "https://nulavio.net/.well-known/security.txt")
        expires = dt.datetime.fromisoformat(fields["Expires"].replace("Z", "+00:00"))
        now = dt.datetime.now(dt.UTC)
        self.assertGreater(expires, now, "security.txt expired: renew it (RFC 9116)")
        self.assertLess(expires - now, dt.timedelta(days=366), "RFC 9116 recommends less than a year")

    def test_copy_is_honest(self):
        for pages in (LANDING, DOCUMENT):
            pt, en = (self.read(page) for page in pages)
            self.assertIn("não é afiliado à Mozilla", pt)
            self.assertIn("not affiliated with Mozilla", en)
        # The document's status is the one packaging/release.json gives (#189).
        pt, en = (self.read(page) for page in DOCUMENT)
        released = build_site.release_values(ROOT)
        if released:
            self.assertIn(f"Alpha pública</strong> · {released['release_version']}", pt)
            self.assertIn(f"Public alpha</strong> · {released['release_version']}", en)
        else:
            self.assertIn("Em desenvolvimento", pt)
            self.assertIn("In development", en)
        # The landing sells the launch, and still says what a browser cannot do: no anonymity
        # (Tor Browser's job), and one trade-off in plain words under every feature.
        pt, en = (self.read(page) for page in LANDING)
        self.assertIn("use o Tor Browser", pt)
        self.assertIn("use Tor Browser", en)
        for page, label in (("index.html", "Sem letra miúda:"), ("en/index.html", "No fine print:")):
            tree = self.tree(page)
            features = [n for n in tree.all("section") if "feature" in n.classes()]
            self.assertGreaterEqual(len(features), 5)
            for feature in features:
                fine = [n for n in feature.walk() if "fine" in n.classes()]
                self.assertEqual(len(fine), 1, feature.attrs)
                self.assertIn(label, fine[0].text())
        # Selling the launch stops where the download starts: what the published alpha does not
        # have yet is marked as coming, and the compatibility figure is the latest real-site run's:
        # the pages it reached with the protections on, its month, and "none broke" only while it found no breakage
        # (frontend audit N-01, N-04; #202).
        run = json.loads(SITE_RUN.read_text(encoding="utf-8"))
        reached = sum(site["reached_with_protections"] for site in run["sites"].values())
        broken = sum(site["breakage"] for site in run["sites"].values())
        self.assertEqual((reached, broken), (run["summary"]["reached_with_protections"], run["summary"]["breakages"]))
        year, month = (int(part) for part in run["date"].split("-")[:2])
        for page, soon, when, intact, packages in (
            (
                "index.html",
                "Em breve",
                f"{MONTHS['pt'][month - 1]} de {year}",
                "nenhum quebrou",
                "Pacotes assinados para Fedora e Ubuntu",
            ),
            (
                "en/index.html",
                "Coming soon",
                f"{MONTHS['en'][month - 1]} {year}",
                "none broke",
                "Signed packages for Fedora and Ubuntu",
            ),
        ):
            with self.subTest(page=page):
                tree = self.tree(page)
                unlock = next(n for n in tree.all("ul") if "unlock" in n.classes())
                methods = [n.text() for n in unlock.walk() if n.tag == "li"]
                coming = [m for m in methods if "FIDO2" in m or "biometr" in m]
                self.assertEqual(len(coming), 2, methods)
                self.assertTrue(all(soon in m for m in coming), coming)
                for node in tree.all():
                    if node.tag in ("p", "td") and "FIDO2" in node.text():
                        self.assertRegex(node.text(), f"(?i){soon}", node.text())
                figure = next(
                    n.parent for n in tree.all("dt") if "sites" in n.text() and ("testados" in n.text() or "tested" in n.text())
                )
                label = next(n.text() for n in figure.children if isinstance(n, Node) and n.tag == "dt")
                number = next(n.text() for n in figure.children if isinstance(n, Node) and n.tag == "dd")
                self.assertEqual(number.strip(), str(reached))
                self.assertIn(when, label)
                self.assertEqual(intact in label, broken == 0, label)
                self.assertNotIn(packages, self.read(page))
        absolute = re.compile(r"(?i)\b(100\s?%|unhackable|imune|immune|totalmente seguro|completely secure|garantid|guarantee)")
        for page in PAGES:
            self.assertIsNone(absolute.search((self.out / page).read_text(encoding="utf-8")), page)
        # The project runs servers (the waitlist's worker, the package repository): what is true is
        # that the browser, on its own, contacts none of them (docs/security/new-profile-connections.md).
        # Each block is checked apart, because text() joins neighbouring cells with no space between them.
        unqualified = []
        for page in sorted(f for f in self.files if f.endswith(".html")):
            tree = self.tree(page)
            for text in prose_blocks(tree):
                for sentence in re.split(r"(?<=[.!?])\s+", " ".join(text.split())):
                    if unqualified_server_claim(sentence):
                        unqualified.append(f"{page}: {sentence}")
            for label, value in figures(tree):
                if unqualified_server_figure(label, value):
                    unqualified.append(f"{page}: {label}: {value}")
        self.assertEqual(unqualified, [])
        # #1276 (item 3, maintainer decision 2026-12-11): the DNS paragraph on the engineering pages keeps
        # its claim specific to DNS instead of a broad "Nulavio receives nothing either way".
        dns_copy = {
            "pt-BR": (
                "As consultas DNS vão para o resolvedor escolhido. O Nulavio não opera um resolvedor.",
                "O Nulavio não recebe nada em nenhum dos casos.",
            ),
            "en-US": (
                "DNS queries go to the selected resolver. Nulavio does not operate a resolver.",
                "Nulavio receives nothing either way.",
            ),
        }
        for page, locale in DOCUMENT.items():
            with self.subTest(page=page, claim="s4-4"):
                dns = next(n for n in self.tree(page).all("div") if n.attrs.get("id") == "s4-4")
                text = " ".join(dns.text().split())
                expected, retired = dns_copy[locale]
                self.assertIn(expected, text)
                self.assertNotIn(retired, text)

    def test_the_server_claim_check_reads_each_sentence_as_meant(self):
        refused = [
            "No telemetry, no account, no server.",
            "None. There is no Nulavio server",
            "Sem telemetria, sem conta, sem servidor.",
            "Nenhuma. Não existe servidor do Nulavio",
            "So «Nulavio has no server» does not mean «the browser never connects to anything».",
            "It blocks trackers from the first launch, sends no data to Nulavio servers, and states it in writing.",
            "Bloqueia rastreadores desde a primeira abertura, não envia dados a servidores do Nulavio e diz isso.",
            "The browser contacts no Nulavio server.",
            "It encrypts your profiles on disk and sends nothing to us.",
            "Cifra seus perfis no disco e não manda nada para nós.",
            # A qualifier in one clause does not cover a denial in another (#904).
            "On its own, the browser contacts Mozilla because there is no Nulavio server.",
            "Sozinho, o navegador acessa a Mozilla porque não existe servidor do Nulavio.",
            "The browser on its own contacts Mozilla; there is no Nulavio server.",
            "Sozinho, o navegador acessa a Mozilla, pois não há servidor do Nulavio.",
            "The browser, on its own: no Nulavio server.",
            "On its own, the browser contacts Mozilla since there is no Nulavio server.",
            "On its own, the browser contacts Mozilla, so there is no Nulavio server.",
            "On its own, the browser contacts Mozilla — there is no Nulavio server.",
            "On its own, the browser contacts Mozilla—there is no Nulavio server.",
            "On its own, the browser contacts Mozilla – there is no Nulavio server.",
            "On its own, the browser contacts Mozilla - there is no Nulavio server.",
            "On its own, the browser contacts Mozilla (there is no Nulavio server).",
            "There is no Nulavio server (on its own, the browser contacts Mozilla).",
            "There is no Nulavio server — on its own, the browser contacts Mozilla.",
            "Sozinho, o navegador acessa a Mozilla já que não há servidor do Nulavio.",
            "Sozinho, o navegador acessa a Mozilla, então não há servidor do Nulavio.",
            "Sozinho, o navegador acessa a Mozilla (não há servidor do Nulavio).",
            # An aside is a clause of its own, also when it holds the qualifier: the site writes it with commas.
            "The browser (on its own) contacts no Nulavio server.",
            "The browser — on its own — contacts no Nulavio server.",
            "On its own, the browser (a new profile left alone) contacts no Nulavio server.",
            "The browser, on its own since 161.0, contacts no Nulavio server.",
            # Passive data claims (#904).
            "Nothing is sent to Nulavio.",
            "Nada é enviado ao Nulavio.",
            "Read just now from the browser settings. Nothing is sent to Nulavio.",
            "It encrypts your profiles on disk, and nothing is sent to us.",
            "Cifra seus perfis no disco, e nada é enviado para nós.",
            "Cifra seus perfis no disco, e nada é enviado a nós.",
            "Nada é enviado para o Nulavio.",
            "Nada jamais é enviado aos servidores do Nulavio.",
            "Nenhum dado é enviado ao Nulavio.",
            "Nothing is ever sent to Nulavio.",
            "Nothing gets sent to Nulavio.",
            "No data is sent to the Nulavio servers.",
            # A feature that needs no server does not excuse a denial next to it (#904).
            "No server is needed because there is no Nulavio server.",
            # More joins (#1276): ", and", "while", "so" and "então" without a comma, "uma vez que", "visto que".
            "On its own, the browser contacts Mozilla, and there is no Nulavio server.",
            "Sozinho, o navegador acessa a Mozilla, e não há servidor do Nulavio.",
            "On its own, the browser contacts Mozilla while there is no Nulavio server.",
            "Sozinho, o navegador acessa a Mozilla enquanto não há servidor do Nulavio.",
            "On its own, the browser contacts Mozilla so there is no Nulavio server.",
            "Sozinho, o navegador acessa a Mozilla então não há servidor do Nulavio.",
            "Sozinho, o navegador acessa a Mozilla uma vez que não há servidor do Nulavio.",
            "Sozinho, o navegador acessa a Mozilla visto que não existe servidor do Nulavio.",
            # A leading clause ends at its comma (#1276).
            "Because there is no Nulavio server, the browser on its own contacts Mozilla.",
            "Since there is no Nulavio server, the browser on its own contacts Mozilla.",
            "While there is no Nulavio server, the browser on its own contacts Mozilla.",
            "Porque não há servidor do Nulavio, o navegador sozinho acessa a Mozilla.",
            "Uma vez que não há servidor do Nulavio, o navegador sozinho acessa a Mozilla.",
            "Visto que não existe servidor do Nulavio, o navegador sozinho acessa a Mozilla.",
            "Enquanto não há servidor do Nulavio, o navegador sozinho acessa a Mozilla.",
            # The commas of "the browser, on its own," keep the leading clause going to its next comma only.
            "Because the browser, on its own, contacts Mozilla, there is no Nulavio server.",
            "Enquanto o navegador, sozinho, acessa a Mozilla, não há servidor do Nulavio.",
            "Because there is no Nulavio server, on its own, the browser contacts Mozilla.",
            # Any other join ends the leading clause before its comma (#1276).
            "Because the browser on its own contacts Mozilla since there is no Nulavio server, nothing is collected.",
            "Because the browser on its own contacts Mozilla - there is no Nulavio server, nothing is collected.",
            "Because the browser on its own contacts Mozilla so there is no Nulavio server, nothing is collected.",
            "Because the browser on its own contacts Mozilla while there is no Nulavio server, nothing is collected.",
            "Because the browser, on its own, contacts Mozilla since there is no Nulavio server, nothing is collected.",
            "Because the browser, on its own, contacts Mozilla - there is no Nulavio server, nothing is collected.",
            "Because the browser, on its own, contacts Mozilla so there is no Nulavio server, nothing is collected.",
            "Because the browser, on its own, contacts Mozilla while there is no Nulavio server, nothing is collected.",
            "Porque o navegador sozinho acessa a Mozilla porque não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador sozinho acessa a Mozilla pois não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador sozinho acessa a Mozilla então não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador sozinho acessa a Mozilla enquanto não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador sozinho acessa a Mozilla visto que não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador sozinho acessa a Mozilla - não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador, sozinho, acessa a Mozilla pois não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador, sozinho, acessa a Mozilla então não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador, sozinho, acessa a Mozilla enquanto não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador, sozinho, acessa a Mozilla visto que não há servidor do Nulavio, nada é coletado.",
            "Porque o navegador, sozinho, acessa a Mozilla - não há servidor do Nulavio, nada é coletado.",
            # Other tenses and verbs of the passive data claim (#1276).
            "Nothing was sent to Nulavio.",
            "Nothing will be sent to Nulavio.",
            "Nothing will ever be sent to Nulavio.",
            "Nothing goes to Nulavio.",
            "No data goes to the Nulavio servers.",
            "Nada vai para o Nulavio.",
            "Nada foi enviado ao Nulavio.",
            "Nada será enviado ao Nulavio.",
            "Nada é mandado ao Nulavio.",
            "Nenhum dado é mandado aos servidores do Nulavio.",
            "Nada vai ser enviado ao Nulavio.",
        ]
        accepted = [
            "No telemetry, no account, and on its own the browser contacts no Nulavio server.",
            "Nenhuma. Sozinho, o navegador não acessa nenhum servidor do Nulavio",
            "It blocks trackers from the first launch, sends no data to Nulavio servers on its own, and says so.",
            "Bloqueia rastreadores desde a primeira abertura, sozinho não envia dados a servidores do Nulavio.",
            "Nulavio has no server-side account.",
            "O Nulavio não tem servidor-proxy próprio.",
            "Agents use the browser through a Nulavio MCP server.",
            "No telemetry, no account.",
            "Ao enviar o formulário, o navegador envia dados a servidores do Nulavio.",
            "On its own, the browser contacts Mozilla because it updates its blocklists.",
            "Since 161.0, the browser on its own contacts no Nulavio server.",
            "The browser, as shipped and on its own, contacts no Nulavio server.",
            "On its own, the browser contacts no Nulavio server, so it sends you nothing.",
            "The built-in blocker loads its lists; on its own, the browser contacts no Nulavio server.",
            "Sozinho, o navegador não acessa nenhum servidor do Nulavio (só a Mozilla, para atualizar listas).",
            "On its own, the browser contacts no Nulavio server — only Mozilla, for its blocklists.",
            "Nothing is sent to Nulavio by the browser on its own.",
            "Pelo navegador sozinho, nada é enviado ao Nulavio.",
            "Nothing is ever sent to Nulavio by the browser on its own.",
            "Pelo navegador sozinho, nada jamais é enviado aos servidores do Nulavio.",
            "Nothing gets sent to Nulavio by the browser on its own.",
            "No data is sent to the Nulavio servers by the browser on its own.",
            "Pelo navegador sozinho, nada é enviado para o Nulavio.",
            "Pelo navegador sozinho, nenhum dado é enviado ao Nulavio.",
            "Nothing is sent to users who did not ask for it.",
            "It sends nothing to users who did not ask.",
            "Nothing is sent to user accounts.",
            # A local feature that needs no server denies none (#904).
            "No server is needed to unlock a protected profile.",
            "No server is required to unlock a protected profile.",
            "No server needed to unlock a protected profile.",
            "No servers are required to unlock a protected profile.",
            "Nenhum servidor é necessário para destravar um perfil protegido.",
            "Nenhum servidor é exigido para destravar um perfil protegido.",
            "Nenhum servidor precisa estar no ar para destravar um perfil protegido.",
            "Destrava um perfil protegido sem precisar de servidor.",
            # The same joins with the qualifier in the denial's clause (#1276).
            "It updates its lists, and on its own the browser contacts no Nulavio server.",
            "Sem telemetria, sem conta, e o navegador, sozinho, não acessa nenhum servidor do Nulavio.",
            "The browser on its own contacts no Nulavio server while you browse.",
            "O navegador sozinho não acessa nenhum servidor do Nulavio enquanto você navega.",
            "So «on its own, the browser sends no data to Nulavio servers» does not mean «the browser never connects».",
            "On its own, the browser contacts no Nulavio server so nothing reaches the project.",
            "Então, sozinho, o navegador não acessa nenhum servidor do Nulavio.",
            "Sozinho, o navegador não acessa nenhum servidor do Nulavio então nada chega ao projeto.",
            "O navegador sozinho não acessa nenhum servidor do Nulavio, uma vez que só atualiza listas.",
            "O navegador sozinho não acessa nenhum servidor do Nulavio, visto que só atualiza listas.",
            "Because it ships no updater, the browser on its own contacts no Nulavio server.",
            "While it updates its lists, the browser on its own contacts no Nulavio server.",
            "Porque não tem atualizador, o navegador sozinho não acessa nenhum servidor do Nulavio.",
            "Uma vez que atualiza suas listas, o navegador sozinho não acessa nenhum servidor do Nulavio.",
            "Visto que só atualiza listas, o navegador sozinho não acessa nenhum servidor do Nulavio.",
            "Enquanto atualiza suas listas, o navegador sozinho não acessa nenhum servidor do Nulavio.",
            # A leading clause with the house commas around the qualifier, and "e.g." after a comma (#1276).
            "Since the browser, on its own, contacts no Nulavio server, nothing is collected.",
            "Because the browser, on its own, contacts no Nulavio server, nothing is collected.",
            "Porque o navegador, sozinho, não acessa nenhum servidor do Nulavio, nada é coletado.",
            "On its own, e.g. in a new profile, the browser contacts no Nulavio server.",
            "Sozinho, e.g. num perfil novo, o navegador não acessa nenhum servidor do Nulavio.",
            "Nothing was sent to Nulavio by the browser on its own.",
            "Nothing will be sent to Nulavio by the browser on its own.",
            "Nothing goes to Nulavio from the browser on its own.",
            "Pelo navegador sozinho, nada vai para o Nulavio.",
            "Pelo navegador sozinho, nada foi enviado ao Nulavio.",
            "Pelo navegador sozinho, nada será enviado ao Nulavio.",
            "Pelo navegador sozinho, nada é mandado ao Nulavio.",
            "Pelo navegador sozinho, nada vai ser enviado ao Nulavio.",
            # "Goes", "vai" and "mandado" deny something only when Nulavio follows them.
            "Nothing goes to a search engine while you type, unless you turn suggestions on.",
            "No Nulavio, nada vai antes do Enter, a não ser que você ligue sugestões.",
            "Um relato de teste mandado de um endereço de fora chegou e foi respondido.",
        ]
        self.assertEqual([s for s in refused if not unqualified_server_claim(s)], [])
        self.assertEqual([s for s in accepted if unqualified_server_claim(s)], [])
        refused_figures = [
            ("Nulavio servers receiving data from your browser", "0"),
            ("servidores do Nulavio recebendo dados do seu navegador", "0"),
            ("Nulavio servers that receive browser data", "None"),
            ("Servidores do Nulavio que recebem dados do navegador", "Nenhum"),
        ]
        accepted_figures = [
            ("Nulavio servers your browser contacts on its own", "0"),
            ("servidores do Nulavio que o seu navegador acessa sozinho", "0"),
            ("Nulavio servers the browser contacts on its own", "None"),
            ("Servidores do Nulavio que o navegador acessa sozinho", "Nenhum"),
            ("defaults changed, each with its reason and its cost in writing", "0"),
        ]
        self.assertEqual([f for f in refused_figures if not unqualified_server_figure(*f)], [])
        self.assertEqual([f for f in accepted_figures if unqualified_server_figure(*f)], [])

    def test_the_server_claim_check_reads_every_heading_and_each_figure_with_its_own_value(self):
        # A dl may wrap each dt/dd group in a div (the fact sheet) or not (the engineering pages' lists):
        # either way a term is read with the values that follow it, up to the next term.
        tree = Tree(
            "<dl><dt>Nulavio servers</dt><dd>2</dd><dt>Accounts required</dt><dd>0</dd></dl>"
            "<dl><div><dt>Engine</dt><dd>Gecko</dd></div><div><dt>Licence</dt><dd>MPL-2.0</dd><dd>public</dd></div></dl>"
        )
        self.assertEqual(
            figures(tree),
            [
                ("Nulavio servers", "2"),
                ("Accounts required", "0"),
                ("Engine", "Gecko"),
                ("Licence", "MPL-2.0"),
                ("Licence", "public"),
            ],
        )
        self.assertEqual([f for f in figures(tree) if unqualified_server_figure(*f)], [])
        headings = Tree("".join(f"<h{level}>Heading {level}</h{level}>" for level in range(1, 7)))
        self.assertEqual(prose_blocks(headings), [f"Heading {level}" for level in range(1, 7)])
        # A table's caption and the accessible text of a picture are read too (#904): a screen reader
        # says them, and an element without that attribute adds nothing.
        accessible = Tree(
            "<table><caption>Caption, no Nulavio server</caption><tr><td>Cell</td></tr></table>"
            '<div role="img" aria-label="Label, no Nulavio server"><span>Inside</span></div>'
            '<img src="/a.webp" alt="Alt, no Nulavio server"><img src="/b.webp" alt="">'
        )
        self.assertEqual(
            sorted(prose_blocks(accessible)),
            sorted(["Caption, no Nulavio server", "Cell", "Label, no Nulavio server", "Alt, no Nulavio server", ""]),
        )
        self.assertEqual(len([t for t in prose_blocks(accessible) if unqualified_server_claim(t)]), 3)

    # -- landing page structure (spec §7, §9) ---------------------------------------------

    def read(self, page: str) -> str:
        return (self.out / page).read_text(encoding="utf-8")

    def tree(self, page: str) -> Tree:
        return Tree(self.read(page))

    def test_no_placeholder_is_left(self):
        for page in PAGES:
            self.assertNotIn("{{", self.read(page), page)

    def test_both_languages_have_the_same_ids(self):
        for pages in (LANDING, WAITLIST, LINK, DOCUMENT, COMPARISON):
            ids = {page: [n.attrs["id"] for n in self.tree(page).all() if "id" in n.attrs] for page in pages}
            pt, en = ids.values()
            with self.subTest(pages=list(pages)):
                self.assertEqual(len(pt), len(set(pt)), "duplicate ids")
                self.assertEqual(pt, en)

    def test_one_h1_and_heading_levels_do_not_skip(self):
        for page in PAGES:
            levels = [int(level) for level in re.findall(r"<h([1-6])\b", self.read(page))]
            with self.subTest(page=page):
                self.assertEqual(levels.count(1), 1)
                self.assertEqual(levels[0], 1)
                for before, after in itertools.pairwise(levels):
                    self.assertLessEqual(after, before + 1, levels)

    def test_images_have_alt_text(self):
        for page in PAGES:
            tree = self.tree(page)
            # Decorative: the sign-off symbol, and what sits inside a drawing that is one image with its own label.
            drawings = [n for n in tree.all() if n.attrs.get("role") == "img" and n.tag != "svg"]
            # A scene's detail is its still frame again, cut at real size: hidden from assistive technology as a
            # whole, because the scene's own picture carries the text.
            details = [n for n in tree.all() if "detail" in n.classes() and n.attrs.get("aria-hidden") == "true"]
            around = [*drawings, *details, *(n for n in tree.all() if n.attrs.get("id") == "signoff")]
            decorative = {id(n) for parent in around for n in parent.walk()}
            for img in tree.all("img"):
                with self.subTest(page=page, src=img.attrs.get("src")):
                    self.assertIn("alt", img.attrs)
                    if id(img) in decorative:
                        self.assertEqual(img.attrs["alt"], "", "decorative: the label is on the drawing around it")
                    else:
                        self.assertTrue(img.attrs["alt"].strip())

    def test_figures_tables_and_scroll_regions_are_labelled(self):
        for page in (*LANDING, *WAITLIST, *LINK, *DOCUMENT, *COMPARISON):
            tree = self.tree(page)
            with self.subTest(page=page):
                figures = tree.all("figure")
                if page in DOCUMENT:
                    self.assertGreaterEqual(len(figures), 5)
                for figure in figures:
                    self.assertTrue(any(n.tag == "figcaption" for n in figure.walk()), figure.attrs)
                for table in tree.all("table"):
                    self.assertTrue(any(n.tag == "caption" for n in table.walk()))
                    for th in (n for n in table.walk() if n.tag == "th"):
                        self.assertIn(th.attrs.get("scope"), ("col", "row"), th.text())
                for node in tree.all():
                    if node.attrs.get("tabindex") == "0":
                        self.assertTrue(node.attrs.get("aria-label") or node.attrs.get("aria-labelledby"), node.attrs)
                    if node.attrs.get("role") == "img" and node.tag != "svg":
                        # a drawing of the interface made of HTML: one image, described in a sentence or more
                        self.assertGreater(len(node.attrs.get("aria-label", "")), 60, node.attrs)
                for svg in (n for n in tree.all("svg") if n.attrs.get("role") == "img"):
                    # the <title> is the name and the <desc> the description: never one long name
                    for attr, kind in (("aria-labelledby", "title"), ("aria-describedby", "desc")):
                        ids = svg.attrs.get(attr, "").split()
                        kinds = [n.tag for n in svg.walk() if n.attrs.get("id") in ids]
                        self.assertEqual(kinds, [kind], (attr, svg.attrs))

    def test_shots_match_the_manifest_and_transcripts_are_on_the_page(self):
        text = (SHOTS / "manifest.json").read_text(encoding="utf-8")
        manifest = json.loads(text)
        entries = {f["file"]: f for f in manifest["files"]}
        self.assertEqual(home_in(text), [], "the manifest must not hold personal paths")
        for shot in sorted(SHOTS.glob("*.webp")):
            with self.subTest(shot=shot.name):
                self.assertIn(shot.name, entries)
                self.assertEqual(hashlib.sha256(shot.read_bytes()).hexdigest(), entries[shot.name]["sha256"])
        # No capture's words or changes name a loopback address where the picture shows a reserved name.
        for entry in manifest["files"]:
            if entry.get("host"):
                self.assertRegex(entry["host"], r"^[a-z]+\.example$")
                self.assertNotRegex(entry["transcript"], r"127\.0\.0\.1|localhost")
                self.assertTrue(entry["profile_changes"], "what maps the reserved name is written down")
        # A cut for the landing is one rectangle of a composed picture, pixel for pixel: LandingCutsTest, with Pillow.
        self.assertTrue([f for f in manifest["files"] if "cut_of" in f])
        # The landing shows captures only, each with the size its manifest entry gives, and says nothing of a
        # loopback address in their words.
        for page, locale in LANDING.items():
            tree = self.tree(page)
            pictures = [
                n
                for n in tree.all()
                if n.tag in ("img", "source") and "/assets/shots/" in (n.attrs.get("src") or n.attrs.get("srcset") or "")
            ]
            self.assertGreaterEqual(len(pictures), 8)
            for node in pictures:
                name = Path(node.attrs.get("src") or node.attrs["srcset"]).name
                with self.subTest(page=page, shot=name):
                    self.assertIn(f"-{locale}-", name)
                    entry = entries[name]
                    shown = (round(entry["width"] / entry["scale"]), round(entry["height"] / entry["scale"]))
                    self.assertEqual((int(node.attrs["width"]), int(node.attrs["height"])), shown)
        for page, locale in DOCUMENT.items():
            tree = self.tree(page)
            onscreen = [" ".join(n.text().split()) for n in tree.all() if "onscreen" in n.classes()]
            used = set(re.findall(r'/assets/shots/([^"]+)', self.read(page)))
            for name in used:
                self.assertIn(name, entries, f"{page} uses a shot that is not in the manifest")
            for key, by_locale in manifest["figures"].items():
                transcript = by_locale.get(locale, {}).get("transcript")
                if transcript and any(key in n or entries[n].get("figure") == key for n in used):
                    with self.subTest(page=page, figure=key):
                        self.assertIn(" ".join(transcript.split()), onscreen)

    def test_the_served_recordings_are_the_recorders_last_and_the_page_has_words_for_its_edits(self):
        """The site serves the recordings record_site.py composed (docs/design/recordings), byte for byte: a copy
        left behind kept the cut sentence and the captions that #928 corrected (#894). And the page has words for
        what the recorder writes today, not only for an older manifest."""
        recorded = ROOT / "docs" / "design" / "recordings" / "2026-11"
        for source in sorted(recorded.iterdir()):
            with self.subTest(file=source.name):
                served, made = (hashlib.sha256(p.read_bytes()).hexdigest() for p in (CLIPS / source.name, source))
                self.assertEqual(served, made, "copy it again, then run scene_stills.py")
        import record_site  # the recorder's own sentences (scripts/site is on the path)

        clips = self.clips
        for locale in ("pt-BR", "en-US"):
            with self.subTest(locale=locale):
                line = build_site.clip_edits({**clips, "_edits": list(record_site.EDITS)}, "link-routed", locale)
                # The seconds cut hold the script's preparation and a fixed pause too: not called waiting.
                self.assertNotRegex(line, r"(?i)espera|waiting")
                cut = clips[f"link-routed-{locale}"]["cuts"][0]["real_seconds_cut"]
                self.assertIn(build_site.seconds(cut, locale) + (" s cortados" if locale == "pt-BR" else " s cut"), line)

    def test_recorded_scenes_match_the_manifest_and_say_what_they_show(self):
        text = (CLIPS / "manifest.json").read_text(encoding="utf-8")
        manifest = json.loads(text)
        self.assertEqual(home_in(text), [], "the manifest must not hold personal paths")
        listed = {f["file"]: f for clip in manifest["recordings"].values() for f in clip["files"]}
        # The stills are cut from the same captures' frames by scene_stills.py, which records each one.
        text = (CLIPS / "stills.json").read_text(encoding="utf-8")
        record = json.loads(text)
        stills = record["stills"]
        self.assertEqual(home_in(text), [], "stills.json must not hold personal paths")
        on_disk = {p.name for p in CLIPS.iterdir()} - {"manifest.json", "stills.json"}
        self.assertEqual(on_disk, set(listed) | set(stills), "every served file is in a manifest, and nothing else is served")
        for name, entry in sorted(stills.items()):
            data = (CLIPS / name).read_bytes()
            clip = manifest["recordings"][entry["recording"]]
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"])
                self.assertLess(len(data), 150_000)
                self.assertEqual(webp_animation(data)[1], 0, "a still frame does not move")
                self.assertTrue(name.startswith(entry["recording"] + "-"))
                self.assertLessEqual(entry["t"], clip["duration_s"], "a frame of that recording")
                self.assertLessEqual(entry["shown_s"][1], clip["duration_s"] + 1e-3, "on screen in that recording")
                # One rectangle of one frame, inside the window, at the capture's scale: never enlarged.
                crop, (width, height) = entry["crop_css"], clip["window_css"]
                self.assertTrue(
                    crop["x"] >= 0 and crop["x"] + crop["w"] <= width and crop["y"] >= 0 and crop["y"] + crop["h"] <= height
                )
                self.assertEqual(entry["scale"], clip["scale"])
                self.assertEqual(entry["px"], [round(crop["w"] * clip["scale"]), round(crop["h"] * clip["scale"])])
        for name, entry in sorted(listed.items()):
            data = (CLIPS / name).read_bytes()
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"])
                self.assertLess(len(data), 150_000 if name.endswith("-poster.webp") else 2_000_000)
                if name.endswith("-loop.webp"):
                    # Nothing on the page can pause it, so it stops by itself within five seconds (WCAG 2.2.2).
                    plays, frames, milliseconds = webp_animation(data)
                    self.assertEqual(plays, 1, "a loop plays once")
                    self.assertGreater(frames, 1)
                    self.assertLessEqual(milliseconds, 5000)
                if name.endswith("-poster.webp"):
                    self.assertEqual(webp_animation(data)[1], 0, "a still frame does not move")
                if name.endswith(".vtt"):
                    self.assertTrue(data.startswith(b"WEBVTT"))
        self.assertLess(sum(f["bytes"] for f in listed.values()), 5_000_000, "the recordings as a whole")
        for page in LANDING:
            self.assertEqual(re.findall(r"/assets/clips/", self.read(page)), [], "no recording on the landing")
            self.assertEqual(self.tree(page).all("video"), [])
        for page, locale in DOCUMENT.items():
            tree, html = self.tree(page), self.read(page)
            used = set(re.findall(r'/assets/clips/([^"]+)', html))
            scenes = [n for n in tree.all("figure") if "scene" in n.classes()]
            with self.subTest(page=page):
                mine = {name for name in (*listed, *stills) if f"-{locale}" in name}
                self.assertEqual(used, mine, "the page's own language, all of it")
                self.assertEqual(len(scenes), len(manifest["recordings"]) // 2)
                self.assertEqual(len(tree.all("video")), len(scenes))
            for scene in scenes:
                nodes = list(scene.walk())
                videos = [n for n in nodes if n.tag == "video"]
                self.assertEqual(len(videos), 1)
                (video,) = videos
                clip = manifest["recordings"][Path(video.attrs["poster"]).name.removesuffix("-poster.webp")]
                with self.subTest(page=page, scene=clip["scene"]):
                    # On a phone, the smaller cut, whatever the motion setting: the loop is the whole window, which a
                    # phone's column shrinks past reading. Elsewhere the loop only for whoever did not ask for less
                    # motion, and the still frame for everyone else. The first source that matches is the one shown.
                    picture = next(n for n in nodes if n.tag == "picture")
                    sources = [n for n in picture.children if isinstance(n, Node) and n.tag == "source"]
                    # The still is the frame the scene's title names, cut so that it is read; a smaller cut on a phone.
                    media = [n.attrs.get("media") for n in sources]
                    self.assertEqual(media, ["(max-width: 47.9375rem)", "(prefers-reduced-motion: no-preference)"])
                    narrow, loop = sources
                    self.assertTrue(loop.attrs["srcset"].endswith("-loop.webp"))
                    self.assertTrue(narrow.attrs["srcset"].endswith("-still-narrow.webp"))
                    still = next(n for n in picture.children if isinstance(n, Node) and n.tag == "img")
                    self.assertTrue(still.attrs["src"].endswith("-still.webp"))
                    self.assertGreater(len(still.attrs["alt"]), 60, "the picture says what the scene shows")
                    detail = next(n for n in nodes if n.tag == "img" and n.attrs["src"].endswith("-detail.webp"))
                    for node in (narrow, still, detail):
                        crop = stills[Path(node.attrs.get("srcset") or node.attrs["src"]).name]["crop_css"]
                        self.assertEqual((int(node.attrs["width"]), int(node.attrs["height"])), (crop["w"], crop["h"]))
                    for node in (*sources, still, video):
                        self.assertTrue(node.attrs.get("width") and node.attrs.get("height"), "no layout shift from media")
                    # Playback controls must remain reachable while the video is playing.
                    self.assertFalse(
                        any(n.tag == "details" or "hidden" in n.attrs for n in iter_parents(video)),
                        "a visitor can hide the playing video and its controls",
                    )
                    # The whole scene: no video bytes fetched before play, never by itself, never with sound.
                    self.assertEqual(video.attrs.get("preload"), "none")
                    for attr in ("controls", "muted", "playsinline"):
                        self.assertIn(attr, video.attrs)
                    for attr in ("autoplay", "loop"):
                        self.assertNotIn(attr, video.attrs)
                    kinds = [n.attrs.get("type") for n in video.children if isinstance(n, Node) and n.tag == "source"]
                    self.assertEqual(kinds, ["video/webm", "video/mp4"])
                    tracks = [n for n in video.children if isinstance(n, Node) and n.tag == "track"]
                    marked = [(t.attrs.get("kind"), t.attrs.get("srclang")) for t in tracks]
                    self.assertEqual(marked, [("captions", PAGE_LANG[locale])])
                    self.assertIn("default", tracks[0].attrs)
                    # What it shows is on the page in words, and what it is comes from the manifest.
                    said = [" ".join(n.text().split()) for n in nodes if "transcript" in n.classes()]
                    self.assertEqual(said, [" ".join(clip["transcript"].split())])
                    webm = next(f for f in clip["files"] if f["file"].endswith(".webm"))
                    origin, edits = (" ".join(n.text().split()) for n in nodes if "prov" in n.classes())
                    # What was done to the recording after its capture is on the page: each edit the manifest
                    # records, this recording's own cut with its seconds, and which frame the still is.
                    self.assertEqual(edits, build_site.clip_edits(self.clips, clip["scene"], locale))
                    typed = bool(build_site.TYPED.search(clip["transcript"]))
                    self.assertEqual(edits.count(" · ") + 1, len(manifest["edits"]) - 2 + typed + len(clip["cuts"]))
                    self.assertEqual(typed, clip["scene"] != "profile-opens", "typing is said where something is typed")
                    for cut in clip["cuts"]:
                        self.assertIn(build_site.seconds(cut["real_seconds_cut"], locale) + " s ", edits)
                    entry = stills[Path(still.attrs["src"]).name]
                    # The time given is one at which the video shows that frame: not before it is on screen.
                    when = build_site.still_time(entry)
                    self.assertTrue(entry["t"] <= entry["shown_s"][0] <= when < entry["shown_s"][1], entry)
                    self.assertIn(build_site.seconds(when, locale, tenths=True) + " s,", edits)
                    for part in (
                        clip["capture"]["buildid"],
                        f"Firefox {clip['capture']['firefox']}",
                        "WebM sha256 " + webm["sha256"][:12],
                    ):
                        self.assertIn(part, origin)
                    metadata = next(n.text() for n in nodes if "scene-video-meta" in n.classes())
                    self.assertIn(f"{round(clip['duration_s'])} s", metadata)
        # An edit the page has no words for stops the build, and so does a cut the manifest's edits do not explain.
        clips = self.clips
        self.assertRaises(
            build_site.BuildError, build_site.clip_edits, {**clips, "_edits": ["frames interpolated"]}, "link-routed", "en-US"
        )
        self.assertRaises(
            build_site.BuildError, build_site.clip_edits, {**clips, "_edits": clips["_edits"][:2]}, "link-routed", "en-US"
        )
        # A known sentence that goes on to say more is a sentence the page has no words for.
        longer = [clips["_edits"][0].removesuffix(")") + "; frames interpolated)", *clips["_edits"][1:]]
        self.assertRaises(build_site.BuildError, build_site.clip_edits, {**clips, "_edits": longer}, "link-routed", "en-US")
        # A scene whose still is not recorded is not built: the page would not say which frame it shows.
        self.assertRaises(build_site.BuildError, build_site.clip_edits, {**clips, "_stills": {}}, "link-routed", "en-US")
        # 6.414 s rounded down was 6.4 s, when the video still showed the window before; the page gives 6.5 s.
        self.assertEqual(build_site.still_time({"shown_s": [6.433, 8.5]}), 6.5)
        self.assertEqual(build_site.still_time({"shown_s": [6.6, 7.4]}), 6.6)
        self.assertRaises(
            build_site.BuildError, build_site.still_time, {"shown_s": [6.433, 6.467], "frame": "f", "recording": "r"}
        )
        # From ten seconds up a cut's length is said in whole seconds, but a still's time keeps its tenth: rounded,
        # a still first on screen at 10.033 s was said to be "the frame at 10 s", the frame before it.
        late = {**clips["_stills"]["link-routed-en-US-still.webp"], "shown_s": [10.033, 12.0]}
        for locale, said in (("en-US", "the frame at 10.1 s,"), ("pt-BR", "o quadro dos 10,1 s,")):
            with self.subTest(locale=locale):
                stills_late = {**clips["_stills"], f"link-routed-{locale}-still.webp": late}
                self.assertIn(said, build_site.clip_edits({**clips, "_stills": stills_late}, "link-routed", locale))
        self.assertEqual(build_site.seconds(18.6, "pt-BR"), "19")
        self.assertEqual(build_site.seconds(0.8, "pt-BR"), "0,8")
        self.assertEqual(build_site.seconds("0.6", "en-US"), "0.6")
        # Neutral about third parties: no recording's words name a search engine or another service.
        words = json.dumps([[c["transcript"], c["captions"]] for c in manifest["recordings"].values()], ensure_ascii=False)
        self.assertNotRegex(words, r"(?i)duckduckgo|google|bing|kagi|brave|startpage|proton|bitwarden|claude|codex|chatgpt")

    def test_nothing_moves_for_whoever_asked_for_less_motion(self):
        """Every animation, and every transition of something that moves, is opted into under no-preference."""
        for sheet in build_site.STYLESHEETS:
            css = re.sub(r"/\*.*?\*/", "", (ROOT / "site" / sheet).read_text(encoding="utf-8"), flags=re.S)
            rest = without_blocks(css, "@media (prefers-reduced-motion: no-preference)")
            rest = without_blocks(rest, "@keyframes")
            with self.subTest(sheet=sheet):
                self.assertNotRegex(rest, r"\banimation(-[a-z]+)?\s*:", "an animation outside the opt-in")
                self.assertNotIn("scroll-behavior", rest)
                for transition in re.findall(r"transition(?:-property)?\s*:([^;}]+)", rest):
                    moving = r"\b(all|transform|translate|rotate|scale|width|height|top|left|right|bottom|margin|padding)\b"
                    self.assertNotRegex(transition, moving)
                self.assertNotIn("0.01ms", css, "no blanket override: each animation is declared under the opt-in")
        for page in PAGES:
            self.assertNotRegex(self.read(page), r"<video[^>]*\b(autoplay|loop)\b", page)

    def test_the_landing_first_view_is_light(self):
        """What a landing page loads before any scroll or click (#173's budget: 1.5 MB), counted generously:
        the page, its style sheets, every picture that is not lazy and every video's still frame."""
        for page in LANDING:
            html = self.read(page)
            tree = self.tree(page)
            wanted = set(re.findall(r'<link rel="(?:stylesheet|icon)" href="(/[^"]+)"', html))
            wanted |= {n.attrs["poster"] for n in tree.all("video")}
            for picture in tree.all("picture"):
                img = next(n for n in picture.children if isinstance(n, Node) and n.tag == "img")
                if img.attrs.get("loading") != "lazy":
                    wanted |= {n.attrs.get("srcset") or n.attrs.get("src") for n in picture.children if isinstance(n, Node)}
            wanted |= {n.attrs["src"] for n in tree.all("img") if n.attrs.get("loading") != "lazy"}
            # What the style sheets fetch: the brand's face, counted whole although text shows before it arrives.
            for sheet in sorted(ref for ref in wanted if ref.endswith(".css")):
                wanted |= set(re.findall(r'url\("?([^")]+)"?\)', (self.out / sheet.lstrip("/")).read_text(encoding="utf-8")))
            total = len(html.encode()) + sum((self.out / ref.lstrip("/")).stat().st_size for ref in wanted)
            with self.subTest(page=page):
                self.assertLess(total, 1_500_000)
                self.assertIn("/assets/landing.css", wanted)
                self.assertIn("/assets/fonts/InterVariable.ttf", wanted)

    def test_excerpts_are_generated_from_the_tree(self):
        headers = (ROOT / "site" / "_headers").read_text(encoding="utf-8")
        e1 = build_site.excerpt_e1(ROOT)
        for page in DOCUMENT:
            tree = self.tree(page)
            pres = {n.parent.attrs.get("aria-label"): n.text() for n in tree.all("pre")}
            with self.subTest(page=page):
                e2 = next(text for label, text in pres.items() if "_headers" in (label or ""))
                lines = [line for line in e2.splitlines() if line.strip()]
                self.assertGreaterEqual(len(lines), 5)
                for line in lines:
                    self.assertIn(line, headers)
                self.assertIn(e1, pres.values(), "E1 must be the command's own output at this tree")

    def test_contrast_pairs_from_the_tokens(self):
        light, dark = tokens((ROOT / "browser" / "startpage" / "tokens.css").read_text(encoding="utf-8"))
        text_pairs = [("text-primary", "bg-canvas"), ("text-primary", "bg-sunken"), ("text-primary", "bg-surface")]
        text_pairs += [("text-secondary", bg) for bg in ("bg-canvas", "bg-surface", "bg-sunken")]
        text_pairs += [("text-muted", "bg-canvas")]  # the revision line sits on the canvas only
        text_pairs += [("status-warning", bg) for bg in ("bg-canvas", "bg-surface", "bg-sunken")]
        border_pairs = [("border-control", bg) for bg in ("bg-canvas", "bg-surface", "bg-sunken")]
        border_pairs += [("focus", "bg-canvas"), ("focus", "bg-sunken")]
        # The landing and the waitlist pages (site/landing.css, site/waitlist.css). Text: buttons, the notices.
        # Icons, large type and control edges need 3:1. The band and selected-control pairs are the tokens'
        # own promise; no page element of the site wears them (see the off-limits families below).
        text_pairs += [("accent-on", "accent-default"), ("text-muted", "bg-surface")]
        tinted = ("accent-tint", "status-warningTint", "bg-raised")
        text_pairs += [(fg, bg) for fg in ("text-primary", "text-secondary") for bg in tinted]
        text_pairs += [("security-guard-text", "security-guard-fill"), ("status-criticalText", "bg-surface")]
        text_pairs += [("band-text", "band-bg"), ("band-meta", "band-bg"), ("control-selected-text", "control-selected-fill")]
        text_pairs += [(f"identityGlyph-{hue}", f"identityTile-{hue}") for hue in ("lima", "sky", "sand", "violet")]
        border_pairs += [("accent-default", bg) for bg in ("bg-canvas", "bg-surface", "bg-sunken", "accent-tint")]
        border_pairs += [("status-warning", "accent-tint"), ("text-muted", "accent-tint"), ("status-critical", "bg-surface")]
        border_pairs += [("control-selected-edge", "bg-sunken"), ("security-temporary-edge", "bg-canvas")]
        # The landing's dark stages (ambience-from, and ambience-to where the current is brightest): the slogan,
        # the lead, the mint line and the route tick. Its drawn visuals: the sample profiles' letters on their
        # identity colours, the agent's ink on a plate, the Guard card's edge.
        stage = ("ambience-from", "ambience-to")
        text_pairs += [(fg, bg) for fg in ("text-primary", "text-secondary", "accent-default") for bg in stage]
        text_pairs += [("identity-on", f"identity-{hue}") for hue in ("lima", "sky", "sand")]
        text_pairs += [("security-agent-ink", "bg-sunken"), ("focusOnAccent", "accent-default")]
        border_pairs += [("security-guard-edge", "bg-surface"), ("route-vertical", "ambience-from"), ("focus", "ambience-from")]
        # The fingerprinting comparison's marks (#437): on the table and in the tinted Nulavio column.
        border_pairs += [
            (mark, bg) for mark in ("accent-default", "status-critical", "text-secondary") for bg in ("bg-surface", "accent-tint")
        ]
        for scheme, values in (("light", light), ("dark", dark)):
            for pairs, minimum in ((text_pairs, 4.5), (border_pairs, 3.0)):
                for fg, bg in pairs:
                    with self.subTest(scheme=scheme, fg=fg, bg=bg):
                        value = ratio(values[f"--nv-color-{fg}"], values[f"--nv-color-{bg}"])
                        self.assertGreaterEqual(value, minimum)
        for sheet in build_site.STYLESHEETS:
            css = (ROOT / "site" / sheet).read_text(encoding="utf-8")
            self.assertNotRegex(css, r"#[0-9A-Fa-f]{3,8}\b|rgb\(|hsl\(", f"{sheet} takes every colour from the tokens")
        # Nothing the landing draws wears the browser's trusted band or chrome: a page styled like them teaches
        # the spoofing the product guards against. Those appear only inside real captures.
        landing = (ROOT / "site" / "landing.css").read_text(encoding="utf-8")
        self.assertNotRegex(landing, r"--nv-color-(band|chrome|control-selected|fullscreen|group)-")
        # text-muted is too faint for small text on a plate in the light theme (4.2:1): never used there.
        self.assertLess(ratio(light["--nv-color-text-muted"], light["--nv-color-bg-sunken"]), 4.5)

    # -- landing and waitlist -------------------------------------------------------------

    def test_stamped_numbers_come_from_the_tree(self):
        prefs = (ROOT / "browser" / "config" / "prefs" / "baseline.js").read_text(encoding="utf-8")
        defaults = len(re.findall(r"^// @why ", prefs, re.M))
        self.assertEqual(build_site.default_count(ROOT), defaults, "every counted default is an annotated one")
        # On the engineering pages since the landing lost its technical data (#173, 2026-11-28): the count of
        # changed defaults, the uBlock Origin version the build installs and the engine's Firefox version.
        for page in DOCUMENT:
            tree = self.tree(page)
            numbers = [n.text().strip() for n in tree.all("dd")]
            with self.subTest(page=page):
                self.assertIn(str(defaults), numbers)
                ublock = [n.text() for n in tree.all("p") if "uBlock Origin" in n.text()]
                self.assertTrue(any(build_site.ublock_version(ROOT) in text for text in ublock), ublock)
                self.assertIn(f"Firefox {build_site.firefox_version(ROOT)}", self.read(page))
        for page in LANDING:  # and none of it on the landing, nor where a capture comes from
            tree = self.tree(page)
            said = [n.text() for n in tree.all() if n.tag in PROSE]
            said += [v for n in tree.all() for k, v in n.attrs.items() if k in ("alt", "aria-label", "title", "content")]
            for text in said:
                with self.subTest(page=page, text=text[:60]):
                    self.assertIsNone(TECHNICAL.search(text), text)

    def test_every_page_to_share_has_a_whole_link_preview(self):
        """#199: every page a search engine may list has the preview's tags, about itself and in its
        language, and a picture of ours with the size and the type it declares. A page behind noindex has none."""
        pages = sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*.html"))
        shared = set()
        for page in pages:
            html = self.read(page)
            head = Tree(html.partition("</head>")[0] + "</head>")
            metas = [n.attrs for n in head.all("meta")]
            og = {m["property"]: m.get("content", "") for m in metas if m.get("property", "").startswith("og:")}
            twitter = {m["name"]: m.get("content", "") for m in metas if m.get("name", "").startswith("twitter:")}
            named = {m["name"]: m.get("content", "") for m in metas if "name" in m}
            discovery = build_site.Discovery(html)  # the builder's own reading of robots and canonical
            canonical = discovery.canonicals
            with self.subTest(page=page):
                self.assertLessEqual(len([m for m in metas if m.get("property") == "og:image"]), 1, "one picture a page")
                if discovery.noindex or not canonical:
                    self.assertEqual((og, twitter), ({}, {}), "an address that is not to be shared has no preview")
                    continue
                shared.add(page)
                language = head.all("html")[0].attrs["lang"]
                locale, other = {"pt-BR": ("pt_BR", "en_US"), "en": ("en_US", "pt_BR")}[language]
                self.assertIn(og["og:type"], ("website", "article"))
                self.assertEqual(og["og:site_name"], "Nulavio")
                self.assertEqual(og["og:locale"], locale)
                self.assertEqual(og["og:locale:alternate"], other)
                self.assertEqual([og["og:url"]], canonical)
                self.assertTrue(og["og:url"].startswith(SAME_SITE))
                self.assertTrue(og["og:title"].strip() and og["og:description"].strip())
                self.assertEqual(og["og:description"], named["description"])
                image = og["og:image"]
                self.assertTrue(image.startswith(SAME_SITE + "assets/og-"), "an absolute https address of this site")
                self.assertIn(f"-{language[:2]}.png", image, "the picture in the page's language")
                data = (self.out / image.removeprefix(SAME_SITE)).read_bytes()
                self.assertEqual(og["og:image:type"], "image/png")
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                size = (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
                self.assertEqual((int(og["og:image:width"]), int(og["og:image:height"])), size)
                self.assertEqual(size, build_site.LINK_PREVIEW_SIZE)
                self.assertLess(len(data), 300_000, "the project's budget for a link-preview picture")
                self.assertGreater(len(og["og:image:alt"]), 20)
                self.assertNotEqual(og["og:image:alt"], og["og:title"], "the alternative text says what the picture shows")
                self.assertEqual(twitter["twitter:card"], "summary_large_image")
                self.assertEqual((twitter["twitter:image"], twitter["twitter:image:alt"]), (image, og["og:image:alt"]))
                # The site's picture comes with its alternative text; a page's own picture (the
                # comparison's) with its own.
                default = build_site.LINK_PREVIEW[language]
                self.assertEqual(image == SAME_SITE + default["image"], og["og:image:alt"] == default["alt"])
        # Every page the build always publishes and lists, and the download pages once a release is out.
        listed = {*LANDING, *WAITLIST, *DOCUMENT, *COMPARISON}
        if build_site.release_values(ROOT):
            listed |= set(build_site.DOWNLOAD_PAGES)
        self.assertLessEqual(listed, shared)

    def test_the_previews_alternative_text_is_what_the_picture_shows(self):
        """The site's two pictures are captures of scripts/site/og-template.html: its texts, in each
        language, are the alternative text, and its colours are the brand's tokens."""
        template = (ROOT / "scripts" / "site" / "og-template.html").read_text(encoding="utf-8")
        tree = Tree(template)
        for language, short in (("pt-BR", "pt"), ("en", "en")):
            shown = []  # the title's two lines, the line under it, the footer
            for node in tree.all():
                if node.attrs.get("data-lang") == short:
                    lines = [span.text() for span in node.walk() if span.tag == "span" and span is not node] or [node.text()]
                    shown += [" ".join(line.split()) for line in lines]
            with self.subTest(language=language):
                self.assertEqual(len(shown), 4)
                self.assertEqual(build_site.LINK_PREVIEW[language]["alt"], "Nulavio. " + " ".join(shown))
                # The picture stands for every page without one of its own (download, release notes,
                # engineering): its foot is the address alone, and it invites to nothing.
                self.assertRegex(shown[3], r"^nulavio\.net(/en)?$")
                self.assertNotRegex(" ".join(shown).lower(), r"waitlist|lista de espera|protegido|protected")
        # The sizes the template's comment and the brand guidelines give for the texts.
        sizes = sorted(int(v) for v in re.findall(r"font-size: (\d+)px", template))
        self.assertEqual(sizes, [34, 36, 56])
        self.assertRegex(template, r'font-family: "Noto Sans", Inter,', "the face the committed pictures are set in first")
        tokens = json.dumps(json.loads((ROOT / "docs/brand/tokens.json").read_text(encoding="utf-8"))).upper()
        colours = set(re.findall(r"#[0-9A-Fa-f]{6}\b", template))
        self.assertGreaterEqual(len(colours), 4)
        for colour in colours:
            self.assertIn(f'"{colour.upper()}"', tokens, f"{colour} in the template is not a brand token")

    def test_waitlist_forms_post_to_this_origin(self):
        accepted = re.search(r"PLATFORMS = new Set\(\[(.*?)\]\)", WORKER.read_text(encoding="utf-8")).group(1)
        platforms = set(accepted.replace('"', "").split(", "))
        for page, locale in {**LANDING, **WAITLIST}.items():
            tree = self.tree(page)
            forms = tree.all("form")
            with self.subTest(page=page):
                self.assertEqual(len(forms), 1)  # one form a page (the landing's hero links to it); nothing leaves by address
                labelled = {n.attrs.get("for") for n in tree.all("label")}
                for form in forms:
                    self.assertEqual((form.attrs.get("action"), form.attrs.get("method")), ("/api/waitlist", "post"))
                    fields = {n.attrs.get("name"): n for n in form.walk() if n.tag in ("input", "select")}
                    self.assertNotIn("action", fields, "no form asks to leave by address")
                    self.assertEqual(fields["lang"].attrs.get("value"), FORM_LANG[locale])
                    self.assertEqual(fields["email"].attrs.get("type"), "email")
                    self.assertIn("required", fields["email"].attrs)
                    self.assertIn(fields["email"].attrs["id"], labelled, "a visible label, not only a placeholder")
                    self.assertEqual(fields["hp"].attrs.get("tabindex"), "-1", "the honeypot is out of the tab order")
                    if "platform" in fields:
                        self.assertIn(fields["platform"].attrs["id"], labelled)
                        options = {n.attrs.get("value") for n in fields["platform"].walk() if n.tag == "option"}
                        self.assertEqual(options, platforms, "the worker accepts exactly the platforms the form offers")
                    self.assertTrue(any(n.tag == "button" and n.attrs.get("type") == "submit" for n in form.walk()))

    def test_waitlist_pages_answer_every_state_of_the_worker(self):
        worker = WORKER.read_text(encoding="utf-8")
        states = set(re.findall(r'redirect\(lang, "(\w+)"\)', worker))
        self.assertEqual(states, {"left", "invalid", "unavailable", "nolink", "leave"})
        targets = dict(re.findall(r'"?([\w-]+)"?: "(/[\w/]+/)"', re.search(r"const PAGES = \{(.*?)\}", worker).group(1)))
        self.assertEqual(targets, {"pt-BR": "/lista/", "en": "/en/waitlist/"})
        for (page, _locale), target in zip(WAITLIST.items(), (targets["pt-BR"], targets["en"]), strict=True):
            tree = self.tree(page)
            with self.subTest(page=page):
                self.assertEqual(target.strip("/") + "/index.html", page)
                notices = {n.attrs.get("id") for n in tree.all() if "notice" in n.classes()}
                self.assertEqual(notices, states - {"leave"}, "one message for each answer of site/_worker.js")
                ids = {n.attrs.get("id") for n in tree.all()}
                self.assertLessEqual({"data", "leave"}, ids, "what is kept and how to leave, linked from the landing")
                self.assertIn("SHA-256", self.read(page), "what is kept names the fingerprint of the link")
        css = (ROOT / "site" / "waitlist.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.notice \{[^}]*display: none", "a message shows only when its fragment is the target")
        self.assertIn(".notice:target", css)
        # The four pages keep the look they had with main's landing.css, which this sheet was cut from: its column,
        # its bold headings, its lead and the pressed button's 1 px (OpenCodeReview round 4 on #890; their
        # computed styles at 1280 and 390 px, light and dark, equal those of main's build).
        for kept in (
            "--page: 75rem;",
            "h1 {\n  font-size: clamp(2.625rem, 1.35rem + 5.6vw, 4.75rem);\n  font-weight: 700;\n  line-height: 1.02;\n"
            "  letter-spacing: -0.035em;\n}",
            "h2 {\n  font-size: clamp(1.875rem, 1.4rem + 2.1vw, 2.875rem);\n  font-weight: 700;\n  line-height: 1.08;\n"
            "  letter-spacing: -0.025em;\n}",
            "font-size: 1.125rem;\n  line-height: 1.5;\n}",
            ".lead { font-size: 1.3125rem; }",
            ".btn:active { transform: translateY(1px); }",
        ):
            self.assertIn(kept, css)
        self.assertNotIn(".btn-primary:active", css, "main's pressed primary button only moves")

    def test_pictures_shown_at_their_real_size_keep_their_pixels_inside_the_hairline(self):
        # The pages size every box with its border (border-box); a capture shown at its real size would lose 2 px
        # of its width to its hairline and be scaled. A scene's detail (on the engineering pages since the scenes
        # moved there) has its frame outside; the landing's Guard review sits in a box 2 px wider than it is.
        # The bands of the old landing (".bands img") are gone: the landing's bands have no frame.
        css = (ROOT / "site" / "site.css").read_text(encoding="utf-8")
        rule = re.search(r"(?m)^" + re.escape(".detail .shot") + r" \{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        self.assertIn("box-sizing: content-box", rule.group(1))
        self.assertIn("max-width: calc(100% - 2px)", rule.group(1), "and the frame still fits a narrow page")
        landing = (ROOT / "site" / "landing.css").read_text(encoding="utf-8")
        manifest = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))
        widths = {f["width"] // f["scale"] for f in manifest["files"] if f["file"].startswith("guard-top-narrow-")}
        self.assertEqual(len(widths), 1)
        self.assertIn(f".guard-plate picture {{ display: block; width: {widths.pop() + 2}px; max-width: 100%; }}", landing)
        self.assertRegex(landing, r"\.guard-plate img \{\s*width: 100%;[^}]*border: 1px solid")
        # The phone hero's corner has no frame and sits at its true size too: a box one px narrower than the crop
        # (437 px for the 438 px corner of the 162.0 run) resampled every glyph of the band and the tab list.
        corner = {f["width"] // f["scale"] for f in manifest["files"] if f["file"].startswith("window-corner-")}
        self.assertEqual(len(corner), 1)
        phone = [d for m, s, d in css_rules(landing) if m == "@media (width < 520px)" and s == ".hero-shot picture"]
        self.assertEqual(phone, [{"width": f"{corner.pop()}px"}])

    def test_no_landing_capture_is_drawn_wider_than_its_true_size(self):
        # site/AGENTS.md: a capture is never enlarged. A rule that sets a capture box's width replaces the width of
        # the rules before it, and a percentage grows with the box, so the bound sits in the same rule: a width in
        # px, a min() that ends in px, or a max-width in px, no larger than the capture's true size (its pixels over
        # its scale; the Guard review's box adds its 1 px hairline on each side). The Guard capture below 760 px
        # once took `width: 100%` alone and was drawn up to 1.62 times its size between 500 and 759 px.
        files = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))["files"]

        def true_width(prefix: str) -> float:
            widths = {f["width"] / f["scale"] for f in files if f["file"].startswith(prefix)}
            self.assertEqual(len(widths), 1, prefix)
            return widths.pop()

        caps = {
            ".guard-plate picture": {"": true_width("guard-top-narrow-") + 2},
            # Below 520 px the <source> is the corner crop (index.html), so the bound there is the corner's.
            ".hero-shot picture": {"": true_width("window-pt-BR-"), "@media (width < 520px)": true_width("window-corner-")},
        }
        self.assertEqual(true_width("window-pt-BR-"), true_width("window-en-US-"))
        for page in LANDING:
            self.assertIn('<source media="(width < 520px)" srcset="/assets/shots/window-corner-', self.read(page))
        seen = set()
        for media, selector, decls in css_rules((ROOT / "site" / "landing.css").read_text(encoding="utf-8")):
            for sel in (s.strip() for s in selector.split(",")):
                if sel in caps and ("width" in decls or "max-width" in decls):
                    bounds = [b for b in (css_px_bound(decls.get(k, "")) for k in ("width", "max-width")) if b is not None]
                    with self.subTest(media=media, rule=sel, decls=decls):
                        self.assertTrue(bounds, "a width with no bound in px in its own rule")
                        self.assertLessEqual(min(bounds), caps[sel].get(media, caps[sel][""]))
                    seen.add((media, sel))
                elif re.search(r"(^|\s)img$", sel) and "width" in decls and sel != ".brand img":
                    # A capture's own <img> fills its bounded box or keeps its own size.
                    with self.subTest(media=media, rule=sel, decls=decls):
                        self.assertIn(decls["width"], ("100%", "auto"))
                        if decls["width"] == "100%":
                            self.assertIn(sel.replace(" img", " picture"), caps)
        required = {(media, selector) for selector, media_caps in caps.items() for media in media_caps}
        required.add(("@media (max-width: 759px)", ".guard-plate picture"))
        self.assertFalse(required - seen, required - seen)

    def test_landing_text_link_underline_contrasts_with_the_stages(self):
        rules = css_rules((ROOT / "site" / "landing.css").read_text(encoding="utf-8"))
        decoration = next(d for m, s, d in rules if not m and s == ".text-link")
        self.assertEqual(decoration["text-decoration"], "underline")
        match = re.fullmatch(r"var\((--nv-color-[\w-]+)\)", decoration["text-decoration-color"])
        self.assertIsNotNone(match, "the underline uses an opaque semantic token")
        foreground = match.group(1)
        light, dark = tokens((ROOT / "browser" / "startpage" / "tokens.css").read_text(encoding="utf-8"))
        for scheme, values in (("light", light), ("dark", dark)):
            for background in ("ambience-from", "ambience-to"):
                with self.subTest(scheme=scheme, background=background):
                    self.assertGreaterEqual(ratio(values[foreground], values[f"--nv-color-{background}"]), 3)

    def test_the_stacked_heros_floor_falls_under_a_row_line_at_every_width(self):
        # From 520 to 1099 px the stacked hero's floor follows the window's width, so it cuts the capture at a
        # fixed height of it: just under one of the statement's row lines, never through a row. The lines of the
        # capture of 2026-11-30 are at 420, 460, 500, 540 and 580 css px in both languages (rows of 40 px; the
        # text of a row starts 10 px under its line); a new capture checks these again. A flat 300 px floor from
        # 600 to 959 px crossed a row at about one width in three (#1125).
        width = {f["width"] / f["scale"] for f in json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))["files"]
                 if re.fullmatch(r"window-(pt-BR|en-US)-(light|dark)\.webp", f["file"])}  # fmt: skip
        self.assertEqual(width, {1366})
        floors, rules = {}, css_rules((ROOT / "site" / "landing.css").read_text(encoding="utf-8"))
        for media, selector, decls in rules:
            if selector == ".hero-shot" and (match := re.search(r"\* (0\.\d+)\)$", decls.get("height", ""))):
                self.assertNotIn(media, floors)
                floors[media] = (float(match.group(1)) * 1366, decls["height"])
        for media, (cut, _) in floors.items():
            with self.subTest(media=media, cut=cut):
                self.assertTrue(any(line + 0.5 <= cut <= line + 3 for line in range(420, 581, 40)))

        # The ranges leave no width between 520 and 1099 px to the flat floor, and none to two rules.
        def span(media: str) -> tuple[int, int]:
            match = re.fullmatch(r"@media \((\d+)px <= width < (\d+)px\)", media)
            self.assertIsNotNone(match, f"{media} must cover all fractional widths up to its upper bound")
            return int(match[1]), int(match[2])

        spans = sorted((span(media), cut, height) for media, (cut, height) in floors.items())
        self.assertEqual([bounds for bounds, _, _ in spans], [(520, 660), (660, 720), (720, 800), (800, 960), (960, 1100)])
        # Below 960 px the floor reads the column's width, not 100vw, which a classic scrollbar widens by 15 px.
        contained = [
            span(media)
            for media, selector, declarations in rules
            if selector == ".hero-water-inner" and declarations == {"container-type": "inline-size"}
        ]
        self.assertEqual(contained, [(520, 960)])
        for bounds, _, height in spans[:-1]:
            with self.subTest(bounds=bounds):
                self.assertRegex(height, r"^calc\(\(100cqw \+ var\(--gutter\)\) / 0\.7525 \* 0\.\d+\)$")
        # Keep every cut on the same row line, including the whole-pixel controls.
        self.assertEqual([round(cut) for _, cut, _ in spans], [541, 501, 461, 421, 421])

    def test_the_heros_floor_beside_the_copy_is_a_row_line_of_the_window(self):
        # From 1100 px the window stands beside the copy and the stage's floor cuts it. The stage's height was the
        # viewport's (33vw between 380 and 470 px) while the window's width follows its column, so the floor
        # crossed a row of the statement at many widths (#1125). Now a box as wide as the window, and as tall as
        # the capture down to one of its row lines, sets the height.
        rules = css_rules((ROOT / "site" / "landing.css").read_text(encoding="utf-8"))
        wide = "@media (min-width: 1100px) and (min-width: 68.75em)"
        picture = next(d for m, s, d in rules if not m and s == ".hero-shot picture")
        box = [d for m, s, d in rules if s == ".hero-shot::before"]
        self.assertEqual(
            box, [{"content": '""', "display": "block", "width": picture["width"], "aspect-ratio": "1366 / var(--floor)"}]
        )
        self.assertIn((wide, ".hero-shot::before", box[0]), rules)
        # The box and the picture read the same --shown, set on their parent, which may not grow to hold the box.
        shot = next(d for m, s, d in rules if not m and s == ".hero-shot")
        self.assertIn("--shown", shot)
        self.assertNotIn("--shown", picture)
        wide_shot = next(d for m, s, d in rules if m == wide and s == ".hero-shot")
        self.assertEqual(wide_shot["min-width"], "0")
        # A tall translation or a large default font can make the copy taller than the crop.
        self.assertEqual(wide_shot.get("align-self"), "end")
        # A height override must be confined to a stacked layout, including large default fonts.
        for media, selector, decls in rules:
            if selector not in (".hero-water-inner", ".hero-water", ".hero-shot") or not {"height", "min-height"}.intersection(
                decls
            ):
                continue
            with self.subTest(media=media, selector=selector):
                if media in ("@media (width < 1100px), (width < 68.75em)", "@media (width >= 1100px) and (width < 68.75em)"):
                    continue
                bounded = re.fullmatch(r"@media \((?:\d+px <= )?width < (\d+)px\)", media)
                self.assertIsNotNone(bounded, media)
                self.assertLessEqual(int(bounded[1]), 1100)
        # The line moves up as the window grows, always to 1 px under a row line (see the test above).
        floors = [(int(re.match(r"@media \(min-width: (\d+)px\)", m).group(1)), int(d["--floor"]))
                  for m, s, d in rules if s == ".hero-shot" and "--floor" in d]  # fmt: skip
        self.assertEqual(floors[0][0], 1100)
        self.assertEqual(floors, sorted(floors, key=lambda f: (f[0], -f[1])))
        self.assertEqual(len({low for low, _ in floors}), len(floors))
        self.assertEqual([cut for _, cut in floors], sorted({cut for _, cut in floors}, reverse=True))
        for low, cut in floors:
            with self.subTest(low=low, cut=cut):
                self.assertIn(cut - 1, range(420, 701, 40))

    def test_no_scene_still_is_drawn_wider_than_its_true_size(self):
        # The engineering pages' scene stills: the narrow one (448 css px) is chosen below 47.9375rem and the wide
        # one (800 css px) above. `width: 100%` alone drew the narrow one up to about 1.6 times its size from 480
        # to 767 px, and a column of 46rem under a larger root font would do the same to the wide one.
        stills = json.loads((CLIPS / "stills.json").read_text(encoding="utf-8"))["stills"]
        sizes = {
            kind: {s["crop_css"]["w"] for name, s in stills.items() if name.endswith(f"-still{suffix}.webp")}
            for kind, suffix in (("wide", ""), ("narrow", "-narrow"))
        }
        self.assertEqual({k: len(v) for k, v in sizes.items()}, {"wide": 1, "narrow": 1})
        narrow_media = "@media (max-width: 47.9375rem)"
        for page in DOCUMENT:
            self.assertIn('<source media="(max-width: 47.9375rem)" srcset="/assets/clips/', self.read(page))
        bounds = {}
        for media, selector, decls in css_rules((ROOT / "site" / "site.css").read_text(encoding="utf-8")):
            if ".scene picture .shot" in (s.strip() for s in selector.split(",")):
                for key in ("width", "max-width"):
                    if (bound := css_px_bound(decls.get(key, ""))) is not None:
                        bounds[media] = min(bound, bounds.get(media, bound))
        self.assertLessEqual(bounds.get("", 1e9), sizes["wide"].pop())
        self.assertLessEqual(bounds.get(narrow_media, 1e9), sizes["narrow"].pop())

    def test_the_landing_has_one_column_sized_in_rem_and_it_is_the_heros_text(self):
        # The old landing capped the columns it sized in rem (".hero-grid", ".feature", ".scene": min(<n>rem, <n>%)),
        # so that a reader whose own style sheet makes the rem larger still had room for the text beside them.
        # Those layouts are gone, and this test does not carry the rule over: it only keeps a column sized in rem
        # from coming back unseen. Today the one such track is the hero's text column, which gives the room to
        # the text (the window beside it takes what is left); every other track is a share of its row, or a label
        # column in em.
        css = (ROOT / "site" / "landing.css").read_text(encoding="utf-8")
        tracks = re.findall(r"grid-template-columns: ([^;]+);", css)
        self.assertGreater(len(tracks), 10)
        fixed = [t for t in tracks if re.search(r"\d(rem|px|vw|ch)\b", t)]
        self.assertEqual(fixed, ["minmax(0, clamp(25.5rem, 34vw, 30rem)) 1fr"])
        for track in tracks:
            if track not in fixed:
                self.assertRegex(track, r"^((repeat\(\d+, )?minmax\(0, \d*fr\)\)?|auto|[\d.]+em)( (minmax\(0, \d+fr\)))*$", track)

    def test_larger_reader_fonts_stack_text_layouts_before_the_capture_needs_to_change(self):
        rules = css_rules((ROOT / "site" / "landing.css").read_text(encoding="utf-8"))
        for media, selector in (
            ("@media (width < 1100px), (width < 68.75em)", ".hero-water-inner"),
            ("@media (width < 64em)", ".features"),
            ("@container (width < 15rem)", ".figures"),
            ("@container (width < 35rem)", ".lanes .own"),
            ("@media (width < 20em)", "ul.unlock"),
        ):
            with self.subTest(selector=selector):
                tracks = [d["grid-template-columns"] for m, s, d in rules if (m, s) == (media, selector)]
                self.assertEqual(tracks, ["minmax(0, 1fr)"])
        # Check every grid override for the hero, including any rule later in the cascade.
        hero_tracks = [
            (m, d["grid-template-columns"]) for m, s, d in rules if s == ".hero-water-inner" and "grid-template-columns" in d
        ]
        self.assertEqual(
            hero_tracks,
            [
                ("", "minmax(0, clamp(25.5rem, 34vw, 30rem)) 1fr"),
                ("@media (width < 1100px), (width < 68.75em)", "minmax(0, 1fr)"),
            ],
        )
        # After the text breakpoint stacks a true-size capture, keep the floor below a row.
        wide_stacked = "@media (width >= 1100px) and (width < 68.75em)"
        self.assertIn((wide_stacked, ".hero-shot", {"height": "421px"}), rules)

    def test_the_landing_carries_only_attributes_html_knows(self):
        """A value written where an attribute belongs (a generator's `None` once sat in a <details> tag as an
        attribute named "none") still parses; only a list of the names the landing may use catches it."""
        known = {
            "action", "alt", "autocapitalize", "autocomplete", "charset", "class", "content", "cx", "cy", "fetchpriority",
            "fill", "fill-opacity", "focusable", "for", "height", "href", "hreflang", "id", "itemid", "itemprop", "itemscope",
            "itemtype", "lang", "loading", "maxlength", "media", "method", "name", "open", "property", "r", "rel",
            "required", "role", "scope", "spellcheck", "src", "srcset", "tabindex", "type", "value", "viewbox", "width",
        }  # fmt: skip
        for page in LANDING:
            names = {name for n in self.tree(page).all() for name in n.attrs}
            unknown = {n for n in names - known if not re.fullmatch(r"(aria|data)-[a-z]+(-[a-z]+)*", n)}
            with self.subTest(page=page):
                self.assertEqual(unknown, set())

    def test_the_landing_keeps_lists_wordmarks_and_the_guards_words_for_every_reader(self):
        """OpenCodeReview round 4 on #890: what a reader of the landing gets beside its look."""
        manifest = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))
        claims = (ROOT / "docs" / "marketing" / "claims.md").read_text(encoding="utf-8")
        c13 = next(line for line in claims.splitlines() if line.startswith("| C13 |")).split(" | ")
        undo = {
            "en-US": "You keep each one, or undo it where Guard can.",
            "pt-BR": "Você mantém cada uma, ou desfaz quando o Guard consegue.",
        }
        for page, locale in LANDING.items():
            tree = self.tree(page)
            with self.subTest(page=page):
                # WebKit drops the list role of a list styled without markers: the cards' lists say it themselves.
                for node in tree.all():
                    if node.tag in ("ul", "ol") and any("feature" in a.classes() for a in iter_parents(node)):
                        self.assertEqual(node.attrs.get("role"), "list", node.attrs)
                # The wordmark is drawn for the dark stages; a light forced-colours palette repaints the stage, not
                # the picture, so it gets the dark-ink lockup there.
                for link in (n for n in tree.all("a") if "brand" in n.classes()):
                    sources = [n for n in link.walk() if n.tag == "source"]
                    self.assertEqual(
                        [(s.attrs.get("media"), s.attrs.get("srcset")) for s in sources],
                        [("(forced-colors: active) and (prefers-color-scheme: light)", "/assets/nulavio-lockup-horizontal.svg")],
                    )
                # Guard undoes some changes and only shows others (user.js, a native-messaging manifest): the card
                # says what the claims sheet says (C13), not that every change can be undone.
                guard = next(n for n in tree.all("section") if n.attrs.get("id") == "guard")
                said = " ".join(guard.text().split())
                self.assertIn(undo[locale], said)
                self.assertIn(undo[locale][:-1], c13[1] if locale == "en-US" else c13[2])  # C13 goes on: «…: <the list>»
                self.assertNotRegex(said, r"(?i)decide whether to undo|decide se desfaz")
                # The plate's floor hides the first finding (its title is the cut's last 50 px): the alt text says
                # what the page shows, not that finding.
                img = next(n for n in guard.walk() if n.tag == "img")
                self.assertNotIn(manifest["figures"]["fig-5"][locale]["cards"][0], img.attrs["alt"])

    def test_every_header_wraps_whatever_size_its_text_is(self):
        """#902: Firefox's minimum font size grows the text but not the em or rem of a media query, so a header that
        only wraps below a breakpoint in those units runs off the screen (the #865 mock-ups at 320 and 768 px, with a
        32 px minimum), hiding a link and its focus ring. Every header's rows of items wrap with no breakpoint, and no
        link or button in it keeps its label on one line."""
        for page in PAGES:
            html = self.read(page)
            sheets = re.findall(r'<link rel="stylesheet" href="/assets/([\w.-]+\.css)"', html)
            rules = [r for sheet in sheets for r in css_rules((self.out / "assets" / sheet).read_text(encoding="utf-8"))]
            headers = self.tree(page).all("header")
            self.assertEqual(len(headers), 1, page)
            containers = 0
            for node in headers[0].walk():
                reaching = [(m, d) for m, s, d in rules if any(selector_matches(p.strip(), node) for p in s.split(","))]
                base = [d for m, d in reaching if m == ""]
                where = f"{page}: <{node.tag} class={sorted(node.classes())}>"
                with self.subTest(node=where):
                    if node.tag in ("a", "button"):
                        spaces = [d["white-space"] for d in base if "white-space" in d]
                        self.assertNotEqual(spaces[-1:], ["nowrap"], "its label can wrap")
                        self.assertNotIn("nowrap", [d.get("white-space") for m, d in reaching if m and "print" not in m])
                        continue
                    shown = [d["display"] for d in base if "display" in d]
                    items = [c for c in node.children if isinstance(c, Node)]
                    if shown[-1:] in (["flex"], ["inline-flex"]) and len(items) > 1:
                        containers += 1
                        wraps = [d["flex-wrap"] for d in base if "flex-wrap" in d]
                        self.assertEqual(wraps[-1:], ["wrap"], "its items wrap whenever they do not fit")
                        self.assertNotIn("nowrap", [d.get("flex-wrap") for m, d in reaching])
            self.assertGreater(containers, 0, page)

    def test_the_waitlist_pages_body_buttons_wrap_whatever_size_their_text_is(self):
        """#1546: the link page's one button («Apagar meu e-mail», «Delete my email») kept its label on one line, so
        under a 32 px minimum font it ran past a 320 px screen and the page scrolled sideways; #902 had let only the
        header's button wrap. No button or button-styled link in a waitlist page's main content keeps `nowrap`."""
        for page in [*WAITLIST, *LINK]:
            html = self.read(page)
            sheets = re.findall(r'<link rel="stylesheet" href="/assets/([\w.-]+\.css)"', html)
            rules = [r for sheet in sheets for r in css_rules((self.out / "assets" / sheet).read_text(encoding="utf-8"))]
            mains = self.tree(page).all("main")
            self.assertEqual(len(mains), 1, page)
            buttons = [n for n in mains[0].walk() if n.tag == "button" or "btn" in n.classes()]
            self.assertEqual(len(buttons), 1, page)
            for node in buttons:
                reaching = [(m, d) for m, s, d in rules if any(selector_matches(p.strip(), node) for p in s.split(","))]
                spaces = [d["white-space"] for m, d in reaching if m == "" and "white-space" in d]
                with self.subTest(node=f"{page}: <{node.tag} class={sorted(node.classes())}>"):
                    self.assertNotEqual(spaces[-1:], ["nowrap"], "its label can wrap")
                    self.assertNotIn("nowrap", [d.get("white-space") for m, d in reaching if m and "print" not in m])

    def test_portuguese_word_pairs_keep_together_on_the_short_pages(self):
        """#1552: a line may break at the hyphen of a Portuguese pair, leaving «e-» at a line's end and «mail» or «lo.»
        alone on the next one (the link page's button «Apagar meu e-mail» at 320 and 375 px with a 32 px minimum
        font; the waitlist pages' paragraphs at 320 and 375 px without one). On the landing and the waitlist pages
        every pair in the text has a word joiner (U+2060) after its hyphen: it is not drawn, and find in the page
        still matches the plain pair. Never in an attribute, and never on another page or in English."""
        pair = re.compile(r"[^\W\d_]-[^\W\d_]")
        hidden = {"head", "script", "style", "svg", "code", "pre"}
        short = {**LANDING, **WAITLIST, **LINK}
        for page, locale in short.items():
            tree = self.tree(page)
            words = []
            for node in tree.all():
                with self.subTest(page=page, tag=node.tag):
                    self.assertNotIn("\u2060", "".join(str(v) for v in node.attrs.values()))
                if node.tag in hidden or any(p.tag in hidden for p in iter_parents(node)):
                    continue
                words += [c for c in node.children if isinstance(c, str)]
            text = "\n".join(words)
            with self.subTest(page=page):
                self.assertNotIn("\u2060", "".join(n.text() for n in tree.all("head")), "not in the title")
                if locale == "pt-BR":
                    self.assertEqual(pair.findall(text), [], "every pair has its joiner")
                    self.assertIn("e-\u2060mail", text)
                else:
                    self.assertNotIn("\u2060", text)
                # The joiner sits only between a hyphen and the letter after it.
                self.assertEqual(re.findall(r"(?<![^\W\d_]-)\u2060|\u2060(?![^\W\d_])", text), [])
        button = next(n for n in self.tree("lista/link/index.html").all("button"))
        self.assertEqual(button.text(), "Apagar meu e-\u2060mail")
        self.assertIn(f"“{button.text()}”", self.tree("lista/index.html").root.text())
        for path in sorted(self.out.rglob("*.html")):
            page = path.relative_to(self.out).as_posix()
            if page not in short:
                with self.subTest(page=page):
                    self.assertNotIn("\u2060", html_module.unescape(self.read(page)))

    def test_forced_colours_draw_the_landings_route_with_system_colours(self):
        """#902: forced colours paint every background as Canvas and drop gradients, so a mark the landing draws
        only with a background (a pseudo-element with no text) is lost while the text stays. Each one is drawn
        again under forced colours, with forced-color-adjust: none and a system colour; so is the forward wake."""
        rules = css_rules((self.out / "assets" / "landing.css").read_text(encoding="utf-8"))
        forced_media = "@media (forced-colors: active)"
        forced = [(s, d) for m, s, d in rules if m == forced_media]
        painted = {}
        for media, selector, decls in rules:
            paint = " ".join(decls.get(k, "") for k in ("background", "background-color", "background-image")).strip()
            if media == forced_media or not paint or paint in ("none", "transparent"):
                continue
            for sel in (s.strip() for s in selector.split(",")):
                if re.search(r"::(before|after)$", sel):
                    painted.setdefault(re.sub(r":nth-child\([^)]*\)", "", sel), []).append(paint)
        route = {".tick::before", ".faq-list details[open] > summary::before", ".hero-water::before", ".harbour::before"}
        self.assertLessEqual(route | {".levels li::after", ".stop::before"}, set(painted))
        for mark, paints in painted.items():
            decls = {k: v for s, d in forced if mark in (x.strip() for x in s.split(",")) for k, v in d.items()}
            with self.subTest(mark=mark):
                self.assertEqual(decls.get("forced-color-adjust"), "none")
                if "background" in decls:
                    self.assertRegex(decls["background"], rf"^{SYSTEM_COLOUR.pattern}$")
                    continue
                # Drawn by its own gradients: their currentColor and every token they use become system colours.
                used = set(re.findall(r"var\((--nv-color-[\w-]+)\)", " ".join(paints)))
                if any("currentColor" in p for p in paints):
                    used.add("color")
                self.assertTrue(used)
                for name in used:
                    self.assertRegex(decls.get(name, ""), rf"^{SYSTEM_COLOUR.pattern}$", name)
        wake = {k: v for s, d in forced if ".wake" in (x.strip() for x in s.split(",")) for k, v in d.items()}
        self.assertEqual(wake.get("forced-color-adjust"), "none")
        self.assertRegex(wake.get("color", ""), rf"^{SYSTEM_COLOUR.pattern}$", "the wake's dots are its currentColor")
        self.assertNotRegex(
            " ".join(v for _, d in forced for k, v in d.items() if not k.startswith("--")), r"var\(--nv-color-", "no token there"
        )

    def test_landing_captures_keep_their_css_pixels_at_any_text_size(self):
        """#902: a capture sized in rem follows the reader's text size and is no longer shown at its size. Every rule
        that sizes a capture on the landing does it in css px (or a share of its column, so it still shrinks on a
        narrow screen), and the two bands are as tall as their captures' css pixels."""
        rules = css_rules((self.out / "assets" / "landing.css").read_text(encoding="utf-8"))
        files = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))["files"]

        def css_height(prefix: str) -> str:
            heights = {f["height"] // f["scale"] for f in files if f["file"].startswith(prefix)}
            self.assertEqual(len(heights), 1, prefix)
            return f"{heights.pop()}px"

        sizes = {}
        for media, selector, decls in rules:
            for sel in (s.strip() for s in selector.split(",")):
                if re.search(r"(^|\s)(img|picture)$", sel) and sel != ".brand img":
                    for key in ("width", "height", "max-width", "max-height", "min-width", "min-height"):
                        if key in decls:
                            with self.subTest(rule=sel, media=media, key=key):
                                self.assertNotRegex(decls[key], r"\d(r?em|ch|ex)\b")
                            sizes[(media, sel, key)] = decls[key]
        self.assertEqual(sizes[("", ".vault-band img", "height")], css_height("band-protected-crop-"))
        self.assertEqual(sizes[("", ".temp img", "max-height")], css_height("band-temporary-seal-"))
        self.assertEqual(sizes[("", ".temp img", "max-width")], "100%")
        self.assertEqual(sizes[("", "img", "max-width")], "100%", "and a band narrower than its column shrinks")

    def test_the_landing_is_short_and_says_alfa_in_portuguese(self):
        """The maintainer's decisions of 2026-11-28 and 2026-11-30 on the landing (#173), as far as a test can
        read them: its sections and their order, one idea a card, and the Portuguese spelling."""
        order = ["main", "hero", "hero-h", "features", "protect", "protect-h", "profiles", "profiles-h", "vault", "vault-h",
                 "guard", "guard-h", "ai", "ai-h", "compare", "compare-h", "faq", "faq-h", "faq-anonymity", "faq-price",
                 "join", "join-h", "join-email", "join-os"]  # fmt: skip
        for page in LANDING:
            tree = self.tree(page)
            with self.subTest(page=page):
                self.assertEqual([n.attrs["id"] for n in tree.all() if "id" in n.attrs], order)
                features = [n for n in tree.all("section") if "feature" in n.classes()]
                self.assertEqual(len(features), 5)
                for feature in features:
                    # A number, a heading, at most one sentence of its own, one visual, the fine line.
                    self.assertEqual(len([n for n in feature.walk() if n.tag == "h2"]), 1, feature.attrs)
                    self.assertEqual(len([n for n in feature.walk() if "plate" in n.classes()]), 1, feature.attrs)
                # The assistant's line left card 05 for the engineering page; the card names agents only.
                ai = next(n for n in features if n.attrs.get("id") == "ai")
                self.assertEqual([n for n in ai.walk() if "caption" in n.classes()], [])
                self.assertNotRegex(ai.text(), r"(?i)\bassistente\b|\bassistant\b")
                # No strip of links under the hero, and the comparison keeps four rows: the full table is on the
                # engineering page, which the landing links to.
                self.assertEqual([n for n in tree.all("nav") if "index" in n.classes()], [])
                body = next(n for n in tree.all("table")[0].walk() if n.tag == "tbody")
                self.assertEqual(len([n for n in body.walk() if n.tag == "tr"]), 4)
        pt = self.read("index.html")
        self.assertNotRegex(pt, r"(?i)alpha", "the Portuguese page spells it alfa, in its text and in its head")
        tree = self.tree("index.html")
        self.assertTrue(next(n for n in tree.all("p") if "eyebrow" in n.classes()).text().startswith("Alfa "))
        self.assertTrue(next(n for n in tree.all("title")).text().endswith("· Alfa"))
        self.assertEqual(pt.count("versão alfa"), 3, "the description, and its copies for link previews")
        self.assertIn("Alfa: mantenha outro navegador instalado.", pt)
        # The full comparison is where the landing says it is, with the row that left the landing, and so is
        # how the captures were made.
        for page, row, assistant in (
            ("engenharia/index.html", "Proteção contra impressão digital",
             "O assistente usa o serviço de IA que você preferir, até um modelo rodando no seu computador."),
            ("en/engineering/index.html", "Fingerprinting protection",
             "The assistant uses the AI service you prefer, even a model running on your own computer."),
        ):  # fmt: skip
            tree = self.tree(page)
            # Card 05's assistant line, moved verbatim into the AI section (D11).
            ai = next(n for n in tree.all("section") if n.attrs.get("id") == "ai")
            self.assertIn(assistant, [n.text() for n in ai.walk() if n.tag == "p"])
            section = next(n for n in tree.all("section") if n.attrs.get("id") == "comparison")
            (table,) = [n for n in section.walk() if n.tag == "table"]
            columns = [n.text().strip() for n in table.walk() if n.tag == "th" and n.attrs.get("scope") == "col"]
            self.assertEqual(columns[1:], ["Nulavio", "Brave", "LibreWolf", "Mullvad Browser", "Tor Browser"])
            rows = [n for n in table.walk() if n.tag == "tr" and any(c.tag == "td" for c in n.children if isinstance(c, Node))]
            self.assertIn(row, [next(c.text() for c in r.children if isinstance(c, Node) and c.tag == "th") for r in rows])
            for r in rows:
                cells = [c for c in r.children if isinstance(c, Node) and c.tag == "td"]
                self.assertEqual(len(cells), 5, r.text())
                self.assertTrue(all(c.text().strip() for c in cells))
            self.assertRegex(section.text(), r"(novembro de|November) 20\d\d")
            captures = next(n for n in tree.all("section") if n.attrs.get("id") == "captures")
            self.assertRegex(captures.text(), r"ban(co|k)\.example")
            self.assertIn("RFC 2606", captures.text())

    def test_the_ai_card_says_what_is_the_default_and_what_full_control_leaves_closed(self):
        """#1147: card 05 said an agent's own profile and Full control with no limit. The AI Workspace is the default
        (an agent given one of the user's profiles works in the user's sessions there), and the browser's internal
        pages stay closed at every level (policy.PRESETS["full_control"]); the claims sheet (C15) says both."""
        said = {
            "en-US": ("By default each agent works in a profile of its own, away from your logins",
                      "it enters one of your profiles only if you allow it",
                      "The browser's internal pages stay closed to every agent"),
            "pt-BR": ("Por padrão, cada agente trabalha num perfil próprio, longe dos seus logins",
                      "ele só entra num perfil seu se você liberar",
                      "As páginas internas do navegador continuam fechadas para qualquer agente"),
        }  # fmt: skip
        claims = (ROOT / "docs" / "marketing" / "claims.md").read_text(encoding="utf-8")
        c15 = next(line for line in claims.splitlines() if line.startswith("| C15 |")).split(" | ")
        for page, locale in LANDING.items():
            with self.subTest(page=page):
                ai = next(n for n in self.tree(page).all("section") if n.attrs.get("id") == "ai")
                default, given, closed = said[locale]
                texts = [" ".join(n.text().split()) for n in ai.walk() if n.tag == "p"]
                # The default and its exception are one sentence, and the limit is in the fine line.
                self.assertTrue(any(default in t and given in t for t in texts), texts)
                fine = " ".join(next(n for n in ai.walk() if "fine" in n.classes()).text().split())
                self.assertIn(closed, fine)
                # The sheet's sentence carries the same limit (its own words for the profile; the fine line's, whole).
                self.assertIn(closed[0].lower() + closed[1:], c15[1] if locale == "en-US" else c15[2])
        # The two sentences that said more than the Bridge does are on no page, with or without the default in front.
        for path in sorted(self.out.rglob("*.html")):
            page = " ".join(path.read_text(encoding="utf-8").split())
            with self.subTest(page=str(path.relative_to(self.out))):
                self.assertNotRegex(page, r"(?i)faz o que você faria|does what you would do")
                self.assertNotRegex(page, r"(?<!Por padrão, )[Cc]ada agente trabalha num perfil próprio")
                self.assertNotRegex(page, r"(?<!By default )[Ee]ach agent works in a profile of its own")

    def test_claims_on_encryption_fingerprinting_and_the_phone_stay_within_the_sheet(self):
        """#1122: only a protected profile is encrypted, and the system login leaves the key to the keyring (C09).
        #1123: Mullvad Browser and Tor Browser aim to make their users look alike; no page promises it of everyone.
        #1124: the release carries the signed Companion APK, and its check on a real phone is #227."""
        claims = (ROOT / "docs" / "marketing" / "claims.md").read_text(encoding="utf-8")
        c09 = next(line for line in claims.splitlines() if line.startswith("| C09 |")).split(" | ")
        keyring = {"en-US": "If you choose the system login as a way to open it", "pt-BR": "Se você escolher o login do sistema"}
        for page, locale in LANDING.items():
            with self.subTest(page=page):
                tree = self.tree(page)
                lead = " ".join(next(n for n in tree.all("p") if "lead" in n.classes()).text().split())
                self.assertRegex(
                    lead,
                    r"cifra no disco os arquivos dos perfis que você protege|encrypts the files of the profiles you protect",
                )
                vault = next(n for n in tree.all("section") if n.attrs.get("id") == "vault")
                fine = " ".join(next(n for n in vault.walk() if "fine" in n.classes()).text().split())
                # The fine line carries C09's sentence on the system login, whole, with the empty keyring (U-T1).
                empty = {
                    "en-US": "no password at all if the keyring's password is empty or automatic login leaves it unprotected",
                    "pt-BR": "sem senha nenhuma se a senha do chaveiro for vazia ou o login automático o deixar desprotegido",
                }
                self.assertIn(empty[locale], fine)
                sentence = next(s for s in re.split(r"(?<=\.) ", c09[1 if locale == "en-US" else 2]) if keyring[locale] in s)
                self.assertIn(sentence[0].lower() + sentence[1:], fine)
                # #1187: the opening promises no more than its fine line: a copy is read with one of the ways to open it.
                taken = {"en-US": "takes the laptop", "pt-BR": "levar o notebook"}[locale]
                opening = next(" ".join(n.text().split()) for n in vault.walk() if n.tag == "p" and taken in n.text())
                qualified = {"en-US": "or other files without one of its ways to open it.",
                             "pt-BR": "nem os outros arquivos dele sem uma das formas de abri-\u2060lo."}  # fmt: skip
                self.assertTrue(opening.endswith(qualified[locale]), opening)
        # #1188: Mullvad's and Tor's "strongest" ranks PrivacyTests.org's published browsers, not Nulavio's
        # results, which were measured apart: both cells name that source, its edition and the score.
        published = json.loads((ROOT / "tests" / "fixtures" / "privacytests" / "published.json").read_text(encoding="utf-8"))
        passed = {b["id"]: 0 for b in published["browsers"]}
        for cells_of_probe in published["rows"].values():
            for browser, cell in cells_of_probe.items():
                passed[browser] += cell["verdict"] == "passed"
        issue, probes, top = published["issue"], len(published["rows"]), max(passed.values())  # rows: the tests on its page
        # Both cells claim the top score: they hold while Mullvad and Tor are among the leaders, also tied with another.
        self.assertLessEqual({"mullvad", "tor"}, {b for b, n in passed.items() if n == top})
        for page, locale in DOCUMENT.items():
            with self.subTest(page=page, row="fingerprinting"):
                section = next(n for n in self.tree(page).all("section") if n.attrs.get("id") == "comparison")
                criterion = {"en-US": "Fingerprinting protection", "pt-BR": "Proteção contra impressão digital"}[locale]
                rows = [[c for c in r.children if isinstance(c, Node)] for r in section.walk() if r.tag == "tr"]
                (row,) = [r for r in rows if any(c.tag == "th" and c.text() == criterion for c in r)]
                cells = [" ".join(c.text().split()) for c in row if c.tag == "td"]
                # The edition and the score come from the fixture the comparison page shows: a refresh that moves
                # either fails here until the cells say so (one that drops Mullvad or Tor from the top fails above).
                scoped = {
                    "en-US": f"The strongest in PrivacyTests.org's No. {issue}: {top} of the {probes} fingerprinting tests "
                    "shown there; designed so that its users look alike",
                    "pt-BR": f"A mais forte na edição nº {issue} do PrivacyTests.org: {top} dos {probes} testes de impressão "
                    "digital mostrados lá; feito para que os usuários se pareçam",
                }
                self.assertEqual(cells[3:], [scoped[locale]] * 2)
                self.assertNotRegex(" ".join(self.read(page).split()), r"A mais forte:|The strongest:")
        shipped = (build_site.release_values(ROOT) or {}).get("companion") == "on"
        for page in [*LANDING, *DOCUMENT]:
            text = " ".join(self.read(page).split())
            with self.subTest(page=page):
                self.assertNotRegex(text, r"(?i)cifra seus perfis|encrypts your profiles")
                self.assertNotRegex(text, r"(?i)separados e cifrados|kept apart and encrypted")
                # #1363 (R89): say a protected profile's files stay encrypted, not the whole profile.
                self.assertNotRegex(text, r"(?i)perfis cifrados no disco|profiles encrypted on disk")
                self.assertNotRegex(
                    text,
                    r"(?i)cifrados no disco os perfis que você protege|(?<!files of )the profiles you protect encrypted on disk",
                )
                self.assertNotRegex(text, r"(?i)todos parecem iguais|everyone looks alike|igual a todos|identical to every")
                if shipped:
                    self.assertNotRegex(text, r"(?i)ainda não pode ser baixado|cannot be downloaded yet")
                    self.assertNotRegex(text, r"(?i)ainda não testado num aparelho|not yet tested on a device")
        # The engineering pages are not built from release.json's companion_apk: they date the claim to the
        # releases that carried the APK (160.0-0.5 on), never point at the download page, which can omit it.
        for page in DOCUMENT:
            text = " ".join(self.read(page).split())
            with self.subTest(page=page, apk="dated"):
                self.assertNotRegex(text, r"(?i)como diz a página de download|as the download page says")
                self.assertNotRegex(text, r"(?i)the alpha's release carries|vem na versão alpha")
                self.assertRegex(text, r"toda versão alpha desde a 160\.0-0\.5|every alpha release since 160\.0-0\.5")
        # The landing keeps the phone "coming soon" until #227 closes (C11); the engineering pages say what ships.
        for page in DOCUMENT:
            if shipped:
                text = " ".join(self.read(page).split())
                self.assertNotRegex(text, r"(?i)celular e chave FIDO2 em breve|phone and FIDO2 key coming soon")
                self.assertIn("#227", text)
        # #1363 (R89): message-house boilerplates also say the files of protected profiles stay encrypted.
        mh = (ROOT / "docs" / "marketing" / "message-house.md").read_text(encoding="utf-8")
        self.assertNotRegex(
            mh,
            r"(?i)keeps the profiles you protect encrypted|mantém criptografados os perfis que você protege",
        )
        self.assertIn("keeps the files of the profiles you protect encrypted while they are locked", mh)
        self.assertIn("mantém criptografados os arquivos dos perfis que você protege enquanto estão bloqueados", mh)

    def test_the_link_page_is_one_form_that_posts_to_its_own_address(self):
        """What a sign-up is answered with: the worker serves it with the key in the address (?k=…), and
        the key is nowhere in the page. A form with no action posts to the address it is on."""
        worker = WORKER.read_text(encoding="utf-8")
        targets = dict(re.findall(r'"?([\w-]+)"?: "(/[\w/]+/)"', re.search(r"const LINKS = \{(.*?)\}", worker).group(1)))
        self.assertEqual([path.strip("/") + "/index.html" for path in targets.values()], list(LINK))
        for page in LINK:
            tree, html = self.tree(page), self.read(page)
            with self.subTest(page=page):
                (form,) = tree.all("form")
                self.assertEqual(form.attrs.get("method"), "post")
                self.assertNotIn("action", form.attrs)
                fields = {n.attrs.get("name"): n for n in form.walk() if n.tag in ("input", "select")}
                # Nothing is typed here: the address is the proof. One hidden field, so that the form
                # has a body; no honeypot, which would tell a person "done" and delete nothing.
                self.assertEqual({name: n.attrs.get("type") for name, n in fields.items()}, {"leave": "hidden"})
                self.assertTrue(any(n.tag == "button" and n.attrs.get("type") == "submit" for n in form.walk()))
                self.assertIn('<meta name="robots" content="noindex">', html)
                self.assertNotIn('rel="canonical"', html)
                self.assertEqual(
                    re.findall(r'(?:href|src|action)="[^"]*[?&]k=', html), [], "no link out of the page carries a key"
                )
                # The other language's page would need the key, and no page has a script to carry it.
                self.assertEqual([n for n in tree.all("a") if n.attrs.get("hreflang")], [])
                shown = [n for n in tree.all() if "notice" in n.classes()]
                self.assertEqual(
                    [n.classes() >= {"notice-on"} for n in shown], [True], "its message does not wait for a fragment"
                )
                self.assertIn("mailto:security@nulavio.net", html, "what to do when the link is lost")
        self.assertRegex((ROOT / "site" / "waitlist.css").read_text(encoding="utf-8"), r"\.notice-on \{ display: block; \}")

    def test_only_the_api_and_the_link_pages_reach_the_worker(self):
        routes = json.loads((self.out / "_routes.json").read_text(encoding="utf-8"))
        self.assertEqual(routes, {"version": 1, "include": ["/api/*", "/lista/link/", "/en/waitlist/link/"], "exclude": []})
        self.assertIn("_worker.js", self.files)
        for page in PAGES:
            loads = re.findall(r'(?:src|href)="[^"]*_worker[^"]*"', self.read(page))
            self.assertEqual(loads, [], f"{page}: no page loads the worker, it is server code")

    def test_engineering_pages_count_the_site_run_as_its_evidence_does(self):
        # Claim 2.7 retells the latest real-site run: the pages reached, the pages flagged and the unflagged
        # pages checked must be the evidence's counts, recomputed from its per-site rows (#202).
        run = json.loads(SITE_RUN.read_text(encoding="utf-8"))
        sites = run["sites"].values()
        flagged = sum(1 for site in sites if site["flags"])
        checked = sum(1 for site in sites if not site["flags"] and site["triage"] != "No difference that matters.")
        reached = sum(site["reached_with_protections"] for site in sites)
        summary = run["summary"]
        self.assertEqual(
            (flagged, checked, reached),
            (summary["flagged"], summary["checked_unflagged"], summary["reached_with_protections"]),
        )
        words = {
            "pt": "zero um dois três quatro cinco seis sete oito nove dez onze doze treze catorze quinze",
            "en": "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen",
        }
        words = {lang: names.split(" ") for lang, names in words.items()}
        for page, lang, flagged_text, checked_text in (
            ("engenharia/index.html", "pt", "{} páginas foram sinalizadas", "outras {} foram conferidas"),
            ("en/engineering/index.html", "en", "{} pages were flagged", "{} more were checked"),
        ):
            with self.subTest(page=page):
                claim = next(n for n in self.tree(page).all() if n.attrs.get("id") == "s2-7")
                text = " ".join(claim.text().split())
                self.assertIn(flagged_text.format(words[lang][flagged]).lower(), text.lower())
                self.assertIn(checked_text.format(words[lang][checked]), text)
                self.assertIn(f" {reached} ", text)
                self.assertIn(SITE_RUN.name, text)

    def test_no_control_fades_for_whoever_asked_for_less_motion(self):
        """Main's landing.css, which styled the waitlist pages too, switched the buttons' and the fields' transitions
        off under reduced motion; waitlist.css, cut from it, had left the colour fades on (OpenCodeReview round 6
        on #890). Every transition is now opted into, as every animation is."""
        for sheet in build_site.STYLESHEETS:
            css = (ROOT / "site" / sheet).read_text(encoding="utf-8")
            for media, selector, declarations in css_rules(css):
                if any(name.startswith("transition") for name in declarations):
                    with self.subTest(sheet=sheet, selector=selector):
                        self.assertIn("(prefers-reduced-motion: no-preference)", media)
        waitlist = css_rules((ROOT / "site" / "waitlist.css").read_text(encoding="utf-8"))
        faded = {s for media, s, d in waitlist if "transition" in d and "no-preference" in media}
        self.assertEqual(faded, {".btn", ".field"}, "and whoever did not ask for less keeps main's two fades")

    def test_full_comparison_keeps_its_row_labels_wherever_it_scrolls(self):
        """On main's landing the comparison's first column was pinned at every width. Moved to the engineering pages,
        it was pinned only under 48rem, while its five 9.5rem columns and 9rem label overflow the column under
        59.5rem (OpenCodeReview round 6 on #890): from 768 to 951 px the criteria scrolled away from their values.
        Very narrow table regions are the intentional exception: pinned labels can obscure all values (#1091)."""
        rules = css_rules((ROOT / "site" / "site.css").read_text(encoding="utf-8"))
        pinned = [d for media, selector, d in rules if media == "" and selector == ".cmp tbody th, .cmp thead th:first-child"]
        self.assertEqual(len(pinned), 1, "pinned outside any media query")
        self.assertEqual((pinned[0].get("position"), pinned[0].get("left")), ("sticky", "0"))
        self.assertIn(
            ("@container (width < 17rem)", ".table-scroll :is(tbody th, thead th:first-child)", {"position": "static"}), rules
        )
        hint = [media for media, selector, d in rules if selector == "#comparison .scroll-hint" and d.get("display") == "block"]
        self.assertEqual(hint, ["@media (max-width: 59.4375rem)"], "the hint shows over the widths where it overflows")
        for page in ("engenharia/index.html", "en/engineering/index.html"):
            section = next(n for n in self.tree(page).all("section") if n.attrs.get("id") == "comparison")
            classes = [sorted(n.classes()) for n in section.walk() if n.tag in ("table", "p")]
            with self.subTest(page=page):
                self.assertIn(["cmp"], classes)
                self.assertIn(["scroll-hint"], classes)

    def test_full_comparison_releases_its_screen_widths_in_print(self):
        rules = css_rules(self.read("assets/site.css"))
        printed = {selector: declarations for media, selector, declarations in rules if media == "@media print"}
        self.assertEqual(printed.get(".cmp", {}).get("min-width"), "0")
        self.assertEqual(printed.get(".cmp", {}).get("table-layout"), "fixed")
        cells = printed.get(".cmp td, .cmp th[scope]", {})
        self.assertEqual(cells.get("min-width"), "0")
        self.assertEqual(cells.get("width"), "auto")
        headings = printed.get(".cmp tbody th, .cmp thead th:first-child", {})
        self.assertEqual(headings.get("position"), "static")

    def test_comparison_names_the_browsers_and_its_date(self):
        for page in LANDING:
            tables = self.tree(page).all("table")
            with self.subTest(page=page):
                self.assertEqual(len(tables), 1)
                columns = [n.text().strip() for n in tables[0].walk() if n.tag == "th" and n.attrs.get("scope") == "col"]
                self.assertEqual(columns[1:], ["Nulavio", "Brave", "LibreWolf", "Mullvad Browser", "Tor Browser"])
                body = next(n for n in tables[0].walk() if n.tag == "tbody")
                for row in (n for n in body.walk() if n.tag == "tr"):
                    cells = [c for c in row.children if isinstance(c, Node) and c.tag == "td"]
                    self.assertEqual(len(cells), 5, row.text())
                    self.assertTrue(all(c.text().strip() for c in cells), "every cell says something in words, not only an icon")
                self.assertRegex(self.read(page), r"(novembro de|November) 20\d\d", "the comparison says when it was made")


class LinkPreviewTest(unittest.TestCase):
    """link_preview (#199) reads the head as HTML, as a browser and a network do."""

    HEAD = (
        '<!doctype html>\n<html lang="en">\n<head>\n<title>Tom &amp; "Jerry"</title>\n{extra}'
        '<link rel="canonical" href="https://nulavio.net/en/x/">\n'
        '<link rel="alternate" hreflang="en" href="https://nulavio.net/en/x/">\n{alternate}'
        "</head>\n<body>\n</body>\n</html>\n"
    )

    def page(self, extra: str = "", alternate: str = "", description: str = '<meta name="description" content="A page.">\n'):
        return self.HEAD.format(extra=description + extra, alternate=alternate)

    def card(self, text: str) -> dict[str, str]:
        return build_site.Discovery(build_site.link_preview(text, "x")).card

    def test_attributes_in_any_order_and_comments_are_html(self):
        reversed_ = self.page(description='<meta content="A page." name="description">\n')
        self.assertEqual(self.card(reversed_)["og:description"], "A page.")
        commented = self.page('<!-- <meta property="og:title" content="old"> -->\n')
        self.assertEqual(self.card(commented)["og:title"], 'Tom & "Jerry"')

    def test_a_link_to_itself_is_no_translation(self):
        self.assertNotIn("og:locale:alternate", self.card(self.page()))
        other = '<link rel="alternate" hreflang="pt-BR" href="https://nulavio.net/x/">\n'
        self.assertEqual(self.card(self.page(alternate=other))["og:locale:alternate"], "pt_BR")

    def test_a_page_that_writes_its_own_preview_writes_all_of_it(self):
        with self.assertRaisesRegex(build_site.BuildError, "lacks og:type"):
            build_site.link_preview(self.page('<meta name="twitter:title" content="Mine">\n'), "x")
        whole = "".join(f'<meta property="{key}" content="1">\n' for key in build_site.CARD if key.startswith("og:"))
        whole += "".join(f'<meta name="{key}" content="1">\n' for key in build_site.CARD if key.startswith("twitter:"))
        text = self.page(whole)
        self.assertEqual(build_site.link_preview(text, "x"), text)
        blank = whole.replace('<meta property="og:image" content="1">', '<meta property="og:image" content=" ">')
        with self.assertRaisesRegex(build_site.BuildError, "lacks og:image$"):
            build_site.link_preview(self.page(blank), "x")

    def test_a_blank_description_is_no_description(self):
        with self.assertRaisesRegex(build_site.BuildError, "a description"):
            build_site.link_preview(self.page(description='<meta name="description" content="  ">\n'), "x")

    def test_rel_is_a_list_of_tokens_in_any_case(self):
        # #900: HTML reads rel as whitespace-separated tokens without case.
        for canonical in ("Canonical", "canonical nofollow", "\tCANONICAL\n"):
            with self.subTest(rel=canonical):
                text = self.page().replace('rel="canonical"', f'rel="{canonical}"')
                self.assertEqual(self.card(text)["og:url"], "https://nulavio.net/en/x/")
        other = '<link rel="Alternate  nofollow" hreflang="pt-BR" href="https://nulavio.net/x/">\n'
        self.assertEqual(self.card(self.page(alternate=other))["og:locale:alternate"], "pt_BR")
        self.assertEqual(build_site.Discovery(self.page(alternate=other)).alternates[-1]["rel"], "alternate")
        # An alternate style sheet is no translation.
        sheet = '<link rel="alternate stylesheet" hreflang="pt-BR" href="https://nulavio.net/x.css">\n'
        self.assertNotIn("og:locale:alternate", self.card(self.page(alternate=sheet)))

    def test_the_head_ends_at_its_own_end_tag(self):
        # #900: not at a </head> inside a comment, and also at an upper-case one.
        commented = self.page("<!-- moved up from </head> -->\n")
        made = build_site.link_preview(commented, "x")
        self.assertIn("<!-- moved up from </head> -->\n", made)
        self.assertEqual(build_site.Discovery(made).card["og:title"], 'Tom & "Jerry"')
        self.assertLess(made.index("<!-- moved up"), made.index('<meta property="og:type"'))
        upper = self.page().replace("</head>", "</HEAD>")
        made = build_site.link_preview(upper, "x")
        self.assertRegex(made, r'<meta name="twitter:image:alt" content="[^"]*">\n</HEAD>\n<body>')
        self.assertEqual(build_site.Discovery(made).card["og:url"], "https://nulavio.net/en/x/")
        # what the body says is not the head's
        body = self.page().replace("<body>\n", '<body>\n<link rel="canonical" href="https://nulavio.net/other/">\n')
        self.assertEqual(build_site.Discovery(body).canonicals, ["https://nulavio.net/en/x/"])
        with self.assertRaisesRegex(build_site.BuildError, "has none"):
            build_site.link_preview(self.page().replace("</head>\n", ""), "x")

    def test_a_title_is_text(self):
        # #900: a literal < in a title is part of it, with the parser this Python has and with one that
        # reads a title as markup: one without the escapable raw text of Python 3.14 (backported to some
        # 3.12 releases only, not 3.12.11), which has no RCDATA_CONTENT_ELEMENTS or no title in it.
        text = self.page().replace('Tom &amp; "Jerry"', "When <code> is &lt;useful&gt; &amp; </Title >")
        for parser in ("this one", "older"):
            older = mock.patch.object(build_site.Discovery, "RCDATA_CONTENT_ELEMENTS", (), create=True)
            with self.subTest(parser=parser), older if parser == "older" else contextlib.nullcontext():
                discovery = build_site.Discovery(text)
                self.assertEqual(discovery.title, "When <code> is <useful> & ")
                self.assertEqual(discovery.canonicals, ["https://nulavio.net/en/x/"])
                self.assertEqual(self.card(text)["og:title"], "When <code> is <useful> &")

    def test_a_page_behind_noindex_has_no_preview(self):
        for robots in ("noindex", "NONE", "NoIndex, follow"):
            noindex = f'<meta name="robots" content="{robots}">\n'
            with self.subTest(robots=robots):
                self.assertEqual(self.card(self.page(noindex)), {})
                with self.assertRaisesRegex(build_site.BuildError, "behind noindex"):
                    build_site.link_preview(self.page(noindex + '<meta property="og:title" content="Mine">\n'), "x")


class HomeInManifestTest(unittest.TestCase):
    def test_the_home_directory_is_looked_for_unless_it_is_the_root(self):
        """#908: with HOME=/ the home directory is part of every path, and looking for it failed every manifest."""
        text = json.dumps({"script": "scripts/site/capture_site.py", "where": "/nv-home-q7/frames"})
        with mock.patch.object(Path, "home", lambda: Path("/")):
            self.assertEqual(home_in(text), [])
        with mock.patch.object(Path, "home", lambda: Path("/nv-home-q7")):
            self.assertEqual(home_in(text), ["/nv-home-q7"])
        with mock.patch.object(Path, "home", lambda: Path("/nv-elsewhere-q7")):
            self.assertEqual(home_in(text), [])


@requires_pillow
class LandingCutsTest(unittest.TestCase):
    """A cut for the landing is one rectangle of a composed picture, pixel for pixel (#1104: Pillow is required in CI)."""

    def test_each_cut_is_its_rectangle_of_the_whole_picture(self):
        from PIL import Image

        manifest = json.loads((SHOTS / "manifest.json").read_text(encoding="utf-8"))
        entries = {f["file"]: f for f in manifest["files"]}
        cuts = [f for f in manifest["files"] if "cut_of" in f]
        self.assertTrue(cuts)
        for entry in cuts:
            parent = entries[entry["cut_of"]]
            with self.subTest(cut=entry["file"]):
                scale, box, origin = entry["scale"], entry["crop_css"], parent["crop_css"] or {"x": 0, "y": 0}
                left, top = round((box["x"] - origin["x"]) * scale), round((box["y"] - origin["y"]) * scale)
                whole = Image.open(SHOTS / parent["file"]).convert("RGB")
                made = Image.open(SHOTS / entry["file"]).convert("RGB")
                self.assertEqual((made.width, made.height), (entry["width"], entry["height"]))
                self.assertEqual(made.tobytes(), whole.crop((left, top, left + made.width, top + made.height)).tobytes())


@requires_node
class WaitlistWorkerTest(unittest.TestCase):
    """site/_worker.js: what it answers (tests/lib/waitlist_worker_driver.mjs) and what its SQL does in SQLite."""

    LINK_RE = r"^/(lista|en/waitlist)/link/\?k=([A-Za-z0-9_-]{43})$"

    @classmethod
    def setUpClass(cls):
        driver = ROOT / "tests" / "lib" / "waitlist_worker_driver.mjs"
        done = subprocess.run(["node", str(driver), str(WORKER)], capture_output=True, text=True, timeout=60, check=True)
        cls.cases = json.loads(done.stdout)

    def database(self, *names: str, before: tuple[str, ...] = ()) -> sqlite3.Connection:
        """SQLite (what D1 runs) after `before` and then the statements of these cases, in order."""
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        for sql in before:
            db.execute(sql)
        for name in names:
            self.replay(db, name)
        return db

    def replay(self, db: sqlite3.Connection, name: str) -> None:
        for statement in self.cases[name]["statements"]:
            db.execute(statement["sql"], statement["args"])

    @staticmethod
    def entries(db: sqlite3.Connection) -> list[tuple]:
        return db.execute("SELECT email, lang, platform, joined FROM waitlist ORDER BY joined, email").fetchall()

    @staticmethod
    def links(db: sqlite3.Connection) -> dict[str, str]:
        return dict(db.execute("SELECT email, link FROM waitlist_links").fetchall())

    def key(self, name: str) -> str:
        """The key in the link a sign-up was answered with."""
        return re.match(self.LINK_RE, self.cases[name]["location"]).group(2)

    @staticmethod
    def kept(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()

    def test_join_keeps_the_address_the_language_the_platform_and_the_time(self):
        join = self.cases["join"]
        self.assertEqual(join["status"], 303)
        self.assertRegex(join["location"], r"^/lista/link/\?k=[A-Za-z0-9_-]{43}$")
        db = self.database("join")
        ((email, lang, platform, joined),) = self.entries(db)
        self.assertEqual((email, lang, platform), ("Ana@Example.org", "pt-BR", "fedora"))
        self.assertRegex(joined, r"^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        (insert,) = [s for s in join["statements"] if s["sql"].startswith("INSERT INTO waitlist ")]
        self.assertEqual(len(insert["args"]), 4, "nothing else is stored: no IP, no user agent")
        # Of the link, only the SHA-256 of its key; the key itself is in the answer and nowhere else.
        self.assertEqual(self.links(db), {"Ana@Example.org": self.kept(self.key("join"))})
        self.assertNotIn(self.key("join"), json.dumps(join["statements"]))

    def test_joining_twice_changes_nothing_and_gives_a_link_that_opens_nothing(self):
        first, again = self.database("join"), self.database("join", "join_again_other_case")
        self.assertEqual(self.entries(again), self.entries(first), "not the date, the language or the platform")
        self.assertEqual(self.links(again), self.links(first), "the first link stays the one that works")
        # The answer has the same shape, with a key of its own: the form does not tell who is on the list.
        self.assertRegex(self.cases["join_again_other_case"]["location"], r"^/en/waitlist/link/\?k=[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(self.key("join_again_other_case"), self.key("join"))
        self.assertEqual(
            [s["sql"] for s in self.cases["join_again_other_case"]["statements"]],
            [s["sql"] for s in self.cases["join"]["statements"]],
        )
        after = self.database("join", "join_again_other_case", "leave_with_the_second_link")
        self.assertEqual((self.entries(after), self.links(after)), (self.entries(first), self.links(first)))

    def test_a_request_is_one_transaction_that_always_writes(self):
        # One batch: the fingerprint is recorded only for an address that is not on the list, which
        # holds for two sign-ups at once because the check and the sign-up cannot be told apart.
        for name in ("join", "join_again_other_case", "leave", "leave_unknown_link"):
            case = self.cases[name]
            kinds = [s["sql"].split("(")[0].strip() for s in case["statements"]]
            with self.subTest(case=name):
                self.assertEqual(case["batches"], 1)
                self.assertTrue(all(kind.startswith("CREATE TABLE IF NOT EXISTS") for kind in kinds[:3]), kinds)
                # The last statement rewrites one row with a new random number whatever was found, so
                # that a request that changes nothing does not answer sooner than one that does.
                pulse = case["statements"][-1]
                self.assertEqual(pulse["sql"], "INSERT OR REPLACE INTO waitlist_pulse (id, n) VALUES (1, ?1)")
                self.assertRegex(pulse["args"][0], r"^[A-Za-z0-9_-]{43}$")
        order = [s["sql"] for s in self.cases["join"]["statements"]]
        link, join = (
            next(i for i, sql in enumerate(order) if sql.startswith(start))
            for start in ("INSERT OR REPLACE INTO waitlist_links", "INSERT INTO waitlist ")
        )
        self.assertLess(link, join, "the fingerprint is decided before the sign-up exists")
        pulses = {self.cases[name]["statements"][-1]["args"][0] for name in ("join", "join_again_other_case", "leave")}
        self.assertEqual(len(pulses), 3, "a new number each time: rewriting the same bytes is no write")
        db = self.database("join", "join_again_other_case", "leave")
        self.assertEqual(db.execute("SELECT count(*) FROM waitlist_pulse").fetchone(), (1,), "one row, about nobody")

    def test_leaving_takes_the_link_and_answers_the_same_for_any_key(self):
        # LESIS 3c38916e: POST action=leave with an address deleted its entry, with no proof asked.
        by_address = self.cases["leave_by_address"]
        self.assertEqual(
            (by_address["status"], by_address["location"], by_address["statements"]), (303, "/en/waitlist/#leave", [])
        )
        db = self.database("join", "join_unknown_platform", "leave_unknown_link")
        self.assertEqual(len(self.entries(db)), 2)
        self.replay(db, "leave")
        self.assertEqual([email for email, *_ in self.entries(db)], ["bruno@example.org"])
        self.assertEqual(list(self.links(db)), ["bruno@example.org"], "the fingerprint goes with the entry")
        self.assertEqual(self.cases["leave"]["location"], "/lista/#left")
        self.assertEqual(self.cases["leave_unknown_link"]["location"], "/en/waitlist/#left")
        self.assertEqual(self.cases["leave_with_the_second_link"]["location"], "/en/waitlist/#left")
        for name in ("leave", "leave_unknown_link"):
            statements = [s for s in self.cases[name]["statements"] if s["sql"].startswith("DELETE")]
            args = [arg for statement in statements for arg in statement["args"]]
            self.assertEqual(len(statements), 2)
            self.assertTrue(args and all(re.fullmatch(r"[0-9a-f]{64}", arg) for arg in args), "the database sees the hash only")
            self.assertNotIn(self.cases[name]["location"], json.dumps(self.cases[name]["statements"]))

    def test_an_entry_from_before_links_gets_none_from_a_second_sign_up(self):
        # Otherwise anyone who knows an address on the old list would sign it up again and leave with the new link.
        join = next(
            s["sql"] for s in self.cases["join"]["statements"] if s["sql"].startswith("CREATE TABLE IF NOT EXISTS waitlist (")
        )
        old = "INSERT INTO waitlist VALUES ('ana@example.org', 'pt-BR', '', '2026-11-09T12:00:00Z')"
        db = self.database("join_again_other_case", "leave_with_the_second_link", before=(join, old))
        self.assertEqual(self.entries(db), [("ana@example.org", "pt-BR", "", "2026-11-09T12:00:00Z")])
        self.assertEqual(self.links(db), {})

    def test_an_entry_removed_by_hand_can_sign_up_again(self):
        db = self.database("join")
        db.execute("DELETE FROM waitlist")  # the maintainer, for someone who lost the link; the fingerprint was left behind
        self.replay(db, "join_again_other_case")
        self.assertEqual(self.links(db), {"ana@example.org": self.kept(self.key("join_again_other_case"))})
        self.replay(db, "leave_with_the_second_link")
        self.assertEqual((self.entries(db), self.links(db)), ([], {}))

    def test_the_link_page_is_the_static_page_whatever_the_key(self):
        for name, body in (("link_page", "the link page, pt-BR"), ("link_page_en", "the link page, en")):
            case = self.cases[name]
            with self.subTest(case=name):
                self.assertEqual((case["status"], case["body"], case["statements"]), (200, body, []), "the list is not looked at")
                self.assertRegex(
                    case["files"][0], r"^GET https://nulavio\.net/(lista|en/waitlist)/link/$", "asked for without the key"
                )
        self.assertEqual((self.cases["link_page_head"]["status"], self.cases["link_page_head"]["body"]), (200, ""))
        for name, location in (("link_page_short_key", "/lista/#nolink"), ("link_page_no_key", "/en/waitlist/#nolink")):
            self.assertEqual((self.cases[name]["status"], self.cases[name]["location"]), (303, location))
        for name in ("link_page_no_files", "link_page_files_fail", "link_page_files_miss"):
            self.assertEqual(
                (self.cases[name]["status"], self.cases[name]["body"][:31]), (503, "This page could not be loaded. "), name
            )
        # The same path without its last slash also reaches the worker: it sends the browser to the
        # page's own address, and the static files never see a key.
        bare = self.cases["link_no_slash"]
        self.assertEqual((bare["status"], bare["location"], bare["files"]), (308, self.cases["join"]["location"], []))
        bare = self.cases["link_no_slash_no_key"]
        self.assertEqual((bare["status"], bare["location"], bare["files"]), (308, "/en/waitlist/link/", []))
        # A page of the site: the headers of site/_headers, and never stored or indexed (its address is a key).
        headers = self.cases["link_page"]["headers"]
        for name, value in verify_live.expected_headers(ROOT / "site").items():
            self.assertEqual(headers.get(name), value, name)
        self.assertEqual((headers["cache-control"], headers["x-robots-tag"]), ("no-store", "noindex"))
        self.assertTrue(headers["content-type"].startswith("text/html"))

    def test_values_are_bound_and_unknown_ones_fall_back(self):
        db = self.database("join", "join_unknown_platform", "unknown_lang")
        kept = {(email, lang, platform) for email, lang, platform, _ in self.entries(db)}
        self.assertEqual(
            kept, {("Ana@Example.org", "pt-BR", "fedora"), ("bruno@example.org", "en", ""), ("carla@example.org", "pt-BR", "")}
        )
        self.assertRegex(
            self.cases["unknown_lang"]["location"], r"^/lista/link/\?k=", "the redirect never follows the form's own text"
        )
        for case in self.cases.values():
            for statement in case["statements"]:
                self.assertNotIn("example.org", statement["sql"], "addresses travel as bound parameters")

    def test_what_is_refused_stores_nothing(self):
        expected = {
            "invalid_email": (303, "/en/waitlist/#invalid"),
            "no_dot_in_domain": (303, "/lista/#invalid"),
            "too_long_email": (303, "/lista/#invalid"),
            "cross_site": (403, None),
            "wrong_content_type": (415, None),
            "too_large": (413, None),
            "get": (405, None),
            "no_database": (303, "/en/waitlist/#unavailable"),
            "database_down": (303, "/lista/#unavailable"),
            "leave_short_key": (303, "/lista/#nolink"),
            "leave_cross_site": (403, None),
            "leave_wrong_content_type": (415, None),
            "leave_too_large": (413, None),
            "leave_put": (405, None),
            "leave_no_database": (303, "/en/waitlist/#unavailable"),
            "leave_database_down": (303, "/en/waitlist/#unavailable"),
        }
        for name, (status, location) in expected.items():
            case = self.cases[name]
            with self.subTest(case=name):
                self.assertEqual((case["status"], case["location"]), (status, location))
                self.assertEqual(case["statements"], [])
        # A bot that fills the honeypot is told it worked, with a link like any other; nothing is kept.
        self.assertRegex(self.cases["honeypot"]["location"], r"^/en/waitlist/link/\?k=[A-Za-z0-9_-]{43}$")
        self.assertEqual(self.cases["honeypot"]["statements"], [])
        self.assertEqual(self.cases["get"]["headers"].get("allow"), "POST")
        self.assertEqual(self.cases["leave_put"]["headers"].get("allow"), "GET, HEAD, POST")
        self.assertRegex(self.cases["no_fetch_metadata"]["location"], self.LINK_RE, "an older browser still gets in")

    def test_addresses_keep_to_a_plain_character_set(self):
        """Letters, digits and . _ % + - before the @; letters, digits and hyphens in each label after it.

        An address is later handled outside the worker (read, removed by hand, mailed to), so the
        worker keeps out every character that means something to a shell or to SQL, not only those
        its own bound parameters would have survived."""
        refused = {name: case for name, case in self.cases.items() if name.startswith("refused_")}
        self.assertGreater(len(refused), 50)
        for name, case in refused.items():
            with self.subTest(case=name):
                self.assertEqual((case["status"], case["location"], case["statements"]), (303, "/en/waitlist/#invalid", []))
        plain = self.cases["plain_characters"]
        self.assertRegex(plain["location"], self.LINK_RE)
        db = self.database("plain_characters")
        self.assertEqual([email for email, *_ in self.entries(db)], ["ana.maria+lista_1%x-y@sub-domain.example.com.br"])

    def test_answers_carry_their_own_headers(self):
        for name in ("join", "leave", "invalid_email", "cross_site", "get", "link_page_short_key"):
            headers = self.cases[name]["headers"]
            with self.subTest(case=name):
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertEqual(headers["referrer-policy"], "no-referrer")
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                self.assertIn("default-src 'none'", headers["content-security-policy"])

    def test_other_paths_fall_through_to_the_static_files(self):
        self.assertEqual((self.cases["other_api_path"]["status"], self.cases["other_api_path"]["body"]), (404, "the 404 page"))


class WaitlistRemovalTest(unittest.TestCase):
    """scripts/site/waitlist_remove.py, how the maintainer removes an entry by hand (CONTRIBUTING, "Website")."""

    # Addresses that may be on the list: today's plain ones, and ones from before the worker narrowed what it
    # takes (any character but whitespace and @), with every printable ASCII character that is not a letter or
    # a digit, and control characters: ESC, DEL, NUL, U+001F and U+0085 (whitespace to Python, not to the worker).
    OTHERS = ("ana@example.org", "Bruno@Example.org", "carla.souza+lista@exemplo.com.br")
    CONTROL = (
        "a\x1b[2Jb@example.org",
        "a\x7fb@example.org",
        "a\x00b@example.org",
        "a\x7f\x00\x1bc@example.org",
        "\x1fa@example.org\x1f",
        "\x85a@example.org",
        "a@exa\x9bmple.org",
    )
    ODD = (
        *(f"a{c}b@example.org" for c in "!\"#$%&'()*+,-./:;<=>?[\\]^_`{|}~"),
        "o'brien@example.org",
        "'@example.org",
        "é@exemplo.br",
        *CONTROL,
        "a\x00bb@example.org",  # differs from a\x00b@… only after the NUL
    )

    SQL = (
        r"^DELETE FROM waitlist WHERE email = CAST\(X'([0-9a-f]+)' AS TEXT\)( AND hex\(email\) = '[0-9A-F]+'|); "
        r"DELETE FROM waitlist_links WHERE email = CAST\(X'\1' AS TEXT\)\2$"
    )

    @classmethod
    def setUpClass(cls):
        cls.schema = re.findall(r'"(CREATE TABLE IF NOT EXISTS waitlist(?:_links)? \(.*?\))"', WORKER.read_text(encoding="utf-8"))
        assert len(cls.schema) == 2, cls.schema

    def listed(self, addresses: list[str]) -> sqlite3.Connection:
        """SQLite with the worker's tables and these addresses, each with a link."""
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        for sql in self.schema:
            db.execute(sql)
        for n, email in enumerate(addresses):
            db.execute("INSERT INTO waitlist VALUES (?, 'en', '', ?)", (email, f"2026-11-{n % 28 + 1:02d}T00:00:00Z"))
            db.execute("INSERT INTO waitlist_links VALUES (?, ?)", (email, f"{n:064x}"))
        return db

    def removing(self, address: str, *, answers=("y",), args=()):
        """What main() printed and sent to the runner, with this address typed at the prompt."""
        typed = iter([address, *answers])
        sent = []

        def read(prompt):
            return next(typed)

        def run(argv):
            sent.append(argv)
            return 0

        out = io.StringIO()
        status = waitlist_remove.main(list(args), read=read, run=run, out=out)
        return status, sent, out.getvalue()

    def test_exactly_the_entry_and_its_link_go_whatever_the_address_holds(self):
        for address in [*self.ODD, *self.OTHERS]:
            with self.subTest(address=address):
                db = self.listed([*self.ODD, *self.OTHERS])
                status, sent, _ = self.removing(address.upper() if address == "ana@example.org" else address)
                self.assertEqual(status, 0)
                (argv,) = sent
                self.assertIsInstance(argv, list, "an argument list, never a shell")
                self.assertEqual(argv[:6], ["wrangler", "d1", "execute", "nulavio-waitlist", "--remote", "--command"])
                self.assertEqual(len(argv), 7, "the SQL is one argument")
                self.assertRegex(argv[6], self.SQL, "the SQL holds none of the address's characters")
                db.executescript(argv[6])
                left = {email for (email,) in db.execute("SELECT email FROM waitlist")}
                linked = {email for (email,) in db.execute("SELECT email FROM waitlist_links")}
                self.assertEqual(left, {*self.ODD, *self.OTHERS} - {address})
                self.assertEqual(linked, left)

    def test_an_address_not_on_the_list_removes_nothing(self):
        db = self.listed(self.OTHERS)
        _, (argv,), _ = self.removing("d'ora@example.org")
        db.executescript(argv[6])
        self.assertEqual(len(db.execute("SELECT * FROM waitlist").fetchall()), len(self.OTHERS))

    def test_the_address_never_comes_from_the_command_line(self):
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            waitlist_remove.main(["ana@example.org"], read=lambda prompt: "", run=lambda argv: 0, out=io.StringIO())
        self.assertEqual(raised.exception.code, 2)

    def test_it_asks_first_and_can_only_show(self):
        status, sent, out = self.removing("ana@example.org", answers=("n",))
        self.assertEqual((status, sent), (2, []))
        self.assertIn("Nothing removed.", out)
        status, sent, out = self.removing("ana@example.org", answers=(), args=("--dry-run",))
        self.assertEqual((status, sent), (0, []))
        self.assertIn("Address: 'ana@example.org'", out)
        status, sent, _ = self.removing("ana@example.org", answers=(), args=("--yes", "--database", "other"))
        self.assertEqual((status, sent[0][3]), (0, "other"))

    def test_only_what_the_worker_never_stored_is_refused(self):
        """Whitespace inside, no @, too long: the older pattern refused these too. Control characters are shown, not refused."""
        spaces = ["a b@example.org", "a\tb@example.org", "a\u00a0b@example.org", "a\u2028b@example.org"]
        for address in ["", *spaces, "no-at", "a" * 250 + "@x.org"]:
            with self.subTest(address=address):
                status, sent, out = self.removing(address)
                self.assertEqual((status, sent), (2, []))
                self.assertIn("Refused", out)
        status, sent, out = self.removing("a\x1b[2Jb@example.org", answers=(), args=("--dry-run",))
        self.assertEqual(status, 0)
        self.assertIn("Address: 'a\\x1b[2Jb@example.org'", out, "spelled out")
        self.assertNotIn("\x1b", out, "nothing reaches the terminal as is")

    def test_it_trims_what_the_worker_trims_and_nothing_more(self):
        trimmed = (
            ("\ufeffana@example.org\r", "ana@example.org"),
            (" \t\x1fa@example.org\x1f ", "\x1fa@example.org\x1f"),
            ("\x85a@example.org", "\x85a@example.org"),
        )
        for typed, meant in trimmed:
            with self.subTest(typed=typed):
                _, (argv,), _ = self.removing(typed)
                self.assertIn(meant.encode("utf-8").hex(), argv[6])
                self.assertEqual(argv[6].count("X'"), 2)

    def test_a_file_on_standard_input_reaches_the_sql_byte_for_byte(self):
        """The real input(): a file holding ESC, DEL and NUL, with a byte order mark, as CONTRIBUTING says to give it."""
        address = "a\x1b[2J\x7f\x00b@example.org"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "address.txt"
            path.write_bytes(b"\xef\xbb\xbf" + address.encode("utf-8") + b"\n")
            with path.open("rb") as stdin:
                done = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "scripts" / "site" / "waitlist_remove.py"), "--dry-run"],
                    stdin=stdin,
                    capture_output=True,
                    timeout=30,
                    env=child_env({"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}),
                )
        self.assertEqual(done.returncode, 0, done.stderr)
        out = done.stdout.decode("ascii")  # ascii(): nothing else reaches the terminal
        self.assertIn(f"CAST(X'{address.encode('utf-8').hex()}' AS TEXT)", out)
        self.assertIn(f"hex(email) = '{address.encode('utf-8').hex().upper()}'", out)

    def test_a_missing_wrangler_is_said_plainly(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(waitlist_remove.run_wrangler([str(ROOT / "no-such-wrangler")]), 2)
        self.assertIn("was not found", out.getvalue())

    def test_the_documented_read_shows_every_address_as_printable_ascii(self):
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        read = r'To read the list: `wrangler d1 execute nulavio-waitlist --remote --command "([^"]+)"`'
        (query,) = re.findall(read, contributing)
        self.assertNotIn("SELECT *", query)
        db = self.listed([*self.ODD, *self.OTHERS])
        rows = db.execute(query).fetchall()
        self.assertEqual(len(rows), len(self.ODD) + len(self.OTHERS))
        shown = {email for email, *_ in rows}
        for email, *rest in rows:
            with self.subTest(email=email):
                self.assertRegex("".join(map(str, [email, *rest])), r"^[ -~]*$")
        for address in [*self.ODD, *self.OTHERS]:
            plain = all(" " <= c <= "~" for c in address)
            self.assertIn(address if plain else "hex:" + address.encode("utf-8").hex().upper(), shown)

    def test_contributing_points_to_the_script_and_holds_no_sql_to_fill_in(self):
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("scripts/site/waitlist_remove.py", contributing)
        self.assertNotRegex(contributing, r"(?i)DELETE FROM waitlist", "the address is never pasted into SQL by hand")


# What scripts/site/build_site.py reads, traced while it builds (#661). The hook logs every file a
# process opens (Python's "open" audit event, imports included) and every process it starts. The
# build runs in a child of the test with the hook installed first; the python3 -c child the build
# starts for `prefs explain` gets the same hook put ahead of its own code. Names are logged joined to
# the cwd but not normalized: in link/../x the kernel resolves link before "..", so abspath, which
# drops "link/.." as text, would name another file (#803).
TRACE_HOOK = """import json as _json, os as _os, sys as _sys
def _nulavio_full(name):  # getcwd() only when needed: it fails once the cwd is removed
    name = _os.fsdecode(name)
    return name if _os.path.isabs(name) else _os.path.join(_os.getcwd(), name)
def _nulavio_trace(event, args, _log=open({log!r}, "a", encoding="utf-8", buffering=1)):
    try:
        if event == "open" and isinstance(args[0], (str, bytes)):
            _log.write("open\\t" + _json.dumps(_nulavio_full(args[0])) + "\\n")
        elif event == "subprocess.Popen":
            cwd = _nulavio_full(args[2]) if args[2] is not None else _os.getcwd()
            _log.write("run\\t" + _json.dumps([cwd, [_os.fsdecode(a) for a in args[1]]]) + "\\n")
        elif event in ("os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork"):
            _log.write("other\\t" + event + "\\n")
    except Exception:
        pass  # an exception in an audit hook would abort the call it audits
_sys.addaudithook(_nulavio_trace)
"""
TRACE_BUILD = """import pathlib, re, subprocess, sys
root, out, hook = sys.argv[1:4]
exec(hook)
_run = subprocess.run
def _traced(argv, *args, **kwargs):
    argv = [str(a) for a in argv]
    code = python_code_at(argv) if pathlib.Path(argv[0]).name.startswith("python") else None
    if code is not None:
        argv[code] = hook + argv[code]
    return _run(argv, *args, **kwargs)
subprocess.run = _traced
sys.path.insert(0, str(pathlib.Path(root) / "scripts" / "site"))
import build_site
build_site.build(pathlib.Path(out))
"""


def python_code_at(argv: list[str]):  # no "| None": its source also runs in the child, without the __future__ import
    """Where the code of python3 [flags] -c <code> is in argv, or None: only flags that take no value may
    come before -c (python3 tool.py -c x runs tool.py, and -c x is its argument)."""
    at = argv.index("-c") if "-c" in argv else 0
    return at + 1 if at and all(re.fullmatch(r"-[bBdEIOqsSuv]+", a) for a in argv[1:at]) else None


def links_met(name: str, hops: int = 40) -> set[str]:
    """Each symlink met while resolving name, by its own path: repointing one changes what is read."""
    parts = Path(name).parts
    for i in range(2, len(parts) + 1):
        prefix = os.path.join(*parts[:i])  # no link before it, so normpath reads its ".." right
        if os.path.islink(prefix) and hops:
            rest = os.path.join(os.path.dirname(prefix), os.readlink(prefix), *parts[i:])
            return {os.path.normpath(prefix), *links_met(rest, hops - 1)}
    return set()


def traced_build_inputs(test: unittest.TestCase) -> set[str]:
    """The files of this tree that a build of the site reads, relative to the root.

    What the trace cannot see: directory listings (the import system lists every directory on
    sys.path, so counting them would demand a glob over each), a file only checked for existence,
    what git and gpg read (git reads .git; gpg is handed its file, which counts), and branches of
    the build this tree does not take (a file read only once release.json names something else).
    """
    with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
        log, out = Path(tmp) / "trace.log", Path(tmp) / "site"
        hook = TRACE_HOOK.format(log=str(log))
        result = subprocess.run(
            [sys.executable, "-I", "-c", inspect.getsource(python_code_at) + TRACE_BUILD, str(ROOT), str(out), hook],
            capture_output=True, text=True, timeout=300, cwd=tmp,
        )  # fmt: skip
        test.assertEqual(result.returncode, 0, result.stderr[-2000:])
        lines = log.read_text(encoding="utf-8").splitlines()
    return trace_inputs(test, lines)


def trace_inputs(test: unittest.TestCase, lines: list[str], root: Path = ROOT) -> set[str]:
    """The files under root that a TRACE_HOOK log says were read, relative to root."""
    read, other = set(), []
    for line in lines:
        kind, _, value = line.partition("\t")
        if kind == "open":
            read.add(json.loads(value))
        elif kind == "run":
            cwd, argv = json.loads(value)
            name = Path(argv[0]).name
            if name.startswith("python"):
                # A traced python logs its own opens; its arguments are code and options, not files.
                code = python_code_at(argv)
                if code is None or "_nulavio_trace" not in argv[code]:
                    other.append(f"untraced python: {argv[:4]}")
            elif name in ("git", "gpg"):
                read.update(os.path.join(cwd, arg) for arg in argv[1:])  # not normalized, as the hook's names
            else:
                other.append(f"unknown program: {argv[0]}")
        else:
            other.append(value)
    test.assertEqual(other, [], "the build starts a process this trace does not follow: teach traced_build_inputs about it")
    inputs = set()
    # Each name by its target and each link on the way, not by the name itself: link/../x is not x.
    for path in {Path(p) for name in read for p in (os.path.realpath(name), *links_met(name))}:
        if path.parent.name == "__pycache__" and path.suffix == ".pyc":
            path = path.parent.parent / (path.name.split(".", 1)[0] + ".py")  # x.cpython-312.pyc is x.py
        if not path.is_relative_to(root) or not (path.is_file() or path.is_symlink()):  # a link to a directory too
            continue
        relative = path.relative_to(root).as_posix()
        if not relative.startswith(".git/"):
            inputs.add(relative)
    return inputs


def hooked_trace(test: unittest.TestCase, root: Path, code: str) -> set[str]:
    """What trace_inputs makes of a python3 child that runs code in root under TRACE_HOOK."""
    log = root / "trace.log"
    result = subprocess.run(
        [sys.executable, "-I", "-c", TRACE_HOOK.format(log=str(log)) + code],
        capture_output=True, text=True, timeout=60, cwd=root,
    )  # fmt: skip
    test.assertEqual(result.returncode, 0, result.stderr[-2000:])
    return trace_inputs(test, log.read_text(encoding="utf-8").splitlines(), root)


def unwatched(inputs: set[str], patterns: list[str]) -> list[str]:
    return sorted(path for path in inputs if not path_filter_matches(patterns, path))


class SiteWorkflowTest(unittest.TestCase):
    """.github/workflows/site.yml: only main deploys, in the site environment, and the workflow hands the token to one step.

    The workflow is read by indentation with comments dropped, so a guard counts only as a key of
    the block it belongs to: moved into a comment or into another job, it no longer does. This is a
    narrow reader for this one file, not a YAML parser, and it cannot tell what a step's script does
    with the token once it has it: that is read in review.
    """

    def setUp(self):
        self.text = (ROOT / ".github/workflows/site.yml").read_text(encoding="utf-8")
        lines = (re.sub(r"\s+#.*$", "", line) for line in self.text.splitlines())  # a comment after a value
        self.lines = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]

    @staticmethod
    def indent(line):
        return len(line) - len(line.lstrip())

    def block(self, lines, key):
        """The lines nested under `key` (a line of `lines` at their shallowest indentation)."""
        level = min(self.indent(line) for line in lines)
        start = next(i for i, line in enumerate(lines) if self.indent(line) == level and line.strip() == key) + 1
        rest = lines[start:]
        stop = next((i for i, line in enumerate(rest) if self.indent(line) <= level), len(rest))
        return rest[:stop]

    def keys(self, lines):
        level = min(self.indent(line) for line in lines)
        return [line.strip() for line in lines if self.indent(line) == level]

    def test_only_a_push_to_main_or_a_manual_run_starts_it(self):
        triggers = self.block(self.lines, "on:")
        self.assertEqual(self.keys(triggers), ["push:", "workflow_dispatch:"])
        self.assertEqual(self.keys(self.block(triggers, "push:"))[0], "branches: [main]")

    def push_paths(self):
        paths = self.block(self.block(self.block(self.lines, "on:"), "push:"), "paths:")
        for line in paths:  # one-line items only: YAML folds a continued line into the entry above
            if self.indent(line) != self.indent(paths[0]) or not line.lstrip().startswith("- "):
                raise ValueError(f"{line.strip()!r}: push_paths reads one-line list items only")
        patterns = []
        for entry in (line.strip().removeprefix("- ").strip() for line in paths):
            quote = entry[0] if len(entry) > 1 and entry[0] == entry[-1] and entry[0] in "'\"" else ""
            if quote == '"' and "\\" in entry:  # YAML decodes it (#803): "\x21a" is !a, an exclusion
                raise ValueError(f"{entry!r}: push_paths does not decode YAML's escapes; write the pattern without them")
            # In single quotes YAML's one escape is '' for '.
            patterns.append(entry[1:-1].replace("''", "'") if quote == "'" else entry[1:-1] if quote else entry)
        return patterns

    def test_a_push_that_changes_anything_the_build_reads_runs_it(self):
        # #661: the build counted the defaults in browser/config/prefs/baseline.js and ran the
        # launcher, which reads it, but a push that changed only that file deployed nothing.
        inputs = traced_build_inputs(self)
        for known in ("browser/config/prefs/baseline.js", "launcher/nulavio_launcher/cli.py", "scripts/release/whats_new.py"):
            self.assertIn(known, inputs, "the trace no longer sees what the build reads")
        self.assertEqual(unwatched(inputs, self.push_paths()), [], "add these to the push paths of site.yml")

    def test_the_trace_counts_a_symlink_the_build_reads_and_its_target(self):
        # A push that only points the link elsewhere changes the site too.
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "site").mkdir()
            (root / "site/logo.svg").write_text("<svg/>", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs/logo.svg").symlink_to("../site/logo.svg")
            inputs = hooked_trace(self, root, "open('docs/logo.svg').close()")
        self.assertEqual(inputs, {"docs/logo.svg", "site/logo.svg"})

    def test_the_trace_counts_a_symlink_met_on_the_way_to_the_target(self):
        # site/assets/icon.svg goes through docs/current: repointing docs/current changes the icon.
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "site/real").mkdir(parents=True)
            (root / "site/real/icon.svg").write_text("<svg/>", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs/current").symlink_to("../site/real")
            (root / "site/assets").mkdir()
            (root / "site/assets/icon.svg").symlink_to("../../docs/current/icon.svg")
            inputs = hooked_trace(self, root, "open('site/assets/icon.svg').close()")
        self.assertEqual(inputs, {"site/assets/icon.svg", "docs/current", "site/real/icon.svg"})

    def test_the_trace_follows_a_symlink_before_the_dotdot_after_it(self):
        # #803: site/current/../logo.svg is docs/releases/logo.svg, not site/logo.svg: the kernel
        # resolves site/current before it reads "..", so the name cannot be normalized as text.
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "docs/releases/v1").mkdir(parents=True)
            (root / "docs/releases/logo.svg").write_text("<svg/>", encoding="utf-8")
            (root / "docs/releases/key.asc").write_text("", encoding="utf-8")
            (root / "site").mkdir()
            (root / "site/current").symlink_to("../docs/releases/v1")
            self.assertEqual(
                hooked_trace(self, root, "open('site/current/../logo.svg').close()"),
                {"site/current", "docs/releases/logo.svg"},
            )
            # gpg is handed its file the same way, by its argument or through the cwd it runs in.
            for argv, cwd in ((["gpg", "--show-keys", "site/current/../key.asc"], None), (["gpg", "key.asc"], "site/current/..")):
                with self.subTest(argv=argv, cwd=cwd):
                    code = f"import sys\nsys.audit('subprocess.Popen', 'gpg', {argv!r}, {cwd!r}, None)\n"
                    (root / "trace.log").unlink(missing_ok=True)
                    self.assertEqual(hooked_trace(self, root, code), {"site/current", "docs/releases/key.asc"})

    def test_the_trace_counts_a_read_by_absolute_path_after_the_cwd_is_removed(self):
        # The hook joins a name to the cwd only when it is relative: getcwd() fails in a removed cwd.
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "x.txt").write_text("", encoding="utf-8")
            (root / "key.asc").write_text("", encoding="utf-8")
            code = "import os, sys\nos.mkdir('gone')\nos.chdir('gone')\nos.rmdir(os.path.join(os.pardir, 'gone'))\n"
            code += f"open({str(root / 'x.txt')!r}).close()\n"
            code += f"sys.audit('subprocess.Popen', 'gpg', ['gpg', 'key.asc'], {str(root)!r}, None)\n"
            self.assertEqual(hooked_trace(self, root, code), {"x.txt", "key.asc"})

    def test_only_a_python_whose_code_is_its_own_c_counts_as_traced(self):
        # python3 tool.py -c x runs tool.py, with -c x as its argument: the hook would not run.
        self.assertEqual(python_code_at(["python3", "-I", "-B", "-c", "code", "prefs"]), 4)
        for argv in (["python3", "tool.py", "-c", "x"], ["python3", "-m", "tool", "-c", "x"], ["python3", "-W", "-c", "x"]):
            with self.subTest(argv=argv):
                self.assertIsNone(python_code_at(argv))
                line = "run\t" + json.dumps(["/", [*argv[:-1], "_nulavio_trace"]])
                with self.assertRaisesRegex(AssertionError, "untraced python"):
                    trace_inputs(self, [line])

    def test_the_trace_does_not_take_a_traced_pythons_arguments_for_files(self):
        # prefs explain runs in the root with --category tracking: a scratch file named tracking
        # there is not read. A traced python logs its own opens; gpg is handed its file.
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "tracking").write_text("", encoding="utf-8")
            (root / "key.asc").write_text("", encoding="utf-8")
            argv = ["python3", "-I", "-B", "-c", "_nulavio_trace", "prefs", "explain", "--category", "tracking"]
            code = f"import sys\nsys.audit('subprocess.Popen', 'python3', {argv!r}, None, None)\n"
            code += "sys.audit('subprocess.Popen', 'gpg', ['gpg', '--show-keys', 'key.asc'], None, None)\n"
            self.assertEqual(hooked_trace(self, root, code), {"key.asc"})

    def test_the_trace_reads_a_file_name_with_a_line_break(self):
        with tempfile.TemporaryDirectory(prefix="nulavio-site-trace-") as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "a\nb").mkdir()
            (root / "a\nb/x.txt").write_text("", encoding="utf-8")
            self.assertEqual(hooked_trace(self, root, "open('a\\nb/x.txt').close()"), {"a\nb/x.txt"})

    def test_the_matcher_refuses_the_characters_github_reads_its_own_way(self):
        # GitHub: ? makes the character before it optional, + repeats it, [] is a class of one
        # character. Read as fnmatch would, baselin?.js would count baseline.js as watched.
        for pattern in ("browser/config/prefs/baselin?.js", "browser/config/prefs/baselin+.js", "browser/[bc]onfig/**"):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                path_filter_matches([pattern], "browser/config/prefs/baseline.js")
        self.assertTrue(path_filter_matches(["**/README.md"], "README.md"), "**/ matches at the root too")
        # * already crosses a line break in a name; ** and **/ cross it as well.
        self.assertTrue(path_filter_matches(["site/**"], "site/a\nb/x.txt"))
        self.assertTrue(path_filter_matches(["**/x.txt"], "a\nb/x.txt"))

    def test_the_push_paths_are_read_single_or_double_quoted(self):
        self.lines = [
            "on:", "  push:", "    branches: [main]", "    paths:",
            '      - "site/**"', "      - 'browser/config/prefs/**'", "      - launcher/**",
            "  workflow_dispatch:",
        ]  # fmt: skip
        self.assertEqual(self.push_paths(), ["site/**", "browser/config/prefs/**", "launcher/**"])

    def test_the_push_paths_refuse_an_escape_in_a_double_quoted_entry(self):
        # #803: YAML reads "\x21browser/..." as !browser/..., an exclusion; taken as text, the check
        # would still count baseline.js as watched. A "\" is refused rather than decoded.
        self.lines = [
            "on:", "  push:", "    paths:", '      - "browser/config/prefs/**"',
            '      - "\\x21browser/config/prefs/baseline.js"', "  workflow_dispatch:",
        ]  # fmt: skip
        with self.assertRaisesRegex(ValueError, "baseline.js"):
            self.push_paths()

    def test_the_push_paths_read_a_doubled_quote_in_a_single_quoted_entry(self):
        # YAML's one escape in single quotes: '' is one '.
        self.lines = ["on:", "  push:", "    paths:", "      - 'docs/it''s/**'", "  workflow_dispatch:"]
        self.assertEqual(self.push_paths(), ["docs/it's/**"])

    def test_the_push_paths_refuse_an_entry_continued_on_the_next_line(self):
        # YAML folds the two lines into one pattern, browser/config/prefs/** extra, which baseline.js does not match.
        self.lines = ["on:", "  push:", "    paths:", "      - browser/config/prefs/**", "        extra", "  workflow_dispatch:"]
        with self.assertRaisesRegex(ValueError, "extra"):
            self.push_paths()

    def test_the_paths_check_finds_an_input_the_workflow_does_not_watch(self):
        patterns = ["site/**", "launcher/**", "scripts/site/**"]  # its own list: site.yml may watch browser/**
        inputs = {"browser/config/prefs/baseline.js", "launcher/nulavio_launcher/cli.py", "site/en/index.html"}
        self.assertEqual(unwatched(inputs, patterns), ["browser/config/prefs/baseline.js"])
        self.assertFalse(path_filter_matches(["site/*"], "site/en/index.html"), "* stops at /")
        self.assertFalse(path_filter_matches(["launcher/**", "!launcher/x.py"], "launcher/x.py"))

    def test_the_deploy_job_runs_on_main_in_the_site_environment_with_read_access_only(self):
        self.assertIn("permissions: {}", self.keys(self.lines))
        jobs = self.block(self.lines, "jobs:")
        self.assertEqual(self.keys(jobs), ["deploy:"])
        deploy = self.block(jobs, "deploy:")
        keys = self.keys(deploy)
        self.assertIn("if: ${{ github.ref == 'refs/heads/main' }}", keys)
        self.assertIn("environment: site", keys)  # limited to main, holds CLOUDFLARE_API_TOKEN (#182)
        self.assertEqual(self.keys(self.block(deploy, "permissions:")), ["contents: read"])

    def test_the_workflow_hands_the_token_only_to_the_deploy_step(self):
        # Counted in the raw file, comments included: a "#" inside a quoted value or a run script is
        # not a comment, and GitHub evaluates the expressions there. Any use of the secrets context
        # counts (secrets.X, secrets['X'], toJSON(secrets)), and so does a "secrets:" key (inherit).
        uses = [m.group(0) for m in re.finditer(r"\$\{\{.*?\}\}", self.text, re.S) if re.search(r"\bsecrets\b", m.group(0))]
        self.assertEqual(uses, ["${{ secrets.CLOUDFLARE_API_TOKEN }}"])
        self.assertIsNone(re.search(r"^\s*-?\s*secrets\s*:", self.text, re.M))
        steps = self.block(self.block(self.block(self.lines, "jobs:"), "deploy:"), "steps:")
        deploy_step = self.block(steps, "- name: Deploy to Cloudflare Pages (production)")
        env = [line.strip() for line in self.block(deploy_step, "env:")]
        self.assertIn("CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}", env)
        # A step can hand a value on to the later steps through these files; this workflow uses none.
        self.assertIsNone(re.search(r"GITHUB_(ENV|OUTPUT|STATE)", self.text))


class VerifyLiveTest(unittest.TestCase):
    """scripts/site/verify_live.py, the check after a deploy (.github/workflows/site.yml), against a fake site."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dist = self.tmp / "site"
        build_site.build(self.dist)
        self.headers = verify_live.expected_headers(self.dist)
        self.served = {
            "https://nulavio.net/" + path: (dist_file, dict(self.headers)) for path, dist_file in verify_live.CHECKED.items()
        }
        # The recordings and pictures the pages reference, with the type Cloudflare Pages sends for each.
        types = {".webm": "video/webm", ".mp4": "video/mp4", ".vtt": "text/vtt; charset=utf-8", ".webp": "image/webp"}
        for path in verify_live.media(self.dist):
            self.served["https://nulavio.net/" + path] = (path, {**self.headers, "content-type": types[Path(path).suffix]})

    def fetch(self, url):
        name, headers = self.served[url]
        return 200, headers, (self.dist / name).read_bytes()

    def test_headers_come_from_the_build(self):
        self.assertIn("content-security-policy", self.headers)
        self.assertEqual(self.headers["strict-transport-security"], "max-age=15552000; includeSubDomains")

    def test_the_build_as_built_passes(self):
        self.assertEqual(verify_live.problems(self.dist, "https://nulavio.net/", self.fetch), [])

    def test_an_older_page_or_a_missing_header_fails(self):
        def stale(url):
            status, headers, body = self.fetch(url)
            if url.endswith("/en/"):
                body = b"<!doctype html><title>old</title>"
            if url == "https://nulavio.net/":
                headers = {k: v for k, v in headers.items() if k != "content-security-policy"}
            return status, headers, body

        found = verify_live.problems(self.dist, "https://nulavio.net/", stale)
        self.assertEqual(len(found), 2, found)
        self.assertTrue(any("/en/" in p and "bytes" in p for p in found), found)
        self.assertTrue(any("content-security-policy" in p for p in found), found)

    def test_an_error_status_fails(self):
        def missing(url):
            status, headers, body = self.fetch(url)
            return (404, headers, b"") if url.endswith("security.txt") else (status, headers, body)

        found = verify_live.problems(self.dist, "https://nulavio.net/", missing)
        self.assertEqual(found, ["https://nulavio.net/.well-known/security.txt: HTTP 404"])

    def test_media_are_every_recording_and_picture_the_pages_reference(self):
        found = verify_live.media(self.dist)
        self.assertEqual(found, sorted(set(found)))
        self.assertEqual({Path(path).suffix for path in found}, {".webm", ".mp4", ".vtt", ".webp"})
        # Every clip the engineering pages play, with its captions, poster and still, in both languages.
        recordings = json.loads((CLIPS / "manifest.json").read_text(encoding="utf-8"))["recordings"]
        self.assertEqual(len(recordings), 6)
        for recording in recordings:
            for suffix in (".webm", ".mp4", ".vtt", "-poster.webp", "-still.webp"):
                self.assertIn(f"assets/clips/{recording}{suffix}", found)
        self.assertIn("assets/shots/window-corner-pt-BR-light.webp", found)  # a srcset candidate
        for path in found:
            self.assertTrue((self.dist / path).is_file(), path)

    def test_media_with_the_wrong_type_or_no_nosniff_fail(self):
        clip, vtt, still = (
            "assets/clips/link-routed-en-US.webm",
            "assets/clips/link-routed-pt-BR.vtt",
            "assets/shots/window-corner-pt-BR-light.webp",
        )

        def sniffable(url):
            status, headers, body = self.fetch(url)
            if url.endswith(clip):
                headers = {**headers, "content-type": "application/octet-stream"}
            if url.endswith(vtt):
                headers = {**headers, "content-type": "text/plain; charset=utf-8"}
            if url.endswith(still):
                headers = {k: v for k, v in headers.items() if k != "x-content-type-options"}
            return status, headers, body

        found = verify_live.problems(self.dist, "https://nulavio.net/", sniffable)
        self.assertEqual(
            found,
            [
                f"https://nulavio.net/{clip}: content-type is 'application/octet-stream', 'video/webm' expected",
                f"https://nulavio.net/{vtt}: content-type is 'text/plain; charset=utf-8', 'text/vtt' expected",
                f"https://nulavio.net/{still}: x-content-type-options is None, 'nosniff' expected",
            ],
        )

    def test_media_missing_or_unreachable_fail(self):
        clip, still = "assets/clips/profile-opens-pt-BR.mp4", "assets/clips/profile-opens-en-US-still.webp"

        def broken(url):
            if url.endswith(still):
                raise OSError("connection reset")
            status, headers, body = self.fetch(url)
            # An error page: only its status is reported, not its type.
            return (404, {"content-type": "text/html"}, b"") if url.endswith(clip) else (status, headers, body)

        found = verify_live.problems(self.dist, "https://nulavio.net/", broken)
        self.assertEqual(found, [f"https://nulavio.net/{still}: connection reset", f"https://nulavio.net/{clip}: HTTP 404"])

    def test_a_reply_cut_short_is_reported_and_the_check_goes_on(self):
        # http.client.IncompleteRead is an HTTPException, not an OSError: it must not stop the check (#1580 review).
        clip = "assets/clips/profile-opens-pt-BR.mp4"

        def truncated(url):
            if url.endswith("/en/") or url.endswith(clip):
                raise http.client.IncompleteRead(b"abc", 7)
            return self.fetch(url)

        found = verify_live.problems(self.dist, "https://nulavio.net/", truncated)
        self.assertEqual(
            found,
            [
                "https://nulavio.net/en/: IncompleteRead(3 bytes read, 7 more expected)",
                f"https://nulavio.net/{clip}: IncompleteRead(3 bytes read, 7 more expected)",
            ],
        )

    def test_what_the_time_left_no_room_for_is_reported_not_checked(self):
        # One tick per request: the first three are made, nothing starts at or after until (#1580 review).
        ticks = itertools.count()
        asked = []

        def counted(url):
            asked.append(url)
            return self.fetch(url)

        found = verify_live.problems(self.dist, "https://nulavio.net/", counted, until=3, clock=lambda: next(ticks))
        urls = ["https://nulavio.net/" + p for p in [*verify_live.CHECKED, *verify_live.media(self.dist)]]
        self.assertEqual(asked, urls[:3])
        self.assertEqual(found, [f"{url}: not checked, out of time" for url in urls[3:]])
        # main() gives each try that limit: --wait from its start, plus PASS_BUDGET.
        argv = ["verify_live.py", str(self.dist), "--wait", "300"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(verify_live.time, "monotonic", return_value=1000.0),
            mock.patch.object(verify_live, "problems", return_value=[]) as checked,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(verify_live.main(), 0)
        self.assertEqual(checked.call_args.kwargs["until"], 1000.0 + 300 + verify_live.PASS_BUDGET)
        # No request starts after --wait (300) plus PASS_BUDGET, and the one under way waits TIMEOUT per socket read:
        # about five of the job's 15 minutes stay for the build, its unit tests and the deploy.
        site = (ROOT / ".github" / "workflows" / "site.yml").read_text(encoding="utf-8")
        self.assertIn("timeout-minutes: 15", site)
        self.assertLessEqual(300 + verify_live.PASS_BUDGET + verify_live.TIMEOUT, (15 - 5) * 60)

    def test_a_redirect_is_followed_only_on_the_same_origin(self):
        # A file redirected elsewhere would pass while the site's policy blocks it in the browser (#1580 review).
        handler = verify_live.SameOrigin()
        self.assertTrue(any(isinstance(h, verify_live.SameOrigin) for h in verify_live.OPENER.handlers))
        url = "https://nulavio.net/assets/clips/link-routed-en-US.webm"
        for elsewhere, origin in (
            ("https://cdn.example/link-routed-en-US.webm", "https://cdn.example"),
            ("http://nulavio.net/assets/clips/link-routed-en-US.webm", "http://nulavio.net"),
            ("https://nulavio.net:8443/assets/clips/link-routed-en-US.webm", "https://nulavio.net"),
            ("https://nulavio.net:0/assets/clips/link-routed-en-US.webm", "https://nulavio.net"),  # :0 is not :443
            ("https://nulavio.net:x/a.webm", "an address that cannot be read"),
        ):
            fp = io.BytesIO(b"moved")
            with self.assertRaises(OSError) as raised:
                handler.redirect_request(urllib.request.Request(url), fp, 302, "Found", {}, elsewhere)
            self.assertEqual(str(raised.exception), f"HTTP 302 redirects to {origin}, another origin")
            self.assertTrue(fp.closed)
        same = "https://NULAVIO.net:443/assets/clips/v2/link-routed-en-US.webm"
        new = handler.redirect_request(urllib.request.Request(url), io.BytesIO(), 301, "Moved", {}, same)
        self.assertEqual(new.full_url, same)
        # fetch() opens every request through that opener, not urllib's default one, which follows any redirect.
        reply = mock.MagicMock(status=200, headers={"Content-Type": "video/webm"})
        reply.__enter__.return_value = reply
        reply.read.return_value = b"clip"
        with (
            mock.patch.object(verify_live.OPENER, "open", return_value=reply) as opened,
            mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("not through OPENER")),
        ):
            # A media file is judged by its status and headers: its body is not read, so a slow one cannot hold
            # the check past its time. A page's body is read and compared.
            self.assertEqual(verify_live.fetch(url), (200, {"content-type": "video/webm"}, b""))
            reply.read.assert_not_called()
            self.assertEqual(verify_live.fetch("https://nulavio.net/en/"), (200, {"content-type": "video/webm"}, b"clip"))
        self.assertEqual(opened.call_args_list[0].args[0].full_url, url)
        # An address urllib cannot read in a redirect is that file's failure, not the end of the check.
        with (
            mock.patch.object(verify_live.OPENER, "open", side_effect=ValueError("Invalid IPv6 URL")),
            self.assertRaises(OSError) as raised,
        ):
            verify_live.fetch(url)
        self.assertIn("Invalid IPv6 URL", str(raised.exception))

    def test_media_by_address_or_relative_path_count_and_other_origins_do_not(self):
        # A page may name a file by its https://nulavio.net/ address or by a path relative to itself (#1580 review).
        (self.dist / "en" / "extra.html").write_text(
            '<img src="../assets/shots/relative.webp?v=2">'
            '<video poster="https://nulavio.net/assets/clips/absolute-poster.webp#t"></video>'
            '<img srcset="https://cdn.example/elsewhere.webp 1x, //cdn.example/protocol.webp 2x">'
            '<img src="http://nulavio.net/assets/shots/plain-http.webp">'
            '<img src="here.webp">'
            '<img srcset="tabbed.webp\t2x, ,  spaced.webp  1x">'
            '<img src="https://NULAVIO.net:443/assets/shots/upper.webp">'
            '<img src="https://nulavio.net:x/assets/shots/bad-port.webp">',
            encoding="utf-8",
        )
        found = verify_live.media(self.dist)
        # HTML whitespace (a tab) separates a srcset URL from its descriptor; the origin is compared, not the text.
        for path in ("en/tabbed.webp", "en/spaced.webp", "assets/shots/upper.webp"):
            self.assertIn(path, found)
        self.assertFalse([p for p in found if "bad-port" in p], found)
        self.assertIn("assets/shots/relative.webp", found)
        self.assertIn("assets/clips/absolute-poster.webp", found)
        self.assertIn("en/here.webp", found)
        self.assertFalse([p for p in found if "elsewhere" in p or "protocol" in p or "plain-http" in p], found)


def throwaway_key(home: Path) -> tuple[str, str]:
    """A signing key made for the test (no passphrase, never a release key): fingerprint and armored public key."""
    home.mkdir(mode=0o700)
    gpg = ["gpg", "--homedir", str(home), "--batch", "--quiet"]
    uid = "Throwaway <t@example.invalid>"
    subprocess.run([*gpg, "--passphrase", "", "--quick-generate-key", uid, "ed25519", "sign", "1d"], check=True)
    listing = subprocess.run([*gpg, "--with-colons", "--list-keys"], capture_output=True, text=True, check=True).stdout
    fpr = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
    armored = subprocess.run([*gpg, "--armor", "--export", fpr], capture_output=True, text=True, check=True).stdout
    return fpr, armored


@requires_gpg
class DownloadPagesTest(unittest.TestCase):
    """The download pages appear only for a published release whose key is in the repository."""

    @classmethod
    def setUpClass(cls):
        # The deepest GnuPG home below it: the manual check's check-<case>-<page>-<shell>/gnupg, for its longest case,
        # page and shell. Room for the agent's socket in each (#1134).
        deepest = "check-swapped-with-key-baixar-bash/gnupg"
        cls.tmp = Path(tempfile.mkdtemp(prefix="nv-pages-", dir=gnupg_base("nv-pages-", deepest)))
        cls.fpr, cls.armored = throwaway_key(cls.tmp / "gnupg")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def source(self, name: str, version: str, fpr: str, key: str | None, apt: bool = False) -> Path:
        src = self.tmp / name
        (src / "packaging").mkdir(parents=True)
        release = json.loads((ROOT / "packaging" / "release.json").read_text(encoding="utf-8"))
        release.update(version=version, key_fingerprint=fpr)
        release.pop("apt_sources", None)
        if apt:
            release["apt_sources"] = "https://nulavio.net/apt/nulavio.sources"
        release.pop("flatpak_bundle", None)
        # Off unless a case turns it on (with the certificate it needs): the tree's release.json names an APK
        # from 160.0-0.5 on, and a case about something else must not depend on it.
        release.pop("companion_apk", None)
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        if key is not None:
            (src / build_site.PUBLIC_KEY).parent.mkdir(parents=True)
            (src / build_site.PUBLIC_KEY).write_text(key, encoding="utf-8")
        (src / build_site.REPO_FILE).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / build_site.REPO_FILE, src / build_site.REPO_FILE)
        if apt and key is not None:
            (src / build_site.SOURCES_FILE).parent.mkdir(parents=True, exist_ok=True)
            sources = (ROOT / build_site.SOURCES_FILE).read_text(encoding="ascii").split("Signed-By:\n")[0]
            block = "".join(" " + (line or ".") + "\n" for line in key.strip("\n").split("\n"))
            (src / build_site.SOURCES_FILE).write_text(sources + "Signed-By:\n" + block, encoding="ascii")
        return src

    def test_the_apt_source_file_names_the_release_key_and_turns_nothing_off(self):
        lines = (ROOT / build_site.SOURCES_FILE).read_text(encoding="ascii").splitlines()
        fields = [line for line in lines if not line.startswith(" ")]
        self.assertEqual(fields, [
            "Types: deb", "URIs: https://packages.nulavio.net/apt", "Suites: stable", "Components: main",
            "Architectures: amd64", "Signed-By:",
        ])  # fmt: skip
        key = (ROOT / build_site.PUBLIC_KEY).read_text(encoding="ascii").strip("\n").split("\n")
        self.assertEqual(build_site.sources_key(ROOT / build_site.SOURCES_FILE), key)
        # One stanza: nothing beside it can name another repository or another key.
        self.assertEqual(sum(1 for line in lines if line.startswith("Types:")), 1)
        self.assertNotIn("", lines)

    def test_ubuntu_appears_only_once_the_apt_repository_is_published(self):
        off = build_site.release_values(self.source("apt-off", "159.0.1-0.1", self.fpr, self.armored))
        on = build_site.release_values(self.source("apt-on", "159.0.1-0.1", self.fpr, self.armored, apt=True))
        self.assertEqual((off["apt"], on["apt"]), ("off", "on"))
        self.assertEqual(on["sources_file"], "https://nulavio.net/apt/nulavio.sources")
        sources = (self.tmp / "apt-on" / build_site.SOURCES_FILE).read_bytes()
        self.assertEqual(on["sources_sha256"], hashlib.sha256(sources).hexdigest(), "the whole file, as the site serves it")
        # A source file that is not the site's, or whose key is not the release key, is refused.
        src = self.source("apt-bucket", "159.0.1-0.1", self.fpr, self.armored, apt=True)
        release = json.loads((src / "packaging" / "release.json").read_text(encoding="utf-8"))
        release["apt_sources"] = "https://packages.nulavio.net/apt/nulavio.sources"
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(src)
        src = self.source("apt-other-key", "159.0.1-0.1", self.fpr, self.armored, apt=True)
        sources = src / build_site.SOURCES_FILE
        sources.write_text(re.sub(r"(?m)^ =\S+$", " =AAAA", sources.read_text(encoding="ascii")), encoding="ascii")
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(src)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        readme_block = re.search(r"(?m)^\(d=\$\(mktemp .*?nulavio\)$", readme, re.S).group(0)
        readme_digest = hashlib.sha256((ROOT / build_site.SOURCES_FILE).read_bytes()).hexdigest()
        self.assertIn(f"echo '{readme_digest}  nulavio.sources' | sha256sum --check &&", readme_block)
        readme_block = readme_block.replace("https://nulavio.net/apt/nulavio.sources", on["sources_file"])
        pages = {}
        for name, values in (("off", off), ("on", on)):
            out = self.tmp / f"apt-site-{name}"
            real = build_site.release_values
            build_site.release_values = lambda src, *, site, values=values: values
            try:
                build_site.build(out)
            finally:
                build_site.release_values = real
            pages[name] = {page: (out / page).read_text(encoding="utf-8") for page in build_site.DOWNLOAD_PAGES}
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page):
                for html in (pages["off"][page], pages["on"][page]):
                    self.assertNotIn("<!--apt:", html)
                    self.assertNotIn("<!--/apt:", html)
                    self.assertNotIn("\n\n<h3", html)
                self.assertNotIn("apt update", pages["off"][page])
                self.assertNotIn("apt-get", pages["off"][page])
                self.assertNotIn("nulavio.sources", pages["off"][page])
                self.assertIn("APT", pages["off"][page])  # "not yet: there is no APT repository"
                on_page = pages["on"][page]
                # Downloaded as the user, checked as a whole, and only then put where apt reads it; `-q` first, so the
                # reader's curlrc is not read (#921).
                self.assertIn("curl -q -fsSLO --proto '=https' https://nulavio.net/apt/nulavio.sources", on_page)
                self.assertNotIn("sudo curl", on_page)
                self.assertIn(on["sources_sha256"], on_page)
                # #897: the README's steps (#878), with this release's file and digest. The checksum gates the install
                # when the block is pasted whole, in a private folder, and a failed refresh stops it too.
                self.assertIn(readme_block.replace(readme_digest, on["sources_sha256"]), html_module.unescape(on_page))
                self.assertNotIn("sha256sum nulavio.sources", on_page, "a digest printed for the eye gates nothing")
                # Every source is refreshed first, tolerating a failure, then Nulavio's alone, strictly (#1084): the page
                # says why as the README does (OCR rounds 1 and 2 on #1085).
                readme = "README.pt-BR.md" if build_site.DOWNLOAD_PAGES[page] == "pt-BR" else "README.md"
                refresh = re.search(
                    r"(?:The first|Depois, o primeiro) `apt-get update` .*? (?:had before|já tinha)\.",
                    (ROOT / readme).read_text(encoding="utf-8"),
                )
                self.assertIsNotNone(refresh, readme)
                self.assertIn(refresh.group(0).replace("`", ""), html_module.unescape(re.sub(r"<[^>]+>", "", on_page)))
                # The block is bash (fish refuses its subshell's assignment): the README names the shell next to it, in
                # the page's words (#921).
                shell = re.search(
                    r"(?:Paste the whole block into bash|Cole o bloco inteiro no bash)[^:\n]*? (?:first|antes):",
                    (ROOT / readme).read_text(encoding="utf-8"),
                )
                self.assertIsNotNone(shell, readme)
                self.assertIn("fish", shell.group(0))
                self.assertIn(shell.group(0).replace("`", ""), html_module.unescape(re.sub(r"<[^>]+>", "", on_page)))
                # Where the folder is made and why, in the README's words: the TMPDIR it avoids is one others can write
                # without the sticky bit, since /tmp, which has it, is where the folder goes (#921 review).
                folder = re.search(
                    r"(?:The steps run in a subshell|Os passos rodam num subshell)[^\n]*? (?:elsewhere|outro lugar)\.",
                    (ROOT / readme).read_text(encoding="utf-8"),
                )
                self.assertIsNotNone(folder, readme)
                sticky = {"README.md": "other accounts can write without the sticky bit,",
                          "README.pt-BR.md": "em que outras contas escrevem sem o sticky bit,"}  # fmt: skip
                self.assertIn(f"`TMPDIR` {sticky[readme]}", folder.group(0))
                self.assertIn(folder.group(0).replace("`", ""), html_module.unescape(re.sub(r"<[^>]+>", "", on_page)))
                self.assertIn("sudo apt remove nulavio\nsudo rm /etc/apt/sources.list.d/nulavio.sources", on_page)
                self.assertNotIn("apt remove", pages["off"][page])
                self.assertIn("Ubuntu 24.04", on_page)
                self.assertNotIn("APT repository</dd>", on_page)
                self.assertNotIn("repositório APT</dd>", on_page)
        ids = [[m for m in re.findall(r'id="([^"]+)"', pages["on"][page])] for page in build_site.DOWNLOAD_PAGES]
        self.assertEqual(ids[0], ids[1], "both languages have the same sections")

    def test_the_ubuntu_steps_install_nothing_unless_the_file_checks_out(self):
        # #897: pasted whole, the steps put nulavio.sources where apt reads it only once its SHA-256 matched, and
        # install the package only once apt refreshed Nulavio's repository (only that one since #1084, so another
        # source that fails does not stop the install). Run as bash runs a paste, with curl and sudo faked: curl writes
        # the file it would download, sudo records what it was asked to do.
        on = build_site.release_values(self.source("apt-run", "159.0.1-0.1", self.fpr, self.armored, apt=True))
        served = (self.tmp / "apt-run" / build_site.SOURCES_FILE).read_bytes()
        out = self.tmp / "apt-run-site"
        real = build_site.release_values
        build_site.release_values = lambda src, *, site: on
        try:
            build_site.build(out)
        finally:
            build_site.release_values = real

        # Only the README's block runs (#878), with this release's file and digest: a changed block fails here before
        # bash sees it (OCR on #914).
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        expected = re.search(r"(?m)^\(d=\$\(mktemp .*?nulavio\)$", readme, re.S).group(0)
        expected = re.sub(r"[0-9a-f]{64}", on["sources_sha256"], expected)
        expected = expected.replace("https://nulavio.net/apt/nulavio.sources", on["sources_file"])
        # curl and sudo are shell functions, and so are the tools the block needs, which call them by their full
        # path; PATH finds nothing, so not even `command curl` or `command sudo` reaches the real ones, and nothing is
        # run from the temporary folder, which may be mounted noexec (OCR on #914).
        # Made absolute: bash runs in another folder, where a relative PATH entry's tool is not found (OCR on #914).
        tools = {name: shutil.which(name) for name in ("mktemp", "sha256sum", "cat", "cmp", "rm", "mkdir")}
        bash = shutil.which("bash")
        if bash is None or None in tools.values():
            self.skipTest(f"needs bash and {', '.join(tools)}")
        bash = os.path.abspath(bash)
        tools = {name: os.path.abspath(target) for name, target in tools.items()}

        def run(page: str, case: str, body: bytes, curl_ok: bool = True, fail: str = "", tmpdir: str = "tmp",
                relative: bool = False, curlrc: bool = False, cdpath: bool = False) -> tuple[list[str], int]:  # fmt: skip
            work = self.tmp / f"apt-run-{case}-{page.split('/')[0]}"
            work.mkdir(parents=True)
            # TMPDIR as the reader set it: a folder of the test's, given as an absolute path unless `relative`. A
            # relative one is under the reader's folder, where the steps start.
            (work / tmpdir).mkdir()
            (work / "nulavio.sources").write_text("the reader's own file\n", encoding="ascii")
            served_copy = work / "body"
            served_copy.write_bytes(body)
            log, made, where = work / "sudo.log", work / "made.log", work / "curl.log"
            # The paths reach the fakes through the environment: a TMPDIR with a colon, quotes or non-ASCII letters
            # cannot break them. curl writes the file it would download; sudo records what it was asked to do and
            # checks that the file installed is the one checked.
            # curl also does what a curlrc's `output-dir` makes it do (curl 8: `-O` writes there), unless `-q` comes
            # first, which skips the curlrc (#921). It records the folder it ran in.
            curl = (
                'local out=.; if [ "$1" != -q ] && [ -n "$FAKE_RC_DIR" ]; then out=$FAKE_RC_DIR; fi; '
                'pwd -P >> "$FAKE_WHERE"; cat "$FAKE_BODY" > "$out/nulavio.sources"'
                if curl_ok
                else "return 22"
            )
            # sudo fails the command whose arguments start with `fail`: a source apt cannot refresh, or a file it
            # cannot install.
            failing = f'case "$*" in {shlex.quote(fail)}*) return 100;; esac; ' if fail else ""
            sudo = f'echo "$*" >> "$FAKE_LOG"; {failing}if [ "$1" = install ]; then cmp -s "$4" "$FAKE_BODY"; fi'
            fakes = f"curl() {{ {curl}; }}\nsudo() {{ {sudo}; }}\n"
            fakes += "".join(f'{name}() {{ "$TOOL_{name.upper()}" "$@"; }}\n' for name in tools if name != "mktemp")
            # mktemp records the folder it made; with `cdpath`, another account that learnt its name makes a folder
            # of the same name in a CDPATH entry it can write, before the block's `cd` (#921).
            fakes += (
                'mktemp() { local d; d=$("$TOOL_MKTEMP" "$@") || return; echo "$d" >> "$FAKE_MADE"; '
                'if [ -n "$FAKE_CDPATH" ]; then mkdir -p -- "$FAKE_CDPATH/$d"; fi; echo "$d"; }\n'
            )
            block = re.search(r'id="install-ubuntu-h".*?<code>(.*?)</code>', (out / page).read_text(encoding="utf-8"), re.S)
            self.assertEqual(html_module.unescape(block.group(1)), expected)
            env = {"PATH": os.devnull, "HOME": str(work), "TMPDIR": tmpdir if relative else str(work / tmpdir),
                   "LC_ALL": "C", "FAKE_BODY": str(served_copy), "FAKE_LOG": str(log), "FAKE_MADE": str(made),
                   "FAKE_WHERE": str(where)}  # fmt: skip
            if curlrc:
                (work / "rc").mkdir()
                (work / "rc" / "nulavio.sources").write_text("the reader's other file\n", encoding="ascii")
                (work / ".curlrc").write_text(f'output-dir = "{work / "rc"}"\n', encoding="utf-8")
                env["FAKE_RC_DIR"] = str(work / "rc")
            if cdpath:
                (work / "cdpath").mkdir()
                env["CDPATH"] = env["FAKE_CDPATH"] = str(work / "cdpath")
            env.update({f"TOOL_{name.upper()}": target for name, target in tools.items()})
            done = subprocess.run([bash, "--noprofile", "--norc"], input=fakes + expected + "\n", cwd=work, env=env,
                                  capture_output=True, text=True, timeout=60)  # fmt: skip
            # The reader's folder is left alone: the file is fetched into a new one.
            self.assertEqual((work / "nulavio.sources").read_text(encoding="ascii"), "the reader's own file\n")
            # One new folder, in /tmp whatever TMPDIR says (a TMPDIR others can write, a relative one that `cd` looks
            # up in CDPATH or one that reads as an option, #921), the one curl ran in, and gone once the steps end,
            # whether they succeeded or stopped (#921).
            folders = [work / line for line in made.read_text(encoding="utf-8").splitlines()]
            for folder in folders:
                self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
            self.assertEqual(len(folders), 1, done.stderr)
            self.assertEqual(folders[0].parent, Path("/tmp"))
            self.assertFalse(os.path.lexists(folders[0]), "the temporary folder is left behind")
            if curl_ok:
                self.assertEqual(where.read_text(encoding="utf-8"), f"{os.path.realpath(folders[0])}\n")
            if curlrc:
                self.assertEqual((work / "rc" / "nulavio.sources").read_text(encoding="ascii"), "the reader's other file\n")
            if cdpath:
                self.assertEqual([p for p in (work / "cdpath").rglob("*") if p.is_file()], [])
            return (log.read_text(encoding="ascii").splitlines() if log.exists() else [], done.returncode)

        install = "install -m 0644 nulavio.sources /etc/apt/sources.list.d/"
        update = (
            "apt-get -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/nulavio.sources -o Dir::Etc::sourceparts=-"
            " -o APT::Get::List-Cleanup=0 -o APT::Update::Error-Mode=any update"
        )
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page):
                steps = [install, "apt-get update", update, "apt install nulavio"]
                # The exit status is the chain's: removing the folder on exit changes none of them (#921).
                self.assertEqual(run(page, "good", served), (steps, 0))
                # Nothing runs as root, not even the tolerant refresh, unless the file checks out: `|| true` is grouped,
                # so it forgives that refresh alone.
                self.assertEqual(run(page, "tampered", served + b"Types: deb\n"), ([], 1))
                self.assertEqual(run(page, "no-download", served, curl_ok=False), ([], 22))
                self.assertEqual(run(page, "no-install", served, fail="install "), ([install], 100))
                # A source that fails the full refresh, such as a third party's expired key, does not stop the steps
                # (#1084); Nulavio's own does (#1084, OCR on #1085).
                self.assertEqual(run(page, "full-refresh-fails", served, fail="apt-get update"), (steps, 0))
                self.assertEqual(run(page, "nulavio-refresh-fails", served, fail="apt-get -o"), (steps[:3], 100))
                # The reader's settings move nothing (#921): a curlrc's `output-dir`, a TMPDIR other accounts can write,
                # a relative one that reads as an option, and a relative one with a CDPATH entry holding the same name.
                self.assertEqual(run(page, "curlrc", served, curlrc=True), (steps, 0))
                self.assertEqual(run(page, "tmpdir-shared", served, tmpdir="shared"), (steps, 0))
                self.assertEqual(run(page, "tmpdir-option", served, tmpdir="-scratch", relative=True), (steps, 0))
                self.assertEqual(run(page, "cdpath", served, tmpdir="rel", relative=True, cdpath=True), (steps, 0))

    def test_no_flatpak_bundle_is_offered_until_flathub(self):
        # #467: the bundle never updated itself (R75), so the pages offer none until Flathub (#88-#91), tell people who
        # installed one that it gets no fixes, and how to move; a release.json that names a bundle is refused.
        src = self.source("fp-named", "159.0.1-0.1", self.fpr, self.armored, apt=True)
        release = json.loads((src / "packaging" / "release.json").read_text(encoding="utf-8"))
        release["flatpak_bundle"] = "nulavio-159.0.1-0.1.x86_64.flatpak"
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaisesRegex(build_site.BuildError, "#467"):
            build_site.release_values(src)
        values = build_site.release_values(self.source("fp-none", "159.0.1-0.1", self.fpr, self.armored, apt=True))
        out = self.tmp / "fp-site"
        real = build_site.release_values
        build_site.release_values = lambda src, *, site: values
        try:
            build_site.build(out)
        finally:
            build_site.release_values = real
        pages = {page: (out / page).read_text(encoding="utf-8") for page in build_site.DOWNLOAD_PAGES}
        for page, text in pages.items():
            with self.subTest(page=page):
                self.assertNotIn("<!--flatpak:", text)
                self.assertNotIn(".x86_64.flatpak", text)
                self.assertNotIn("flatpak install", text)
                self.assertIn("Flathub", text)
                self.assertIn("flatpak uninstall --user net.nulavio.Nulavio", text)  # to remove a bundle installed before
                self.assertIn("~/.var/app/net.nulavio.Nulavio", text)
                self.assertIn('href="#remove"', text)
        for page in build_site.DOWNLOAD_PAGES:
            self.assertIn('id="install-flatpak-h"', pages[page])
        ids = [re.findall(r'id="([^"]+)"', pages[page]) for page in build_site.DOWNLOAD_PAGES]
        self.assertEqual(ids[0], ids[1], "both languages have the same sections")

    def test_a_repo_file_without_the_checks_or_off_the_site_is_refused(self):
        src = self.source("checks-off", "159.0.1-0.1", self.fpr, self.armored)
        repo_file = src / build_site.REPO_FILE
        repo_file.write_text(repo_file.read_text(encoding="utf-8").replace("gpgcheck=1", "gpgcheck=0"), encoding="utf-8")
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(src)
        src = self.source("bucket", "159.0.1-0.1", self.fpr, self.armored)
        release = json.loads((src / "packaging" / "release.json").read_text(encoding="utf-8"))
        release["repo_file"] = "https://packages.nulavio.net/rpm/nulavio.repo"
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(src)

    def test_no_release_no_download_pages(self):
        self.assertIsNone(build_site.release_values(self.source("none", "", "", None)))
        self.assertIsNone(build_site.release_values(self.source("no-key", "159.0.1-0.1", "", None)))
        # The real tree: the pages follow packaging/release.json (out before the first release,
        # in since v160.0-0.1), and a named release must have its key in the repository.
        released = build_site.release_values(ROOT) is not None
        out = self.tmp / "current"
        files = build_site.build(out)
        for page in build_site.DOWNLOAD_PAGES:
            self.assertEqual(page in files, released, page)
        self.assertTrue((out / "en" / "index.html").exists())

    def test_the_key_must_match_the_fingerprint(self):
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(self.source("missing", "159.0.1-0.1", self.fpr, None))
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(self.source("other", "159.0.1-0.1", "A" * 40, self.armored))
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(self.source("bad-version", "alpha", self.fpr, self.armored))

    def test_the_engineering_pages_say_which_release_is_out_or_that_none_is(self):
        # #189: they said "no release to download" while the download pages offered one.
        values = build_site.release_values(self.source("eng-released", "159.0.1-0.1", self.fpr, self.armored))
        pages = {}
        real = build_site.release_values
        for name, released in (("on", values), ("off", None)):
            out = self.tmp / f"eng-{name}"
            build_site.release_values = lambda src, *, site, released=released: released
            try:
                build_site.build(out)
            finally:
                build_site.release_values = real
            pages[name] = {page: (out / page).read_text(encoding="utf-8") for page in DOCUMENT}
        none = {"pt-BR": "sem versão para baixar", "en-US": "no release to download"}
        for page, locale in DOCUMENT.items():
            on, off = pages["on"][page], pages["off"][page]
            with self.subTest(page=page):
                for html in (on, off):
                    self.assertNotIn("<!--release:", html)
                    self.assertNotIn("<!--/release:", html)
                    self.assertEqual(html.count('<meta name="description"'), 1)
                self.assertIn("159.0.1-0.1", on)
                self.assertNotIn(none[locale], on)
                self.assertNotIn("F-Droid's review", on)
                self.assertNotIn("revisão do F-Droid", on)
                self.assertIn(none[locale], off)
                self.assertNotIn("159.0.1-0.1", off)
                tree = Tree(on)
                description = next(n.attrs["content"] for n in tree.root.walk() if n.attrs.get("name") == "description")
                self.assertIn("159.0.1-0.1", description)
        ids = [re.findall(r'id="([^"]+)"', pages["on"][page]) for page in DOCUMENT]
        self.assertEqual(ids[0], ids[1], "both languages have the same sections")

    def test_whats_new_pages_follow_the_published_version(self):
        # #198: an index and a page per published version, in both languages, from packaging/whats-new/.
        real = build_site.release_values
        current = real(ROOT)
        self.assertIsNotNone(current, "the tree names a published release")
        built = {}
        for name, values in (("on", current), ("off", None), ("older", {**current, "release_version": "159.0.1-0.1"})):
            out = self.tmp / f"whats-new-{name}"
            build_site.release_values = lambda src, *, site, values=values: values
            try:
                built[name] = (out, set(build_site.build(out)))
            finally:
                build_site.release_values = real
        # A published version older than every record: no pages, and the download pages link to none.
        older_out, older_files = built["older"]
        self.assertFalse({f for f in older_files if f.startswith(("novidades/", "en/whats-new/"))})
        for page in build_site.DOWNLOAD_PAGES:
            self.assertNotIn("whats-new/", (older_out / page).read_text(encoding="utf-8").replace("novidades/", "whats-new/"))
        out, files = built["on"]
        version = current["release_version"]
        pages = ["novidades/index.html", "en/whats-new/index.html",
                 f"novidades/{version}/index.html", f"en/whats-new/{version}/index.html"]  # fmt: skip
        self.assertLessEqual(set(pages), files)
        self.assertFalse({f for f in built["off"][1] if f.startswith(("novidades/", "en/whats-new/"))})
        sitemap = (out / "sitemap.xml").read_text(encoding="utf-8")
        for page in pages:
            html = (out / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertNotIn("<script", html)
                self.assertNotIn("style=", html)
                self.assertNotIn("{{", html)
                for url in re.findall(r'(?:src|href|srcset)="(https?://[^"]+)"', html):
                    self.assertTrue(url.startswith(SAME_SITE), url)
                for ref in re.findall(r'(?:src|href|srcset)="(/[^"#]*)"', html):
                    target = out / ref.lstrip("/")
                    self.assertTrue(target.is_file() or (target / "index.html").is_file(), ref)
                self.assertIn(f"<body>\n{build_site.EMAIL_OFF[0]}\n", html)
                self.assertIn(f"<loc>https://nulavio.net/{page.removesuffix('index.html')}</loc>", sitemap)
        record = json.loads((ROOT / "packaging" / "whats-new" / f"{version}.json").read_text(encoding="utf-8"))
        en = (out / f"en/whats-new/{version}/index.html").read_text(encoding="utf-8")
        pt = (out / f"novidades/{version}/index.html").read_text(encoding="utf-8")
        self.assertIn(html_module.escape(record["en-US"]["summary"], quote=True), en)
        self.assertIn(html_module.escape(record["pt-BR"]["summary"], quote=True), pt)
        self.assertEqual(re.findall(r'id="([^"]+)"', en), re.findall(r'id="([^"]+)"', pt), "same sections in both")
        for page in build_site.DOWNLOAD_PAGES:  # the download pages link to the version's notes
            self.assertIn(f"whats-new/{version}/" if page.startswith("en/") else f"novidades/{version}/",
                          (out / page).read_text(encoding="utf-8"))  # fmt: skip

    def test_the_companion_shows_once_a_published_release_carries_its_apk(self):
        # ADR 0014: the download pages offer the APK and its certificate's SHA-256 only from the
        # first release whose assets have it (release_metadata.py sets companion_apk).
        src = self.source("companion", "160.0-0.5", self.fpr, self.armored)
        (src / "site" / "keys").mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "site" / "keys" / "nulavio-companion.der", src / "site" / "keys")
        self.assertEqual(build_site.release_values(src)["companion"], "off")
        release = json.loads((src / "packaging" / "release.json").read_text(encoding="utf-8"))
        release["companion_apk"] = "nulavio-companion-0.1.0.apk"
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        on = build_site.release_values(src)
        fpr = hashlib.sha256((ROOT / "site" / "keys" / "nulavio-companion.der").read_bytes()).hexdigest()
        self.assertEqual((on["companion"], on["companion_apk"], on["companion_fpr"]), ("on", "nulavio-companion-0.1.0.apk", fpr))
        release["companion_apk"] = "https://evil.example/x.apk"
        (src / "packaging" / "release.json").write_text(json.dumps(release), encoding="utf-8")
        with self.assertRaises(build_site.BuildError):
            build_site.release_values(src)
        pages = {}
        real = build_site.release_values
        for name, values in (("on", on), ("off", {**on, "companion": "off"})):
            out = self.tmp / f"companion-site-{name}"
            build_site.release_values = lambda src, *, site, values=values: values
            try:
                build_site.build(out)
            finally:
                build_site.release_values = real
            pages[name] = {page: (out / page).read_text(encoding="utf-8") for page in build_site.DOWNLOAD_PAGES}
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page):
                self.assertNotIn("<!--companion:", pages["on"][page])
                self.assertIn('id="companion"', pages["on"][page])
                self.assertIn(fpr, pages["on"][page])
                self.assertIn("apksigner verify --print-certs nulavio-companion-0.1.0.apk", pages["on"][page])
                self.assertNotIn('id="companion"', pages["off"][page])
                self.assertNotIn("<!--companion:", pages["off"][page])
        ids = [re.findall(r'id="([^"]+)"', pages["on"][page]) for page in build_site.DOWNLOAD_PAGES]
        self.assertEqual(ids[0], ids[1], "both languages have the same sections")

    def test_release_pages(self):
        values = build_site.release_values(self.source("released", "159.0.1-0.1", self.fpr, self.armored))
        self.assertEqual(values["key_fpr"].replace(" ", ""), self.fpr)
        out = self.tmp / "released-site"
        real = build_site.release_values
        build_site.release_values = lambda src, *, site: values
        try:
            files = set(build_site.build(out))
        finally:
            build_site.release_values = real
        ids = []
        for page in build_site.DOWNLOAD_PAGES:
            self.assertIn(page, files)
            html = (out / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertNotIn("{{", html)
                self.assertNotIn("<script", html)
                self.assertNotIn("style=", html)
                self.assertIn(values["key_fpr"], html)
                # Also as dnf prints it, without spaces, and the red "Signing key not found" it shows first (#120).
                self.assertIn(self.fpr, html)
                self.assertIn("Signing key not found", html)
                # The key from the release assets is checked against that fingerprint before import (audit R5),
                # by the block itself, not only by the reader's eyes (#744).
                self.assertLess(html.index("gpg --show-keys --with-colons"), html.index("gpg --import nulavio-packages.asc"))
                self.assertLess(html.index(f'f == "{self.fpr}")'), html.index("gpg --import nulavio-packages.asc"))
                self.assertIn("dnf config-manager addrepo --from-repofile=https://nulavio.net/rpm/nulavio.repo", html)
                self.assertIn("159.0.1-0.1", html)
                for url in re.findall(r'(?:src|href|srcset)="(https?://[^"]+)"', html):
                    self.assertTrue(url.startswith(SAME_SITE), url)
                for ref in re.findall(r'(?:src|href|srcset)="(/[^"]*)"', html):
                    target = ref.lstrip("/")
                    self.assertIn(f"{target}index.html" if not target or target.endswith("/") else target, files)
                levels = [int(level) for level in re.findall(r"<h([1-6])\b", html)]
                self.assertEqual(levels.count(1), 1)
                ids.append([n.attrs["id"] for n in Tree(html).all() if "id" in n.attrs])
        self.assertEqual(ids[0], ids[1])

    def test_gpgs_english_message_on_the_pt_page_is_marked_english(self):
        # #651: a screen reader reads the quoted terminal text in English, as the terminal prints it.
        html = (ROOT / "site/baixar/index.html").read_text(encoding="utf-8")
        tags = re.findall(r"<code([^>]*)>Good signature</code>", html)
        self.assertTrue(tags)
        for attrs in tags:
            self.assertIn('lang="en"', attrs)

    def test_the_manual_check_is_plain_commands(self):
        # #651 (review of PR #733): the four lines before #651 also ran in Fish, and a shell variable
        # (`sig=$(...)`) made Fish 3 refuse the whole paste ("Unsupported use of '='"). Commands joined by `&&`
        # and `|` run in bash, zsh and Fish 3; no assignment, no command substitution.
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page):
                html = (ROOT / "site" / page).read_text(encoding="utf-8")
                block = html_module.unescape(re.search(r'<section id="verify".*?<code>(.*?)</code>', html, re.S).group(1))
                for line in block.splitlines():
                    self.assertNotRegex(line, r"(^|&&|\||;)\s*[A-Za-z_][A-Za-z0-9_]*=", "a shell variable")
                self.assertNotIn("$(", block)
                self.assertNotIn("`", block)

    def test_the_key_recovery_keeps_a_secret_key_the_reader_had(self):
        # Review of #752 (round 3): an old key file could hold only the public part of a key whose secret part
        # the reader already had, and `--delete-secret-and-public-key` deletes that secret part as well. The
        # recovery deletes public keys first, says how to tell whether the file brought a secret part, and keeps
        # a secret part when in doubt.
        changelog = (ROOT / "docs/security/changelog.md").read_text(encoding="utf-8")
        entry = next(line for line in changelog.splitlines() if "the key before the import** (#744)" in line)
        self.assertIn("gpg --show-keys nulavio-packages.asc", entry)
        self.assertLess(entry.index("gpg --delete-key <fingerprint>"), entry.index("--delete-secret-and-public-key"))
        self.assertIn("leave it in place", entry)

    def test_the_manual_check_prints_checksums_only_for_the_release_key(self):
        # #651: pasted as a block, the check must print no checksum result after a failed signature or one
        # by another key, even one already in the reader's keyring. The block is run as a paste runs it.
        def site(name: str, fpr: str, key: str) -> Path:
            values = build_site.release_values(self.source(name, "159.0.1-0.1", fpr, key))
            built = self.tmp / f"{name}-site"
            real = build_site.release_values
            build_site.release_values = lambda src, *, site: values
            try:
                build_site.build(built)
            finally:
                build_site.release_values = real
            return built

        out = site("manual-check", self.fpr, self.armored)
        other_home = self.tmp / "gnupg-other"
        if not other_home.exists():
            throwaway_key(other_home)
        other = subprocess.run(["gpg", "--homedir", str(other_home), "--batch", "--quiet", "--armor", "--export"],
                               capture_output=True, text=True, check=True).stdout  # fmt: skip
        other_secret = subprocess.run(["gpg", "--homedir", str(other_home), "--batch", "--quiet", "--pinentry-mode",
                                       "loopback", "--passphrase", "", "--armor", "--export-secret-keys"],
                                      capture_output=True, text=True, check=True).stdout  # fmt: skip
        self.assertIn("PRIVATE KEY BLOCK", other_secret)
        # The release key, then a block holding it and three bytes that are no OpenPGP packet.
        binary = subprocess.run(["gpg", "--homedir", str(self.tmp / "gnupg"), "--batch", "--export", self.fpr],
                                capture_output=True, check=True).stdout  # fmt: skip
        enarmored = subprocess.run(["gpg", "--batch", "--enarmor"], input=binary + b"\x01\x02\x03", env={
            "PATH": os.environ.get("PATH", os.defpath), "GNUPGHOME": str(self.tmp / "gnupg")},
            capture_output=True, check=True).stdout.decode("ascii")  # fmt: skip
        unreadable = self.armored + enarmored.replace("PGP ARMORED FILE", "PGP PUBLIC KEY BLOCK")
        # The case's precondition: gpg lists the release key alone, and then exits non-zero.
        listed = subprocess.run(["gpg", "--batch", "--show-keys", "--with-colons", "-"], input=unreadable,
                                capture_output=True, text=True, env={"PATH": os.environ.get("PATH", os.defpath),
                                "GNUPGHOME": str(self.tmp / "gnupg"), "LC_ALL": "C"})  # fmt: skip
        self.assertNotEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([line.split(":")[0] for line in listed.stdout.splitlines() if line[:4] in ("pub:", "sec:")],
                         ["pub"], listed.stdout)  # fmt: skip
        # #776: a gpg whose colon listing prints the key file's keys, the release key alone, and then exits 130, as
        # one interrupted after its listing would. Every other gpg call goes to the real gpg, found on the PATH
        # without the shim's folder.
        gpg_shim = self.tmp / "gpg-shim" / "gpg"
        gpg_shim.parent.mkdir(exist_ok=True)
        gpg_shim.write_text(f"""#!/bin/sh
PATH={shlex.quote(os.environ.get("PATH", os.defpath))}
case " $* " in
*" --with-colons "*) gpg "$@"; exit 130 ;;
esac
exec gpg "$@"
""", encoding="utf-8")  # fmt: skip
        gpg_shim.chmod(0o755)
        shimmed = subprocess.run([str(gpg_shim), "--batch", "--show-keys", "--with-colons", "-"], input=self.armored,
                                 capture_output=True, text=True, env={"PATH": os.environ.get("PATH", os.defpath),
                                 "GNUPGHOME": str(self.tmp / "gnupg"), "LC_ALL": "C"})  # fmt: skip
        self.assertEqual(shimmed.returncode, 130, shimmed.stderr)
        self.assertIn(f"fpr:::::::::{self.fpr}:", shimmed.stdout.splitlines())

        def run(page: str, case: str, signer: Path, key: str, tamper: bool = False, keyring: str = "",
                built: Path = out, extra_sig: bool = False, shell: str = "bash", prelude: str = "",
                shim: bool = False) -> str:  # fmt: skip
            work = self.tmp / f"check-{case}-{page.split('/')[0]}-{shell}"
            home = work / "gnupg"
            home.mkdir(parents=True, mode=0o700)
            (work / "nulavio-packages.keys").write_text("the reader's own file\n", encoding="ascii")
            if key:
                (work / "nulavio-packages.asc").write_text(key, encoding="ascii")
            sums = work / "SHA256SUMS"

            def package(data: bytes) -> None:
                (work / "nulavio.rpm").write_bytes(data)
                sums.write_text(f"{hashlib.sha256(data).hexdigest()}  nulavio.rpm\n", encoding="ascii")

            package(b"the package\n")
            gpg = ["gpg", "--homedir", str(signer), "--batch", "--quiet", "--yes"]
            armor = [] if extra_sig else ["--armor"]  # binary signatures concatenate into one file
            subprocess.run([*gpg, *armor, "--detach-sign", "-o", str(work / "SHA256SUMS.asc"), str(sums)], check=True)
            if extra_sig:  # a second signature, over other bytes: gpg prints our VALIDSIG, then BADSIG, and exits 1
                other_sig = subprocess.run([*gpg, "--detach-sign", "-o", "-"], input=b"other bytes\n",
                                           capture_output=True, check=True).stdout  # fmt: skip
                with (work / "SHA256SUMS.asc").open("ab") as f:
                    f.write(other_sig)
            if tamper:  # another package, and the list changed to match it, under the old signature
                package(b"another package\n")
            env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(work), "GNUPGHOME": str(home), "LC_ALL": "C"}
            if keyring:
                subprocess.run(["gpg", "--batch", "--quiet", "--import"], input=keyring, text=True, env=env, check=True)
            html = (built / page).read_text(encoding="utf-8")
            block = re.search(r'<section id="verify".*?<code>(.*?)</code>', html, re.S).group(1)
            blocks.add(block)
            before = primary_keys(env)
            # #776: with the shim first on PATH, every gpg the block runs is the shim.
            paste_env = {**env, "PATH": f"{gpg_shim.parent}{os.pathsep}{env['PATH']}"} if shim else env
            ran = subprocess.run([shell], input=prelude + html_module.unescape(block) + "\n", cwd=work, env=paste_env,
                                 capture_output=True, text=True, timeout=60)  # fmt: skip
            keyrings[case, page, shell] = (before, primary_keys(env))
            # Review of #752: the block writes no file of its own, so a file the reader had keeps its content.
            self.assertEqual((work / "nulavio-packages.keys").read_text(encoding="ascii"), "the reader's own file\n")
            return ran.stdout

        def primary_keys(env: dict[str, str]) -> list[str]:
            """The fingerprints of the primary keys in the reader's keyring, in order."""
            listing = subprocess.run(["gpg", "--batch", "--with-colons", "--list-keys"], env=env,
                                     capture_output=True, text=True).stdout  # fmt: skip
            lines = listing.splitlines()
            return [lines[i + 1].split(":")[9] for i, line in enumerate(lines)
                    if line.startswith("pub:") and i + 1 < len(lines) and lines[i + 1].startswith("fpr:")]  # fmt: skip

        blocks: set[str] = set()
        keyrings: dict[tuple[str, str, str], tuple[list[str], list[str]]] = {}
        # The block is pasted into bash, and into Fish where it is installed (test_the_manual_check_is_plain_commands).
        shells = ["bash", *(["fish"] if shutil.which("fish") else [])]
        for page, sh in itertools.product(build_site.DOWNLOAD_PAGES, shells):
            with self.subTest(page=page, shell=sh):
                ours = self.tmp / "gnupg"
                self.assertIn("nulavio.rpm: OK", run(page, "good", ours, self.armored, shell=sh))
                # The key file is imported once its fingerprint matched, and only then (#744).
                self.assertEqual(keyrings["good", page, sh], ([], [self.fpr]))
                if sh == "bash":  # Review of #752: with noclobber set, no redirection into a file stops the block.
                    self.assertIn("nulavio.rpm: OK", run(page, "noclobber", ours, self.armored, prelude="set -o noclobber\n"))
                # Signed by a key the reader already has: gpg says "Good signature", the list is still not ours.
                self.assertNotIn("nulavio.rpm", run(page, "foreign", other_home, self.armored, keyring=other, shell=sh))
                # The key file swapped for another one, with that key's signature.
                self.assertNotIn("nulavio.rpm", run(page, "swapped", other_home, other, shell=sh))
                # #744: the swapped key is not imported, so the reader's keyring stays as it was: empty, ...
                self.assertEqual(keyrings["swapped", page, sh], ([], []))
                # ... or holding the release key already.
                self.assertNotIn("nulavio.rpm", run(page, "swapped-with-key", other_home, other, keyring=self.armored,
                                                    shell=sh))  # fmt: skip
                self.assertEqual(keyrings["swapped-with-key", page, sh], ([self.fpr], [self.fpr]))
                # #744: the release key with another key beside it in the file: the block stops before the import.
                self.assertNotIn("nulavio.rpm", run(page, "bundled", ours, self.armored + other, shell=sh))
                self.assertEqual(keyrings["bundled", page, sh], ([], []))
                # Review of #752: a secret key beside the release key is listed as "sec", not "pub"; in either order
                # it stops the block, and neither key reaches the keyring.
                secret_cases = (("bundled-secret", self.armored + other_secret), ("secret-first", other_secret + self.armored))
                for case, key in secret_cases:
                    self.assertNotIn("nulavio.rpm", run(page, case, ours, key, shell=sh))
                    self.assertEqual(keyrings[case, page, sh], ([], []))
                # Review of #752: gpg lists the release key, then fails on the rest of the file. The listing's exit
                # status stops the block too, as it did before #744; awk alone would have passed it.
                self.assertNotIn("nulavio.rpm", run(page, "unreadable", ours, unreadable, shell=sh))
                self.assertEqual(keyrings["unreadable", page, sh], ([], []))
                # #776: the colon listing prints the release key alone and then fails. Its exit status stops the
                # block before the import, though awk, at the end of its pipeline, saw the key it wanted.
                self.assertNotIn("nulavio.rpm", run(page, "listing-failed", ours, self.armored, shim=True, shell=sh))
                self.assertEqual(keyrings["listing-failed", page, sh], ([], []))
                # The list changed after it was signed.
                self.assertNotIn("nulavio.rpm", run(page, "tampered", ours, self.armored, tamper=True, shell=sh))
                # gpg found our valid signature but failed on another one, and exited non-zero.
                self.assertNotIn("nulavio.rpm", run(page, "gpg-failed", ours, self.armored, extra_sig=True, shell=sh))
                # No key file: the key setup fails, and the block stops there, even with the key already in the keyring.
                self.assertNotIn("nulavio.rpm", run(page, "no-key-file", ours, "", keyring=self.armored, shell=sh))
        self.assertEqual(len(blocks), 1, "both languages give the same commands")

        # A key that signs with a subkey: VALIDSIG names the subkey first and the pinned primary key last.
        sub_home = self.tmp / "gnupg-subkey"
        sub_home.mkdir(mode=0o700)
        gpg = ["gpg", "--homedir", str(sub_home), "--batch", "--quiet", "--passphrase", ""]
        subprocess.run([*gpg, "--quick-generate-key", "Throwaway <s@example.invalid>", "ed25519", "cert", "1d"], check=True)
        listing = subprocess.run([*gpg, "--with-colons", "--list-keys"], capture_output=True, text=True, check=True).stdout
        primary = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        subprocess.run([*gpg, "--quick-add-key", primary, "ed25519", "sign", "1d"], check=True)
        sub_key = subprocess.run([*gpg, "--armor", "--export", primary], capture_output=True, text=True, check=True).stdout
        sub_site = site("manual-check-subkey", primary, sub_key)
        for page in build_site.DOWNLOAD_PAGES:
            with self.subTest(page=page, signer="subkey"):
                self.assertIn("nulavio.rpm: OK", run(page, "subkey", sub_home, sub_key, built=sub_site))


if __name__ == "__main__":
    unittest.main()
