"""Passwords on the Nulavio build (S17): provider chooser (flows B, H) and look-alike login warning (flow D).

Artificial data only: one throwaway login for a fixture site, served from
127.0.0.1 under two names (the real one and a look-alike) through the engine's
own local-domains pref, test profile only. Installing the pinned Proton Pass
from addons.mozilla.org runs only with NULAVIO_NETWORK_TESTS=1.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
import settings_page
from marionette import MarionetteError

PASSWORDS = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioPasswords.sys.mjs")'
REAL, FAKE = "paypal.example", "paypa1.example"
PRIMARY = "artificial-primary-1"  # a throwaway profile's Primary Password (test_07)
TOKEN = "const token = Cc['@mozilla.org/security/internalkeytoken;1'].createInstance(Ci.nsIPKCS11Token);"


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
        raise AssertionError(result["error"])
    return result["ok"]


@unittest.skipUnless(harness.nulavio_engine(), "the Nulavio build's Shell (NULAVIO_ENGINE)")
class PasswordsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        port = cls.server.port
        cls.real = f"http://{REAL}:{port}"
        cls.fake = f"http://{FAKE}:{port}"
        # Test profile only: both names reach the fixture server; HTTPS-Only exceptions for them.
        chrome_async(
            cls.m,
            "Services.prefs.setStringPref('network.dns.localDomains', args[2]);"
            "for (const origin of [args[0], args[1]]) {"
            " const p = Services.scriptSecurityManager.createContentPrincipalFromOrigin(origin);"
            " Services.perms.addFromPrincipal(p, 'https-only-load-insecure', Ci.nsIPermissionManager.ALLOW_ACTION); }"
            "const info = Cc['@mozilla.org/login-manager/loginInfo;1'].createInstance(Ci.nsILoginInfo);"
            "info.init(args[0], args[0], null, 'tester', 'artificial-pass-1', 'username', 'password');"
            "await Services.logins.addLoginAsync(info); return true;",
            [cls.real, cls.fake, f"{REAL},{FAKE}"],
        )
        cls.base = cls.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")
        cls.shots = harness.artifacts_dir() / "passwords"
        cls.shots.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    def focus_password(self, origin: str) -> str:
        self.m.navigate(origin + "/login")
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        time.sleep(1.5)
        return self.m.current_url()

    def shoot(self, name: str, keep: str | None = None) -> None:
        for scheme in ("light", "dark"):
            self.m.execute(
                "document.documentElement.dataset.theme = arguments[0]; document.body.style.display = 'none';"
                "document.body.offsetHeight; document.body.style.display = '';"
                "for (const s of arguments[1] ? document.querySelectorAll('section.section') : []) {"
                " s.hidden = s.id !== arguments[1]; }",
                [scheme, keep],
            )
            time.sleep(0.3)
            (self.shots / f"{name}-{scheme}.png").write_bytes(self.m.screenshot_png(full=True))
        self.m.execute("delete document.documentElement.dataset.theme;")

    def test_01_lookalike_rules(self):
        cases = {
            "paypa1.com": "paypal.com",
            "pаypal.com": "paypal.com",  # Cyrillic а
            "paypal-secure-login.com": "paypal.com",
            "paypal.com.account-check.net": "paypal.com",
            "paypall.com": "paypal.com",
            "www.paypal.com": None,
            "example.com": None,
            "github.com": None,
            "nubank.com.br": None,
            "nubnak.com.br": "nubank.com.br",
            "bb-login.com.br": None,  # "bb" is too short to compare
        }
        saved = ["paypal.com", "nubank.com.br", "bb.com.br"]
        got = chrome_async(
            self.m,
            f"const {{ lookalikeOf }} = {PASSWORDS}; const out = {{}};"
            "for (const host of Object.keys(args[0])) { out[host] = lookalikeOf(host, args[1]); } return out;",
            [cases, saved],
        )
        self.assertEqual(got, cases)

    def on_warning(self) -> bool:
        return self.m.current_url().startswith(self.base + "passwords/lookalike.html")

    def script_focus(self, origin: str) -> None:
        """The look-alike page focuses its own password field, with no input from the person."""
        self.m.navigate(origin + "/login")
        focused = self.m.execute("document.getElementById('password').focus(); return document.activeElement.id;")
        self.assertEqual(focused, "password")
        time.sleep(1.5)  # as long as focus_password gives the check; nothing may happen in it
        self.assertFalse(self.on_warning(), "checked on a focus the page gave itself")

    def slow_check(self, ms: int) -> None:
        """Until the test ends, each check waits `ms` first, as the first read of the saved logins can."""
        chrome_async(
            self.m,
            f"const p = {PASSWORDS}.NulavioPasswords; const real = Object.getPrototypeOf(p).checkLogin;"
            "const { setTimeout } = ChromeUtils.importESModule('resource://gre/modules/Timer.sys.mjs');"
            "p.checkLogin = async function (url) {"
            " await new Promise(r => setTimeout(r, args[0])); return real.call(this, url); };"
            "return true;",
            [ms],
        )
        self.addCleanup(chrome_async, self.m, f"delete {PASSWORDS}.NulavioPasswords.checkLogin; return true;")

    def test_01b_a_focus_the_page_gives_itself_is_not_checked_the_persons_key_is(self):
        self.script_focus(self.fake)
        self.m.send("WebDriver:ElementSendKeys", {"id": self.m.find_element("#password"), "text": "a"})
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())

    def test_01c_a_click_in_a_field_the_page_focused_is_checked(self):
        self.script_focus(self.fake)
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())

    def test_01d_a_change_of_address_inside_the_page_does_not_cancel_the_warning(self):
        self.slow_check(1500)
        self.m.navigate(self.fake + "/login")
        self.m.execute(
            "document.getElementById('password').addEventListener('focus', () =>"
            " setTimeout(() => history.replaceState(null, '', '/login?moved#elsewhere'), 100));"
        )
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())
        # The page asks the module again which saved site the address imitates (as slow here as the first check).
        ready = "return document.documentElement?.dataset.ready === 'true';"
        self.assertTrue(harness.wait_until(lambda: self.m.execute(ready), 10))
        self.assertIn(self.fake + "/login", self.m.execute("return document.getElementById('address').textContent;"))

    def test_01e_a_page_the_tab_left_during_the_check_is_not_replaced_and_is_checked_on_return(self):
        self.slow_check(2000)
        self.m.navigate(self.fake + "/login")
        self.m.execute(
            "window.addEventListener('pageshow', e => { document.documentElement.dataset.restored = String(e.persisted); });"
        )
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.m.navigate(self.real + "/login")  # while the check of the look-alike waits
        time.sleep(3)  # past the end of that check
        self.assertTrue(self.m.current_url().startswith(self.real), f"the warning replaced another page: {self.m.current_url()}")
        chrome_async(self.m, f"delete {PASSWORDS}.NulavioPasswords.checkLogin; return true;")
        self.m.send("WebDriver:Back")
        self.assertTrue(harness.wait_until(lambda: self.m.current_url().startswith(self.fake), 10), self.m.current_url())
        # Whether the page came back from the back-forward cache (the same document, told it was not decided)
        # or was loaded again: either way it is checked. Printed for the record of the run.
        restored = self.m.execute("return document.documentElement.dataset.restored ?? 'loaded again';")
        print(f"test_01e: back-forward cache restored the page: {restored}", file=sys.stderr)
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"not checked after coming back: {self.m.current_url()}")

    def to_top(self) -> bool:
        try:
            self.m.send("WebDriver:SwitchToFrame", {})  # neither element nor id: the tab's page
            return True
        except MarionetteError:
            return False  # the tab was changing documents: try again

    def click_in_frame(self, page: str | None, setup: str) -> None:
        """Opens `page` (None: the page already open), adds a frame to it (`setup`, in the page's script, sets up
        `f`) and clicks the frame's password field (#password), as the person would."""
        if page:
            self.m.navigate(page)
        self.m.execute(
            "const f = document.createElement('iframe'); f.id = 'f';"
            "f.addEventListener('load', () => { document.documentElement.dataset.framed = 'yes'; }, { once: true });"
            + setup
            + "document.body.append(f);"
        )
        framed = "return document.documentElement.dataset.framed === 'yes';"
        self.assertTrue(harness.wait_until(lambda: self.m.execute(framed), 10), "the frame did not load")
        self.click_frames_field()

    def warning_params(self) -> dict:
        return self.m.execute("return Object.fromEntries(new URLSearchParams(location.search));")

    def warning_ready(self) -> None:
        ready = "return document.documentElement?.dataset.ready === 'true';"
        self.assertTrue(harness.wait_until(lambda: self.m.execute(ready), 10))

    def test_01f_a_lookalike_frame_in_another_sites_page_shows_the_warning_and_continue_goes_back_to_that_page(self):
        home = self.real + "/page/home"
        self.m.navigate(home)
        self.m.execute("history.replaceState(null, '', '/page/home?route=2#r');")  # the page's own route
        route = self.real + "/page/home?route=2#r"
        self.click_in_frame(None, f"f.src = {self.fake + '/login?token=artificial#x'!r};")
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())
        self.warning_ready()
        # The frame's site by its origin only, and a flag with no address: "continue" goes back.
        self.assertEqual(self.warning_params(), {"url": self.fake + "/", "in": "frame"})
        shown = self.m.execute(
            "return { address: document.getElementById('address').textContent,"
            " text: document.querySelector('main').textContent, onward: document.getElementById('continue').checkVisibility(),"
            " why: !document.getElementById('why-continue').hidden };"
        )
        self.assertEqual(shown["address"], self.fake + "/")
        self.assertIn(REAL, shown["text"])
        self.assertTrue(shown["onward"])
        self.assertTrue(shown["why"])
        forget = f"{PASSWORDS}.NulavioPasswords.removeConfirmed(args[0], args[1]); return true;"
        self.addCleanup(chrome_async, self.m, forget, [FAKE, REAL])  # test_02 and test_06 expect no pair before them
        self.m.execute("document.getElementById('continue').click();")
        # Back to the embedding page, at the route it had taken; its frame is not warned again for this pair.
        self.assertTrue(harness.wait_until(lambda: self.m.current_url() == route, 10), self.m.current_url())
        time.sleep(1.5)  # as long as focus_password gives the check; nothing may happen in it
        self.assertEqual(self.m.current_url(), route)

    def test_01g_password_fields_in_srcdoc_data_and_blob_frames_of_a_lookalike_page_are_checked(self):
        field = "<!doctype html><input id=password type=password>"
        setups = {
            "srcdoc": f"f.srcdoc = {field!r};",
            "data": f"f.src = 'data:text/html,' + encodeURIComponent({field!r});",
            "blob": f"f.src = URL.createObjectURL(new Blob([{field!r}], {{ type: 'text/html' }}));",
        }
        for kind, setup in setups.items():
            with self.subTest(kind):
                self.click_in_frame(self.fake + "/page/" + kind, setup)
                self.assertTrue(harness.wait_until(self.on_warning, 10), f"{kind}: {self.m.current_url()}")
                params = self.warning_params()
                self.assertTrue(params["url"].startswith(self.fake + "/"), params)
                self.assertEqual(params.get("in"), "frame", params)

    def test_01h_a_frame_of_another_site_in_the_real_sites_page_is_not_warned(self):
        home = self.real + "/page/home"
        self.click_in_frame(home, f"f.src = {'http://localhost:' + str(self.server.port) + '/login'!r};")
        time.sleep(1.5)  # as long as focus_password gives the check; nothing may happen in it
        self.assertEqual(self.m.current_url(), home)

    def test_01i_with_no_page_to_go_back_to_only_the_real_site_is_offered(self):
        """`in=frame` on a warning the engine's actor did not open for that tab's page (after a page of the tab, or as a
        tab's first entry, also once a later entry exists ahead of it): "continue" is not offered, rather than go back
        somewhere else or do nothing."""
        query = urllib.parse.urlencode({"url": self.fake + "/", "in": "frame"})
        warning = self.base + "passwords/lookalike.html?" + query
        shown = "const seen = s => document.querySelector(s).checkVisibility();"
        # The reason "you can continue" sits in a closed <details>, so it is never visible as such: its own flag (#862).
        shown += "return { real: seen('#go-real'), onward: seen('#continue'), note: seen('#continue-note'),"
        shown += " why: !document.getElementById('why-continue').hidden };"
        ready = "return document.body.dataset.state === 'ready';"
        # Opened by hand after a page of this tab (as another extension could): not the engine's warning for that
        # page, so it does not go back either.
        self.m.navigate(self.real + "/page/before")
        self.m.navigate(warning)
        self.assertTrue(harness.wait_until(lambda: self.m.execute(ready), 10))
        self.assertEqual(self.m.execute(shown), {"real": True, "onward": False, "note": False, "why": False})
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        self.m.switch_to(self.m.new_tab())
        try:
            self.m.navigate(warning)
            self.assertTrue(harness.wait_until(lambda: self.m.execute(ready), 10))
            self.assertEqual(self.m.execute(shown), {"real": True, "onward": False, "note": False, "why": False})
            # Another page after it, then back to the warning and a reload: the tab's history has 2 entries, the
            # warning still has none before it.
            self.m.navigate(self.real + "/page/after")
            self.m.send("WebDriver:Back")
            self.assertTrue(harness.wait_until(lambda: self.m.current_url() == warning, 10), self.m.current_url())
            self.m.send("WebDriver:Refresh")
            self.assertTrue(harness.wait_until(lambda: self.m.execute(ready), 10))
            self.assertEqual(self.m.execute("return history.length;"), 2)
            self.assertEqual(self.m.execute(shown), {"real": True, "onward": False, "note": False, "why": False})
            self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])
        finally:
            self.m.send("WebDriver:CloseWindow")
            self.m.switch_to(main)

    def test_01ib_when_continue_finds_no_way_back_the_reason_no_longer_says_you_can_continue(self):
        """#862: "continue" refused with `no-way-back` (the tab left the warning while the saved logins were read) hides
        the button, its note and the reason that says the person can continue; only the real site is left. The
        refusal is the module's own error, set up here: the race it stands for is not reproducible on demand."""
        url = self.focus_password(self.fake)
        self.assertTrue(url.startswith(self.base + "passwords/lookalike.html"), url)
        self.warning_ready()
        shown = "const seen = s => document.querySelector(s).checkVisibility();"
        shown += "return { real: seen('#go-real'), onward: seen('#continue'), note: seen('#continue-note'),"
        shown += " why: !document.getElementById('why-continue').hidden };"
        self.assertEqual(self.m.execute(shown), {"real": True, "onward": True, "note": True, "why": True})
        refuse = (
            f"const p = {PASSWORDS}.NulavioPasswords;"
            "p.dismissFor = async () => { throw Object.assign(new Error('no-way-back'), { code: 'no-way-back' }); };"
            "return true;"
        )
        self.addCleanup(chrome_async, self.m, f"delete {PASSWORDS}.NulavioPasswords.dismissFor; return true;")
        chrome_async(self.m, refuse)
        self.m.execute("document.getElementById('continue').click();")
        failed = harness.wait_until(
            lambda: self.m.execute("return document.getElementById('status').dataset.level;") == "error", 10
        )
        self.assertTrue(failed, "no error shown")
        self.assertTrue(self.m.current_url().startswith(self.base + "passwords/lookalike.html"))
        self.assertEqual(self.m.execute(shown), {"real": True, "onward": False, "note": False, "why": False})
        self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])

    def test_01j_a_lookalike_address_longer_than_the_pages_api_takes_still_shows_the_warning(self):
        """The passwords API takes strings of 8192 characters at most; the page asks it by the site's origin."""
        long = self.fake + "/login?state=" + "a" * 9000
        self.m.navigate(long)
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url()[:200])
        self.assertTrue(harness.wait_until(lambda: self.m.execute("return document.body.dataset.state === 'ready';"), 10))
        self.assertEqual(self.m.execute("return document.getElementById('address').textContent;"), long)

    def mark_page(self) -> None:
        """Marks the tab's page: the same document, shown again from the back-forward cache, still has the mark."""
        self.m.execute("document.documentElement.dataset.kept = 'yes';")

    def back_from_warning_to(self, page: str) -> None:
        """Back from the warning to `page`, as the person would."""
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())
        self.m.send("WebDriver:Back")
        self.assertTrue(harness.wait_until(lambda: self.m.current_url() == page, 10), self.m.current_url())
        # Whether the engine showed the same document again from its back-forward cache or loaded the page again:
        # either way the next use of the field is checked. Printed for the record of the run.
        kept = self.m.execute("return document.documentElement.dataset.kept === 'yes';")
        print(f"{self.id().rsplit('.', 1)[-1][:8]}: back-forward cache kept the page: {kept}", file=sys.stderr)

    def click_frames_field(self) -> None:
        """Clicks the password field (#password) of the tab's page's frame #f, as the person would."""
        self.m.send("WebDriver:SwitchToFrame", {"element": self.m.find_element("#f")})
        try:
            self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        finally:
            self.assertTrue(harness.wait_until(self.to_top, 10), "could not go back to the tab's page")

    def test_01k_back_from_the_warning_to_the_page_warns_again_on_the_next_use_of_its_field(self):
        page = self.fake + "/login"
        self.m.navigate(page)
        self.mark_page()
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.back_from_warning_to(page)
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"no warning after Back: {self.m.current_url()}")
        self.assertEqual(self.warning_params(), {"url": page})

    def test_01l_back_from_a_frames_warning_to_the_page_warns_again_on_the_next_use_of_the_frames_field(self):
        home = self.real + "/page/home?" + urllib.parse.urlencode({"frame": self.fake + "/login"})
        self.m.navigate(home)  # its load waits for the frame's
        self.mark_page()
        self.click_frames_field()
        self.back_from_warning_to(home)
        self.click_frames_field()
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"no warning after Back: {self.m.current_url()}")
        self.assertEqual(self.warning_params(), {"url": self.fake + "/", "in": "frame"})

    def test_01m_a_pending_continue_with_the_keyboard_focus_keeps_a_full_contrast_dashed_ring(self):
        """#1281: Continue pressed from the keyboard is pending (aria-disabled) while its choice is saved, and keeps the
        focus. While it shows the focus ring it is not dimmed, and the ring turns dashed with its colour and width;
        without the focus it is dimmed with the disabled-state opacity. Computed by the engine, against the whole
        cascade: test_shell only reads the rules. The save is held until the test ends, and then remembers nothing."""
        url = self.focus_password(self.fake)
        self.assertTrue(url.startswith(self.base + "passwords/lookalike.html"), url)
        self.warning_ready()
        hold = (
            f"const p = {PASSWORDS}.NulavioPasswords;"
            "p.dismissFor = () => new Promise(resolve => { p.heldDismiss = resolve; }); return true;"
        )
        release = (
            f"const p = {PASSWORDS}.NulavioPasswords; p.heldDismiss?.({{ dismissed: false }});"
            "delete p.heldDismiss; delete p.dismissFor; return true;"
        )
        self.addCleanup(chrome_async, self.m, release)  # test_02 and test_06 expect no pair before them
        chrome_async(self.m, hold)

        def press(key: str) -> None:
            keys = [{"type": "keyDown", "value": key}, {"type": "keyUp", "value": key}]
            self.m.send("WebDriver:PerformActions", {"actions": [{"type": "key", "id": "keys", "actions": keys}]})
            self.m.send("WebDriver:ReleaseActions")

        # The button's own opacity, the one it is seen with (its ancestors' too), its ring, and the token.
        look = (
            "const b = document.getElementById('continue'); const style = getComputedStyle(b); let seen = 1;"
            "for (let e = b; e; e = e.parentElement) { seen *= Number(getComputedStyle(e).opacity); }"
            "return { focused: document.activeElement === b, ring: b.matches(':focus-visible'),"
            " pending: b.getAttribute('aria-disabled') === 'true', opacity: Number(style.opacity), seen,"
            " outline: [style.outlineStyle, style.outlineColor, style.outlineWidth],"
            " token: Number.parseFloat(style.getPropertyValue('--nv-state-disabledOpacity')) };"
        )
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "go-real")
        press("\ue004")  # Tab: from the real site's button to Continue, which shows the focus ring
        before = self.m.execute(look)
        self.assertEqual((before["focused"], before["ring"], before["pending"]), (True, True, False), before)
        self.assertEqual(before["outline"][0], "solid", before)
        self.assertNotEqual(before["outline"][2], "0px", before)
        press("\ue007")  # Enter: the press, held while its choice is saved
        pending = "return document.getElementById('continue').getAttribute('aria-disabled') === 'true';"
        self.assertTrue(harness.wait_until(lambda: self.m.execute(pending), 10), "Continue is not pending")
        ringed = self.m.execute(look)
        self.assertEqual((ringed["focused"], ringed["ring"]), (True, True), ringed)
        self.assertEqual((ringed["opacity"], ringed["seen"]), (1, 1), f"the focus ring is dimmed: {ringed}")
        self.assertEqual(ringed["outline"], ["dashed", *before["outline"][1:]], ringed)
        self.assertTrue(self.on_warning(), self.m.current_url())
        # Still pending, without the focus (the real site's button has it again): dimmed, as a disabled button is.
        self.m.execute("document.getElementById('go-real').focus();")
        dimmed = self.m.execute(look)
        self.assertEqual((dimmed["focused"], dimmed["ring"], dimmed["pending"]), (False, False, True), dimmed)
        self.assertLess(dimmed["token"], 1, dimmed)  # else the two looks could not be told apart
        self.assertAlmostEqual(dimmed["opacity"], dimmed["token"], places=3, msg=f"a pending Continue is not dimmed: {dimmed}")

    def test_02_lookalike_site_shows_the_warning_and_continue_is_remembered(self):
        url = self.focus_password(self.fake)
        self.assertTrue(url.startswith(self.base + "passwords/lookalike.html"), url)
        text = self.m.execute("return document.querySelector('main').textContent;")
        self.assertIn(REAL, text)
        self.assertIn(FAKE, text)
        # What "continue" does is on the button and right next to it, with where to undo it (SB-10).
        page = self.m.execute(
            "const b = document.getElementById('continue');"
            "const note = document.getElementById(b.getAttribute('aria-describedby'));"
            "return {label: b.textContent.trim(), note: note?.textContent ?? '', focused: document.activeElement.id};"
        )
        self.assertEqual(page["label"], "Continuar e não avisar de novo para este par")
        for words in (FAKE, REAL, "Configurações › Senhas"):
            self.assertIn(words, page["note"])
        self.assertEqual(page["focused"], "go-real")
        self.shoot("lookalike")
        # If the choice cannot be saved, the site does not open as if it had been.
        chrome_async(self.m, f"{PASSWORDS}.NulavioPasswords.dismiss = () => {{ throw new Error('disk full'); }}; return true;")
        try:
            self.m.execute("document.getElementById('continue').click();")
            failed = harness.wait_until(
                lambda: self.m.execute("return document.getElementById('status').dataset.level;") == "error", 10
            )
            self.assertTrue(failed, "no error shown")
            self.assertTrue(self.m.current_url().startswith(self.base + "passwords/lookalike.html"))
            self.assertIn("Nada foi alterado", self.m.execute("return document.getElementById('status').textContent;"))
            # Not `no-way-back`: "continue" is offered again, and so is the reason that says so (#862).
            self.assertFalse(self.m.execute("return document.getElementById('why-continue').hidden;"))
        finally:
            chrome_async(self.m, f"delete {PASSWORDS}.NulavioPasswords.dismiss; return true;")
        # #762: the saved login is removed while the warning is open. The pair shown is no longer found, so nothing is
        # remembered, the page says so and the site does not open; with the login back, "continue" saves that pair.
        self.m.execute("const s = document.getElementById('status'); s.textContent = ''; delete s.dataset.level;")
        chrome_async(
            self.m,
            "const login = (await Services.logins.getAllLogins()).find(l => l.origin === args[0]);"
            "await Services.logins.removeLoginAsync(login); return true;",
            [self.real],
        )
        try:
            self.m.execute("document.getElementById('continue').click();")
            refused = harness.wait_until(
                lambda: self.m.execute("return document.getElementById('status').dataset.level;") == "error", 10
            )
            self.assertTrue(refused, "no error shown")
            self.assertTrue(self.m.current_url().startswith(self.base + "passwords/lookalike.html"))
            self.assertIn("Nada foi alterado", self.m.execute("return document.getElementById('status').textContent;"))
            self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])
            shown = "const b = document.getElementById('continue'); return b.checkVisibility() && !b.disabled;"
            self.assertTrue(self.m.execute(shown), "continue is offered again")
        finally:
            chrome_async(
                self.m,
                "const info = Cc['@mozilla.org/login-manager/loginInfo;1'].createInstance(Ci.nsILoginInfo);"
                "info.init(args[0], args[0], null, 'tester', 'artificial-pass-1', 'username', 'password');"
                "await Services.logins.addLoginAsync(info); return true;",
                [self.real],
            )
        self.m.execute("document.getElementById('continue').click();")
        self.assertTrue(harness.wait_until(lambda: self.m.current_url().startswith(self.fake), 10))
        confirmed = chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();")
        self.assertEqual(confirmed, [{"site": FAKE, "similar": REAL}])
        self.assertTrue(self.focus_password(self.fake).startswith(self.fake))  # not asked again for this pair

    def test_02b_the_warning_page_without_a_site_offers_only_the_way_out(self):
        """Audit 2026-11 S-01: opened without a site to compare, the page says so. No warning, no empty
        address, no button without a name and none that would do nothing."""
        self.m.navigate(self.base + "passwords/lookalike.html")
        self.assertTrue(harness.wait_until(lambda: self.m.execute("return document.body.dataset.state === 'invalid';"), 10))
        shown = self.m.execute(
            "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
            "return {buttons: seen('button').map(b => b.textContent.trim()),"
            " callouts: seen('.callout--warning, .callout svg').length,"
            " address: seen('#address').length, headline: document.getElementById('headline').textContent,"
            " said: seen('.callout--info[role=status]').map(e => e.textContent.trim()), focus: document.activeElement.id};"
        )
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        self.assertEqual(shown["buttons"], [msg("warnCloseTab")], shown)
        self.assertEqual((shown["callouts"], shown["address"]), (0, 0), shown)
        self.assertEqual(shown["headline"], msg("lookalikeInvalidHeadline"))
        self.assertEqual(shown["said"], [msg("lookalikeInvalid")])
        self.assertEqual(shown["focus"], "go-real")
        self.assertIsNone(self.m.execute("return document.querySelector('.moment__severity');"), "no warning: no level")

    def test_03_the_real_site_is_never_warned(self):
        self.assertTrue(self.focus_password(self.real).startswith(self.real))

    def test_04_provider_chooser_shows_real_state(self):
        state = chrome_async(self.m, f"return await {PASSWORDS}.NulavioPasswords.state();")
        self.assertEqual(state["current"], "builtin")
        self.assertEqual(state["engineLogins"], 1)
        keepass = next(p for p in state["providers"] if p["key"] == "keepassxc")
        self.assertEqual(keepass["native"], {"required": True, "found": False})  # no KeePassXC in this HOME
        # The settings page shows the same (ADR 0011: "Quem guarda as senhas", in Senhas e preenchimento).
        settings_page.open_pane(self.m, "passwordsAutofill")
        rows = settings_page.wait_rows(self.m, "nulavio-passwords-providers", len, "moz-box-item.nulavio-provider")
        self.assertEqual(
            [[row["data"]["provider"], row["data"]["inUse"]] for row in rows],
            [
                ["builtin", "true"],
                ["proton-pass", "false"],
                ["keepassxc", "false"],
                ["bitwarden", "false"],
                ["1password", "false"],
            ],
        )
        self.assertIn("1 login", settings_page.wait_control(self.m, "nulavio-passwords-logins")["label"])
        settings_page.shoot(self.m, self.shots, "settings")

    def test_06_confirmed_sites_are_listed_in_settings_and_removing_one_brings_the_warning_back(self):
        settings_page.open_pane(self.m, "passwordsAutofill")
        pairs, none = "moz-box-item.nulavio-confirmed", "moz-box-item.nulavio-confirmed-none"
        rows = settings_page.wait_rows(self.m, "nulavio-confirmed-sites", len, pairs)
        self.assertEqual(
            [[row["data"]["site"], row["data"]["similar"], row["buttons"][0]["named"]] for row in rows],
            [[FAKE, REAL, f"Remover {FAKE}"]],
        )
        self.assertEqual(settings_page.rows(self.m, "nulavio-confirmed-sites", none), [])
        settings_page.shoot(self.m, self.shots, "settings-confirmed")
        settings_page.click_row(self.m, "nulavio-confirmed-sites", FAKE, "remove", pairs)
        emptied = settings_page.wait_rows(self.m, "nulavio-confirmed-sites", len, none)  # the pair is no longer listed
        self.assertEqual(emptied[0]["label"], "Nenhum site confirmado.")
        self.assertEqual(settings_page.rows(self.m, "nulavio-confirmed-sites", pairs), [])
        self.assertIn(FAKE, settings_page.wait_control(self.m, "nulavio-confirmed-said")["message"])
        self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])
        url = self.focus_password(self.fake)
        self.assertTrue(url.startswith(self.base + "passwords/lookalike.html"), f"the warning did not come back: {url}")

    def open_private_window(self) -> str:
        """A new private window, ready on its start page: the handle of its tab, which Marionette is now in.
        #873: the handle is that of the window OpenBrowserWindow returned, found by its browsing context, not any new
        one (another tab can open meanwhile); and the window has finished its delayed start-up and the load of its
        first page, which could otherwise replace the navigation that follows (harness.open_private_window, #1364)."""
        return harness.open_private_window(self.m)

    def end_private_browsing(self) -> bool | None:
        """Close every private window: whether the engine then said private browsing ended (None: none was open).
        The observer and the timer go in any case, so a late notice touches nothing of a later test."""
        return chrome_async(
            self.m,
            "const {PrivateBrowsingUtils} = ChromeUtils.importESModule('resource://gre/modules/PrivateBrowsingUtils.sys.mjs');"
            "const topic = 'last-pb-context-exited'; let seen; let timer;"
            "const ended = new Promise(resolve => { seen = () => resolve(true); Services.obs.addObserver(seen, topic); });"
            "try {"
            " const open = [...Services.wm.getEnumerator('navigator:browser')]"
            "  .filter(w => !w.closed && PrivateBrowsingUtils.isWindowPrivate(w));"
            " if (!open.length) return null;"
            " for (const win of open) win.close();"
            " return await Promise.race([ended, new Promise(resolve => { timer = setTimeout(() => resolve(false), 20000); })]);"
            "} finally { Services.obs.removeObserver(seen, topic); clearTimeout(timer); }",
        )

    def test_06b_continue_in_a_private_window_is_kept_for_private_windows_only_and_not_in_the_profile(self):
        """#652: a private window leaves no record. "Continue" there writes nothing to prefs.js and adds nothing to
        Settings; the pair is not warned again in private windows until the last one closes, and a normal window still
        warns. test_02 covers a normal window, which remembers the pair in the profile."""
        pref = f"return Services.prefs.prefHasUserValue({PASSWORDS}.PREF_DISMISSED);"
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        # Whatever fails below, from the first check on, the next tests start in the normal tab, with no private
        # window and no confirmed pair (test_07 expects the warning). Cleanups run last first.
        self.addCleanup(self.m.chrome, f"Services.prefs.clearUserPref({PASSWORDS}.PREF_DISMISSED);")
        self.addCleanup(self.end_private_browsing)
        self.addCleanup(self.m.switch_to, main)
        self.assertFalse(self.m.chrome(pref), "test_06 left a confirmed pair")
        private = self.open_private_window()
        self.focus_password(self.fake)
        self.assertTrue(harness.wait_until(self.on_warning, 10), self.m.current_url())
        self.warning_ready()
        note = self.m.execute("return document.getElementById('continue-note').textContent;")
        for words in (FAKE, REAL, "janelas privativas", "Nada é guardado neste perfil"):
            self.assertIn(words, note)
        self.assertNotIn("Configurações › Senhas", note)
        why = self.m.execute("return document.getElementById('why-continue').textContent;")
        self.assertIn("não é guardada neste perfil", why)
        self.shoot("lookalike-private")
        self.m.execute("document.getElementById('continue').click();")
        self.assertTrue(harness.wait_until(lambda: self.m.current_url().startswith(self.fake), 10))
        self.assertFalse(self.m.chrome(pref), "a private window's choice was written to the profile")
        self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])
        self.assertTrue(self.focus_password(self.fake).startswith(self.fake))  # not warned again in private
        self.m.switch_to(main)
        self.focus_password(self.fake)
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"a normal window was not warned: {self.m.current_url()}")
        # Closing the last private window forgets the pair (the engine's notice that private browsing ended).
        self.assertTrue(self.end_private_browsing(), "private browsing did not end")
        self.assertNotIn(private, self.m.window_handles())
        self.open_private_window()
        self.focus_password(self.fake)
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"not warned after closing: {self.m.current_url()}")
        self.m.send("WebDriver:CloseWindow")
        self.m.switch_to(main)
        self.assertFalse(self.m.chrome(pref))

    def test_06c_an_entry_edited_by_hand_with_a_tab_or_other_whitespace_confirms_nothing(self):
        """#899: the pair with a tab or other whitespace in it (about:config): on the engine's own IDN service, the
        warning stays and Settings lists nothing. The unit suite (test_lookalike_logins.py) covers Continue and Remove."""
        entries = [
            f"{FAKE} {REAL}\t",
            f"{FAKE}\t{REAL}",
            f"{FAKE}\t {REAL}",
            f"{FAKE} \t",
            f"\t {REAL}",
            f"{FAKE} {REAL}\u00a0",
            f"{FAKE}\u3000 {REAL}",
        ]
        self.addCleanup(self.m.chrome, f"Services.prefs.clearUserPref({PASSWORDS}.PREF_DISMISSED);")
        chrome_async(
            self.m, f"Services.prefs.setStringPref({PASSWORDS}.PREF_DISMISSED, args[0]); return true;", [json.dumps(entries)]
        )
        self.assertEqual(chrome_async(self.m, f"return {PASSWORDS}.NulavioPasswords.listConfirmed();"), [])
        self.focus_password(self.fake)
        self.assertTrue(
            harness.wait_until(self.on_warning, 10), f"an entry with whitespace confirmed the pair: {self.m.current_url()}"
        )
        settings_page.open_pane(self.m, "passwordsAutofill")
        none = settings_page.wait_rows(self.m, "nulavio-confirmed-sites", len, "moz-box-item.nulavio-confirmed-none")
        self.assertEqual(none[0]["label"], "Nenhum site confirmado.")
        self.assertEqual(settings_page.rows(self.m, "nulavio-confirmed-sites", "moz-box-item.nulavio-confirmed"), [])

    def test_07_a_primary_password_not_entered_is_not_asked_for_and_is_waited_for(self):
        """#708: reading the saved logins decrypts them, which asks for a Primary Password not yet entered, and
        the check runs on any site with a password field. So nothing is read, and nothing asked, until the person
        enters it; then their next input in the field is checked (R41)."""
        other = f"http://other.example:{self.server.port}"
        locked = chrome_async(
            self.m,
            TOKEN + "await token.changePassword('', args[0]);"
            # A change to the saved logins, so the module reads them again rather than keep what it read before.
            "const info = Cc['@mozilla.org/login-manager/loginInfo;1'].createInstance(Ci.nsILoginInfo);"
            "info.init(args[1], args[1], null, 'tester', 'artificial-pass-2', 'username', 'password');"
            "await Services.logins.addLoginAsync(info); await token.logout();"
            "return token.hasPassword && !Services.logins.isLoggedIn;",
            [PRIMARY, other],
        )
        self.addCleanup(
            chrome_async,
            self.m,
            TOKEN + "await token.changePassword(args[0], '');"
            "for (const l of await Services.logins.searchLoginsAsync({ origin: args[1] })) {"
            " await Services.logins.removeLoginAsync(l); } return true;",
            [PRIMARY, other],
        )
        self.assertTrue(locked, "the Primary Password was not set, or the token not locked")
        url = self.focus_password(self.fake)
        self.assertFalse(self.m.chrome("return Services.logins.uiBusy;"), "the Primary Password was asked for")
        self.assertTrue(url.startswith(self.fake), f"warned without reading the saved logins: {url}")
        # The person enters it elsewhere (the token's own check logs it in, with no prompt here).
        unlock = "await token.changePassword(args[0], args[0]); return Services.logins.isLoggedIn;"
        entered = chrome_async(self.m, TOKEN + unlock, [PRIMARY])
        self.assertTrue(entered)
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#password")})  # the same page
        self.assertTrue(harness.wait_until(self.on_warning, 10), f"not checked once entered: {self.m.current_url()}")

    @unittest.skipUnless(os.environ.get("NULAVIO_NETWORK_TESTS") == "1", "downloads Proton Pass from addons.mozilla.org")
    def test_05_choosing_proton_pass_installs_the_pinned_version_and_switching_back_keeps_it(self):
        state = chrome_async(self.m, f"return await {PASSWORDS}.NulavioPasswords.choose('proton-pass');")
        self.assertEqual(state["current"], "proton-pass")
        proton = next(p for p in state["providers"] if p["key"] == "proton-pass")["extension"]
        self.assertTrue(proton["enabled"])
        self.assertEqual(proton["version"], proton["pinned"])
        self.assertFalse(self.m.chrome("return Services.prefs.getBoolPref('signon.rememberSignons');"))
        state = chrome_async(self.m, f"return await {PASSWORDS}.NulavioPasswords.choose('builtin');")
        self.assertEqual(state["current"], "builtin")
        proton = next(p for p in state["providers"] if p["key"] == "proton-pass")["extension"]
        self.assertTrue(proton["installed"])  # flow H: the extension is not removed
        self.assertEqual(state["engineLogins"], 1)  # saved logins are kept

    def test_05b_a_lock_whose_add_on_id_is_not_the_files_installs_nothing(self):
        """#1556: the Shell passes the lock's add-on ID to the engine's install with its SHA-256 and version, and the
        engine refuses a file with another ID before it installs anything. A file served here (unsigned, so the
        engine's later signature check would refuse it too) matches the lock's SHA-256 and version, and only its
        ID differs: the engine's error says the ID was the reason, and nothing is installed or changed."""
        lock_id, file_id = "lock-id@nulavio.invalid", "file-id@nulavio.invalid"
        manifest = {
            "manifest_version": 2,
            "name": "Stand-in provider",
            "version": "1.0",
            "browser_specific_settings": {"gecko": {"id": file_id}},
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as xpi:
            xpi.writestr("manifest.json", json.dumps(manifest))
        package = buffer.getvalue()
        route = self.server.route
        self.server.route = lambda raw: (package, "application/x-xpinstall", {}) if raw == "/provider.xpi" else route(raw)
        self.addCleanup(setattr, self.server, "route", route)
        # A copy of the module that reads a provider list where Proton Pass's lock entry names the served file; the
        # module everything else uses keeps its own list.
        result = chrome_async(
            self.m,
            """
            const { NetUtil } = ChromeUtils.importESModule("resource://gre/modules/NetUtil.sys.mjs");
            const { AddonManager } = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
            const DATA = "resource://builtin-addons/nulavio-shell/shared/providers.json";
            const text = await new Promise((resolve, reject) => NetUtil.asyncFetch(
              { uri: DATA, loadUsingSystemPrincipal: true },
              (stream, status) => Components.isSuccessCode(status)
                ? resolve(NetUtil.readInputStreamToString(stream, stream.available(), { charset: "UTF-8" }))
                : reject(new Error("no provider list"))));
            const data = JSON.parse(text);
            const extension = data.providers["proton-pass"].extension;
            Object.assign(extension, { id: args[0], url: args[1], sha256: args[2], version: "1.0" });
            const list = "data:application/json," + encodeURIComponent(JSON.stringify(data));
            const errors = [];
            const ours = install => install.sourceURI?.spec === args[1];
            const listener = {
              onDownloadFailed: install => ours(install) && errors.push(install.error),
              onInstallFailed: install => ours(install) && errors.push(install.error),
              onInstallEnded: (install, addon) => ours(install) && errors.push(`installed ${addon.id}`),
            };
            const fetch = NetUtil.asyncFetch;
            NetUtil.asyncFetch = function (options, callback) {
              const own = options.uri === DATA ? { uri: list, loadUsingSystemPrincipal: true } : options;
              return fetch.call(this, own, callback);
            };
            AddonManager.addInstallListener(listener);
            let code = null;
            try {
              const copy = new (Object.getPrototypeOf(PASSWORDS.NulavioPasswords).constructor)();
              await copy.choose("proton-pass");
            } catch (e) {
              code = e?.code ?? String(e);
            } finally {
              NetUtil.asyncFetch = fetch;
              AddonManager.removeInstallListener(listener);
            }
            return {
              code, errors, incorrectId: AddonManager.ERROR_INCORRECT_ID,
              lock: Boolean(await AddonManager.getAddonByID(args[0])),
              file: Boolean(await AddonManager.getAddonByID(args[3])),
              remember: Services.prefs.getBoolPref("signon.rememberSignons"),
            };
            """.replace("PASSWORDS", PASSWORDS),
            [lock_id, self.server.url("/provider.xpi"), hashlib.sha256(package).hexdigest(), file_id],
        )
        self.assertEqual(result["code"], "install-failed", result)
        self.assertEqual(result["errors"], [result["incorrectId"]], result)  # the ID, not the signature, refused it
        self.assertFalse(result["lock"] or result["file"], result)
        self.assertTrue(result["remember"], result)  # the engine's own manager still saves and fills
        self.assertIn("/provider.xpi", self.server.hits)


if __name__ == "__main__":
    unittest.main()
