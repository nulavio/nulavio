"""Nulavio Profiles (docs/adr/0003-nulavio-profiles-and-routing.md), Nulavio build only.

Runs a *registered* profile in a disposable HOME (harness.GeckoProfileSession),
like a user's menu entry, because the engine's profile management is off for
the ``--profile <dir>`` profiles the launcher uses. Switching starts a second,
real engine instance; the test drives it too (Marionette, test-only prefs) to
prove that cookies and site storage do not cross profiles, that a second
switch does not start a duplicate instance, and that a running profile cannot
be deleted.
"""

from __future__ import annotations

import json
import signal
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
import settings_page

from marionette import MarionetteError

MODULE = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs").NulavioProfiles'
SERVICE = 'ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs").SelectableProfileService'
ACTION_BUTTON = "shell_nulavio_net-BAP"
ACTION_WIDGET = "shell_nulavio_net-browser-action"


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
    )
    m.set_context("chrome")
    try:
        return m.execute_async(script, list(args))
    finally:
        m.set_context("content")


GRID = """
const grid = document.querySelector(arguments[0]);
const radios = [...grid.querySelectorAll('input[type=radio][name=avatar]')];
const tone = name => {
  const probe = document.createElement('span');
  probe.style.background = `var(--nv-color-identityTile-${name})`;
  document.body.append(probe);
  const value = getComputedStyle(probe).backgroundColor;
  probe.remove();
  return value;
};
const checked = grid.querySelector('input:checked + .swatch__tile');
const other = grid.querySelector('input:not(:checked) + .swatch__tile');
return {
  legend: grid.querySelector('legend').textContent,
  count: radios.length,
  named: radios.every(r => r.closest('label').querySelector('.visually-hidden').textContent.trim().length > 0),
  glyphs: grid.querySelectorAll('.swatch__tile svg').length,
  chosen: grid.querySelector('input:checked')?.value ?? null,
  tinted: getComputedStyle(checked).backgroundColor === tone(arguments[1]),
  quiet: getComputedStyle(other).backgroundColor !== tone(arguments[1]),
};
"""


# The toolbar's profile button as drawn: its most opaque pixel (the glyph, not its 14 % tile) and the toolbar's scheme.
INK_READ = """
const done = arguments[arguments.length - 1];
const button = document.getElementById(arguments[0]);
const url = getComputedStyle(button).getPropertyValue('--webextension-toolbar-image').match(/url\\("?([^")]+)"?\\)/)?.[1];
if (!url) { done(null); return; }
const image = new Image();
image.onload = () => {
  const canvas = new OffscreenCanvas(image.width, image.height), ctx = canvas.getContext('2d');
  ctx.drawImage(image, 0, 0);
  const px = ctx.getImageData(0, 0, image.width, image.height).data;
  let best = null;  // the most opaque pixel: the glyph, not its 14 % tile
  for (let i = 0; i < px.length; i += 4) if (!best || px[i + 3] > best[3]) best = [px[i], px[i + 1], px[i + 2], px[i + 3]];
  done({ ink: best.slice(0, 3), dark: matchMedia('(prefers-color-scheme: dark)').matches });
};
image.onerror = () => done(null);
image.src = url;
"""
INK_LIGHT, INK_DARK = [0x23, 0x49, 0x5A], [0xBF, 0xD0, 0xD6]  # lib/profile-icon.js TOOLBAR_INK
ANNOUNCE_LOOK = "Services.obs.notifyObservers(null, 'look-and-feel-changed');"  # as the desktop announces a change


def drawn_ink(m):
    """The ink of the toolbar's profile button as drawn now, and the toolbar's scheme (chrome only: wakes nothing)."""
    m.set_context("chrome")
    try:
        return m.execute_async(INK_READ, [ACTION_BUTTON])
    finally:
        m.set_context("content")


def is_ink(read, want) -> bool:
    # The glyph's most opaque pixel is not always fully opaque, and taking the transparency back out
    # rounds: a release run read 189, 207, 213 for 191, 208, 214. The two inks are 100 apart or more.
    return all(abs(a - b) <= 3 for a, b in zip(read, want, strict=True))


@unittest.skipUnless(harness.nulavio_engine(), "engine profiles need the Nulavio build (NULAVIO_ENGINE)")
class ProfilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.shell_url = cls.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    # -- helpers -----------------------------------------------------------

    def profiles(self, body: str, *args):
        result = chrome_async(self.m, f"const P = {MODULE}; const SPS = {SERVICE}; {body}", args)
        if "error" in result:
            raise AssertionError(f"NulavioProfiles failed: {result['error']}")
        return result["ok"]

    def profiles_error(self, body: str, *args):
        return chrome_async(self.m, f"const P = {MODULE}; {body}", args).get("error")

    def listed(self):
        return {p["name"]: p for p in self.profiles("return (await P.list()).profiles;")}

    def path_of(self, profile_id: int) -> Path:
        return Path(self.profiles("return (await SPS.getProfile(args[0])).path;", profile_id))

    def ready(self, m=None) -> bool:
        m = m or self.m
        try:
            return m.execute("return document.documentElement && document.documentElement?.dataset.ready === 'true';")
        except MarionetteError:
            return False

    def open_instance(self, path: Path, launch) -> harness.Marionette:
        """Launch another profile through the UI or the module and connect to it."""
        harness.GeckoProfileSession.enable_marionette(path)
        launch()
        self.assertTrue(harness.wait_until(lambda: self.session.processes_for(path), timeout=60), "no instance started")
        return harness.GeckoProfileSession.connect(path, timeout=90)

    def close_instance(self, client, path: Path) -> None:
        client.quit()
        self.assertTrue(harness.wait_until(lambda: not self.session.processes_for(path), timeout=30), "instance did not exit")
        (path / "MarionetteActivePort").unlink(missing_ok=True)

    # -- tests -------------------------------------------------------------

    def test_01_selector_in_the_toolbar_with_shortcut(self):
        state = self.m.chrome(
            "const {CustomizableUI} = ChromeUtils.importESModule('moz-src:///browser/components/customizableui/CustomizableUI.sys.mjs');"
            "const keys = [...document.querySelectorAll('key')].filter(k => k.getAttribute('key') === 'P'"
            " && k.getAttribute('modifiers') === 'alt,shift');"
            f"return {{area: CustomizableUI.getPlacementOfWidget('{ACTION_WIDGET}')?.area,"
            f" tooltip: document.getElementById('{ACTION_BUTTON}')?.getAttribute('tooltiptext'),"
            " keysets: keys.map(k => k.closest('keyset')?.id ?? '')};"
        )
        self.assertEqual(state["area"], "nav-bar", "the profile selector is not on the toolbar")
        self.assertIn("Pessoal", state["tooltip"])
        self.assertTrue(any("shell_nulavio_net" in k for k in state["keysets"]), state["keysets"])

    def test_02_create_from_template(self):
        self.assertTrue(self.profiles("return (await P.list()).available;"))
        work = self.profiles("return P.create({templateId: 'work', name: 'Trabalho'});")
        profiles = self.listed()
        self.assertEqual(profiles["Trabalho"]["avatar"], "briefcase")
        self.assertEqual(profiles["Trabalho"]["color"], "sky")
        self.assertFalse(profiles["Trabalho"]["isCurrent"])
        self.assertEqual(sum(p["isCurrent"] for p in profiles.values()), 1)
        self.assertTrue(self.path_of(work).is_dir())
        shared = json.loads(self.profiles("return SPS.getDBPref('nulavio.profiles.colors');"))
        self.assertEqual(shared.get(str(work)), "sky", "the colour is not shared with the other profiles")
        type(self).work = work

    def chooser(self) -> dict:
        """The engine's start-up profile chooser: on or off, as the service and profiles.ini have it."""
        ini = next(Path(self.session.env["HOME"]).rglob("profiles.ini")).read_text()
        return {
            "service": self.profiles("return SPS.groupToolkitProfile.showProfileSelector;"),
            "ini": "ShowSelector=1" in ini,
            "adopted": self.profiles("return Services.prefs.getBoolPref('nulavio.profiles.startChooserAdopted', false);"),
        }

    def test_02b_the_engine_start_chooser_is_off_and_a_later_choice_stays(self):
        # The engine turns its chooser on as the group is made; it cannot open a protected profile
        # (the start ends in an error), so Nulavio turns it off once per group.
        self.assertEqual(self.chooser(), {"service": False, "ini": False, "adopted": True})
        shared = self.profiles("return SPS.getDBPref('nulavio.profiles.startChooserAdopted');")
        self.assertTrue(shared, "not shared with the group")
        # The person turns it on (the engine's own checkbox): another profile made later does not undo that.
        self.profiles("await SPS.setShowProfileSelectorWindow(true);")
        extra = self.profiles("return P.create({name: 'Depois'});")
        self.assertEqual(self.chooser(), {"service": True, "ini": True, "adopted": True})
        self.profiles("await SPS.setShowProfileSelectorWindow(false);")
        self.profiles("await P.remove(args[0]);", extra)

    def test_03_validation(self):
        cases = {
            "invalid-name": "return P.create({name: '   '});",
            "name-taken": "return P.create({name: 'trabalho'});",
            "invalid-color": "return P.create({name: 'X1', color: 'red'});",
            "invalid-avatar": "return P.create({name: 'X2', avatar: '../../etc/passwd'});",
            "unknown-template": "return P.create({name: 'X3', templateId: 'temporary'});",
            # #495: the profile's own code, not the search chooser's ("the list was refreshed").
            "invalid-profile-search": "return P.create({name: 'X4', search: {provider: 'duckduckgo', extra: 1}});",
            "unknown-provider": "return P.create({name: 'X5', search: {provider: 'nowhere'}});",
        }
        for code, body in cases.items():
            with self.subTest(code=code):
                self.assertEqual(self.profiles_error(body), code)
        self.assertEqual(self.profiles_error("return P.create({name: 'a/b'});"), "invalid-name")
        self.assertFalse({"X1", "X2", "X3", "X4", "X5"} & set(self.listed()), "a rejected profile was created")

    def test_04_update(self):
        self.profiles("await P.update(args[0], {name: 'Trabalho cliente', color: 'violet', avatar: 'star'});", self.work)
        updated = self.listed()["Trabalho cliente"]
        self.assertEqual((updated["color"], updated["avatar"]), ("violet", "star"))
        self.profiles("await P.update(args[0], {name: 'Trabalho'});", self.work)

    def test_05_switch_isolates_and_never_duplicates(self):
        path = self.path_of(self.work)
        # Site data in the current profile.
        self.m.navigate(self.server.url("/page/isolation-a"))
        self.m.execute("document.cookie = 'nv_iso=1; path=/'; localStorage.setItem('nv_iso', '1');")
        self.assertIn("nv_iso=1", self.m.execute("return document.cookie;"))

        other = self.open_instance(
            path, lambda: self.assertEqual(self.profiles("return P.switchTo(args[0]);", self.work), {"action": "launched"})
        )
        try:
            other.navigate(self.server.url("/page/isolation-b"))
            self.assertNotIn("nv_iso", other.execute("return document.cookie;"), "a cookie crossed profiles")
            self.assertIsNone(other.execute("return localStorage.getItem('nv_iso');"), "site storage crossed profiles")

            # A second switch reaches the running instance instead of starting another one.
            first = self.session.processes_for(path)
            self.profiles("return P.switchTo(args[0]);", self.work)
            time.sleep(6)
            self.assertEqual(self.session.processes_for(path), first, "a second instance of the profile is running")

            # The engine's profile lock: a running profile is not deleted.
            self.assertEqual(self.profiles_error("return P.remove(args[0]);", self.work), "in-use")
            self.assertTrue(path.is_dir())
        finally:
            self.close_instance(other, path)

    def test_06_current_profile_is_not_deleted_here(self):
        current = self.profiles("return (await P.current()).id;")
        self.assertEqual(self.profiles_error("return P.remove(args[0]);", current), "is-current")

    def test_07_popup_switches_with_one_click(self):
        self.m.navigate(self.shell_url + "profiles/popup.html")
        self.assertTrue(harness.wait_until(self.ready, timeout=15))
        page = self.m.execute(
            "return {current: document.querySelector('#current .popup__name')?.textContent,"
            " others: [...document.querySelectorAll('#others .popup__item')]"
            ".map(b => [b.querySelector('.popup__name').textContent, b.getAttribute('aria-keyshortcuts')]),"
            " templates: document.querySelectorAll('#templates button').length,"
            " unavailable: !document.getElementById('unavailable').hidden};"
        )
        self.assertFalse(page["unavailable"])
        self.assertTrue(page["current"])
        self.assertEqual(page["templates"], 5)
        self.assertIn(["Trabalho", "1"], page["others"])

        path = self.path_of(self.work)
        item = self.m.find_element(f'#others .popup__item[data-profile-id="{self.work}"]')
        other = self.open_instance(path, lambda: self.m.send("WebDriver:ElementClick", {"id": item}))
        # UX4: an open profile says so, in words and in its name (the engine's lock names its process).
        self.assertEqual(self.popup_row(self.work), {"running": "true", "label": "Abrir Trabalho, aberto", "mark": "aberto"})
        self.close_instance(other, path)
        self.assertEqual(self.popup_row(self.work), {"running": "false", "label": "Abrir Trabalho", "mark": None})

    def popup_row(self, profile_id: int) -> dict:
        self.m.navigate(self.shell_url + "profiles/popup.html")
        self.assertTrue(harness.wait_until(self.ready, timeout=15))
        return self.m.execute(
            "const b = document.querySelector(`#others .popup__item[data-profile-id='${arguments[0]}']`);"
            "return {running: b.dataset.running, label: b.getAttribute('aria-label'),"
            " mark: b.querySelector('.popup__running')?.textContent ?? null};",
            [profile_id],
        )

    def test_07b_two_launches_of_a_closed_profile_at_once_start_one_engine(self):
        """#1093: its window from the menus and a tab moved there, both begun in the same turn of this engine, so the
        second is certain to find the first one's engine still starting. One engine is started, and the second
        launch's command line reaches it once it answers (before, each found no engine answering and each started
        one). The Shell holds a start for 15 s at most: an engine slower than that to answer may still get a second
        one beside it, the profile lock deciding between them and what becomes of the second launch's command line
        unobserved (ADR 0003). So then only what ADR 0003 says is checked: no more than that second start, and not
        before the hold has passed."""
        path = self.path_of(self.work)
        self.assertEqual(self.session.processes_for(path), [])
        url = self.server.url("/page/one-start")
        harness.GeckoProfileSession.enable_marionette(path)
        # The engine's own starts and sends, counted in this test's engine only (both go through the service).
        self.profiles(
            "const proto = Object.getPrototypeOf(SPS);"
            "const seen = { started: [], delivered: [] };"
            "SPS.nulavioTest1093 = seen;"
            "SPS.execProcess = function (argv) {"
            "  seen.started.push([ChromeUtils.now(), argv]);"
            "  return proto.execProcess.call(this, argv);"
            "};"
            "SPS.sendCommandLine = function (to, argv, raise) {"
            "  proto.sendCommandLine.call(this, to, argv, raise);"
            "  seen.delivered.push([ChromeUtils.now(), to, argv]);"
            "};"
            "const profile = await SPS.getProfile(args[0]);"
            "SPS.launchInstance(profile, []);"
            "SPS.launchInstance(profile, [args[1]]);",
            self.work,
            url,
        )
        other = None
        answered = False

        def seen() -> dict:
            return self.profiles("return SPS.nulavioTest1093;")

        def mine(argv: list) -> bool:  # one of the two launches' command lines, not the engine's own notices
            return url in argv or "--profiles-activate" in argv

        def done() -> bool:  # the second launch delivered, or a second engine started
            record = seen()
            return any(to == str(path) and mine(argv) for _, to, argv in record["delivered"]) or len(record["started"]) > 1

        try:
            self.assertTrue(harness.wait_until(done, timeout=90), seen())
            record = seen()
            starts = [at for at, argv in record["started"] if str(path) in argv]
            delivered = [at for at, to, argv in record["delivered"] if to == str(path) and mine(argv)]
            self.assertTrue(starts, record)
            self.assertLessEqual(len(starts), 2, record)  # the hold's, and one after it at most
            self.assertTrue(all(at - starts[0] >= 14000 for at in starts[1:]), f"a second start within the hold: {record}")
            # The engine answered within the hold: one start, and the second launch reached it.
            answered = bool(delivered) and delivered[0] - starts[0] < 14000
            if answered:
                self.assertEqual(len(starts), 1, record)
                self.assertEqual(len(delivered), 1, record)
            other = harness.GeckoProfileSession.connect(path, timeout=90)
            if len(starts) == 1:
                # One engine (answered within the hold, or reached by a send after it): the link opened there. Only a
                # second engine, which the limit allows, leaves the link unobserved.
                tabs = (
                    "return [...Services.wm.getEnumerator('navigator:browser')]"
                    ".flatMap(w => w.gBrowser.tabs.map(t => t.linkedBrowser.currentURI.spec));"
                )
                # #1377: which launch started the engine, whether the other one reached it within the hold, and when.
                starter = next(argv for _, argv in record["started"] if str(path) in argv)
                started_by = "the link's launch" if url in starter else "the window's launch"
                self.assertTrue(
                    harness.wait_until(lambda: url in other.chrome(tabs), timeout=30),
                    f"tabs {other.chrome(tabs)}; engine started by {started_by}; the other launch reached it within the "
                    f"hold: {answered}; record (ms on this engine's clock): {record}",
                )
                self.assertEqual(len(self.session.processes_for(path)), 1)
        finally:
            self.profiles("delete SPS.execProcess; delete SPS.sendCommandLine; delete SPS.nulavioTest1093;")
            if other is not None and answered:
                self.close_instance(other, path)
            else:
                # Slower than the hold, or not reached: a second engine may be left on the profile's lock, which the
                # limit allows; it is stopped here so the tests after this one find the profile closed.
                if other is not None:
                    try:
                        other.quit()
                    except (MarionetteError, OSError):
                        pass  # stopped below
                if not harness.wait_until(lambda: not self.session.processes_for(path), timeout=30):
                    harness.signal_checked(self.session.processes_for(path), signal.SIGKILL, self.session.is_session_process)
                    harness.wait_until(lambda: not self.session.processes_for(path), timeout=30)
                (path / "MarionetteActivePort").unlink(missing_ok=True)

    def test_08_settings_page_edits_and_deletes_with_confirmation(self):
        research = self.profiles("return P.create({templateId: 'research', name: 'Pesquisa'});")
        # ADR 0011: the profiles are a list of the settings page; deleting asks in the engine's own prompt.
        settings_page.open_pane(self.m, "nulavioProfiles")
        each = "moz-box-item.nulavio-profile"
        rows = settings_page.wait_rows(self.m, "nulavio-profile-list", lambda found: len(found) == 3, each)
        self.assertEqual(sum("Este perfil" in (row["description"] or "") for row in rows), 1, "the current profile is not marked")

        # Delete asks first; cancelling keeps the profile.
        settings_page.click_row(self.m, "nulavio-profile-list", str(research), "delete", each)
        self.assertIn("apaga de vez", settings_page.wait_prompt(self.m))
        settings_page.answer_prompt(self.m, False)
        time.sleep(0.5)
        self.assertIn("Pesquisa", self.listed())
        settings_page.click_row(self.m, "nulavio-profile-list", str(research), "delete", each)
        settings_page.wait_prompt(self.m)
        settings_page.answer_prompt(self.m, True)
        harness.wait_until(lambda: "Pesquisa" not in self.listed(), timeout=10)
        self.assertNotIn("Pesquisa", self.listed())
        self.assertNotIn(str(research), json.loads(self.profiles("return SPS.getDBPref('nulavio.profiles.colors');")))

    def test_09_toolbar_follows_a_rename(self):
        current = self.profiles("return (await P.current()).id;")
        self.profiles("await P.update(args[0], {name: 'Casa'});", current)
        tooltip = lambda: self.m.chrome(f"return document.getElementById('{ACTION_BUTTON}').getAttribute('tooltiptext');")  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: "Casa" in tooltip(), timeout=10), tooltip())

    def test_09b_toolbar_follows_a_rename_while_the_shell_page_is_suspended(self):
        """#1376: the Shell's background is an event page, which the engine suspends after 30 s idle. Its toolbar title
        and link menu follow nulavioProfiles.onChanged, whose listener went with the page: a rename made while it was
        suspended reached nothing, and the tooltip kept the old name until something else woke the page (the nightly
        #1371, where 09 ran after a quiet failure of 07b). Here the engine's own suspension is called first."""
        state = "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.backgroundState;"
        stop = (
            "const ext = WebExtensionPolicy.getByID('shell@nulavio.net').extension;"
            " if (ext.backgroundState !== 'stopped') { await ext.terminateBackground(); } return ext.backgroundState;"
        )
        # The engine's own idle suspension, called now: it declines while a listener's answer is pending, once.
        self.assertTrue(harness.wait_until(lambda: self.profiles(stop) == "stopped", timeout=20), self.profiles(stop))
        current = self.profiles("return (await P.current()).id;")
        was = self.profiles("return (await P.current()).name;")
        self.addCleanup(self.profiles, "await P.update(args[0], {name: args[1]});", current, was)
        tooltip = lambda: self.m.chrome(f"return document.getElementById('{ACTION_BUTTON}').getAttribute('tooltiptext');")  # noqa: E731
        self.assertNotIn("Morada", tooltip())
        # Otherwise something else woke the page, and this test would check nothing.
        self.assertEqual(self.profiles(state), "stopped", "the Shell's page was woken before the rename")
        self.profiles("await P.update(args[0], {name: 'Morada'});", current)
        self.assertTrue(harness.wait_until(lambda: "Morada" in tooltip(), timeout=10), tooltip())

    def test_10_delete_after_close(self):
        path = self.path_of(self.work)
        self.assertEqual(self.session.processes_for(path), [])
        self.profiles("await P.remove(args[0]);", self.work)
        self.assertNotIn("Trabalho", self.listed())
        self.assertTrue(harness.wait_until(lambda: not path.exists(), timeout=10), "profile files were kept")

    def test_11_sensitive_sites_profile_clears_on_close(self):
        """The "Sensitive sites" template (docs/security/phase5-spikes.md): its own profile, cleared when it closes."""
        sensitive = self.profiles("return P.create({templateId: 'sensitive', name: 'Sites sensíveis'});")
        path = self.path_of(sensitive)
        user_js = (path / "user.js").read_text()
        for line in (
            'user_pref("privacy.sanitize.sanitizeOnShutdown", true);',
            'user_pref("privacy.clearOnShutdown_v2.cookiesAndStorage", true);',
            'user_pref("xpinstall.enabled", false);',
        ):
            self.assertIn(line, user_js)
        listed = self.listed()
        self.assertEqual(listed["Sites sensíveis"]["kind"], "sensitive")
        self.assertEqual([p["kind"] for p in listed.values() if p["isCurrent"]], [None])

        def launch():
            self.profiles("return P.switchTo(args[0]);", sensitive)

        other = self.open_instance(path, launch)
        try:
            other.navigate(self.server.url("/page/sensitive"))
            other.execute("document.cookie = 'nv_s=1; path=/; max-age=86400'; localStorage.setItem('nv_s', '1');")
            self.assertIn("nv_s=1", other.execute("return document.cookie;"))
            prefs = other.chrome(
                "return [Services.prefs.getBoolPref('xpinstall.enabled'),"
                " Services.prefs.getBoolPref('privacy.sanitize.sanitizeOnShutdown')];"
            )
            self.assertEqual(prefs, [False, True])
        finally:
            self.close_instance(other, path)

        other = self.open_instance(path, launch)
        try:
            other.navigate(self.server.url("/page/sensitive-again"))
            self.assertNotIn("nv_s", other.execute("return document.cookie;"), "a cookie survived closing")
            self.assertIsNone(other.execute("return localStorage.getItem('nv_s');"), "site storage survived closing")
            visits = chrome_async(
                other,
                "const {PlacesUtils} = ChromeUtils.importESModule('resource://gre/modules/PlacesUtils.sys.mjs');"
                "return (await PlacesUtils.history.fetch(args[0])) !== null;",
                [self.server.url("/page/sensitive")],
            )
            self.assertEqual(visits, {"ok": False}, "history survived closing")
        finally:
            self.close_instance(other, path)

        # The settings page says what this profile does when it closes, on its row.
        settings_page.open_pane(self.m, "nulavioProfiles")
        says = lambda found: any(  # noqa: E731
            row["data"].get("profile") == str(sensitive) and "apagados sempre que ele fecha" in (row["description"] or "")
            for row in found
        )
        settings_page.wait_rows(self.m, "nulavio-profile-list", says, "moz-box-item.nulavio-profile")

    def test_12_create_sheet_fills_and_creates_only_on_submit(self):
        """UX4 (audit SPA-09): "Novo perfil…" opens a sheet; a template only fills it."""
        before = set(self.listed())
        self.m.navigate(self.shell_url + "profiles/popup.html")
        self.assertTrue(harness.wait_until(self.ready, timeout=15))
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#new-profile")})
        self.assertEqual(
            self.m.execute(
                "const $ = id => document.getElementById(id);"
                "return [$('menu').hidden, $('sheet').hidden, document.activeElement.id];"
            ),
            [True, False, "sheet-name"],
        )
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element('#templates button[data-template="research"]')})
        filled = self.m.execute(
            "const f = document.getElementById('sheet');"
            "return {name: f.elements.name.value, avatar: f.elements.avatar.value, color: f.elements.color.value,"
            " pressed: [...document.querySelectorAll('#templates button[aria-pressed=true]')].map(b => b.dataset.template)};"
        )
        self.assertEqual(filled, {"name": "Pesquisa", "avatar": "book", "color": "violet", "pressed": ["research"]})
        # The icon is a grid of glyph tiles; only the chosen one wears the template's colour.
        grid = self.m.execute(GRID, ["#sheet-avatars .swatches--glyphs", "violet"])
        self.assertEqual(
            grid, {"legend": "Ícone", "count": 14, "named": True, "glyphs": 14, "chosen": "book", "tinted": True, "quiet": True}
        )
        time.sleep(0.5)
        self.assertEqual(set(self.listed()), before, "a template created a profile before Criar")
        # Back returns to the menu with nothing created.
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#sheet-back")})
        self.assertEqual(
            self.m.execute("return [document.getElementById('menu').hidden, document.activeElement.id];"), [False, "new-profile"]
        )
        # "Proteger com senha" continues in the Vault's own steps, prefilled; nothing is created here.
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#new-profile")})
        self.m.execute(
            "const f = document.getElementById('sheet');"
            "f.elements.name.value = 'Banco seguro'; f.elements.protect.checked = true;"
        )
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#sheet-create")})
        vault = harness.wait_until(
            lambda: next(
                (u for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);") if "/vault/create.html?" in u),
                None,
            ),
            timeout=10,
        )
        self.assertTrue(vault, "the protected steps did not open")
        self.assertIn("name=Banco+seguro", vault)
        self.assertEqual(set(self.listed()), before)
        self.m.navigate(vault)
        harness.wait_until(lambda: self.m.execute("return document.querySelectorAll('#templates button').length;"), timeout=10)
        self.assertEqual(self.m.execute("return document.getElementById('name').value;"), "Banco seguro")
        # The name is not asked twice: the Vault starts at the protection step, showing the profile (FR-06).
        settled = "const s = document.body.dataset.step; return s === 'protection' || s === 'unavailable' ? s : null;"
        step = harness.wait_until(lambda: self.m.execute(settled), timeout=10)
        if step == "protection":
            self.assertIn("Banco seguro", self.m.execute("return document.getElementById('summary').textContent;"))
            self.assertEqual(self.m.execute("return document.getElementById('progress').textContent;")[-6:], "1 de 2")

    def test_13_typing_filters_the_profile_menu(self):
        """UX4 (audit SPA-17): letters filter the list by name (accents ignored), Escape clears it."""
        made = [self.profiles("return P.create({name: args[0]});", name) for name in ("Álbum", "Bolsa")]
        try:
            self.m.navigate(self.shell_url + "profiles/popup.html")
            self.assertTrue(harness.wait_until(self.ready, timeout=15))
            self.m.execute("document.querySelector('#others .popup__item').focus();")
            self.m.send("WebDriver:ElementSendKeys", {"id": self.m.find_element("#others .popup__item"), "text": "alb"})
            shown = lambda: self.m.execute(  # noqa: E731
                "return [...document.querySelectorAll('#others li:not([hidden]) .popup__name')].map(n => n.textContent);"
            )
            self.assertTrue(harness.wait_until(lambda: shown() == ["Álbum"], 5), shown())
            self.assertEqual(
                self.m.execute("return [document.activeElement.id, document.getElementById('filter').value];"), ["filter", "alb"]
            )
            self.m.send("WebDriver:ElementSendKeys", {"id": self.m.find_element("#filter"), "text": "zz"})
            self.assertTrue(
                harness.wait_until(lambda: not self.m.execute("return document.getElementById('filter-none').hidden;"), 5)
            )
            self.m.send("WebDriver:ElementSendKeys", {"id": self.m.find_element("#filter"), "text": "\ue00c"})  # Escape
            self.assertTrue(
                harness.wait_until(
                    lambda: len(shown()) >= 2 and self.m.execute("return document.getElementById('filter').hidden;"), 5
                )
            )
        finally:
            for profile_id in made:
                self.profiles("await P.remove(args[0]);", profile_id)

    def test_14_the_buttons_ink_follows_the_toolbars_scheme_not_the_pages(self):
        """#368: the profile button is drawn in the toolbar's ink. The Shell's background page is windowless: a desktop's
        scheme change reached the browser window but not the page's own matchMedia, so the button kept the other scheme's
        ink (1.78:1 on KDE). Here the toolbar is dark and the pages light (a setting people choose too), and the
        appearance change is announced as the desktop announces it; the ink must be the toolbar's. Then both turn light."""
        drawn = lambda: drawn_ink(self.m)  # noqa: E731
        for pref in ("browser.theme.toolbar-theme", "browser.theme.content-theme"):
            self.addCleanup(self.m.chrome, f"Services.prefs.clearUserPref('{pref}');" + ANNOUNCE_LOOK)
        self.m.chrome(
            "Services.prefs.setIntPref('browser.theme.content-theme', 1);"  # pages light
            "Services.prefs.setIntPref('browser.theme.toolbar-theme', 0);" + ANNOUNCE_LOOK  # toolbar dark
        )
        self.assertTrue(harness.wait_until(lambda: (d := drawn()) and d["dark"] and is_ink(d["ink"], INK_DARK), 10), drawn())
        self.m.chrome("Services.prefs.setIntPref('browser.theme.toolbar-theme', 1);" + ANNOUNCE_LOOK)
        self.assertTrue(harness.wait_until(lambda: (d := drawn()) and not d["dark"] and is_ink(d["ink"], INK_LIGHT), 10), drawn())


@unittest.skipUnless(harness.nulavio_engine(), "engine profiles need the Nulavio build (NULAVIO_ENGINE)")
class SuspendedShellInkTest(unittest.TestCase):
    """#1378: the toolbar's profile button is drawn in the toolbar's ink and redrawn on nulavioPersonalise.onChanged
    (test_14). The Shell's background is an event page, which the engine suspends after 30 s idle, and the event's
    listener went with the page: a light/dark change made while it was suspended reached nothing, and the button kept
    the other scheme's ink until something else woke the page.

    A profile of its own, with no other profile created: once a group exists, the engine's profile service rewrites
    the profile's theme colours on every appearance change (SelectableProfileService.lookAndFeelChanged and
    matchMediaObserver, Firefox 161), and that write wakes the page through nulavioProfiles.onChanged (persistent since
    #1376), which would redraw the ink without this event. A subscriber of NulavioProfiles stands watch: it hears what
    that event would, and must hear nothing."""

    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def test_the_buttons_ink_follows_a_scheme_change_while_the_shell_page_is_suspended(self):
        m = self.m
        drawn = lambda: drawn_ink(m)  # noqa: E731
        for pref in ("browser.theme.toolbar-theme", "browser.theme.content-theme"):
            self.addCleanup(m.chrome, f"Services.prefs.clearUserPref('{pref}');" + ANNOUNCE_LOOK)
        # Toolbar and pages light, drawn by the live page.
        m.chrome(
            "Services.prefs.setIntPref('browser.theme.content-theme', 1);"
            "Services.prefs.setIntPref('browser.theme.toolbar-theme', 1);" + ANNOUNCE_LOOK
        )
        self.assertTrue(harness.wait_until(lambda: (d := drawn()) and is_ink(d["ink"], INK_LIGHT), 10), drawn())
        # Whatever would fire nulavioProfiles.onChanged while the page is stopped, the only time it could wake the page
        # (a direct subscriber: no Shell page is involved; the woken page's own reads come after the wake).
        watch = (
            f"const P = {MODULE}; const ext = WebExtensionPolicy.getByID('shell@nulavio.net').extension;"
            " window.__nv1378 = { heard: 0 };"
            " window.__nv1378.stop = P.subscribe(() => { if (ext.backgroundState === 'stopped') window.__nv1378.heard += 1; });"
        )
        m.chrome(watch)
        self.addCleanup(m.chrome, "window.__nv1378?.stop(); delete window.__nv1378;")
        heard = lambda: m.chrome("return window.__nv1378.heard;")  # noqa: E731
        state = "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.backgroundState;"
        stop = (
            "const ext = WebExtensionPolicy.getByID('shell@nulavio.net').extension;"
            " if (ext.backgroundState !== 'stopped') { await ext.terminateBackground(); } return ext.backgroundState;"
        )
        # The engine's own idle suspension, called now: it declines while a listener's answer is pending, once.
        self.assertTrue(harness.wait_until(lambda: chrome_async(m, stop).get("ok") == "stopped", timeout=20))
        self.assertTrue((d := drawn()) and is_ink(d["ink"], INK_LIGHT), d)
        # Otherwise something else woke the page, and this test would check nothing.
        self.assertEqual(m.chrome(state), "stopped", "the Shell's page was woken before the scheme changed")
        before = heard()
        m.chrome("Services.prefs.setIntPref('browser.theme.toolbar-theme', 0);" + ANNOUNCE_LOOK)  # toolbar dark
        self.assertTrue(harness.wait_until(lambda: (d := drawn()) and is_ink(d["ink"], INK_DARK), 10), drawn())
        # The page was woken by the appearance change, not by a profile change.
        self.assertEqual(heard(), before, "nulavioProfiles.onChanged fired while the page was stopped: it may have woken it")


if __name__ == "__main__":
    unittest.main()
