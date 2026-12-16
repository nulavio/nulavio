#!/usr/bin/env python3
"""Capture the figures of nulavio.net from the real Nulavio build (spec §6).

    NULAVIO_ENGINE=/path/to/nulavio/nulavio \\
        python3 -I scripts/site/capture_site.py [--locales pt-BR en-US] [--only window,bands,guard]

That is both steps on one machine. They are two because the release test container, where the site's
recordings are made and whose fonts are fixed, has no Pillow and only a copy of the checkout:

1. capture (needs the engine, synced with scripts/build/dev_sync.py from a Git checkout):
   ``tests/integration/capture_site_shots.py``, run by name where the integration tests run, writes the
   window screenshots as they came and ``captures.json`` (crops in CSS px, what the DOM said, the Shell
   stamp the package carries) to a directory of its own, ``<artifacts>/site-shots/<run>/``, which it prints
   first, marked ``complete`` once every scene asked for was tried. It refuses a package without a stamp,
   one whose Shell is not the one stamped, and a directory that already exists;
2. compose (needs Pillow and git, no engine): ``python3 -I scripts/site/capture_site.py compose <run dir>``
   refuses a capture that did not finish, and one whose Shell is not the one this checkout assembles; it
   cuts and encodes the rest into the tree and writes the manifest, staging every file before it replaces
   any, one run at a time (scripts/site/publish_set.py). It stamps the commit the package's Shell was synced
   from, not this checkout's.
   ``python3 -I scripts/site/capture_site.py cut`` makes the landing's cuts (CUTS) again from the composed
   pictures, without a capture.

Every scene runs on tests/lib/harness.GeckoProfileSession: a throwaway HOME,
registered engine profiles, headless, never a user profile. The cast is the one of the
site's recordings (scripts/site/record_site.py): the first profile "Pessoal"/"Personal" has no
password and the protected profile is "Bancos"/"Banking". The figures:

* C1 ``window``: the main window of the protected profile "Bancos"/"Banking"
  (the banking template) created and unlocked through the Shell's own Vault API on
  a real gocryptfs volume, three sample pages served by this script, Lateral layout.
  The pages are https://banco.example/... (bank.example in English): a name RFC 2606
  reserves, which reaches this script's server on 127.0.0.1 only in that throwaway
  profile (a proxy script for that one host and a test CA made for the run), so the
  address bar shows no loopback address; each entry's ``profile_changes`` says so.
  Also ``window-corner``, the top-left corner of that screenshot for the landing on a
  phone. Left out if the Vault is not available here, and the manifest says so.
* C2 ``bands``: element crops of ``#nulavio-band``: the plain first profile,
  the protected profile, a temporary profile made by the build's own
  ``nulavio-tools temporary api``, and a private window. The AI Workspace
  state needs a live bridge session and is not captured. Each state also has a
  ``strip`` crop for the landing: the cues it shows with the same space around them,
  the band's row without the dashed edge some states add, and one width for the states of a language and theme.
* C3 ``guard``: the Guard review document after part of
  tests/integration/test_guard.py::test_02 (proxy in prefs.js, malware
  protection off in user.js, a native-messaging manifest pointing to
  /usr/bin/true and a throwaway test CA), at 800 and 390 CSS px. ``guard-top-narrow``
  is the landing's cut of the narrow one: its header, title and opening lines (CUTS).

Captures stay in the history for good: nothing is rewritten to remove them. Each release measures
the media in the history against ADR 0013's budget (250 MB, docs/adr/0013-repository-layout.md).

The only DOM change is removing the window's ``remotecontrol`` attribute
(the striped address bar and robot icon the engine shows under automation).
Every transcript in the manifest is read from the DOM at capture time.

Outputs: lossless WebP in site/assets/shots/, PNG masters in
docs/design/screenshots/site/, and site/assets/shots/manifest.json.
"""

from __future__ import annotations

import argparse
import base64
import configparser
import datetime as dt
import hashlib
import html
import http.server
import io
import json
import os
import re
import secrets
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(ROOT / "launcher"),
    str(ROOT / "tests" / "lib"),
    str(ROOT / "scripts" / "build"),
]

import harness  # noqa: E402
import shell_provenance  # noqa: E402
from capture_manifest import personal_values, transcript_fields  # noqa: E402
from publish_set import exclusive, publish  # noqa: E402

SHOTS = ROOT / "site" / "assets" / "shots"
MASTERS = ROOT / "docs" / "design" / "screenshots" / "site"
THEMES = {"light": 0, "dark": 1}
SCALE = 2
WINDOW_CROP = {"x": 0, "y": 0, "w": 600, "h": 420}  # CSS px of the 900x640 window
CORNER, CORNER_GAP = (438, 260), 8  # CSS px of the 1366x768 window: the phone hero's corner crop, at most
# The landing's cuts of a composed picture: name -> (the picture it is cut from, the rectangle per language in CSS
# px of that picture). One rectangle, never scaled. The Guard review's top: from the line that names the profile
# to the edge of the first finding, whose details (a certificate's fingerprint, a loopback proxy) stay out. A
# width of None is the picture's whole width: the narrow review is as wide as the window went (394 css px in the
# run of 2026-11-27 on Firefox 160.0.1, 406 in the run of 2026-12-16 on 162.0; 390 if a build lets the window reach
# the width asked for).
CUTS = {
    "guard-top-narrow-{locale}-{theme}": (
        "guard-review-{locale}-narrow-{theme}",
        {"pt-BR": {"x": 0, "y": 60, "w": None, "h": 247.5}, "en-US": {"x": 0, "y": 60, "w": None, "h": 226}},
    ),
}
SEALS = {"private": "nv-band-private", "temporary": "nv-band-temporary"}
STRIP_PAD = 8  # CSS px to the left and right of the cues of a strip crop
STRIP_STATES = ("personal", "protected", "temporary")  # the landing's three; their widest cut sets the width
STRIP_WINDOW = (900, 640)  # as the window of the corner crop: the band has a row to itself
NOT_ATTEMPTED = ["band-agent (C2e): needs a live AI Bridge session", "assistant (C4): not attempted"]
SCENES = {"window", "bands", "guard"}  # what --only can name
RAW = "site-shots"  # under the artifacts directory: what the capture step leaves for compose
DOM_CHANGES = ["removed the remotecontrol attribute from the browser window's root element (automation cue)"]

SHELL = "ChromeUtils.importESModule('resource://builtin-addons/nulavio-shell/modules/{0}.sys.mjs')"
PROFILES = SHELL.format("NulavioProfiles") + ".NulavioProfiles"
VAULT = SHELL.format("NulavioVault")
LAYOUT = SHELL.format("NulavioLayout") + ".NulavioLayout"
GUARD = SHELL.format("NulavioGuard") + ".NulavioGuard"

# The sample statement of the hero window (C1): day, (pt-BR, en-US) entry, amount in cents. Original text, no
# third-party names; enough rows to run past the bottom of the 1366x768 window, so the page fills it.
OPENING_CENTS = 248000
STATEMENT_ROWS = [
    ("02", ("Aluguel", "Rent"), -185000),
    ("03", ("Padaria", "Bakery"), -2340),
    ("05", ("Salário", "Salary"), 620000),
    ("06", ("Farmácia", "Pharmacy"), -8790),
    ("08", ("Conta de luz", "Electricity"), -21430),
    ("09", ("Transporte", "Transit"), -16000),
    ("10", ("Escola", "School"), -98000),
    ("12", ("Conta de água", "Water bill"), -9645),
    ("14", ("Restaurante", "Restaurant"), -13280),
    ("15", ("Mercado", "Groceries"), -64275),
    ("17", ("Academia", "Gym"), -11900),
    ("18", ("Reembolso recebido", "Refund received"), 25000),
    ("20", ("Internet", "Internet"), -11990),
    ("22", ("Combustível", "Fuel"), -28000),
    ("24", ("Plano de saúde", "Health plan"), -53000),
    ("25", ("Mercado", "Groceries"), -31860),
    ("27", ("Presente de aniversário", "Birthday present"), -14500),
    ("28", ("Rendimento da reserva", "Savings interest"), 3812),
]


def money(cents: int, sign: bool, symbol: str, thousands: str, decimal: str) -> str:
    whole, frac = divmod(abs(cents), 100)
    text = f"{symbol}{whole:,}".replace(",", thousands) + f"{decimal}{frac:02d}"
    return (("+ " if cents > 0 else "− ") if sign else ("− " if cents < 0 else "")) + text


STATEMENT = {
    locale: [(day, names[i], cents) for day, names, cents in STATEMENT_ROWS] for i, locale in enumerate(("pt-BR", "en-US"))
}

TEXT = {
    "pt-BR": {
        "first": "Pessoal",
        "bank": "Bancos",
        "lang": "pt_BR.UTF-8",
        "pages": [
            ("/extrato", "Extrato do mês"),
            ("/contas", "Contas a pagar"),
            ("/reserva", "Reserva"),
        ],
        "host": "banco.example",
        "rows_head": ("Dia", "Lançamento", "Valor", "Saldo"),
        "rows": STATEMENT["pt-BR"],
        "money": lambda cents, sign: money(cents, sign, "R$ ", ".", ","),
        "opening": "Saldo em 1º de novembro",
        "closing": "Saldo atual",
        "rows_h2": "Lançamentos",
        "rows_lead": "Conta de exemplo · novembro",
        "on_screen": "Na tela: ",
        "and": " e ",
    },
    "en-US": {
        "first": "Personal",
        "bank": "Banking",
        "lang": "en_US.UTF-8",
        "pages": [
            ("/statement", "Monthly statement"),
            ("/bills", "Bills to pay"),
            ("/savings", "Savings"),
        ],
        "host": "bank.example",
        "rows_head": ("Day", "Entry", "Amount", "Balance"),
        "rows": STATEMENT["en-US"],
        "money": lambda cents, sign: money(cents, sign, "$", ",", "."),
        "opening": "Balance on 1 November",
        "closing": "Current balance",
        "rows_h2": "Entries",
        "rows_lead": "Sample account · November",
        "on_screen": "On screen: ",
        "and": " and ",
    },
}

# Visible cues of the band, in order, as a reader sees them (read from the DOM, never typed here).
BAND_CUES = """(() => {
  const row = document.querySelector('#nulavio-band .nv-band-row');
  if (!row) return null;
  const shown = e => e && !e.hidden && e.checkVisibility() && e.getBoundingClientRect().width > 0;
  const cues = [];
  for (const e of row.querySelectorAll('button, .nv-band-seal, .nv-band-header')) {
    if (!shown(e) || cues.some(c => c.node.contains(e))) continue;
    let text = e.textContent.trim();
    if (e.classList.contains('nv-band-identity')) {
      text = [e.querySelector('.nv-band-flag')?.textContent.trim(), e.querySelector('.nv-band-name')?.textContent.trim()]
        .filter(Boolean).join(' ');
    }
    if (text) cues.push({node: e, kind: e.className, text});
  }
  const rect = e => { const r = e.getBoundingClientRect(); return {x: r.x, y: r.y, w: r.width, h: r.height}; };
  const pick = sel => { const e = row.querySelector(sel); return shown(e) ? rect(e) : null; };
  const band = document.getElementById('nulavio-band');
  return {cues: cues.map(c => ({kind: c.kind, text: c.text, rect: rect(c.node)})), band: rect(band),
    identity: pick('.nv-band-identity'), protection: pick('.nv-band-protection'), seals: pick('.nv-band-seals'),
    data: {...row.dataset}};
})()"""


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
    )
    m.set_context("chrome")
    try:
        result = m.execute_async(script, list(args))
    finally:
        m.set_context("content")
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["ok"]


# -- fixtures -----------------------------------------------------------------------------


def fixture_page(locale: str, path: str) -> bytes | None:
    t = TEXT[locale]
    titles = dict(t["pages"])
    if path not in titles:
        return None
    title = titles[path]
    if path == t["pages"][0][0]:
        cells = lambda row, tag: "".join(f"<{tag}>{html.escape(c)}</{tag}>" for c in row)  # noqa: E731
        balance, rows = OPENING_CENTS, []
        for day, entry, cents in t["rows"]:
            balance += cents
            rows.append(f"<tr>{cells((day, entry, t['money'](cents, True), t['money'](balance, False)), 'td')}</tr>")
        body = (
            f"<h1>{title}</h1><p class=meta>{t['rows_lead']}</p>"
            f"<dl><div><dt>{t['opening']}</dt><dd>{t['money'](OPENING_CENTS, False)}</dd></div>"
            f"<div><dt>{t['closing']}</dt><dd>{t['money'](balance, False)}</dd></div></dl>"
            f"<h2>{t['rows_h2']}</h2>"
            f"<table><thead><tr>{cells(t['rows_head'], 'th')}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )
    else:
        body = f"<h1>{title}</h1>"
    css = (
        ":root{color-scheme:light dark;font-family:'Noto Sans',Cantarell,system-ui,sans-serif;"
        # the page is longer than the window: its scrollbar in the page's own colours (the headless engine draws
        # the default one light in the dark theme too)
        "scrollbar-color:color-mix(in srgb,GrayText 60%,Canvas) Canvas}"
        "body{max-width:42rem;margin:3rem auto;padding:0 1.5rem;line-height:1.55;"
        "background:Canvas;color:CanvasText}"
        "h1{font-size:1.75rem;margin:0 0 .25rem}.meta{color:GrayText;margin:0 0 1.5rem}"
        "dl{display:flex;gap:3rem;margin:0 0 1.75rem}dl div{margin:0}dt{font-size:.8rem;color:GrayText;font-weight:600}"
        "dd{margin:0;font-size:1.35rem;font-weight:600;font-variant-numeric:tabular-nums}"
        "h2{font-size:1.1rem;margin:0 0 .5rem}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}"
        "th,td{text-align:left;padding:.45rem 1.5rem .45rem 0;border-bottom:1px solid color-mix(in srgb,GrayText 35%,Canvas)}"
        "th{font-size:.8rem;color:GrayText;font-weight:600}td:nth-child(n+3),th:nth-child(n+3){text-align:right}"
        "td:last-child,th:last-child{padding-right:0}"
    )
    doc = f'<!doctype html><html lang="{locale}"><meta charset=utf-8><title>{title}</title><style>{css}</style>{body}'
    return doc.encode()


def test_tls(host: str, folder: Path) -> tuple[ssl.SSLContext, str]:
    """A throwaway test CA (two days) and a certificate for `host` signed by it, made here and never kept.

    Returns the server's TLS context and the CA as base64 DER, for the one capture profile that trusts it."""
    folder.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(a, check=True, capture_output=True, cwd=folder)  # noqa: E731
    ec = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes")
    run("openssl", "req", "-x509", *ec, "-days", "2", "-subj", "/CN=Nulavio capture test CA",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-keyout", "ca.key", "-out", "ca.pem")  # fmt: skip
    run("openssl", "req", *ec, "-subj", f"/CN={host}", "-keyout", "site.key", "-out", "site.csr")
    (folder / "site.ext").write_text(
        f"subjectAltName=DNS:{host}\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
    )
    run("openssl", "x509", "-req", "-in", "site.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-days", "2", "-extfile", "site.ext", "-out", "site.pem")  # fmt: skip
    (folder / "ca.key").unlink()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_alpn_protocols(["http/1.1"])
    context.load_cert_chain(folder / "site.pem", folder / "site.key")
    der = ssl.PEM_cert_to_DER_cert((folder / "ca.pem").read_text())
    return context, base64.b64encode(der).decode()


class Fixtures:
    """Sample pages with original text (no third-party names, no favicons).

    Served on 127.0.0.1 over plain HTTP (the band scenes), and as https://<host>/... for the hero window: that
    reserved .example name (RFC 2606) reaches this server only in the capture profile that loads `pac_url`, a
    proxy script sending that one host to this server, which answers CONNECT for it with a certificate of a
    throwaway test CA that only that profile trusts. No loopback address appears in that window's address bar.
    Only the hero window needs that CA, and its scene makes it (`secure`) once the Vault is known to be there: until
    then openssl is not needed and a CONNECT is refused, so a machine without openssl still captures the bands and
    the Guard review (#908). What a failed start made is removed before it raises."""

    def __init__(self, locale: str):
        outer = self
        self.locale = locale
        self.host = TEXT[locale]["host"]
        self.tmp = Path(tempfile.mkdtemp(prefix="nulavio-capture-tls-"))
        self.tls, self.ca_b64 = None, None

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, body: bytes | None, kind: str = "text/html; charset=utf-8"):
                self.send_response(200 if body else 404)
                self.send_header("Content-Type", kind)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                path = self.path.partition("?")[0]
                if path == "/capture.pac":
                    self.answer(outer.pac().encode(), "application/x-ns-proxy-autoconfig")
                    return
                self.answer(fixture_page(outer.locale, path))

            def do_CONNECT(self):
                if outer.tls is None or self.path != f"{outer.host}:443":
                    self.send_error(403)
                    return
                self.send_response(200, "Connection established")
                self.end_headers()
                self.close_connection = True
                try:
                    tls = outer.tls.wrap_socket(self.connection, server_side=True)
                except (ssl.SSLError, OSError):
                    return
                try:
                    Pages(tls, self.client_address, self.server)
                except (ssl.SSLError, OSError):
                    pass
                finally:
                    tls.close()

            def log_message(self, *_args):
                pass

        class Pages(Handler):  # inside the tunnel: the pages only
            def do_GET(self):
                self.answer(fixture_page(outer.locale, self.path.partition("?")[0]))

            def do_CONNECT(self):
                self.send_error(405)

        try:
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except BaseException:
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise
        self.port = self.server.server_address[1]
        try:
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        except BaseException:  # no thread (a process at its limit): the bound socket and the folder go too
            self.server.server_close()
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise

    def secure(self) -> None:
        """Make the run's test CA and the certificate of the reserved name, for the hero window's profile. If that
        fails, its files go (the CA's key among them, if not yet deleted) and the error goes on to the scene."""
        if self.tls is not None:
            return
        try:
            self.tls, self.ca_b64 = test_tls(self.host, self.tmp)
        except BaseException:
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def site_url(self, path: str) -> str:
        return f"https://{self.host}{path}"

    def pac(self) -> str:
        return (
            f"function FindProxyForURL(url, host) {{ return host === '{self.host}' ? 'PROXY 127.0.0.1:{self.port}' : 'DIRECT'; }}"
        )

    @property
    def pac_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/capture.pac"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)


# -- sessions -----------------------------------------------------------------------------


def capture_prefs(locale: str) -> dict:
    return {
        "layout.css.devPixelsPerPx": str(SCALE),
        "intl.locale.requested": locale,
        "ui.systemUsesDarkTheme": 0,
        "browser.sessionstore.resume_from_crash": False,
    }


def add_prefs(profile_dir: Path, prefs: dict) -> None:
    lines = [f'user_pref("{k}", {harness.Session._js(v)});' for k, v in prefs.items()]
    with open(Path(profile_dir) / "user.js", "a", encoding="utf-8") as handle:
        handle.write("// capture_site.py overlay (disposable profile only)\n" + "\n".join(lines) + "\n")


class CaptureSession(harness.GeckoProfileSession):
    """GeckoProfileSession with the capture prefs (scale, locale) in each disposable profile."""

    def __init__(self, locale: str, name: str):
        super().__init__(name=name)
        self.locale = locale
        self.env["LANG"] = TEXT[locale]["lang"]
        self.prefs = capture_prefs(locale)

    def enable_marionette(self, profile_dir: Path) -> None:  # called by start() on the first profile
        harness.GeckoProfileSession.enable_marionette(profile_dir)
        add_prefs(profile_dir, self.prefs)


def window_png(m) -> bytes:
    m.set_context("chrome")
    m.execute("document.documentElement.removeAttribute('remotecontrol');")
    time.sleep(0.2)
    data = m.send("WebDriver:TakeScreenshot", {"full": False})["value"]
    return base64.b64decode(data)


def set_theme(m, theme: str) -> None:
    m.chrome("Services.prefs.setIntPref('ui.systemUsesDarkTheme', arguments[0]);", [THEMES[theme]])
    time.sleep(0.8)


def show_pages(m, fixtures: Fixtures, locale: str, secure: bool = False) -> None:
    """Three local tabs, the first selected; every other tab (the new tab, Shell pages) closed.

    `secure`: the https://<reserved .example name> pages, for a profile that went through use_test_site()."""
    urls = [(fixtures.site_url if secure else fixtures.url)(p) for p, _ in TEXT[locale]["pages"]]
    chrome_async(
        m,
        """
      const old = [...gBrowser.tabs];
      const tabs = args[0].map(u => gBrowser.addTrustedTab(u));
      gBrowser.selectedTab = tabs[0];
      for (const t of old) gBrowser.removeTab(t);
      await Promise.all(tabs.map(t => new Promise(resolve => {
        const check = () => (t.linkedBrowser.currentURI.spec.startsWith('http') && !t.hasAttribute('busy'))
          ? resolve() : setTimeout(check, 100);
        check();
      })));
      gBrowser.selectedBrowser.focus();
      gURLBar.blur();
    """,
        [urls],
    )
    time.sleep(1.0)


def use_test_site(m, fixtures: Fixtures) -> list[str]:
    """Map the reserved name to the fixture server in this (throwaway) profile only: trust the run's test CA and
    load the proxy script that sends that one host to 127.0.0.1. Returns what was changed, for the manifest."""
    chrome_async(
        m,
        """
      const db = Cc['@mozilla.org/security/x509certdb;1'].getService(Ci.nsIX509CertDB);
      db.addCertFromBase64(args[0], 'C,,');
      Services.prefs.setStringPref('network.proxy.autoconfig_url', args[1]);
      Services.prefs.setIntPref('network.proxy.type', 2);
    """,
        [fixtures.ca_b64, fixtures.pac_url],
    )
    time.sleep(0.5)
    return [
        f"{fixtures.host} (RFC 2606 reserved name) mapped to the capture's page server on 127.0.0.1 in this throwaway "
        "profile only: network.proxy.type 2 with network.proxy.autoconfig_url set to that server's proxy script, which "
        f"sends {fixtures.host} through it (HTTP CONNECT) and every other host DIRECT; set while the profile ran",
        "the profile trusts a throwaway test CA made for this run (two days; its key deleted after signing the "
        f"certificate of {fixtures.host}), added with nsIX509CertDB.addCertFromBase64 while the profile ran",
    ]


# What the window shows, read before each screenshot: every tab's document, the connection's security state,
# the identity box and the address bar's box.
WINDOW_STATE = """(() => {
  const wpl = Ci.nsIWebProgressListener;
  const r = document.getElementById('urlbar').getBoundingClientRect();
  return {
    tabs: gBrowser.visibleTabs.map(t => ({doc: t.linkedBrowser.documentURI?.spec ?? null,
      title: t.linkedBrowser.contentTitle, busy: t.hasAttribute('busy')})),
    selected: gBrowser.visibleTabs.indexOf(gBrowser.selectedTab),
    state: gBrowser.selectedBrowser.securityUI?.state ?? 0,
    flags: {secure: wpl.STATE_IS_SECURE, broken: wpl.STATE_IS_BROKEN, insecure: wpl.STATE_IS_INSECURE,
      overridden: wpl.STATE_CERT_USER_OVERRIDDEN ?? 0},
    identity: document.getElementById('identity-box')?.className ?? null,
    urlbar: {x: r.x, y: r.y, w: r.width, h: r.height},
    notifications: [...(gNotificationBox.allNotifications ?? [])].map(n => n.getAttribute('value')),
  };
})()"""


def check_window(m, fixtures: Fixtures, locale: str) -> dict:
    """Refuse a window whose pages did not load as the .example site over a verified connection: an error page
    (certificate, HTTPS-Only, proxy) keeps the URL in the address bar and would otherwise pass."""
    w = m.chrome(f"return {WINDOW_STATE};")
    want = [(fixtures.site_url(p), title) for p, title in TEXT[locale]["pages"]]
    got = [(tab["doc"], tab["title"]) for tab in w["tabs"]]
    if got != want or w["selected"] != 0 or any(tab["busy"] for tab in w["tabs"]):
        raise RuntimeError(f"the window does not show the test site: {w['tabs']}, selected {w['selected']}")
    f = w["flags"]
    if not w["state"] & f["secure"] or w["state"] & (f["broken"] | f["insecure"] | f["overridden"]):
        raise RuntimeError(f"the connection is not shown as verified: state {w['state']:#x}, identity {w['identity']!r}")
    if "nulavio-guard" in w["notifications"]:
        raise RuntimeError("Guard reports a change in the capture profile")
    print(f"  window: identity {w['identity']!r}, state {w['state']:#x}, address bar x {w['urlbar']['x']:.1f}, "
          f"notifications {w['notifications']}", flush=True)  # fmt: skip
    return w


def lateral(m) -> None:
    applied = chrome_async(m, f"return await {LAYOUT}.apply(window, 'lateral');")
    if "error" in (applied or {}):
        raise RuntimeError(f"layout: {applied}")
    m.chrome("SidebarController.hide?.();")
    time.sleep(0.5)


def dismiss_bars(m) -> None:
    m.chrome("gNotificationBox.removeAllNotifications?.(true);")


def band_state(m) -> dict:
    return m.chrome(f"return {BAND_CUES};")


def transcript_of(state: dict) -> str:
    return " · ".join(c["text"] for c in state["cues"])


def window_transcript(locale: str, band: list[str], titles: list[str], address: str) -> str:
    t = TEXT[locale]
    tabs = [f"«{x}»" for x in titles]
    tab_list = ", ".join(tabs[:-1]) + t["and"] + tabs[-1] if len(tabs) > 1 else tabs[0]
    band_list = t["and"].join(f"«{x}»" for x in band)
    if locale == "pt-BR":
        return f"Na tela: faixa {band_list}; abas {tab_list}; endereço «{address}»."
    return f"On screen: band {band_list}; tabs {tab_list}; address «{address}»."


def guard_transcript(locale: str, title: str, headings: list[str]) -> str:
    cards = ", ".join(f"«{c}»" for c in headings)
    if locale == "pt-BR":
        return f"Na tela: «{title}», com um cartão para cada mudança: {cards}."
    return f"On screen: «{title}», with a card for each change: {cards}."


def screenshot_words(figure: str, locale: str, entry: dict) -> list[str]:
    """Band transcripts are all DOM text. The window and Guard quote the DOM inside fixed narration.
    Check every word if the saved sentence doesn't match the capture's format."""
    transcript = entry.get("transcript", "")
    fields = None
    if figure == "fig-1" and locale in TEXT:
        # scene_protected checks for two cues; check_window verifies every fixture tab.
        template = window_transcript(locale, ["{}"] * 2, ["{}"] * len(TEXT[locale]["pages"]), "{}")
        fields = transcript_fields(transcript, template)
    elif figure == "fig-5" and locale in TEXT:
        # The headings inside the quotes are joined only by punctuation.
        fields = transcript_fields(transcript, guard_transcript(locale, "{}", ["{}"]))
    words = fields if fields is not None else [transcript]
    # These fields are copied directly from the browser as well, even when stored separately from the transcript.
    return [*words, *entry.get("cards", []), *entry.get("band_data", {}).values(), entry.get("identity_box") or ""]


# -- image output -------------------------------------------------------------------------


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ValueError("not a PNG")
    return struct.unpack(">II", png[16:24])


class Output:
    """What the capture step leaves: each screenshot as it came, and what to cut from it (in CSS px)."""

    def __init__(self, raw: Path):
        self.raw = raw
        self.entries: list[dict] = []
        self.figures: dict = {}

    def save(self, png: bytes, name: str, crop_css: dict | None, meta: dict, strip: dict | None = None) -> None:
        file = hashlib.sha256(png).hexdigest()[:20] + ".png"  # one screenshot is cut several times
        if not (self.raw / file).exists():
            (self.raw / file).write_bytes(png)
        entry = {"name": name, "raw": file, "crop_css": crop_css, "strip": strip, "meta": meta,
                 "date": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}  # fmt: skip
        self.entries = [e for e in self.entries if e["name"] != name] + [entry]
        print(f"  {name}", flush=True)

    def figure(self, key: str, locale: str, **fields) -> None:
        self.figures.setdefault(key, {})[locale] = fields


def union(*rects) -> dict:
    rects = [r for r in rects if r]
    x0, y0 = min(r["x"] for r in rects), min(r["y"] for r in rects)
    x1, y1 = max(r["x"] + r["w"] for r in rects), max(r["y"] + r["h"] for r in rects)
    pad = 4
    return {"x": max(0, x0 - pad), "y": max(0, y0 - pad), "w": x1 - x0 + 2 * pad, "h": y1 - y0 + 2 * pad}


def capture_band(out: Output, m, state_key: str, locale: str, meta: dict, width: int = 1280, height: int = 800) -> str:
    """C2: #nulavio-band in this window, both themes, full band and the narrow crop."""
    m.set_context("chrome")
    m.send("WebDriver:SetWindowRect", {"width": width, "height": height})
    time.sleep(0.8)
    transcript = None
    for theme in THEMES:
        set_theme(m, theme)
        state = band_state(m)
        if state is None:
            raise RuntimeError("no band in this window")
        transcript = transcript_of(state)
        png = window_png(m)
        base = {**meta, "figure": "fig-2", "state": state_key, "locale": locale, "theme": theme,
                "viewport_css": [width, height], "transcript": transcript, "band_data": state["data"]}  # fmt: skip
        out.save(png, f"band-{state_key}-{locale}-{theme}", state["band"], base)
        # Narrow variants (<48rem) are crops of the same shot: the identity and protection cues, and, where
        # the state has a seal at the row's far end, that seal as a second crop (never composited). Their
        # transcript is the whole band's, which they show only part of.
        part = {**base, "transcript_of": "the whole band"}
        out.save(png, f"band-{state_key}-crop-{locale}-{theme}", union(state["identity"], state["protection"]), part)
        seal = SEALS.get(state_key)
        if seal:
            rect = next((c["rect"] for c in state["cues"] if seal in c["kind"].split()), None)
            if rect is None:
                raise RuntimeError(f"no visible {seal} in the band")
            out.save(png, f"band-{state_key}-seal-{locale}-{theme}", union(rect), part)
    # The landing's strip, from a narrower window: there the band has a row to itself in every state, so the
    # states share its height. Compose gives the states of one language and theme one width; `cues` is what
    # must be inside the cut and `align` the side of the band they are on.
    m.send("WebDriver:SetWindowRect", {"width": STRIP_WINDOW[0], "height": STRIP_WINDOW[1]})
    time.sleep(0.8)
    for theme in THEMES:
        set_theme(m, theme)
        state = band_state(m)
        size = m.chrome("return [innerWidth, innerHeight];")
        seal = SEALS.get(state_key)
        cues = [state["identity"], state["protection"]]
        if seal:  # the seal sits at the far end of the row
            cues = [c["rect"] for c in state["cues"] if seal in c["kind"].split()]
        if not cues or not all(cues):
            raise RuntimeError("the band does not show what its strip is cut around")
        base = {**meta, "figure": "fig-2", "state": state_key, "locale": locale, "theme": theme,
                "viewport_css": size, "transcript": transcript_of(state), "transcript_of": "the whole band",
                "band_data": state["data"]}  # fmt: skip
        out.save(window_png(m), f"band-{state_key}-strip-{locale}-{theme}", None, base,
                 strip={"cues": cues, "band": state["band"], "align": "end" if seal else "start"})  # fmt: skip
    set_theme(m, "light")
    out.figure(f"band-{state_key}", locale, transcript=transcript, port=meta.get("port"))
    return transcript


# -- scenes -------------------------------------------------------------------------------


def scene_first_profile(out: Output, locale: str, fixtures: Fixtures, meta: dict) -> None:
    """The plain first profile (no password) and a private window from it: C2a, C2d."""
    s = CaptureSession(locale, TEXT[locale]["first"])
    try:
        m = s.start()
        time.sleep(2)
        lateral(m)
        dismiss_bars(m)
        show_pages(m, fixtures, locale)
        capture_band(out, m, "personal", locale, {**meta, "port": fixtures.port, "profile": "first (plain)"})
        before = set(m.window_handles())
        m.chrome("OpenBrowserWindow({private: true});")
        if not harness.wait_until(lambda: set(m.window_handles()) - before, 15):
            raise RuntimeError("no private window")
        private = (set(m.window_handles()) - before).pop()
        m.switch_to(private)
        harness.wait_until(lambda: m.chrome("return !!document.querySelector('#nulavio-band .nv-band-row');"), 15)
        m.navigate(fixtures.url(TEXT[locale]["pages"][2][0]))
        time.sleep(1)
        if m.chrome("return document.querySelector('#nulavio-band .nv-band-row').dataset.private;") != "true":
            raise RuntimeError("the band does not say this window is private")
        capture_band(out, m, "private", locale, {**meta, "port": fixtures.port, "profile": "first (plain), private window"})
    finally:
        s.cleanup()


def scene_protected(out: Output, locale: str, fixtures: Fixtures, meta: dict) -> bool:
    """C1 and C2b: a protected profile on a real gocryptfs volume, unlocked, in its own instance."""
    t = TEXT[locale]
    s = CaptureSession(locale, t["first"])
    try:
        m = s.start()
        time.sleep(2)
        caps = chrome_async(m, f"return await {VAULT}.NulavioVault.capabilities();")
        if not (caps.get("storage") and caps.get("sodium")):
            print(f"  Vault unavailable here: {caps}", flush=True)
            return False
        fixtures.secure()  # only now: without openssl this scene fails alone, and the others still run
        body = f"""
          const V = {VAULT};
          const SPS = ChromeUtils.importESModule('resource:///modules/profiles/SelectableProfileService.sys.mjs').SelectableProfileService;
          const {{id}} = await V.NulavioVault.createProtected(
            {{name: args[1], templateId: 'banking', keyring: false, password: args[0]}});
          const path = (await SPS.getProfile(id)).path;
          await V.vaultHelper({{op: 'unlock', path, method: 'password', secret: args[0]}});
          return {{id, path}};
        """
        made = chrome_async(m, body, ["synthetic capture password, throwaway volume", t["bank"]])
        path = Path(made["path"])
        harness.GeckoProfileSession.enable_marionette(path)
        add_prefs(path, s.prefs)
        launched = chrome_async(m, f"return {PROFILES}.switchTo(args[0]);", [made["id"]])
        if launched != {"action": "launched"}:
            raise RuntimeError(f"switchTo: {launched}")
        child = harness.GeckoProfileSession.connect(path)
        try:
            if not harness.wait_until(lambda: t["bank"] in transcript_of(band_state(child) or {"cues": []}), 20):
                raise RuntimeError("the protected profile's band did not appear")
            time.sleep(2)
            notes = child.chrome("return [...(gNotificationBox.allNotifications ?? [])].map(n => n.getAttribute('value'));")
            print(f"  notifications at start: {notes}", flush=True)
            if "nulavio-guard" in notes:  # before dismiss_bars, which would hide it
                raise RuntimeError("Guard reports a change in the new protected profile")
            changes = use_test_site(child, fixtures)
            meta = {**meta, "host": fixtures.host, "profile_changes": changes}
            lateral(child)
            dismiss_bars(child)
            show_pages(child, fixtures, locale, secure=True)
            child.set_context("chrome")
            child.send("WebDriver:SetWindowRect", {"width": 1366, "height": 768})
            time.sleep(1)
            for theme in THEMES:
                set_theme(child, theme)
                window = check_window(child, fixtures, locale)
                state = band_state(child)
                if len(state["cues"]) != 2:  # the profile and its protection, nothing else (no seal, no warning)
                    raise RuntimeError(f"the band shows more than the profile and its protection: {transcript_of(state)}")
                screen = child.chrome(
                    "return {tabs: gBrowser.visibleTabs.map(t => t.label), selected: gBrowser.selectedTab.label,"
                    " address: gURLBar.inputField.value, size: [innerWidth, innerHeight]};"
                )
                band = [c["text"] for c in state["cues"]]
                transcript = window_transcript(locale, band, screen["tabs"], screen["address"])
                if "127.0.0.1" in transcript or "localhost" in transcript:
                    raise RuntimeError(f"loopback on screen: {transcript}")
                png = window_png(child)
                base = {**meta, "figure": "fig-1", "state": "protected-unlocked", "locale": locale, "theme": theme,
                        "viewport_css": screen["size"], "port": fixtures.port, "transcript": transcript,
                        "band_data": state["data"], "profile": "protected (gocryptfs volume, unlocked by password)",
                        "identity_box": window["identity"]}  # fmt: skip
                out.save(png, f"window-{locale}-{theme}", None, base)
                # The phone crop (the landing below 520 px): the window's top-left corner, the band, the first
                # toolbar buttons and the tab list, ending CORNER_GAP css px left of the address bar.
                corner = {"x": 0, "y": 0, "w": min(CORNER[0], int(window["urlbar"]["x"]) - CORNER_GAP), "h": CORNER[1]}
                out.save(png, f"window-corner-{locale}-{theme}", corner,
                         {**base, "crop_note": f"top-left corner, ends {CORNER_GAP} css px left of the address bar",
                          "transcript_of": "the whole window"})  # fmt: skip
            # The narrow variant (<48rem) is a crop of a smaller window, so the sample page sits next to the
            # tab list: band, address bar, tabs and the page's title all fit in the crop the alt text describes.
            child.send("WebDriver:SetWindowRect", {"width": 900, "height": 640})
            time.sleep(1)
            for theme in THEMES:
                set_theme(child, theme)
                size = child.chrome("return [innerWidth, innerHeight];")
                base = {**base, "theme": theme, "viewport_css": size}
                part = {**base, "transcript_of": "the whole window"}
                out.save(window_png(child), f"window-crop-{locale}-{theme}", WINDOW_CROP, part)
            set_theme(child, "light")
            out.figure("fig-1", locale, transcript=transcript, port=fixtures.port, state="protected-unlocked")
            capture_band(out, child, "protected", locale, {**meta, "port": fixtures.port, "profile": "protected, unlocked"})
        finally:
            child.quit()
        return True
    finally:
        s.cleanup()


def scene_temporary(out: Output, locale: str, fixtures: Fixtures, meta: dict) -> None:
    """C2c: a temporary profile made by the build's own tools, started as its own instance."""
    s = CaptureSession(locale, TEXT[locale]["first"])
    engine = None
    try:
        s.start()
        tools = Path(s.engine.path).parent / "nulavio-tools" / "bin" / "nulavio"
        made = subprocess.run(
            [str(tools), "temporary", "api"], input=json.dumps({"op": "create"}), env=s.env,
            capture_output=True, text=True, timeout=60, check=True,
        )  # fmt: skip
        path = Path(json.loads(made.stdout)["path"])
        harness.GeckoProfileSession.enable_marionette(path)
        add_prefs(path, s.prefs)
        engine = subprocess.Popen(
            [str(s.engine.path), "--profile", str(path)], env=s.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
        m = harness.GeckoProfileSession.connect(path, engine)
        try:
            harness.wait_until(lambda: m.chrome("return !!document.querySelector('#nulavio-band .nv-band-row');"), 20)
            time.sleep(2)
            if m.chrome("return document.querySelector('#nulavio-band .nv-band-row').dataset.temporary;") != "true":
                raise RuntimeError("the band does not say this profile is temporary")
            lateral(m)
            dismiss_bars(m)
            show_pages(m, fixtures, locale)
            capture_band(
                out, m, "temporary", locale, {**meta, "port": fixtures.port, "profile": "temporary (nulavio-tools temporary api)"}
            )
        finally:
            m.quit()
    finally:
        if engine is not None:
            try:
                engine.wait(timeout=30)
            except subprocess.TimeoutExpired:
                engine.kill()
        s.cleanup()


def scene_guard(out: Output, locale: str, meta: dict, theme: str) -> None:
    """C3: the Guard review document after changes made while the profile was closed.

    Each theme gets its own session started in that theme: switching the system theme while the page
    is open leaves its secondary buttons with the light background (seen on 2026-11-04), which is not
    what someone who uses the dark theme sees."""
    s = CaptureSession(locale, TEXT[locale]["first"])
    s.prefs["ui.systemUsesDarkTheme"] = THEMES[theme]
    try:
        m = s.start()
        record = s.profile_dir / "nulavio-guard.json"
        if not harness.wait_until(record.exists, timeout=30):
            raise RuntimeError("no Guard record")
        s.stop()
        with open(s.profile_dir / "prefs.js", "a", encoding="utf-8") as prefs_js:
            prefs_js.write('user_pref("network.proxy.type", 1);\nuser_pref("network.proxy.http", "127.0.0.1");\n')
        with open(s.profile_dir / "user.js", "a", encoding="utf-8") as user_js:
            user_js.write('user_pref("browser.safebrowsing.malware.enabled", false);\n')
        hosts = Path(s.env["HOME"]) / ".mozilla" / "native-messaging-hosts"
        hosts.mkdir(parents=True, exist_ok=True)
        manifest = {"name": "net.nulavio.guard_test", "description": "test", "path": "/usr/bin/true",
                    "type": "stdio", "allowed_extensions": ["x@y"]}  # fmt: skip
        (hosts / "net.nulavio.guard_test.json").write_text(json.dumps(manifest))
        if shutil.which("certutil") and shutil.which("openssl"):
            ca = s.tmp / "ca"
            ca.mkdir()
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2",
                 "-subj", "/CN=Nulavio Guard Test CA", "-keyout", str(ca / "key.pem"), "-out", str(ca / "ca.pem")],
                check=True, capture_output=True,
            )  # fmt: skip
            subprocess.run(
                ["certutil", "-A", "-d", f"sql:{s.profile_dir}", "-n", "Nulavio Guard Test CA", "-t", "C,,",
                 "-i", str(ca / "ca.pem")], stdin=subprocess.DEVNULL, check=True, capture_output=True,
            )  # fmt: skip
            (ca / "key.pem").unlink()
        m = s.restart()
        bar = "const n = gNotificationBox.getNotificationWithValue('nulavio-guard'); return n ? n.messageText.textContent : '';"
        if not harness.wait_until(lambda: "Nulavio Guard" in m.chrome(bar), timeout=30):
            raise RuntimeError("no Guard bar")
        shell = m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")
        m.navigate(shell + "guard/review.html")
        if not harness.wait_until(lambda: m.execute("return document.documentElement.dataset.ready === 'true';"), 15):
            raise RuntimeError("review page not ready")
        m.chrome("gNotificationBox.getNotificationWithValue('nulavio-guard')?.close();")
        for target, label in ((800, "800"), (390, "narrow")):
            for _ in range(4):  # size the window so the document's viewport is `target` CSS px, or as close as it goes
                inner = m.execute("return document.documentElement.clientWidth;")
                if inner == target:
                    break
                rect = m.send("WebDriver:GetWindowRect")
                rect = rect.get("value", rect)
                m.send("WebDriver:SetWindowRect", {"width": rect["width"] + target - inner, "height": 900})
                time.sleep(0.6)
            dark = m.execute("return matchMedia('(prefers-color-scheme: dark)').matches;")
            if dark != (theme == "dark"):
                raise RuntimeError(f"the review page does not follow the {theme} theme")
            page = m.execute(
                "const cards = [...document.querySelectorAll('#findings > li')];"
                "const last = cards.at(-1).getBoundingClientRect();"
                "return {title: document.getElementById('headline').textContent.trim(),"
                " cards: cards.map(li => li.querySelector('h2').textContent.trim()),"
                " bottom: last.bottom + scrollY, width: document.documentElement.clientWidth,"
                " details: document.querySelector('details.why').open};"
            )
            if page["details"]:
                raise RuntimeError("the limits section is open")
            png = m.screenshot_png(full=True)
            px_w, px_h = png_size(png)
            crop = {"x": 0, "y": 0, "w": px_w / SCALE, "h": min(px_h / SCALE, page["bottom"] + 8)}
            transcript = guard_transcript(locale, page["title"], page["cards"])
            base = {**meta, "figure": "fig-5", "state": "guard-review", "locale": locale, "theme": theme,
                    "viewport_css": [page["width"], 900], "transcript": transcript, "port": None,
                    "capture": "document (content), not the window; session started in this theme"}  # fmt: skip
            out.save(png, f"guard-review-{locale}-{label}-{theme}", crop, base)
        out.figure("fig-5", locale, transcript=transcript, port=None, cards=page["cards"])
    finally:
        s.cleanup()


# -- main ---------------------------------------------------------------------------------


def build_info(engine_path: Path) -> dict:
    ini = configparser.ConfigParser()
    ini.read(engine_path.parent / "application.ini")
    return {"buildid": ini["App"]["BuildID"], "version": ini["App"]["Version"], "vendor": ini["App"]["Vendor"]}


LEFT_OUT = "failed; the message is in the capture's log"


def left_out_reason(label: str, error: BaseException) -> str:
    """What the record says of a scene that failed: the scene, the exception's type and a fixed reason. The record
    goes into the served manifest, possibly composed on another machine than the capture's, and a message can hold
    a path (a home folder, a user or host name, with spaces in it or not) or the browser's words; the whole
    message is in the capture's log only (#908)."""
    return f"{label}: {type(error).__name__}: {LEFT_OUT}"


def run_dir(artifacts: Path) -> Path:
    """A directory for one capture run under ``artifacts``, named by its start and a random part."""
    return artifacts / RAW / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"


def capture(raw: Path, locales: list[str], only: set[str]) -> int:
    """Step 1: run the scenes, leave the screenshots and ``captures.json`` in ``raw``, a directory this run
    makes: never one that exists, so two runs never write over or delete each other's. No Pillow, no git."""
    engine = harness.nulavio_engine()
    if engine is None:
        print("needs the Nulavio build (NULAVIO_ENGINE)", file=sys.stderr)
        return 2
    info = build_info(Path(engine.path))
    shell = shell_provenance.packaged(Path(engine.path).parent / "browser" / "omni.ja")
    try:
        raw.mkdir(parents=True)
    except FileExistsError:
        raise SystemExit(f"{raw} exists: each capture writes to a directory of its own") from None
    print(f"capture directory: {raw}", flush=True)
    out = Output(raw)
    argv = ["--locales", *locales, "--only", ",".join(sorted(only))]
    # The container is named only when the runner says which one it is: another image has other fonts and tools.
    image = os.environ.get("NULAVIO_INTEGRATION_IMAGE", "")
    if Path("/run/.containerenv").exists():
        where = f", in ci/containers/{image}" if re.fullmatch(r"[a-z0-9-]+", image) else ", in a container"
    else:
        where = ""
    meta = {"harness": f"tests/lib/harness.GeckoProfileSession (throwaway HOME, headless){where}"}
    left_out: list[str] = []

    def write(complete: bool) -> None:
        # Written after each scene, so a run that stops keeps what it made; `complete` only once every scene it
        # was asked for has been tried, and compose refuses a record without it (a run stopped between languages).
        record = {"schema": 2, "shell": shell, "harness": meta["harness"], "buildid": info["buildid"], "firefox": info["version"],
                  "args": argv, "scale": SCALE, "complete": complete,
                  "dom_changes": DOM_CHANGES, "left_out": left_out, "figures": out.figures, "entries": out.entries}  # fmt: skip
        (raw / "captures.json").write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    def run(label: str, scene, *scene_args) -> None:
        entries, figures = list(out.entries), {k: dict(v) for k, v in out.figures.items()}
        try:
            if scene(*scene_args) is False:
                left_out.append(f"{label}: not available in this environment")
        except Exception as e:  # a figure that cannot be made real is left out, never faked
            left_out.append(left_out_reason(label, e))
            print(f"  {label} left out: {e}", flush=True)  # the whole message, in this machine's log only
            out.entries, out.figures = entries, figures  # nor half made: what it saved before failing goes too
        write(complete=False)

    for locale in locales:
        print(f"[{locale}]", flush=True)
        fixtures = Fixtures(locale)
        try:
            if "bands" in only:
                run(f"bands {locale}", scene_first_profile, out, locale, fixtures, meta)
                run(f"band-temporary {locale}", scene_temporary, out, locale, fixtures, meta)
            if "window" in only:
                run(f"fig-1 {locale}", scene_protected, out, locale, fixtures, meta)
            if "guard" in only:
                for theme in THEMES:
                    run(f"fig-5 {locale} {theme}", scene_guard, out, locale, meta, theme)
        finally:
            fixtures.close()
    write(complete=True)
    print(f"{len(out.entries)} cuts; left out: {left_out}")
    return 1 if left_out else 0


# -- compose (host) -----------------------------------------------------------------------


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def strip_boxes(entries: list[dict]) -> dict[str, dict]:
    """The strip crops, in CSS px: the states of one language and theme get one width and the band's height.

    One width for the three is only known from the three: a language and theme of which this run has fewer (a run
    of ``--only window`` or ``--only bands``, or one that could not reach a state) gets no strip, and the three
    of an earlier run of the same build stay as they are."""
    groups: dict[tuple, list[dict]] = {}
    for e in entries:
        if e.get("strip") and e["meta"]["state"] in STRIP_STATES:
            groups.setdefault((e["meta"]["locale"], e["meta"]["theme"]), []).append(e)
    boxes = {}
    for key, group in groups.items():
        states = sorted(e["meta"]["state"] for e in group)
        if states != sorted(STRIP_STATES):
            print(f"  {key}: strips of {states} only, not cut; the three come from one run (--only window,bands)", flush=True)
            continue
        spans = {
            e["name"]: (min(c["x"] for c in e["strip"]["cues"]), max(c["x"] + c["w"] for c in e["strip"]["cues"])) for e in group
        }
        # A temporary or private band adds a dashed lower edge (1.5 px) to the same row: every strip is cut at
        # the row's height, the lowest band's, and the cues must lie inside it.
        height = min(e["strip"]["band"]["h"] for e in group)
        low = [
            e["name"]
            for e in group
            if any(
                c["y"] < e["strip"]["band"]["y"] or c["y"] + c["h"] > e["strip"]["band"]["y"] + height for c in e["strip"]["cues"]
            )
        ]
        if low:
            raise SystemExit(f"{key}: cues below the band's common height of {height} px in {low}; the strips are not cut")
        width = max(right - left for left, right in spans.values()) + 2 * STRIP_PAD
        for e in group:
            (left, right), band = spans[e["name"]], e["strip"]["band"]
            x = left - STRIP_PAD if e["strip"]["align"] == "start" else right + STRIP_PAD - width
            # Where the band's own edge is nearer than the pad, the cut stops at the edge: it never leaves the band.
            x = min(max(band["x"], x), band["x"] + band["w"] - width)
            boxes[e["name"]] = {"x": x, "y": band["y"], "w": width, "h": height}
    return boxes


def encode(image) -> tuple[bytes, bytes]:
    """The PNG master and the lossless WebP of one picture."""
    master, webp = io.BytesIO(), io.BytesIO()
    image.save(master, "PNG", optimize=True)
    image.save(webp, "WEBP", lossless=True, quality=100, method=6)
    return master.getvalue(), webp.getvalue()


def cut_entries(files: list[dict], picture) -> tuple[list[dict], dict[str, tuple[bytes, bytes]]]:
    """The landing's cuts (CUTS) of the composed pictures in `files`: their manifest entries and their bytes.

    `picture(entry)` gives a composed picture as a Pillow image. A cut keeps what its picture's entry says (the
    commit, the build, the date, what was read from the window) and adds which picture it is a rectangle of. Its
    transcript is the whole picture's, which can name what the cut leaves out (the other findings of the Guard
    review): `transcript_of` says whose it is, as the capture says it of a crop of the band or the window."""
    by_name = {f["file"]: f for f in files}
    entries, staged = [], {}
    for pattern, (source, boxes) in CUTS.items():
        for locale, box in boxes.items():
            for theme in THEMES:
                parent = by_name.get(source.format(locale=locale, theme=theme) + ".webp")
                if parent is None:
                    continue
                name, scale, rule = pattern.format(locale=locale, theme=theme), parent["scale"], box
                if rule["w"] is None:  # to this picture's right edge, in CSS px (a whole number stays one)
                    width = parent["width"] / scale - rule["x"]
                    rule = {**rule, "w": int(width) if float(width).is_integer() else width}
                left, top = round(rule["x"] * scale), round(rule["y"] * scale)
                rect = (left, top, left + round(rule["w"] * scale), top + round(rule["h"] * scale))
                if rect[0] < 0 or rect[1] < 0 or rect[2] > parent["width"] or rect[3] > parent["height"]:
                    raise SystemExit(f"{name}: the cut {rule} leaves {parent['file']} ({parent['width']}x{parent['height']} px)")
                image = picture(parent).convert("RGB").crop(rect)
                master, data = encode(image)
                staged[name] = (master, data)
                origin = parent["crop_css"] or {"x": 0, "y": 0}
                entries.append({
                    **parent,
                    "file": f"{name}.webp",
                    "master": f"docs/design/screenshots/site/{name}.png",
                    "cut_of": parent["file"],
                    **({"transcript_of": parent["file"]} if "transcript" in parent else {}),
                    "crop_css": {"x": origin["x"] + rule["x"], "y": origin["y"] + rule["y"], "w": rule["w"], "h": rule["h"]},
                    "width": image.width,
                    "height": image.height,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "bytes": len(data),
                })  # fmt: skip
    return entries, staged


def manifest_text(manifest: dict) -> str:
    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    # A failed scene can include text returned by the browser in its exception message.
    seen = []
    for reason in manifest.get("not_captured", []):
        if reason not in NOT_ATTEMPTED:
            label, _, detail = reason.partition(": ")
            if detail != "not available in this environment":
                seen.append(detail or label)
    for key, locales in manifest.get("figures", {}).items():
        for locale, entry in locales.items():
            seen.extend(screenshot_words(key, locale, entry))
    for entry in manifest["files"]:
        seen.extend(screenshot_words(entry.get("figure", ""), entry.get("locale", ""), entry))
    for private in personal_values(text, seen, str(Path.home()), os.environ.get("USER", ""), os.uname().nodename):
        raise SystemExit(f"manifest would contain a personal value ({private!r}); not written")
    return text


def cut() -> int:
    """Cut the landing's cuts again from the composed pictures in the tree, without a capture: the pictures are
    lossless, so a rectangle of one is the same pixels as that rectangle of its screenshot."""
    with exclusive(SHOTS):  # one run at a time, from reading the manifest to writing it
        return cut_locked()


def cut_locked() -> int:
    from PIL import Image

    manifest_path = SHOTS / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sources = [f for f in manifest["files"] if "cut_of" not in f]
    entries, staged = cut_entries(sources, lambda entry: Image.open(SHOTS / entry["file"]))
    made = {e["file"] for e in entries}
    manifest["files"] = sorted([f for f in manifest["files"] if f["file"] not in made] + entries, key=lambda f: f["file"])
    publishing: dict[Path, bytes] = {}
    for name, (master, data) in staged.items():
        publishing[MASTERS / f"{name}.png"], publishing[SHOTS / f"{name}.webp"] = master, data
    publishing[manifest_path] = manifest_text(manifest).encode("utf-8")
    publish(publishing)
    for entry in entries:
        print(f"  {entry['file']} {entry['width']}x{entry['height']} of {entry['cut_of']}", flush=True)
    return 0


def kept_files(old_files: list[dict], names: set[str], old_build: str | None, build: str) -> list[dict]:
    """The entries of the earlier set that stay beside a run that makes `names`: every one the run does not make
    again, less the landing's cuts of a picture it makes again (those follow their picture: cut_entries makes them
    again from this run's). What stays must be of this run's build, or nothing is composed."""
    kept = [f for f in old_files if f["file"] not in names and f.get("cut_of") not in names]
    if kept and old_build != build:
        # The manifest names one build for every capture, and the pages print it.
        raise SystemExit(f"this run leaves {len(kept)} captures of build {old_build} in place: capture the whole set")
    return kept


NAME = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")  # a file name of words and hyphens: no separator, no dot
RAW_FILE = re.compile(r"[0-9a-f]{20}\.png")


def compose(raw: Path) -> int:
    """Step 2: cut and encode what the capture left, into the tree, and write the manifest.

    Nothing in the tree changes until every cut is made: a capture that cannot be composed whole leaves the
    set as it was. One run at a time: a second one, which would merge against the same manifest, stops."""
    SHOTS.mkdir(parents=True, exist_ok=True)
    with exclusive(SHOTS):
        return compose_locked(raw)


def compose_locked(raw: Path) -> int:
    from PIL import Image  # here, not at the top: the capture step runs where Pillow is not installed

    record = json.loads((raw / "captures.json").read_text(encoding="utf-8"))
    if record.get("complete") is not True:
        raise SystemExit("captures.json: the capture stopped before it tried every scene it was asked for; capture again")
    scale = record["scale"]
    for e in record["entries"]:  # names become paths in the tree: only the shapes the capture step writes
        if not NAME.fullmatch(e["name"]) or not RAW_FILE.fullmatch(e["raw"]):
            raise SystemExit(f"captures.json: not a capture's name or file: {e['name']!r}, {e['raw']!r}")
    # The commit is the one the package's Shell was synced from, and only while this checkout assembles the
    # same Shell: a compose on a later checkout whose Shell changed stamps nothing.
    shell = shell_provenance.validate(record.get("shell"))
    if shell_provenance.assembled() != shell["sha256"]:
        raise SystemExit("the Shell this checkout assembles is not the captured package's; compose where it is the same")
    try:
        commit = git("rev-parse", "--verify", "--short=7", shell["commit"] + "^{commit}")
    except subprocess.CalledProcessError:
        raise SystemExit(f"the package's commit {shell['commit']} is not in this repository; fetch it first") from None
    clean = shell["worktree_clean"]
    manifest_path = SHOTS / "manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    strips = strip_boxes(record["entries"])
    entries = [e for e in record["entries"] if not e.get("strip") or e["name"] in strips]  # the landing's states only
    names = {e["name"] + ".webp" for e in entries}
    kept = kept_files(old.get("files", []), names, old.get("buildid"), record["buildid"])
    files, staged, images = [], {}, {}
    for e in entries:
        image = Image.open(raw / e["raw"]).convert("RGB")
        crop = strips.get(e["name"], e["crop_css"])
        if crop:
            # The size is rounded once, not each edge: strips of one CSS width get one pixel width wherever they start.
            left, top = round(crop["x"] * scale), round(crop["y"] * scale)
            box = (left, top, left + round(crop["w"] * scale), top + round(crop["h"] * scale))
            if box[0] < 0 or box[1] < 0 or box[2] > image.width or box[3] > image.height:
                raise SystemExit(f"{e['name']}: the cut {crop} leaves the screenshot ({image.width}x{image.height} px)")
            image = image.crop(box)
        name = e["name"]
        master, data = encode(image)
        staged[name] = (master, data)
        images[f"{name}.webp"] = image
        files.append({
            "file": f"{name}.webp",
            "master": f"docs/design/screenshots/site/{name}.png",
            "commit": commit,
            "worktree_clean": clean,
            "buildid": record["buildid"],
            "firefox": record["firefox"],
            "script": "scripts/site/capture_site.py",
            "args": record["args"],
            **e["meta"],
            "scale": scale,
            "crop_css": crop,
            "width": image.width,
            "height": image.height,
            "dom_changes": record["dom_changes"],
            "date": e["date"],
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        })  # fmt: skip
        print(f"  {name}.webp {image.width}x{image.height} {len(data) // 1024} KiB", flush=True)
    # The landing's cuts follow the pictures they are cut from: made again from this run's, kept with a kept one.
    cuts, cut_bytes = cut_entries(files, lambda entry: images[entry["file"]])
    kept = [f for f in kept if f["file"] not in {c["file"] for c in cuts}]
    files += cuts
    staged.update(cut_bytes)
    figures = {key: dict(by_locale) for key, by_locale in old.get("figures", {}).items()} if kept else {}
    for key, by_locale in record["figures"].items():  # a run of one language keeps the other's words
        figures.setdefault(key, {}).update(by_locale)
    manifest = {
        "schema": 1,
        "commit": commit,
        "worktree_clean": clean,
        "buildid": record["buildid"],
        "firefox": record["firefox"],
        "script": "scripts/site/capture_site.py",
        "args": record["args"],
        "harness": record["harness"],
        "dom_changes": record["dom_changes"],
        "not_captured": [*NOT_ATTEMPTED, *record["left_out"]],
        "figures": figures,
        "files": sorted(kept + files, key=lambda f: f["file"]),
    }
    text = manifest_text(manifest)
    MASTERS.mkdir(parents=True, exist_ok=True)
    publishing: dict[Path, bytes] = {}
    for name, (master, data) in staged.items():
        publishing[MASTERS / f"{name}.png"], publishing[SHOTS / f"{name}.webp"] = master, data
    publishing[manifest_path] = text.encode("utf-8")
    publish(publishing)
    listed = {f["file"] for f in manifest["files"]}
    for stale in sorted(SHOTS.glob("*.webp")):  # a capture the set no longer has (a renamed state) is not served
        if stale.name not in listed:
            stale.unlink()
            (MASTERS / f"{stale.stem}.png").unlink(missing_ok=True)
            print(f"  removed {stale.name}", flush=True)
    print(f"{len(files)} files; left out: {record['left_out']}")
    return 1 if record["left_out"] else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["compose"]:
        parser = argparse.ArgumentParser(prog="capture_site.py compose", description="Cut and encode a capture into the tree.")
        parser.add_argument("raw", type=Path, help="the run directory the capture printed (site-shots/<run>/)")
        return compose(parser.parse_args(argv[1:]).raw)
    if argv[:1] == ["cut"]:
        argparse.ArgumentParser(prog="capture_site.py cut", description=cut.__doc__).parse_args(argv[1:])
        return cut()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--locales", nargs="+", default=["pt-BR", "en-US"], choices=sorted(TEXT))
    parser.add_argument("--only", default="window,bands,guard", help="comma list of: window, bands, guard")
    args = parser.parse_args(argv)
    only = set(args.only.split(","))
    if not only or not only <= SCENES:
        parser.error(f"--only: {sorted(only - SCENES)} not among {sorted(SCENES)}")
    with tempfile.TemporaryDirectory(prefix="nulavio-shots-") as tmp:
        status = capture(Path(tmp) / RAW, args.locales, only)
        if status == 2:
            return 2
        return compose(Path(tmp) / RAW) or status


if __name__ == "__main__":
    raise SystemExit(main())
