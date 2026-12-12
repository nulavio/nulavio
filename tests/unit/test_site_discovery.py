"""Search discovery uses the pages that are actually published, never private link pages."""

from __future__ import annotations

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from test_site import Tree, build_site

NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "x": "http://www.w3.org/1999/xhtml"}
BASE = "https://nulavio.net/"


class DiscoveryTest(unittest.TestCase):
    def test_sitemap_lists_only_published_canonical_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            build_site.build(out)
            sitemap = ET.parse(out / "sitemap.xml")
            urls = [n.text for n in sitemap.findall("s:url/s:loc", NS)]
            expected = {BASE + p for p in ("", "en/", "lista/", "en/waitlist/", "engenharia/", "en/engineering/")}
            expected |= {BASE + "engenharia/impressao-digital/", BASE + "en/engineering/fingerprinting/"}  # #437
            if (out / "baixar/index.html").exists():
                expected |= {BASE + "baixar/", BASE + "en/download/"}
            # What's new: the index and a page per published version, in both languages (#198).
            for index in (out / "novidades").rglob("index.html"):
                path = index.parent.relative_to(out / "novidades").as_posix()
                suffix = "" if path == "." else f"{path}/"
                expected |= {BASE + "novidades/" + suffix, BASE + "en/whats-new/" + suffix}
            self.assertEqual(set(urls), expected)
            self.assertEqual(len(urls), len(expected))
            alternatives = {}
            for entry in sitemap.findall("s:url", NS):
                url = entry.find("s:loc", NS).text
                alternatives[url] = {a.attrib["hreflang"]: a.attrib["href"] for a in entry.findall("x:link", NS)}
                self.assertEqual(set(alternatives[url]) - {"x-default"}, {"pt-BR", "en"})
                for target in alternatives[url].values():
                    self.assertIn(target, expected)
            for group in alternatives.values():
                for target in group.values():
                    self.assertEqual(alternatives[target], group, "language links must be reciprocal")
            self.assertIn("Sitemap: https://nulavio.net/sitemap.xml", (out / "robots.txt").read_text())

    def test_sitemap_omits_downloads_before_a_release(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(build_site, "release_values", return_value=None):
            out = Path(tmp) / "site"
            build_site.build(out)
            urls = {n.text for n in ET.parse(out / "sitemap.xml").findall("s:url/s:loc", NS)}
            self.assertNotIn(BASE + "baixar/", urls)
            self.assertNotIn(BASE + "en/download/", urls)
            # the landing, the waitlist and the engineering pages, and the fingerprinting comparison (#437), whose
            # Nulavio column names the release it measured in its own data, not packaging/release.json
            self.assertEqual(len(urls), 8)

    def test_sitemap_respects_noindex_even_when_a_page_has_a_canonical(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "index.html").write_text('<head><link rel="canonical" href="https://nulavio.net/"></head>')
            (out / "private.html").write_text(
                '<head><meta name="robots" content="FOLLOW, NOINDEX">'
                '<link rel="canonical" href="https://nulavio.net/private.html"></head>'
            )
            build_site.write_sitemap(out, {"index.html": "pt-BR", "private.html": "pt-BR"})
            self.assertEqual([n.text for n in ET.parse(out / "sitemap.xml").findall("s:url/s:loc", NS)], [BASE])

    def test_sitemap_reads_rel_and_the_head_as_html(self):
        # #900: rel is a list of tokens without case, and the head ends at its own end tag, in any case.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "index.html").write_text(
                '<HEAD><!-- </head> --><link rel="Canonical" href="https://nulavio.net/">'
                '<link hreflang="en" rel="alternate  Nofollow" href="https://nulavio.net/en/"></HEAD>'
                '<body><link rel="alternate" hreflang="de" href="https://nulavio.net/de/"></body>'
            )
            (out / "en").mkdir()
            (out / "en/index.html").write_text(
                '<head><link rel="canonical nofollow" href="https://nulavio.net/en/">'
                '<link rel="ALTERNATE" hreflang="pt-BR" href="https://nulavio.net/"></head>'
            )
            build_site.write_sitemap(out, {"index.html": "pt-BR", "en/index.html": "en-US"})
            entries = ET.parse(out / "sitemap.xml").findall("s:url", NS)
            self.assertEqual([e.find("s:loc", NS).text for e in entries], [BASE, BASE + "en/"])
            links = [[a.attrib for a in e.findall("x:link", NS)] for e in entries]
            self.assertEqual(
                links,
                [
                    [{"hreflang": "en", "rel": "alternate", "href": BASE + "en/"}],
                    [{"rel": "alternate", "hreflang": "pt-BR", "href": BASE}],
                ],
            )

    def test_sitemap_refuses_offsite_canonicals_and_unpublished_translations(self):
        cases = [
            '<link rel="canonical" href="https://example.org/">',
            '<link rel="canonical" href="https://nulavio.net/">'
            '<link rel="alternate" hreflang="en" href="https://nulavio.net/missing/">',
        ]
        for head in cases:
            with self.subTest(head=head), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                (out / "index.html").write_text(f"<head>{head}</head>")
                with self.assertRaises(build_site.BuildError):
                    build_site.write_sitemap(out, {"index.html": "pt-BR"})

    def test_faq_answers_and_software_are_machine_readable_without_scripts(self):
        for page in ("index.html", "en/index.html"):
            tree = Tree((build_site.ROOT / "site" / page).read_text())
            websites = [n for n in tree.all() if n.attrs.get("itemtype") == "https://schema.org/WebSite"]
            self.assertEqual(len(websites), 1, page)
            descriptions = [
                n.attrs["content"]
                for n in tree.all("meta")
                if n.attrs.get("name") in {"description", "twitter:description"} or n.attrs.get("property") == "og:description"
            ]
            self.assertEqual(len(descriptions), 3)
            self.assertEqual(len(set(descriptions)), 1)
            software = [n for n in tree.all() if n.attrs.get("itemtype") == "https://schema.org/SoftwareApplication"]
            self.assertEqual(len(software), 1, page)
            self.assertTrue(any(n.attrs.get("itemprop") == "description" and n.text().strip() for n in software[0].walk()))
            faq = [n for n in tree.all() if n.attrs.get("itemtype") == "https://schema.org/FAQPage"]
            self.assertEqual(len(faq), 1, page)
            questions = [n for n in faq[0].walk() if n.attrs.get("itemtype") == "https://schema.org/Question"]
            # Every question of the list is one. The landing keeps two since it became short (#173, the
            # maintainer's decisions of 2026-11-28 and 2026-11-30): anonymity and price.
            self.assertEqual(len(questions), len(tree.all("details")), page)
            self.assertEqual([q.attrs.get("id") for q in questions], ["faq-anonymity", "faq-price"], page)
            for question in questions:
                self.assertEqual(question.attrs.get("itemprop"), "mainEntity")
                self.assertTrue(question.attrs.get("id"))
                self.assertTrue(any(n.attrs.get("itemprop") == "name" and n.text().strip() for n in question.walk()))
                answers = [n for n in question.walk() if n.attrs.get("itemprop") == "acceptedAnswer"]
                self.assertEqual(len(answers), 1)
                self.assertEqual(answers[0].attrs.get("itemtype"), "https://schema.org/Answer")
                self.assertTrue(any(n.attrs.get("itemprop") == "text" and n.text().strip() for n in answers[0].walk()))
            self.assertEqual(tree.all("script"), [])


if __name__ == "__main__":
    unittest.main()
