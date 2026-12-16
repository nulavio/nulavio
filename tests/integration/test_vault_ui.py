"""Protected profiles in the browser UI (S6): create in three decisions, then every state of the
locked-profile page. Nulavio build only; needs gocryptfs, FUSE and libsodium.

The pages talk to the Nulavio tools installed next to the engine (nulavio-tools/), which do
the cryptography in a separate process. The system keyring is a stand-in `secret-tool`
(NULAVIO_SECRET_TOOL) inside the throwaway home; passwords are artificial. Screenshots of
each state go to tests/artifacts/ (light and dark) for design review.
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
import settings_page
from fake_avahi import FAKE_BUSCTL
from phone_link_ref import LinkedPhone
from phone_reference import ReferencePhone
from staged_mount import StagedMount

from nulavio_launcher.vault import sodium, storage

PASSWORD = "artificial pass 11"
READY = sodium.available() and storage.tools_available()
SHELL = "resource://builtin-addons/nulavio-shell/modules"
PRELUDE = (
    f'const V = ChromeUtils.importESModule("{SHELL}/NulavioVault.sys.mjs").NulavioVault;'
    f'const P = ChromeUtils.importESModule("{SHELL}/NulavioProfiles.sys.mjs").NulavioProfiles;'
    f'const R = ChromeUtils.importESModule("{SHELL}/NulavioRouting.sys.mjs").NulavioRouting;'
    'const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")'
    ".SelectableProfileService;"
)
# A pause for test_16k and test_16l (#1544), and nothing else: own properties of the NulavioProfiles singleton (and of
# NulavioRouting's, for openIn) over some of its methods, each of which calls the method itself with what it was given
# and answers what it answers. One of them waits once, at one point, until the test lets it go on (GATE_GO). GATE_OFF
# ends the gate (#1544 review): from then on a call it wraps fails ("test-ended") when it arrives and when it goes on
# after each of its waits (the pause, the real check, the profile made), so a launch that began before, even one still
# waiting on the Vault's helper short of the hold, starts nothing, and a profile made for the page is removed again.
# GATE_OFF takes the stand-ins away (instance properties, as test_11's P.list) only once no call that began is still
# running and the calls the test expects (GATE_EXPECT, after a click of its own) have come; until then it answers
# false, and gate_off() asks again. A gate left there keeps refusing, and the next one is refused ("gate-busy").
# The refusals are kept to the test's own profile: its folder for a launch, the name the test typed for a creation.
GATE_BASE = (
    "if (P.__gate) { throw Object.assign(new Error('a gate is still there'), {code: 'gate-busy'}); }"
    "const proto = Object.getPrototypeOf(P);"
    "const gate = {reached: false, released: false, off: false, id: null, path: null, entered: 0, expect: 0,"
    " running: new Set()};"
    "const live = () => { if (gate.off) { throw Object.assign(new Error('the test ended'), {code: 'test-ended'}); } };"
    "const track = run => { gate.running.add(run); const over = () => gate.running.delete(run); run.then(over, over);"
    " return run; };"
    "const pause = () => new Promise((resolve, reject) => Object.assign(gate, {go: resolve, stop: reject, reached: true}));"
    "P.__gate = gate;"
)
# GATE_HOLD: the check NulavioProfiles.sendOrStart runs just before it starts an engine on the profile at args[0]
# (`beforeStart`: the hold for an unlocked profile, holdForStart, from #launchChecked and from routing's #launchRouted)
# waits before it runs, once nothing answered and an engine would be started. The ways a launch comes in, the profile
# panel's switchTo and routing's openIn, are counted while they run, so GATE_OFF waits for one still short of the hold.
GATE_HOLD = GATE_BASE + (
    "gate.path = args[0];"
    "let armed = false;"
    "for (const [target, name] of [[P, 'switchTo'], [R, 'openIn']]) {"
    " const real = target[name];"
    " target[name] = function (...given) { gate.entered += 1; return track(real.apply(this, given)); };"
    "}"
    "P.sendOrStart = function (path, sent, start, beforeStart) {"
    " if (path !== gate.path) { return proto.sendOrStart.call(this, path, sent, start, beforeStart); }"
    " return track((async () => {"
    "  live();"
    "  const check = beforeStart;"
    "  if (check) {"
    "   const first = !armed;"
    "   armed = true;"
    "   beforeStart = async () => {"
    "    live();"
    "    if (first && !gate.reached) { await pause(); live(); }"
    "    const held = await check();"
    "    live();"  # the last point before an engine starts: a hold taken after the test ended starts nothing
    "    return held;"
    "   };"
    "  }"
    "  return proto.sendOrStart.call(this, path, sent, start, beforeStart);"
    " })());"
    "};"
    "return true;"
)
# GATE_CREATE: NulavioProfiles.create for a profile named args[0] (the page calls it from the Vault's createProtected)
# waits once it made the profile, before it answers; the profile's id and folder are in P.__gate then. A creation the
# gate ends is removed again before it fails, as createProtected removes one whose protection failed.
GATE_CREATE = GATE_BASE + (
    "gate.name = args[0];"
    "P.create = function (...given) {"
    " if (given[0]?.name !== gate.name) { return proto.create.apply(this, given); }"
    " gate.entered += 1;"
    " return track((async () => {"
    "  live();"
    "  const id = await proto.create.apply(this, given);"
    "  const first = gate.id === null;"
    "  if (first) { gate.id = id; }"
    "  try {"
    "   live();"
    "   if (first) {"
    "    gate.path = (await SPS.getProfile(id)).path;"
    "    live();"
    "    await pause();"
    "    live();"
    "   }"
    "  } catch (e) {"
    "   await P.remove(id, {lastUnprotected: true}).catch(() => null);"
    "   throw e;"
    "  }"
    "  return id;"
    " })());"
    "};"
    "return true;"
)
GATE_REACHED = "return P.__gate?.reached ? {id: P.__gate.id, path: P.__gate.path ?? null} : null;"
GATE_GO = "P.__gate.released = true; P.__gate.go(); return true;"
GATE_EXPECT = "P.__gate.expect += 1; return true;"
GATE_OFF = (
    "const gate = P.__gate;"
    "if (!gate) { return true; }"
    "gate.off = true;"
    "if (!gate.released) { gate.stop?.(Object.assign(new Error('the test ended'), {code: 'test-ended'})); }"
    "if (gate.running.size > 0 || gate.entered < gate.expect) { return false; }"
    "delete P.sendOrStart; delete P.create; delete P.switchTo; delete R.openIn; delete P.__gate;"
    "return true;"
)
FAKE_SECRET_TOOL = """#!/usr/bin/python3 -I
import json, os, sys
store = os.environ["NV_FAKE_KEYRING"]
items = json.load(open(store)) if os.path.exists(store) else []
cmd, rest = sys.argv[1], sys.argv[2:]
if cmd == "store":
    rest = rest[1:]
attrs = dict(zip(rest[::2], rest[1::2]))
if cmd == "store":
    items = [i for i in items if i["attrs"] != attrs] + [{"attrs": attrs, "secret": sys.stdin.read()}]
elif cmd == "lookup":
    match = [i for i in items if i["attrs"] == attrs]
    if not match:
        sys.exit(1)
    sys.stdout.write(match[0]["secret"])
elif cmd == "clear":
    items = [i for i in items if i["attrs"] != attrs]
open(store, "w").write(json.dumps(items))
"""


@unittest.skipUnless(READY and harness.nulavio_engine(), "needs the Nulavio build, gocryptfs, FUSE and libsodium")
class VaultUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        tool = cls.session.tmp / "secret-tool"
        tool.write_text(FAKE_SECRET_TOOL)
        tool.chmod(0o700)
        cls.keyring_store = cls.session.tmp / "keyring.json"
        cls.session.env["NULAVIO_SECRET_TOOL"] = str(tool)
        cls.session.env["NV_FAKE_KEYRING"] = str(cls.keyring_store)
        # The phone is found through a stand-in for Avahi: nothing is announced on the real network.
        busctl = cls.session.tmp / "busctl"
        busctl.write_text(FAKE_BUSCTL.format(python=sys.executable))
        busctl.chmod(0o700)
        cls.avahi = cls.session.tmp / "avahi.json"
        cls.session.env["NULAVIO_BUSCTL"] = str(busctl)
        cls.session.env["NV_FAKE_AVAHI"] = str(cls.avahi)
        cls.m = cls.session.start()
        # Connecting a phone is offered by default (D10 revised 2026-11-10); test 13 turns it off.
        cls.m.chrome('Services.prefs.setBoolPref("nulavio.vault.phone.pairing", true);')
        cls.base = cls.m.chrome('return WebExtensionPolicy.getByID("shell@nulavio.net").getURL("");')
        cls.shots = harness.artifacts_dir() / "vault-ui"
        cls.shots.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        try:
            # The engines first, those on a volume too, then each volume, then the folder (harness, #1038).
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    # -- helpers -------------------------------------------------------------------

    def call(self, body: str, *args):
        script = (
            "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
            f"(async () => {{ {PRELUDE} {body} }})()"
            ".then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
        )
        self.m.set_context("chrome")
        try:
            result = self.m.execute_async(script, list(args))
        finally:
            self.m.set_context("content")
        if "error" in result:
            raise AssertionError(result["error"])
        return result["ok"]

    def gate_off(self) -> None:
        """test_16k's and test_16l's gate ended (GATE_OFF), and its stand-ins taken away once no call it wraps is still
        running (#1544 review); until then each call that comes fails, so nothing that began goes on after the test."""
        self.assertTrue(
            harness.wait_until(lambda: self.call(GATE_OFF), timeout=90),
            "a call at the test's gate did not end: its stand-ins stay, and refuse it",
        )

    def unlock_with_link(self, profile_id: int, url: str) -> str:
        """The unlock page for a link held back for this profile, as routing opens it: the page's address
        names the profile and the id of the held link; the link itself is read from the routing module."""
        held = self.call("return R.hold('vault/unlock.html', {u: args[0], p: args[1]});", url, profile_id)
        return f"vault/unlock.html?p={profile_id}&h={held}"

    def open_page(self, page: str) -> None:
        # A new tab, as the browser opens these pages (the unlock page closes its tab after success).
        self.m.switch_to(self.m.window_handles()[0])
        handle = self.m.send("WebDriver:NewWindow", {"type": "tab"})["handle"]
        self.m.switch_to(handle)
        self.m.navigate(self.base + page)
        self.assertTrue(
            harness.wait_until(lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=30)
        )

    def state(self, attribute: str = "state") -> str:
        return self.m.execute(f"return document.body.dataset.{attribute};")

    def wait_state(self, expected: str, attribute: str = "state", timeout: float = 60) -> None:
        ok = harness.wait_until(lambda: self.state(attribute) == expected, timeout=timeout)
        if not ok:
            errors = self.m.execute(
                "return ['protection-error','recovery-error'].map(id=>document.getElementById(id)?.textContent ?? '');"
            )
            self.fail(
                f"{attribute} is {self.state(attribute)!r}, expected {expected!r}; "
                f"status: {self.status_text()}; inline errors: {errors}"
            )

    def status_text(self) -> str:
        return self.m.execute("return document.getElementById('status')?.textContent ?? '';")

    def status_line(self) -> dict:
        """The status line as drawn: its level, the mark before the words, and whether errors use the critical colour."""
        return self.m.execute(
            "const s = document.getElementById('status'); const before = getComputedStyle(s, '::before');"
            "const probe = v => { const e = document.createElement('i'); e.style.color = v; document.body.append(e);"
            " const out = getComputedStyle(e).color; e.remove(); return out; };"
            "return {level: s.dataset.level, text: s.textContent, mark: before.content, mask: before.maskImage,"
            " color: getComputedStyle(s).color, critical: probe('var(--nv-color-status-criticalText)'),"
            " warning: probe('var(--nv-color-status-warning)'), state: document.body.dataset.state};"
        )

    def assert_status(self, level: str) -> dict:
        line = self.status_line()
        self.assertEqual(line["level"], level, line)
        # Marks are SVG masks now (Calmaria): the check only for a result that happened.
        self.assertEqual("icon-check.svg" in line["mask"], level == "ok", f"✓ only for a result that happened: {line}")
        if level == "error":
            self.assertEqual(line["color"], line["critical"], "errors use the critical style")
            self.assertIn("icon-critical.svg", line["mask"], "errors carry the critical icon")
        if level == "warn":
            self.assertEqual(line["color"], line["warning"])
            self.assertIn("icon-warning.svg", line["mask"], "a warning carries the warning icon")
        return line

    def type_into(self, element_id: str, text: str) -> None:
        self.m.execute(
            "const el = document.getElementById(arguments[0]); el.focus(); el.value = arguments[1];"
            "el.dispatchEvent(new Event('input', {bubbles: true}));",
            [element_id, text],
        )

    def click(self, selector: str) -> None:
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element(selector)})

    def shoot(self, name: str, element: str | None = None) -> None:
        """Light and dark captures through the tokens' own data-theme switch (as the design screenshots)."""
        for scheme in ("light", "dark"):
            # Re-render the whole page in that scheme (headless captures can reuse stale pixels otherwise).
            self.m.execute(
                "document.documentElement.dataset.theme = arguments[0]; document.body.style.display = 'none';"
                "document.body.offsetHeight; document.body.style.display = ''; return document.body.offsetHeight;",
                [scheme],
            )
            time.sleep(0.3)
            if element:  # only the section that holds it (long pages)
                self.m.execute(
                    "const keep = document.querySelector(arguments[0]).closest('section');"
                    "for (const s of document.querySelectorAll('section.section')) { s.hidden = s !== keep; }",
                    [element],
                )
                time.sleep(0.2)
            (self.shots / f"{name}-{scheme}.png").write_bytes(self.m.screenshot_png(full=True))
        self.m.execute("delete document.documentElement.dataset.theme;")

    def password_prompt(self, wait: float = 3) -> bool:
        """Whether the engine's password manager offers to save a login, in any tab (these pages open in the background)."""
        script = (
            "for (const w of Services.wm.getEnumerator('navigator:browser')) {"
            " if (w.gBrowser.browsers.some(b => w.PopupNotifications.getNotification('password', b))) { return true; } }"
            "return false;"
        )
        return harness.wait_until(lambda: self.m.chrome(script), timeout=wait, interval=0.25)

    def profile_path(self, profile_id: int) -> Path:
        return Path(self.call("return (await SPS.getProfile(args[0])).path;", profile_id))

    def create_via_api(self, name: str, *, password: str | None, keyring: bool) -> tuple[int, str]:
        details = {"name": name, "templateId": "banking", "keyring": keyring}
        if password:
            details["password"] = password
        created = self.call("return V.createProtected(args[0]);", details)
        return created["id"], created["recoveryCode"]

    def instances(self, path: Path) -> list[int]:
        """Engine instances of a profile (not the Vault's watcher, which also names the path)."""
        engine = str(self.session.engine.path)
        return [
            pid
            for pid in self.session.processes_for(path)
            if Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode() == engine
        ]

    def start_entry(self) -> tuple[str, list[str]]:
        """The folder a plain start opens (the profile group's entry in profiles.ini), and every profile the file names."""
        ini = next(self.session.tmp.rglob("profiles.ini"))
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.optionxform = str
        parsed.read(ini, encoding="utf-8")
        profiles = [parsed[name] for name in parsed.sections() if name.startswith("Profile")]
        group = next(section for section in profiles if section.get("StoreID"))
        folder = Path(group["Path"])
        return str(folder if folder.is_absolute() else ini.parent / folder), [section["Name"] for section in profiles]

    def engines(self, path: Path) -> list[int]:
        """instances(), listed again when one exited between its listing and the read of its command line."""
        while True:
            try:
                return self.instances(path)
            except OSError:
                continue

    def staged_mount(self, path: Path, tag: str) -> StagedMount:
        """A folder at `P.plaintext-migrating` with a file system mounted inside it (tests/lib/staged_mount.py), cleaned
        up after the test: no engine left on P, nothing left mounted."""
        return StagedMount(self, path, tmp=self.session.tmp, password=PASSWORD, engines=lambda: self.engines(path), tag=tag)

    def stop_instance(self, path: Path) -> None:
        for pid in self.instances(path):
            os.kill(pid, 15)
        self.assertTrue(harness.wait_until(lambda: not self.instances(path), timeout=30))

    # -- tests ---------------------------------------------------------------------

    def test_01_create_a_protected_profile_in_three_decisions(self):
        self.open_page("vault/create.html")
        self.wait_state("profile", "step")
        # "Tentar de novo" belongs to a failed state the page lists, never to a page that just opened.
        self.assertIsNone(self.m.execute("return document.querySelector('.moment__retry');"))
        # The pressed template looks pressed (DS-05): another surface and edge, and a ✓, not only aria-pressed.
        templates = self.m.execute(
            "return [...document.querySelectorAll('#templates button')].map(b => ({pressed: b.getAttribute('aria-pressed'),"
            " bg: getComputedStyle(b).backgroundColor, border: getComputedStyle(b).borderTopColor,"
            " mark: getComputedStyle(b, '::before').content, mask: getComputedStyle(b, '::before').maskImage}));"
        )
        pressed = [b for b in templates if b["pressed"] == "true"]
        others = [b for b in templates if b["pressed"] == "false"]
        self.assertEqual(len(pressed), 1, templates)
        self.assertTrue(others)
        for other in others:
            self.assertNotEqual((pressed[0]["bg"], pressed[0]["border"]), (other["bg"], other["border"]))
            self.assertEqual(other["mark"], "none")
        self.assertEqual(pressed[0]["mark"], '""')  # a check drawn by an SVG mask, not a font glyph
        self.assertIn("icon-check.svg", pressed[0]["mask"])
        # Native radios and checkboxes take the brand accent, not the toolkit's blue (DS-11).
        accent = self.m.execute(
            "const probe = document.createElement('i'); probe.style.color = 'var(--nv-color-accent-default)';"
            "document.body.append(probe); const want = getComputedStyle(probe).color; probe.remove();"
            "return [getComputedStyle(document.querySelector('input[name=method]')).accentColor, want];"
        )
        self.assertEqual(accent[0], accent[1])
        self.shoot("create-1-profile")
        self.type_into("name", "Cofre UI")
        self.click("#step-profile button[type=submit]")
        self.wait_state("protection", "step")
        self.assertEqual(self.m.execute("return document.activeElement.type;"), "radio")
        # The password protects the files while the profile is locked, not while it is open (SB-14).
        hint = self.m.execute("return document.querySelector('[data-i18n=vaultChoosePasswordHint]').textContent;")
        self.assertIn("bloqueado", hint)
        self.assertIn("aberto", hint)
        # A refused field is marked (the 2 px critical edge) and described by its message, and both go when
        # the person types in it again (accessibility.md; audit 2026-11 S-04).
        refused = (
            "const f = document.getElementById(arguments[0]);"
            "return [f.getAttribute('aria-invalid'), f.getAttribute('aria-describedby'), document.activeElement.id,"
            " document.getElementById(arguments[1]).textContent.length > 0];"
        )
        self.type_into("password", "short")
        self.type_into("password2", "short")
        self.click("#step-protection button[type=submit]")
        self.assertEqual(
            self.m.execute(refused, ["password", "protection-error"]), ["true", "protection-error", "password", True]
        )
        self.type_into("password", PASSWORD)
        self.assertEqual(self.m.execute(refused, ["password", "protection-error"]), [None, None, "password", False])
        self.type_into("password2", PASSWORD + "x")
        self.click("#step-protection button[type=submit]")
        self.assertEqual(
            self.m.execute(refused, ["password2", "protection-error"]), ["true", "protection-error", "password2", True]
        )
        self.assertIsNone(self.m.execute(refused, ["password", "protection-error"])[0], "only the field that was refused")
        self.type_into("password2", PASSWORD)
        self.assertEqual(self.m.execute(refused, ["password2", "protection-error"]), [None, None, "password2", False])
        self.shoot("create-2-protection")
        # The refusals above moved focus (and the page) back up to the fields; the capture's re-render
        # leaves the headless page unscrollable for a pointer click, so this one is a script click.
        self.m.execute("document.querySelector('#step-protection button[type=submit]').click();")
        self.wait_state("recovery", "step", timeout=90)
        code = self.m.execute("return document.getElementById('code').dataset.code;")
        # UX4 (SB-08): 7 numbered groups, and the heading (not a field below the code) has the keyboard.
        self.assertEqual(self.m.execute("return document.querySelectorAll('#code > li').length;"), 7)
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "headline")
        self.assertRegex(code, r"^([0-9A-HJKMNP-TV-Z]{4}-){6}[0-9A-HJKMNP-TV-Z]{4}$")
        self.shoot("create-3-recovery")
        groups = code.split("-")
        index = lambda label: int(self.m.execute(f"return document.getElementById('{label}').textContent.match(/\\d+/)[0];")) - 1  # noqa: E731
        self.type_into("group-a", "ZZZZ")
        self.type_into("group-b", groups[index("group-b-label")])
        self.click("#step-recovery button[type=submit]")
        self.assertEqual(self.state("step"), "recovery")  # a wrong group is caught
        # ...and it is the group that differs that is marked, not the other one.
        self.assertEqual(self.m.execute(refused, ["group-a", "recovery-error"]), ["true", "recovery-error", "group-a", True])
        self.assertIsNone(self.m.execute(refused, ["group-b", "recovery-error"])[0])
        self.type_into("group-a", groups[index("group-a-label")].lower())
        self.click("#step-recovery button[type=submit]")
        self.wait_state("done", "step")
        self.assertEqual(self.m.execute("return document.getElementById('code').textContent;"), "")  # no longer on screen
        self.assertIsNone(self.m.execute("return document.getElementById('code').dataset.code ?? null;"))
        self.shoot("create-4-done")
        profile = next(p for p in self.call("return (await P.list()).profiles;") if p["name"] == "Cofre UI")
        self.assertEqual((profile["encrypted"], profile["locked"]), (True, True))
        path = self.profile_path(profile["id"])
        self.assertEqual(list(path.iterdir()), [])
        self.assertTrue((path.parent / f"{path.name}.vault" / "vault.json").exists())
        type(self).created_id = profile["id"]
        # "Abrir <perfil>" on the last screen: the profile was created locked, so it opens through its unlock
        # page (it used to answer "Esse perfil está bloqueado" and stop there).
        self.click("#done-actions .button--primary")
        unlock = f"/vault/unlock.html?p={profile['id']}"
        tabs = "return gBrowser.tabs.map(tab => tab.linkedBrowser.currentURI.pathQueryRef);"
        self.m.set_context("chrome")
        try:
            opened = harness.wait_until(lambda: any(t.startswith(unlock) for t in self.m.execute(tabs)), 10)
            self.assertTrue(opened, self.m.execute(tabs))
            self.m.execute(
                "gBrowser.removeTab(gBrowser.tabs.find(tab => tab.linkedBrowser.currentURI.filePath === '/vault/unlock.html'));"
            )
        finally:
            self.m.set_context("content")
        self.assertEqual(self.m.execute("return document.getElementById('status').textContent;"), "")

    def test_02_unlock_page_wrong_then_right_password_opens_the_profile_and_relocks(self):
        profile_id = self.created_id
        path = self.profile_path(profile_id)
        url = self.server.url("/page/vault-opened")
        self.open_page(self.unlock_with_link(profile_id, url))
        self.wait_state("idle")
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "password")  # keyboard first
        self.assertEqual(self.m.execute("return document.getElementById('url').textContent;"), url)
        self.shoot("unlock-idle")
        # Typed with real keys: the engine's password manager only captures what a person typed.
        self.m.send("WebDriver:ElementSendKeys", {"id": self.m.find_element("#password"), "text": "not the password"})
        self.click("#password-form button[type=submit]")
        self.wait_state("error")
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "password")
        self.assert_status("error")  # critical colour and icon, no ✓ and no amber (SB-12)
        # The refused field is marked and the message is its description; neither outlives the attempt.
        marked = (
            "const f = document.getElementById(arguments[0]);"
            "return [f.getAttribute('aria-invalid'), f.getAttribute('aria-describedby')];"
        )
        self.assertEqual(self.m.execute(marked, ["password"]), ["true", "status"])
        self.shoot("unlock-error")
        # The profile's password is never offered to this profile's password manager, which may be unprotected.
        origin = self.base.rstrip("/")
        self.assertFalse(self.m.chrome("return Services.logins.getLoginSavingEnabled(arguments[0]);", [origin]))
        self.assertFalse(self.password_prompt(), "the engine offered to save the profile's password")
        self.click("#use-recovery")
        self.assertEqual((self.state(), self.status_text()), ("idle", ""), "the password's error stayed over the other form")
        self.assertIsNone(self.m.execute(marked, ["password"])[0])
        self.type_into("recovery", "1234")
        self.click("#recovery-form button[type=submit]")
        self.wait_state("error")
        self.assertEqual(self.m.execute(marked, ["recovery"]), ["true", "status"])
        self.click("#recovery-back")
        self.assertEqual((self.state(), self.m.execute(marked, ["recovery"])[0]), ("idle", None))
        self.assertEqual(self.server.requests_to("/page/vault-opened"), [])  # nothing loaded while locked
        self.type_into("password", PASSWORD)
        self.click("#password-form button[type=submit]")
        # Progress is not a result: no ✓ while unlocking; then the result says when it locks again (SB-12, SB-14).
        seen: dict[str, dict] = {}

        def watch():
            line = self.status_line()
            seen.setdefault(line["state"], line)
            return line["state"] == "unlocked"

        self.assertTrue(harness.wait_until(watch, timeout=60, interval=0.1), f"never showed unlocked: {seen}")
        if "unlocking" in seen:  # usually caught; the unlock can be faster than one poll
            self.assertEqual((seen["unlocking"]["level"], "icon-check.svg" in seen["unlocking"]["mask"]), ("progress", False))
        self.assertEqual(seen["unlocked"]["level"], "ok")
        self.assertIn("última janela", seen["unlocked"]["text"])
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60), "the profile did not start")
        self.assertTrue(harness.wait_until(lambda: self.server.requests_to("/page/vault-opened"), timeout=60))
        # While it is open, Settings says when it locks again, next to "Lock now" (SB-14).
        self.m.switch_to(self.m.window_handles()[0])
        settings_page.open_pane(self.m, "nulavioProfiles")
        relocks = lambda found: any(  # noqa: E731
            row["data"].get("profile") == str(profile_id) and "última janela" in (row["description"] or "") for row in found
        )
        settings_page.wait_rows(self.m, "nulavio-profile-list", relocks, "moz-box-item.nulavio-profile", timeout=20)
        self.stop_instance(path)
        box = storage.Container(path)
        self.assertTrue(harness.wait_until(lambda: not box.mounted(), timeout=30), "not locked after the window closed")
        self.assertEqual(list(path.iterdir()), [])

    def test_03_computer_login_unavailable_offers_the_password(self):
        profile_id, _ = self.create_via_api("Login", password=PASSWORD, keyring=True)
        self.keyring_store.write_text("[]")  # e.g. the keyring was reset
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("idle")
        self.click("#use-keyring")
        self.wait_state("device-unavailable")
        self.assert_status("error")
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "password")
        # The pointer is still on the button: hover feedback is visible (state tokens are opacities).
        self.assertNotEqual(self.m.execute("return getComputedStyle(document.getElementById('use-keyring')).boxShadow;"), "none")
        self.shoot("unlock-device-unavailable")

    def test_04_only_the_recovery_code_left(self):
        profile_id, code = self.create_via_api("SoLogin", password=None, keyring=True)
        self.keyring_store.write_text("[]")
        url = self.server.url("/page/recovery-opened")
        self.open_page(self.unlock_with_link(profile_id, url))
        self.wait_state("idle")  # computer login is still offered first
        self.click("#use-keyring")
        self.wait_state("device-unavailable")
        self.click("#use-recovery")
        self.type_into("recovery", code.lower().replace("-", " "))
        self.click("#recovery-form button[type=submit]")
        self.wait_state("unlocked", timeout=60)
        path = self.profile_path(profile_id)
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60))
        # Stop it once it is really up, as tests 02 and 09 do. The watcher polls for the engine that took
        # the profile: one ended in its first half second is never seen, and the watcher then waits out
        # its two-minute grace period before locking (this test failed that way about one run in four).
        self.assertTrue(harness.wait_until(lambda: self.server.requests_to("/page/recovery-opened"), timeout=60))
        self.stop_instance(path)
        self.assertTrue(harness.wait_until(lambda: not storage.Container(path).mounted(), timeout=30))

    def test_05_recovery_required_and_not_locked_states(self):
        # A profile whose only everyday method is gone shows the recovery form directly.
        profile_id, _ = self.create_via_api("Recovery", password="temporary pass 1", keyring=False)
        path = self.profile_path(profile_id)
        vault_file = path.parent / f"{path.name}.vault" / "vault.json"
        from nulavio_launcher.vault.core import Vault

        vault = Vault.load(vault_file)
        vault.unlock_password("temporary pass 1")
        vault.remove(next(e.id for e in vault.envelopes("password")))
        vault.save()
        vault.lock()
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("recovery-required")
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "recovery")
        line = self.assert_status("warn")  # a degraded state with its reason and next step, never a ✓ (SB-12)
        self.assertIn("código de recuperação", line["text"])
        self.shoot("unlock-recovery-required")
        # The current profile is not locked: the page says so instead of asking.
        current = self.call("return (await P.current()).id;")
        self.open_page(f"vault/unlock.html?p={current}")
        self.wait_state("not-locked")

    def test_06_tools_missing(self):
        tools = Path(self.session.engine.path).parent / "nulavio-tools"
        hidden = tools.with_name("nulavio-tools.hidden-by-test")
        os.rename(tools, hidden)
        try:
            self.open_page(f"vault/unlock.html?p={self.created_id}")
            self.wait_state("storage-unavailable")
            # SB-19: the state says what to do next; "Tentar de novo" reads it again.
            retry = self.m.execute("return document.querySelector('.moment__retry button')?.textContent ?? null;")
            self.assertEqual(retry, self.m.execute("return browser.i18n.getMessage('momentRetry');"))
            self.shoot("unlock-storage-unavailable")
        finally:
            os.rename(hidden, tools)

    def test_07_selector_and_settings_lead_to_the_unlock_page(self):
        locked = next(p for p in self.call("return (await P.list()).profiles;") if p["name"] == "Cofre UI")
        self.assertTrue(locked["locked"])
        self.assertEqual(
            self.call("try { await P.switchTo(args[0]); return 'opened'; } catch (e) { return e.code; }", locked["id"]), "locked"
        )
        self.call("await V.openUnlockPage(args[0]);", locked["id"])
        tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: any(f"vault/unlock.html?p={locked['id']}" in u for u in tabs()), timeout=20))
        self.assertEqual(self.instances(self.profile_path(locked["id"])), [])
        self.assertTrue(shutil.which("gocryptfs"))  # sanity: the environment still has the tools
        # Settings: the locked profile offers "Unlock…" instead of "Open".
        self.m.switch_to(self.m.window_handles()[0])
        each = "moz-box-item.nulavio-profile"
        mine = lambda found: [row for row in found if row["data"].get("profile") == str(locked["id"])]  # noqa: E731
        drawn = lambda found: mine(found) and mine(found)[0]["description"]  # noqa: E731
        settings_page.open_pane(self.m, "nulavioProfiles")
        row = mine(settings_page.wait_rows(self.m, "nulavio-profile-list", drawn, each, 20))[0]
        self.assertIn("bloqueado", row["description"])
        unlock = row["buttons"][0]
        self.assertEqual((unlock["action"], unlock["label"]), ("unlock", "Desbloquear…"))
        # The accessible name says the state and the action shown, not "Abrir" (SPA-10, SB-17).
        self.assertEqual(unlock["named"], "Cofre UI, bloqueado, desbloquear…")
        self.assertIn(unlock["label"].lower(), unlock["named"].lower(), "WCAG 2.5.3: the visible label is in the name")
        # The same in the toolbar's profile selector, whose rows are buttons named by aria-label.
        self.m.navigate(self.base + "profiles/popup.html")
        popup = harness.wait_until(
            lambda: self.m.execute(
                "const b = document.querySelector(`.popup__item[data-profile-id='${arguments[0]}']`);"
                "return b ? [b.getAttribute('aria-label'), b.textContent] : null;",
                [locked["id"]],
            ),
            timeout=20,
        )
        self.assertTrue(popup, "locked profile missing from the selector")
        self.assertEqual(popup[0], "Cofre UI, bloqueado, desbloquear…")
        self.assertIn("Bloqueado", popup[1])  # the visible badge, now also in the name
        settings_page.open_pane(self.m, "nulavioProfiles")
        settings_page.wait_rows(self.m, "nulavio-profile-list", drawn, each, 20)
        settings_page.shoot(self.m, self.shots, "settings-locked-profile")
        # Deleting a locked protected profile drops its keys, then the profile.
        path = self.profile_path(locked["id"])
        self.call("await P.remove(args[0]);", locked["id"])
        self.assertFalse((path.parent / f"{path.name}.vault").exists())
        self.assertFalse(path.exists())

    # -- phone (Nulavio Companion, S11) ---------------------------------------------------------

    def qr_code(self, selector: str) -> str:
        script = f"return document.querySelector('{selector} svg')?.dataset.code ?? null;"
        self.assertTrue(harness.wait_until(lambda: self.m.execute(script), timeout=30), "no code shown")
        return self.m.execute(script)

    def test_08_connect_a_phone_with_the_six_digits(self):
        profile_id, _code = self.create_via_api("Celular", password=PASSWORD, keyring=False)
        type(self).phone_profile = profile_id
        self.open_page(f"vault/phone.html?p={profile_id}")
        self.wait_state("idle")
        # Honest copy (SB-13): one more way to unlock, the others keep working; the button shows a QR, not the
        # recovery code; the "no master key" footer names no method, so it is true for every profile.
        copy = self.m.execute(
            "return {explain: document.getElementById('explain').textContent,"
            " cta: document.querySelector('#start-form button[type=submit]').textContent,"
            " footer: document.querySelector('[data-i18n=vaultNoMasterKey]').textContent};"
        )
        self.assertIn("mais um jeito de desbloquear", copy["explain"])
        self.assertIn("continuam valendo", copy["explain"])
        self.assertEqual(copy["cta"], "Mostrar QR para o celular")
        self.assertIn("um dos jeitos de desbloquear deste perfil", copy["footer"])
        self.shoot("phone-idle")
        self.type_into("current", "not the password")
        self.click("#start-form button[type=submit]")
        self.wait_state("error")
        self.assert_status("error")
        # The refused secret is marked and the status line is its description, until the next keystroke (S-04).
        marked = (
            "const f = document.getElementById('current');"
            "return [f.getAttribute('aria-invalid'), f.getAttribute('aria-describedby'), document.activeElement.id];"
        )
        self.assertEqual(self.m.execute(marked), ["true", "status", "current"])
        self.type_into("current", PASSWORD)
        self.assertEqual((self.m.execute(marked)[:2], self.state(), self.status_text()), ([None, None], "idle", ""))
        self.click("#start-form button[type=submit]")
        self.wait_state("waiting")
        code = self.qr_code("#qr")
        line = self.assert_status("progress")  # waiting is not a result (SB-12)
        self.assertNotEqual(line["text"], self.m.execute("return document.getElementById('pair-hint').textContent;"))
        self.shoot("phone-qr")
        linked = LinkedPhone(ReferencePhone("Pixel de teste"), registry=self.avahi)
        self.addClassCleanup(linked.close)
        linked.pair(code)
        self.wait_state("compare")
        compare = self.m.execute(
            "const d = document.getElementById('digits');"
            "const weight = b => [...b.classList].filter(c => c.startsWith('button--')).join();"
            "return {shown: d.querySelector('[aria-hidden=true]').textContent,"
            " spoken: d.querySelector('.visually-hidden').textContent,"
            " focused: document.activeElement.id,"
            " question: document.getElementById(d.getAttribute('aria-describedby')).textContent,"
            " match: weight(document.getElementById('match')), differ: weight(document.getElementById('differ')),"
            " status: document.getElementById('status').textContent};"
        )
        self.assertEqual(compare["shown"].replace(" ", ""), linked.sas)  # the same 6 digits on both screens
        # Neither answer is the default (SB-07): the focus is on the digits, both answers weigh the same,
        # the digits are read one by one, and nothing else is announced over them.
        self.assertEqual(compare["focused"], "digits")
        self.assertEqual(compare["match"], compare["differ"])
        self.assertNotIn("primary", compare["match"])
        self.assertTrue(compare["spoken"].endswith(" ".join(linked.sas)), compare)
        self.assertIn("6 dígitos", compare["question"])
        self.assertEqual(compare["status"], "")
        self.shoot("phone-compare")
        self.click("#match")
        self.wait_state("paired")
        phones = self.m.execute("return document.getElementById('phones').textContent;")
        self.assertIn("Pixel de teste", phones)
        type(self).linked = linked

    def test_09_unlock_with_the_phone_opens_the_profile(self):
        profile_id = self.phone_profile
        path = self.profile_path(profile_id)
        url = self.server.url("/page/phone-opened")
        self.open_page(self.unlock_with_link(profile_id, url))
        self.wait_state("idle")
        self.click("#use-phone")
        self.wait_state("waiting")
        code = self.qr_code("#phone-qr")
        line = self.assert_status("progress")
        hint = self.m.execute("return document.getElementById('phone-hint').textContent;")
        self.assertNotEqual(line["text"], hint, "the instruction is shown once, not repeated in the status line")
        self.shoot("unlock-phone")
        self.assertEqual(self.server.requests_to("/page/phone-opened"), [])
        self.linked.unlock(code)
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60), "the profile did not start")
        self.assertTrue(harness.wait_until(lambda: self.server.requests_to("/page/phone-opened"), timeout=60))
        self.stop_instance(path)
        box = storage.Container(path)
        self.assertTrue(harness.wait_until(lambda: not box.mounted(), timeout=30), "not locked after the window closed")

    def test_10_unlock_methods_page(self):
        """UX4 (audit SB-09, SB-16): every method by kind; each change confirmed with a current secret."""
        profile_id, code = self.create_via_api("Metodos", password=PASSWORD, keyring=False)
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(sorted(rows), ["password", "recovery-code"])
        self.assertTrue(self.m.execute("return document.getElementById('few').hidden;"))  # two methods: no warning
        self.shoot("methods-idle")
        # #413: a lost record or key file is not replaced, so the page's "why" text says what a whole backup is.
        why = self.m.execute(
            "const d = document.querySelector('details.why'); d.open = true;"
            "return [...d.querySelectorAll('p')].map(p => p.textContent.trim());"
        )
        self.assertEqual(len(why), 2, why)
        self.assertIn(".vault", why[1])
        self.assertEqual(why[1], self.m.execute("return browser.i18n.getMessage('methodsBackup');"))
        self.shoot("methods-why")
        self.m.execute("document.querySelector('details.why').open = false;")
        # A change without the current secret is refused next to the field, and nothing changes.
        self.click("#add-password")
        self.type_into("new-password", "second pass 22")
        self.type_into("new-password2", "second pass 22")
        self.click("#password-form button[type=submit]")
        self.assertTrue(self.m.execute("return document.getElementById('current-error').textContent.length > 0;"))
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "current")
        # A new password that is too short: its own field is marked, with its message (S-04).
        self.type_into("new-password", "short")
        self.click("#password-form button[type=submit]")
        short = self.m.execute(
            "const f = document.getElementById('new-password');"
            "return [f.getAttribute('aria-invalid'), f.getAttribute('aria-describedby'), document.activeElement.id];"
        )
        self.assertEqual(short, ["true", "password-error", "new-password"])
        # With the wrong secret: refused, the field is cleared and marked.
        self.type_into("new-password", "second pass 22")
        self.type_into("new-password2", "second pass 22")
        self.type_into("current", "not the password")
        self.click("#password-form button[type=submit]")
        self.assertTrue(
            harness.wait_until(
                lambda: self.m.execute("return document.getElementById('current').getAttribute('aria-invalid');") == "true", 30
            )
        )
        self.assertEqual(self.m.execute("return document.getElementById('current').value;"), "")
        # With the password: a second password is added.
        self.type_into("new-password", "second pass 22")
        self.type_into("new-password2", "second pass 22")
        self.type_into("current", PASSWORD)
        self.click("#password-form button[type=submit]")
        self.assertTrue(
            harness.wait_until(
                lambda: self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]').length;") == 2, 30
            )
        )
        # A new recovery code: confirmed, shown once as 7 groups, two typed back; the old one stops working.
        self.type_into("current", "second pass 22")
        self.click("#new-code")
        self.click("dialog[open] button[value=confirm]")
        self.wait_state("code")
        new_code = self.m.execute("return document.getElementById('code').dataset.code;")
        self.assertNotEqual(new_code, code)
        self.assertEqual(self.m.execute("return document.querySelectorAll('#code > li').length;"), 7)
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "code-heading")
        self.shoot("methods-new-code")
        groups = new_code.split("-")
        index = lambda label: int(self.m.execute(f"return document.getElementById('{label}').textContent.match(/\\d+/)[0];")) - 1  # noqa: E731
        # Until two groups are typed back, the old code still opens the profile and is still listed once (#187).
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(rows.count("recovery-code"), 1, rows)
        self.type_into("group-a", groups[index("group-a-label")])
        self.type_into("group-b", groups[index("group-b-label")])
        self.click("#code-step button[type=submit]")
        self.wait_state("idle")
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(rows.count("recovery-code"), 1, rows)
        self.assertEqual(self.m.execute("return document.getElementById('code').textContent;"), "")
        # Removing a method asks first; the old code no longer confirms anything.
        self.type_into("current", code)
        first = self.m.execute("return document.querySelector('#methods > li[data-method=password]').dataset.envelope;")
        self.click(f"#methods > li[data-envelope='{first}'] button")
        self.click("dialog[open] button[value=confirm]")
        self.assertTrue(
            harness.wait_until(
                lambda: self.m.execute("return document.getElementById('current-error').textContent.length > 0;"), 30
            )
        )
        self.assertEqual(self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]').length;"), 2)
        self.type_into("current", new_code)
        self.click(f"#methods > li[data-envelope='{first}'] button")
        self.click("dialog[open] button[value=confirm]")
        self.assertTrue(
            harness.wait_until(
                lambda: self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]').length;") == 1, 30
            )
        )
        # Down to one method: the page says what that means, and the last one cannot be removed.
        self.type_into("current", new_code)
        self.click("#methods > li[data-method=password] button")
        self.click("dialog[open] button[value=confirm]")
        self.assertTrue(
            harness.wait_until(lambda: self.m.execute("return document.querySelectorAll('#methods > li').length;") == 1, 30)
        )
        last = self.m.execute(
            "const b = document.querySelector('#methods > li button');"
            "return {disabled: b.disabled, why: document.querySelector('#methods [id^=keep-]')?.textContent ?? null,"
            " few: !document.getElementById('few').hidden, kind: document.querySelector('#methods > li').dataset.method};"
        )
        self.assertEqual((last["disabled"], last["few"], last["kind"]), (True, True, "recovery-code"))
        self.assertTrue(last["why"])
        self.shoot("methods-last")

    def test_11_lock_now_for_the_profile_in_this_window(self):
        """UX4: "Bloquear agora" for this window's protected profile asks first and only then calls the Vault.
        The Vault call quits the browser, so here it is replaced by a recorder (the tools part is a unit test)."""
        self.call(
            "const real = await P.list(); const me = real.profiles.find(p => p.isCurrent);"
            "P.nvRealList = P.list; P.nvLockCalls = 0;"
            "const shown = real.profiles.map(p => (p.isCurrent ? {...p, encrypted: true, locked: false} : p));"
            "P.list = async () => ({...real, profiles: shown});"
            "V.lockCurrent = async () => { P.nvLockCalls++; return {quit: false}; };"
            "return me.name;"
        )
        try:
            self.open_page("profiles/popup.html")
            name = self.call("return (await P.nvRealList.call(P)).profiles.find(p => p.isCurrent).name;")
            self.assertEqual(
                self.m.execute("return document.getElementById('lock-current')?.textContent;"),
                self.m.execute("return browser.i18n.getMessage('vaultLockCurrent', [arguments[0]]);", [name]),
            )
            self.click("#lock-current")
            dialog = self.m.execute(
                "const d = document.querySelector('dialog[open]');"
                "return d && {focused: document.activeElement.value, primary: d.querySelector('.button--primary').value};"
            )
            self.assertEqual(dialog, {"focused": "cancel", "primary": "cancel"})  # closing windows: Cancel first
            self.click("dialog[open] button[value=cancel]")
            time.sleep(0.5)
            self.assertEqual(self.call("return P.nvLockCalls;"), 0)
            self.click("#lock-current")
            self.click("dialog[open] button[value=confirm]")
            self.assertTrue(harness.wait_until(lambda: self.call("return P.nvLockCalls;") == 1, 10))
            self.assertTrue(
                harness.wait_until(
                    lambda: self.status_text() == self.m.execute("return browser.i18n.getMessage('vaultLockCurrentKept');"), 10
                )
            )
        finally:
            self.call("delete P.list; delete P.nvRealList; delete P.nvLockCalls; delete V.lockCurrent;")

    def test_12_the_last_password_or_recovery_code_stays(self):
        """Review F1: changes are confirmed with a password or the recovery code; with the computer login and
        the code, the code cannot be removed (nothing could confirm a change after it)."""
        profile_id, _ = self.create_via_api("SoChave", password=None, keyring=True)
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        rows = self.m.execute(
            "return Object.fromEntries([...document.querySelectorAll('#methods > li')].map(li => [li.dataset.method,"
            " {disabled: li.querySelector('button').disabled, note: li.querySelector('[id^=keep-]')?.textContent ?? null,"
            " label: [...li.querySelectorAll('.row__note')].map(n => n.textContent)}]));"
        )
        self.assertEqual(sorted(rows), ["os-keyring", "recovery-code"])
        self.assertTrue(rows["recovery-code"]["disabled"])
        self.assertEqual(rows["recovery-code"]["note"], self.m.execute("return browser.i18n.getMessage('methodsLastConfirmer');"))
        self.assertFalse(rows["os-keyring"]["disabled"])
        self.assertEqual(rows["os-keyring"]["label"], [])  # the tools' own "computer login" label is not shown
        self.shoot("methods-keyring")

    def test_13_connecting_a_phone_is_not_offered_yet(self):
        """With the pref off (the build offers it since D10 was revised) no page offers to connect a phone
        and the Shell refuses to start one; a phone connected before keeps working."""
        pref = "nulavio.vault.phone.pairing"
        self.m.chrome("Services.prefs.clearUserPref(arguments[0]);", [pref])
        try:
            self.assertTrue(self.m.chrome("return Services.prefs.getBoolPref(arguments[0], false);", [pref]), "the build default")
            self.m.chrome("Services.prefs.setBoolPref(arguments[0], false);", [pref])
            profile_id, _ = self.create_via_api("SemCelular", password=PASSWORD, keyring=False)
            # The unlock-methods page: no link to the phones, and it says what is not available yet.
            self.open_page(f"vault/methods.html?p={profile_id}")
            self.wait_state("idle")
            page = self.m.execute(
                "return {link: document.getElementById('phones').getClientRects().length,"
                " note: document.getElementById('not-yet').textContent};"
            )
            self.assertEqual(page["link"], 0, "the link to connect a phone is shown")
            for words in ("celular", "chave de segurança", "ainda não disponíveis"):
                self.assertIn(words, page["note"])
            self.shoot("methods-not-yet")
            # The phone page, opened by its address: it says so, offers no code and nothing to try again.
            self.open_page(f"vault/phone.html?p={profile_id}")
            self.wait_state("not-yet")
            page = self.m.execute(
                "return {explain: document.getElementById('explain').textContent,"
                " form: document.getElementById('start-form').getClientRects().length,"
                " retry: document.querySelector('.moment__retry') !== null};"
            )
            not_yet = self.m.execute("return browser.i18n.getMessage('phoneNotYet');")
            self.assertEqual(page, {"explain": not_yet, "form": 0, "retry": False})
            self.shoot("phone-not-yet")
            # A page or anything else that calls the Shell directly is refused the same way.
            with self.assertRaises(AssertionError) as refused:
                self.call("return V.phoneStart(args[0], 'pair', {current: args[1]});", profile_id, PASSWORD)
            self.assertEqual(str(refused.exception), "phone-not-yet")
            # The phone connected in test 08 is still listed and can be removed, but no new one is offered.
            self.open_page(f"vault/methods.html?p={self.phone_profile}")
            self.wait_state("idle")
            self.assertGreater(self.m.execute("return document.getElementById('phones').getClientRects().length;"), 0)
            self.open_page(f"vault/phone.html?p={self.phone_profile}")
            self.wait_state("idle")
            page = self.m.execute(
                "const form = document.getElementById('start-form');"
                "return {phones: document.getElementById('phones').textContent,"
                " remove: document.querySelectorAll('#phones button').length,"
                " field: document.getElementById('current').getClientRects().length > 0,"
                " connect: form.querySelector('button[type=submit]').getClientRects().length};"
            )
            self.assertIn("Pixel de teste", page["phones"])
            self.assertEqual((page["remove"], page["field"], page["connect"]), (1, True, 0))
            # ... and it still unlocks that profile.
            self.open_page(f"vault/unlock.html?p={self.phone_profile}")
            self.wait_state("idle")
            self.assertIsNotNone(self.m.execute("return document.getElementById('use-phone');"))
        finally:
            self.m.chrome("Services.prefs.setBoolPref(arguments[0], true);", [pref])

    def test_14_a_protected_profile_used_last_is_not_the_one_a_plain_start_opens(self):
        """The engine makes the profile used last the one a plain start opens. A protected profile is locked again
        when it closes, and its folder is then empty: started there, the engine made a new, empty profile outside
        the group (the first run again, and no way back to the person's profiles). The start-up entry is given back
        to the unprotected profile used last, and a plain start afterwards makes no profile."""
        here = str(self.session.profile_dir)
        # The tests above end a protected profile's process within a moment of its start, which is the gap R18
        # names: the entry may still be that profile's. This profile gets it back as the engine does on its
        # next window activation.
        self.call("return SPS.setDefaultProfileForGroup().then(() => true);")
        self.assertEqual(self.start_entry()[0], here)
        profile_id, _code = self.create_via_api("Início", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        self.assertEqual(
            self.call("return V.unlock(args[0], 'password', args[1]);", profile_id, PASSWORD), {"opened": "launched"}
        )
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60), "the profile did not start")
        given_back = harness.wait_until(lambda: self.start_entry()[0] == here, timeout=30)
        self.assertTrue(given_back, f"the start-up entry is {self.start_entry()[0]}")
        time.sleep(7)  # a write the engine made as that profile started can wait five seconds and land late
        self.assertEqual(self.start_entry()[0], here)
        self.stop_instance(path)
        self.assertTrue(harness.wait_until(lambda: not storage.Container(path).mounted(), timeout=30))
        entry, names = self.start_entry()
        self.assertEqual(entry, here)
        # A start with no flags, as the desktop entry makes it: it reaches the running instance and ends.
        env = {name: value for name, value in self.session.env.items() if name != "MOZ_MARIONETTE"}
        plain = subprocess.Popen(
            [str(self.session.engine.path)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
        try:
            self.assertEqual(plain.wait(60), 0, "the plain start did not hand over to the running instance")
        finally:
            if plain.poll() is None:
                plain.kill()
        self.assertEqual(self.start_entry(), (here, names), "a plain start made a profile")
        self.assertEqual(list(path.iterdir()), [])

    def test_15_the_last_profile_without_a_password_stays_while_a_protected_one_exists(self):
        """A plain start needs a profile it can open without a password. With only protected profiles left, every
        start made a new, empty profile outside the group (seen on 160.0 after deleting the unprotected one from
        inside a protected one). So the last unprotected profile is not deleted while a protected one exists: not
        from Nulavio's settings, and not through the engine's own page for the profile of the window."""
        listed = self.call("return (await P.list()).profiles.map(p => [p.encrypted, p.isCurrent]);")
        self.assertEqual([encrypted for encrypted, current in listed if current], [False])
        self.assertEqual(sum(not encrypted for encrypted, _ in listed), 1, "this session's profile is the only unprotected one")
        self.assertTrue(any(encrypted for encrypted, _ in listed))
        delete_tabs = (
            "return gBrowser.tabs.filter(t => t.linkedBrowser.currentURI.spec.startsWith('about:deleteprofile')).length;"
        )
        for door in ("return P.openCurrentPage('delete');", "return SPS.deleteCurrentProfile();"):
            with self.subTest(door=door), self.assertRaises(AssertionError) as refused:
                self.call(door)
            self.assertEqual(str(refused.exception), "last-unprotected")
        self.assertEqual(self.m.chrome(delete_tabs), 0)
        self.assertEqual(len(self.call("return (await P.list()).profiles;")), len(listed))
        self.open_page("settings/settings.html")
        self.assertIn("único perfil sem senha", self.m.execute("return browser.i18n.getMessage('err_last_unprotected');"))
        # With another profile without a password, this one's delete page opens as before, and that other one can go.
        other = self.call("return P.create({ name: 'Outro sem senha' });")
        self.call("return P.openCurrentPage('delete');")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(delete_tabs) == 1, timeout=15))
        self.m.chrome(
            "for (const t of gBrowser.tabs.filter(t => t.linkedBrowser.currentURI.spec.startsWith('about:deleteprofile')))"
            " gBrowser.removeTab(t, { skipPermitUnload: true });"
        )
        # The engine asks for another profile to start in only as it deletes or resets this one. Asked for a
        # protected one, the stand-in is the other unprotected profile: never this one, which would be going away.
        here = str(self.session.profile_dir)
        protected = self.call("return (await P.list()).profiles.find(p => p.encrypted).id;")
        asked = (
            "return SPS.setDefaultProfileForGroup(args[0] ? await SPS.getProfile(args[0]) : undefined).then(p => p?.id ?? null);"
        )
        self.assertEqual(self.call(asked, protected), other)
        self.assertEqual(self.start_entry()[0], str(self.profile_path(other)))
        self.assertNotEqual(self.call(asked, None), other)  # asked for this instance's own: it is unprotected
        self.assertEqual(self.start_entry()[0], here)
        self.call("return P.remove(args[0]);", other)
        self.assertEqual(len(self.call("return (await P.list()).profiles;")), len(listed))
        # With the other one gone there is no stand-in: nothing is made the start-up profile, and it stays this one.
        self.assertIsNone(self.call(asked, protected))
        self.assertEqual(self.start_entry()[0], here)

    def test_16_a_profile_that_no_longer_exists_is_not_called_locked(self):
        """Audit 2026-11 S-01: the unlock and methods pages of a profile that is gone say so, and leave
        no field to type a password or recovery code into and no action that could not work."""
        gone = 987654
        seen = (
            "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
            "return {fields: seen('input').map(e => e.id), buttons: seen('button').map(b => b.id || b.textContent.trim()),"
            " headline: document.getElementById('headline').textContent, status: document.getElementById('status').textContent,"
            " level: document.getElementById('status').dataset.level, band: seen('.moment__check').length};"
        )
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        self.open_page(f"vault/unlock.html?p={gone}")
        self.wait_state("error")
        unlock = self.m.execute(seen)
        self.assertEqual((unlock["fields"], unlock["buttons"]), ([], []), unlock)
        self.assertEqual(unlock["headline"], msg("vaultGoneHeadline"))
        self.assertEqual((unlock["status"], unlock["level"]), (msg("vaultGone"), "error"))
        self.assertEqual(unlock["band"], 0, "nothing to type: no reminder to look at the band first")
        self.open_page(f"vault/methods.html?p={gone}")
        self.wait_state("unavailable")
        methods = self.m.execute(seen)
        self.assertEqual((methods["fields"], methods["buttons"]), ([], []), methods)
        self.assertEqual(methods["headline"], msg("vaultGoneHeadline"))
        self.assertEqual((methods["status"], methods["level"]), (msg("vaultGone"), "error"))

    def test_16b_a_change_on_a_method_or_profile_that_went_meanwhile_says_which(self):
        """#519: `not-found` is the profile or one of its methods. The list is read again: a method that went is said
        so with the list as it is now; a profile that went is said as the page says it on load. Never "the list was
        refreshed", which is the other modules' words for the code."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Some", password=PASSWORD, keyring=False)
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        recovery = self.m.execute("return document.querySelector('#methods > li[data-method=recovery-code]').dataset.envelope;")
        # The method goes behind the page's back; the page still lists it.
        self.call(
            "await V.change(args[0], 'remove-method', {current: args[1], envelope: args[2]});", profile_id, PASSWORD, recovery
        )
        self.type_into("current", PASSWORD)
        self.click(f"#methods > li[data-envelope='{recovery}'] button")
        self.click("dialog[open] button[value=confirm]")
        gone = lambda: self.status_text() == msg("methodsMethodGone")  # noqa: E731
        self.assertTrue(harness.wait_until(gone, 30), self.status_text())
        self.assertEqual(self.status_line()["level"], "error")
        self.assertNotIn(msg("err_not_found"), self.status_text())
        self.wait_state("idle")
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(rows, ["password"])
        # The profile goes behind the page's back: the page says what it says when it loads, and offers nothing.
        self.call("await P.remove(args[0]);", profile_id)
        self.type_into("current", PASSWORD)
        self.click("#new-code")
        self.click("dialog[open] button[value=confirm]")
        self.wait_state("unavailable")
        self.assertEqual(self.status_text(), msg("vaultGone"))
        self.assertEqual(self.m.execute("return document.getElementById('headline').textContent;"), msg("vaultGoneHeadline"))
        self.assertFalse(self.m.execute("return document.getElementById('current').closest('.field').checkVisibility();"))

    def test_16c_the_unlock_and_phone_pages_say_a_profile_that_went_meanwhile_is_gone(self):
        """#547: the same as 16b on the other pages. After the page loaded, `not-found` for a profile that was
        deleted behind its back says what the page says on load, and offers nothing: never "the list was refreshed"."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        seen = (
            "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
            "return {fields: seen('input').map(e => e.id), headline: document.getElementById('headline').textContent,"
            " status: document.getElementById('status').textContent, level: document.getElementById('status').dataset.level};"
        )
        # Unlock: the profile is there when the page loads, gone when the password is sent.
        profile_id, _code = self.create_via_api("Some", password=PASSWORD, keyring=False)
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("idle")
        self.call("await P.remove(args[0]);", profile_id)
        self.type_into("password", PASSWORD)
        self.click("#password-form button[type=submit]")
        self.wait_state("error")
        page = self.m.execute(seen)
        self.assertEqual((page["status"], page["level"], page["headline"]), (msg("vaultGone"), "error", msg("vaultGoneHeadline")))
        self.assertEqual(page["fields"], [])
        self.assertNotIn(msg("err_not_found"), page["status"])
        # Phone: the same, when a code is asked for.
        profile_id, _code = self.create_via_api("Some", password=PASSWORD, keyring=False)
        self.open_page(f"vault/phone.html?p={profile_id}")
        self.wait_state("idle")
        self.call("await P.remove(args[0]);", profile_id)
        self.type_into("current", PASSWORD)
        self.click("#start-form button[type=submit]")
        self.wait_state("unavailable")
        page = self.m.execute(seen)
        self.assertEqual((page["status"], page["level"], page["headline"]), (msg("vaultGone"), "error", msg("vaultGoneHeadline")))
        self.assertEqual(page["fields"], [])

    def test_16d_a_link_where_a_protection_sets_files_aside_is_named_to_be_moved_away(self):
        """#1069: a link at `P.plaintext-migrating` (one that leads nowhere, as a restore or a sync tool leaves it) is no
        protection's, and the real tools refuse the profile until it is moved away (#1032). The unlock page and the
        profile panel's and Settings' switchTo() said only that the storage could not be opened, or "migrating": they
        say which entry to move away now ("staging-refused"), with no field to type a secret into."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Sobra", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        staging = path.with_name(path.name + ".plaintext-migrating")
        staging.symlink_to(self.session.tmp / "sobra-gone")
        try:
            self.open_page(f"vault/unlock.html?p={profile_id}")
            self.wait_state("error")
            page = self.m.execute(
                "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
                "return {fields: seen('input').map(e => e.id), status: document.getElementById('status').textContent,"
                " level: document.getElementById('status').dataset.level};"
            )
            self.assertEqual((page["status"], page["level"], page["fields"]), (msg("err_staging_refused"), "error", []))
            self.assertIn(".plaintext-migrating", page["status"])
            with self.assertRaises(AssertionError) as refused:
                self.call("return P.switchTo(args[0]);", profile_id)
            self.assertEqual(str(refused.exception), "staging-refused")
            self.assertTrue(staging.is_symlink(), "the entry was not left as it was")
            self.assertEqual(self.instances(path), [])
        finally:
            if staging.is_symlink():
                staging.unlink()
        # Moved away, the profile is read as it is again: protected and locked.
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("idle")
        self.call("await P.remove(args[0]);", profile_id)

    def test_16e_a_staged_folder_with_a_file_system_mounted_inside_it_is_named_and_kept(self):
        """#1493: a folder at `P.plaintext-migrating` with a file system mounted at a folder inside it is refused by the
        helper as "storage-failed", with the entry and what it is beside the code (#991), which the Shell says as
        "staging-mounted-inside" (#1531). test_profile_chooser's test_02j shows the chooser's words for it on a build;
        this shows the unlock page's: it says err_staging_mounted_inside, which names the staged folder,
        with the recovery guide and no field to type a secret into, never the words for any "storage-failed"; and the
        profile panel's and Settings' switchTo() fail with the same code. Nothing starts, and the staged files, the
        mount and its file are kept. Set up as in test_02j: a protection of a plain profile stopped after its rename
        (no key file yet), then another container's gocryptfs volume mounted by this user at a folder inside the
        staged one (TB6). The mount alone was refused: once it is gone, the page's next read settles the protection
        (undone), and the profile is plain again."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id = self.call("return P.create({name: 'Montado'});")
        path = self.profile_path(profile_id)
        staged = self.staged_mount(path, "16e")
        staging, box = staged.staging, staged.box
        staged.interrupt()
        staged.mount()

        # The unlock page, as the profile panel, Settings and a new profile open it: its first read is refused.
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("error")
        said = msg("err_staging_mounted_inside")  # the page's own words, in the engine's language
        self.assertIn(".plaintext-migrating", said)
        self.assertNotEqual(said, msg("err_storage_failed"))
        page = self.m.execute(
            "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
            "return {fields: seen('input').map(e => e.id), headline: document.getElementById('headline').textContent,"
            " status: document.getElementById('status').textContent, level: document.getElementById('status').dataset.level,"
            " guide: document.getElementById('recovery-guide').checkVisibility()};"
        )
        self.assertEqual(
            (page["status"], page["level"], page["headline"], page["fields"], page["guide"]),
            (said, "error", msg("vaultUnreadHeadline"), [], True),
            page,
        )
        self.shoot("16e-staging-mounted-inside")
        # The profile panel's and Settings' way to it: refused with the same code, so in the same words.
        with self.assertRaises(AssertionError) as refused:
            self.call("return P.switchTo(args[0]);", profile_id)
        self.assertEqual(str(refused.exception), "staging-mounted-inside")
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        # Kept as it was: the staged files, the mount and its file; no P and no key file made.
        staged.assert_kept()

        # The mount alone was refused: once it is gone, the page's read settles the protection (undone) and shows the
        # profile as not protected; it is plain again, and removed for the tests after this one.
        staged.release()
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("not-locked")
        self.assertFalse(staging.exists())
        self.assertEqual(box.mount_kinds(), (False, False))
        self.assertFalse(box.root.exists())
        self.assertTrue(set(staged.files) <= {p.name for p in path.iterdir()}, sorted(p.name for p in path.iterdir()))
        self.assertEqual(self.engines(path), [])
        self.call("await P.remove(args[0]);", profile_id)

    def settle_staged(self, profile_id: int, staged: StagedMount) -> None:
        """After staged.release(): the next read of the profile settles the protection (undone), and the profile is plain
        again, with its files, and removed for the tests after this one."""
        self.assertEqual(self.call("return V.status(args[0]);", profile_id).get("encrypted"), False)
        self.assertFalse(staged.staging.exists())
        self.assertEqual(staged.box.mount_kinds(), (False, False))
        names = sorted(p.name for p in staged.path.iterdir())
        self.assertTrue(set(staged.files) <= set(names), names)
        self.assertEqual(self.engines(staged.path), [])
        self.call("await P.remove(args[0]);", profile_id)

    def test_16f_the_profile_panel_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1493: the profile panel's "Open" for a profile with a file system mounted inside its staged folder. Its
        switchTo() fails with "staging-mounted-inside" (test_16e), and the panel says err_staging_mounted_inside, which
        names the staged folder, as an error, never the words for any "storage-failed". Nothing starts, the panel stays
        open, and the staged files, the mount and its file are kept. Set up as in test_16e (tests/lib/staged_mount.py)."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id = self.call("return P.create({name: 'Painel'});")
        path = self.profile_path(profile_id)
        staged = self.staged_mount(path, "16f")
        staged.interrupt()
        staged.mount()

        self.open_page("profiles/popup.html")
        row = f".popup__item[data-profile-id='{profile_id}']"
        shown = "return document.querySelector(arguments[0])?.getAttribute('aria-label') ?? null;"
        label = harness.wait_until(lambda: self.m.execute(shown, [row]), timeout=20)
        # Listed as it reads, a profile without a password (no key file yet), so its button is "Open", not "Unlock".
        self.assertEqual(
            label, self.m.execute("return browser.i18n.getMessage('profilesOpenNamed', [arguments[0]]);", ["Painel"])
        )
        said = msg("err_staging_mounted_inside")  # the panel's own words, in the engine's language
        self.assertIn(".plaintext-migrating", said)
        self.assertNotEqual(said, msg("err_storage_failed"))
        self.click(row)
        self.assertTrue(harness.wait_until(lambda: self.status_text() == said, timeout=60), self.status_text())
        line = self.status_line()
        self.assertEqual((line["text"], line["level"]), (said, "error"), line)
        self.assertTrue(self.m.execute("return document.querySelector(arguments[0]) !== null;", [row]), "the panel closed")
        self.shoot("16f-panel-staging-mounted-inside")
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        staged.assert_kept()

        staged.release()
        self.settle_staged(profile_id, staged)

    def test_16g_settings_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1493: Settings' "Open" in the profiles' list for a profile with a file system mounted inside its staged
        folder. Its switchTo() fails with "staging-mounted-inside" (test_16e), and the list's error bar says the Shell's
        err_staging_mounted_inside, from the page's own messages, which names the staged folder. Nothing starts, and the
        staged files, the mount and its file are kept. Set up as in test_16e (tests/lib/staged_mount.py)."""
        profile_id = self.call("return P.create({name: 'Ajustes'});")
        path = self.profile_path(profile_id)
        staged = self.staged_mount(path, "16g")
        staged.interrupt()
        staged.mount()

        self.m.switch_to(self.m.window_handles()[0])
        settings_page.open_pane(self.m, "nulavioProfiles")
        each = "moz-box-item.nulavio-profile"
        mine = lambda found: [row for row in found if row["data"].get("profile") == str(profile_id)]  # noqa: E731
        drawn = lambda found: mine(found) and mine(found)[0]["description"]  # noqa: E731
        row = mine(settings_page.wait_rows(self.m, "nulavio-profile-list", drawn, each, 20))[0]
        self.assertIn("open", [button["action"] for button in row["buttons"]], row)
        # The words the page says, from the Shell's messages, as the page reads them (its msg()).
        said = self.m.chrome(
            "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.localizeMessage('err_staging_mounted_inside');"
        )
        self.assertIn(".plaintext-migrating", said)
        settings_page.click_row(self.m, "nulavio-profile-list", str(profile_id), "open", each)
        bar = settings_page.wait_control(self.m, "nulavio-profile-error", lambda state: state["shown"] and state["message"], 60)
        self.assertEqual(bar["message"], said, bar)
        self.assertFalse((settings_page.control(self.m, "nulavio-profile-said") or {}).get("shown"))
        settings_page.shoot(self.m, self.shots, "16g-settings-staging-mounted-inside")
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        staged.assert_kept()

        staged.release()
        self.settle_staged(profile_id, staged)

    def test_16h_a_new_key_is_refused_beside_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1493: the methods page's new key for a protected profile, refused by the helper's `rekey` for a folder at
        `P.plaintext-migrating` with a file system mounted inside it, is refused before anything was made: the page
        says err_staging_mounted_inside, which names the staged folder, as an error (never that the new key was
        interrupted), and the key file, the closed profile, the staged folder and the mount are as they were.

        Beside such a folder the page's first read is refused (as the unlock page's in test_16e): it says
        vaultUnreadHeadline and the refusal and offers no new key. So the folder is made here by the test, after the
        page was read and the new key's check passed, with the dialog open: an empty folder of this user's with another
        container's volume mounted inside it (tests/lib/staged_mount.py), no protection's. It is taken away before the
        profile is read again."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Chave nova", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        box = storage.Container(path)
        staging = path.with_name(path.name + ".plaintext-migrating")

        def tidy() -> None:  # after the mount's clean-up (registered first, so it runs last): the folders made here
            for folder in (staging / "sub", staging):
                if folder.is_dir() and not os.path.ismount(folder):
                    folder.rmdir()

        self.addCleanup(tidy)
        staged = self.staged_mount(path, "16h")
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        self.assertFalse(self.m.execute("return document.getElementById('rekey').disabled;"))
        self.type_into("current", PASSWORD)
        self.click("#rekey")
        asked = lambda: self.m.execute("return Boolean(document.querySelector('dialog[open]'));")  # noqa: E731
        self.assertTrue(harness.wait_until(asked, 20), "the new key's check did not pass")
        key_file = box.vault_path.read_bytes()  # as it is once the page and the check read it
        staging.mkdir(mode=0o700)
        staged.mount()
        self.click("dialog[open] button[value=confirm]")
        said = msg("err_staging_mounted_inside")
        self.assertIn(".plaintext-migrating", said)
        self.assertTrue(harness.wait_until(lambda: self.status_text() == said, 120), self.status_text())
        self.assertEqual(self.status_line()["level"], "error")
        self.assertNotIn(msg("methodsRekeyInterrupted"), self.status_text())
        self.wait_state("idle")
        self.shoot("16h-rekey-staging-mounted-inside")
        # Refused before anything was made: the same key file, no new key begun, the profile closed and nothing started.
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.assertFalse((box.root / storage.REKEY).exists())
        self.assertFalse(box.mounted())
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(self.engines(path), [])
        staged.assert_kept()

        # The folder made here goes before the profile is read again, which would settle it otherwise.
        staged.release()
        tidy()
        self.assertFalse(staging.exists())
        status = self.call("return V.status(args[0]);", profile_id)
        self.assertEqual((status["encrypted"], status["locked"]), (True, True), status)
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.call("await P.remove(args[0]);", profile_id)

    @staticmethod
    def tidy_staging(staging: Path) -> None:
        """The folders a test made at `P.plaintext-migrating` (an empty one, and `sub` in it for the mount), once nothing
        is mounted there: before the profile is read again, which would settle the folder otherwise."""
        for folder in (staging / "sub", staging):
            if folder.is_dir() and not os.path.ismount(folder):
                folder.rmdir()

    def test_16i_the_methods_and_phone_pages_first_read_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1544: the methods page and the phone page of a profile with a file system mounted inside its staged folder.
        Their first read (the Vault's status, refused with "staging-mounted-inside" as in test_16e) says the Shell's
        err_staging_mounted_inside, which names the staged folder, as an error, never the words for any
        "storage-failed": the methods page with vaultUnreadHeadline and nothing to change (no method, no action, no
        field for a secret), the phone page with nothing to start. Nothing starts, and the staged files, the mount and
        its file are kept. Set up as in test_16e (tests/lib/staged_mount.py)."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id = self.call("return P.create({name: 'Leitura'});")
        path = self.profile_path(profile_id)
        staged = self.staged_mount(path, "16i")
        staged.interrupt()
        staged.mount()
        seen = (
            "const seen = s => [...document.querySelectorAll(s)].filter(e => e.checkVisibility());"
            "return {headline: document.getElementById('headline').textContent,"
            " status: document.getElementById('status').textContent, level: document.getElementById('status').dataset.level,"
            " fields: seen('input').map(e => e.id), actions: seen('#add-actions button, #methods button, #key button').length};"
        )

        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("unavailable")
        said = msg("err_staging_mounted_inside")  # the page's own words, in the engine's language
        self.assertIn(".plaintext-migrating", said)
        self.assertNotEqual(said, msg("err_storage_failed"))
        page = self.m.execute(seen)
        self.assertEqual(
            (page["status"], page["level"], page["headline"], page["fields"], page["actions"]),
            (said, "error", msg("vaultUnreadHeadline"), [], 0),
            page,
        )
        self.shoot("16i-methods-staging-mounted-inside")

        self.open_page(f"vault/phone.html?p={profile_id}")
        self.wait_state("error")
        page = self.m.execute(seen)
        self.assertEqual((page["status"], page["level"], page["fields"]), (said, "error", []), page)
        self.shoot("16i-phone-staging-mounted-inside")
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        staged.assert_kept()

        staged.release()
        self.settle_staged(profile_id, staged)

    def test_16j_the_methods_pages_changes_are_refused_beside_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1544: each change of the methods page (a password added, the computer login added, a new recovery code, a
        method removed), confirmed with the current password, for a protected profile with a file system mounted inside
        its staged folder. The helper refuses each before anything is changed ("staging-mounted-inside": it settles the
        profile first), and the page says err_staging_mounted_inside, which names the staged folder, as an error: the
        same key file and methods, no new code shown, nothing kept in the keyring, nothing started, and the folder, the
        mount and its file as they were.

        As in test_16h, the folder is made by the test once the page was read (beside it the first read is refused,
        test_16i): an empty folder of this user's with another container's volume mounted inside it
        (tests/lib/staged_mount.py), no protection's. It is taken away before the profile is read again."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Metodos montado", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        box = storage.Container(path)
        staging = path.with_name(path.name + ".plaintext-migrating")
        self.addCleanup(self.tidy_staging, staging)  # after the mount's clean-up, registered after it
        staged = self.staged_mount(path, "16j")
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        rows = "return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method).sort();"
        self.assertEqual(self.m.execute(rows), ["password", "recovery-code"])
        self.assertTrue(self.m.execute("return !document.getElementById('add-keyring').hidden;"), "no computer login")
        first = self.m.execute("return document.querySelector('#methods > li[data-method=password]').dataset.envelope;")
        key_file = box.vault_path.read_bytes()  # as it is once the page read it
        keyring = self.keyring_store.read_bytes() if self.keyring_store.exists() else None
        staging.mkdir(mode=0o700)
        staged.mount()
        said = msg("err_staging_mounted_inside")
        self.assertIn(".plaintext-migrating", said)

        def add_password() -> None:
            self.click("#add-password")
            self.type_into("new-password", "second pass 22")
            self.type_into("new-password2", "second pass 22")
            self.type_into("current", PASSWORD)
            self.click("#password-form button[type=submit]")

        def add_keyring() -> None:
            self.type_into("current", PASSWORD)
            self.click("#add-keyring")

        def new_code() -> None:
            self.type_into("current", PASSWORD)
            self.click("#new-code")
            self.click("dialog[open] button[value=confirm]")

        def remove_method() -> None:
            self.type_into("current", PASSWORD)
            self.click(f"#methods > li[data-envelope='{first}'] button")
            self.click("dialog[open] button[value=confirm]")

        for name, change in (
            ("add-password", add_password),
            ("add-keyring", add_keyring),
            ("new-recovery-code", new_code),
            ("remove-method", remove_method),
        ):
            with self.subTest(name):
                # The status line emptied first, so that the words waited for are this change's.
                self.m.execute("document.getElementById('status').textContent = '';")
                change()
                self.assertTrue(harness.wait_until(lambda: self.status_text() == said, 60), self.status_text())
                self.assertEqual(self.status_line()["level"], "error")
                self.wait_state("idle")
                self.shoot(f"16j-{name}-staging-mounted-inside")
                # Refused before anything was changed: the same key file and methods, no code to type back.
                self.assertEqual(box.vault_path.read_bytes(), key_file)
                self.assertEqual(self.m.execute(rows), ["password", "recovery-code"])
                self.assertTrue(self.m.execute("return document.getElementById('code-step').hidden;"))
                self.assertEqual(self.keyring_store.read_bytes() if self.keyring_store.exists() else None, keyring)
                self.assertFalse(box.mounted())
                self.assertEqual(self.engines(path), [])
                staged.assert_kept()

        # The folder made here goes before the profile is read again, which would settle it otherwise.
        staged.release()
        self.tidy_staging(staging)
        self.assertFalse(staging.exists())
        status = self.call("return V.status(args[0]);", profile_id)
        self.assertEqual((status["encrypted"], status["locked"], len(status["methods"])), (True, True, 2), status)
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.call("await P.remove(args[0]);", profile_id)

    def test_16k_the_hold_before_an_engine_starts_names_a_file_system_mounted_inside_the_staged_folder(self):
        """#1544, #1532: the hold before the Shell starts an engine on a protected profile it read as unlocked (the
        helper's `hold-for-engine`, #1108) settles the profile too, and is refused ("staging-mounted-inside") when a file
        system was mounted inside its staged folder after the Shell's own look. The profile panel's "Open" (switchTo,
        #launchChecked) then says err_staging_mounted_inside, which names the staged folder, as an error, and "Open link
        in profile" (routing's openIn, #launchRouted) fails with that code. Nothing starts, the link is not requested,
        the volume stays open (nothing locked or unmounted), the key file is the same, and the folder, the mount and its
        file are kept.

        A stand-in for the timing only (GATE_HOLD): the Shell looks at the staged folder first (#settled, and routing's
        #reachable), and with the folder there that look refuses it through `status`, before any hold; the hold meets
        the mount only when it comes between the two, a moment a test cannot reach from outside. So the check
        NulavioProfiles.sendOrStart runs before it starts an engine (the hold itself) waits once, there, while the test
        makes the folder: an empty folder of this user's with another container's volume mounted inside it
        (tests/lib/staged_mount.py), no protection's, as in test_16h. The pause then runs the real check: the profile's
        lock state, the helper's hold and its answer, with a real gocryptfs volume at P and one in the folder, are the
        Shell's and the launcher's own, and nothing is answered for them. Had the hold not refused, an engine would
        have started and this test would fail. Each folder is taken away before the profile is read again."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Retido", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        box = storage.Container(path)
        staging = path.with_name(path.name + ".plaintext-migrating")
        helper = "const { helper } = ChromeUtils.importESModule(args[0] + '/NulavioVault.sys.mjs');"

        def lock() -> None:  # the last clean-up: after the engines were stopped and the folders taken away
            if box.mounted():
                self.call(helper + "await helper({op: 'lock', path: args[1]}); return true;", SHELL, str(path))

        self.addCleanup(lock)
        self.addCleanup(self.tidy_staging, staging)
        self.addCleanup(self.gate_off)  # before tidy_staging: nothing that began at the gate goes on without the folder
        # Unlocked as the Vault's unlock page does, without its watcher (test_profile_chooser's starts_unlocked): nothing
        # locks it again during the test.
        unlocked = self.call(
            helper + "return helper({op: 'unlock', path: args[1], method: 'password', secret: args[2], autolock: false});",
            SHELL,
            str(path),
            PASSWORD,
        )
        self.assertEqual(unlocked.get("unlocked"), True, unlocked)
        self.assertTrue(box.mounted())
        key_file = box.vault_path.read_bytes()
        said = msg("err_staging_mounted_inside")
        self.assertIn(".plaintext-migrating", said)
        self.assertNotEqual(said, msg("err_storage_failed"))

        def at_the_hold(staged: StagedMount) -> None:
            """Once the launch waits at the hold, the folder and the mount are made, and the launch goes on."""
            self.assertTrue(harness.wait_until(lambda: self.call(GATE_REACHED), timeout=60), "the launch did not reach the hold")
            self.assertEqual(self.engines(path), [])
            staging.mkdir(mode=0o700)
            staged.mount()
            self.call(GATE_GO)

        def kept(staged: StagedMount) -> None:
            self.assertEqual(self.engines(path), [], "started beside the staged folder")
            self.assertTrue(box.mounted(), "the volume was closed")
            self.assertEqual(box.vault_path.read_bytes(), key_file)
            staged.assert_kept()
            # The folder made here goes before the profile is read again, which would settle it otherwise.
            reset(staged)
            self.assertFalse(staging.exists())

        def reset(staged: StagedMount) -> None:
            """The launch's gate, the mount and the folder made for it go before the next launch, whatever failed in its
            subTest (#1544 review): the gate is ended first (gate_off), so a launch still paused there, or one still on
            its way to it (the Vault's helper), fails there and starts nothing, and it is taken away once that launch is
            over; the next subTest makes its own folder and gate. After kept(), nothing is left for it to do."""
            self.gate_off()
            if os.path.ismount(staged.sub):
                staged.release()
            self.tidy_staging(staging)

        with self.subTest("the profile panel"):
            staged = self.staged_mount(path, "16k-panel")
            try:
                self.call(GATE_HOLD, str(path))
                self.open_page("profiles/popup.html")
                row = f".popup__item[data-profile-id='{profile_id}']"
                shown = "return document.querySelector(arguments[0])?.getAttribute('aria-label') ?? null;"
                label = harness.wait_until(lambda: self.m.execute(shown, [row]), timeout=20)
                opens = self.m.execute("return browser.i18n.getMessage('profilesOpenNamed', [arguments[0]]);", ["Retido"])
                self.assertTrue((label or "").startswith(opens), label)  # read as unlocked: "Open", not "Unlock"
                self.click(row)
                self.call(GATE_EXPECT)  # the panel's switchTo, which the gate waits for when it ends
                at_the_hold(staged)
                self.assertTrue(harness.wait_until(lambda: self.status_text() == said, timeout=60), self.status_text())
                line = self.status_line()
                self.assertEqual((line["text"], line["level"]), (said, "error"), line)
                self.assertTrue(
                    self.m.execute("return document.querySelector(arguments[0]) !== null;", [row]), "the panel closed"
                )
                self.shoot("16k-panel-hold-staging-mounted-inside")
                kept(staged)
            finally:
                reset(staged)

        with self.subTest("Open link in profile"):
            staged = self.staged_mount(path, "16k-routing")
            try:
                self.call(GATE_HOLD, str(path))
                url = self.server.url("/page/held-beside-the-mount")
                self.call(
                    "R.__opened = R.openIn(args[0], args[1]).then(v => ({ok: v}), e => ({error: e?.code ?? String(e)}));"
                    "return true;",
                    profile_id,
                    url,
                )
                at_the_hold(staged)
                self.assertEqual(
                    self.call("const opened = await R.__opened; delete R.__opened; return opened;"),
                    {"error": "staging-mounted-inside"},
                )
                self.assertEqual(self.server.requests_to("/page/held-beside-the-mount"), [])
                kept(staged)
            finally:
                reset(staged)

        lock()
        self.assertFalse(box.mounted())
        self.assertEqual(self.engines(path), [])
        self.call("await P.remove(args[0]);", profile_id)

    def test_16l_the_create_page_names_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1544: the create page's new protected profile, when a file system is mounted inside the staged folder beside
        the profile it made. The helper's `encrypt` settles the profile first and refuses it ("staging-mounted-inside")
        before anything is made; the page says err_staging_mounted_inside, which names the staged folder, under its
        protection step, and shows no recovery code. The profile made for it is taken away again (the Vault's
        createProtected: never a profile the person takes for protected), no key file is made, nothing starts, and the
        folder, the mount and its file are kept.

        A stand-in for the timing only (GATE_CREATE): the profile's folder is made by the engine when the page asks for
        it, with a name of the engine's, and protected right after, so a folder beside it can only come between the
        two. NulavioProfiles.create waits once, after it made the profile and before it answers, while the test makes
        the folder: an empty folder of this user's with another container's volume mounted inside it
        (tests/lib/staged_mount.py), as in test_16h. The page, the Vault's createProtected, the helper's refusal and
        the removal are the Shell's and the launcher's own, and nothing is answered for them: had `encrypt` not refused,
        the page would show a recovery code and this test would fail. The folder is taken away afterwards."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        made_here: dict[str, Path] = {}
        self.addCleanup(lambda: made_here and self.tidy_staging(made_here["staging"]))
        self.addCleanup(self.gate_off)  # before the folder is tidied: a profile made at the gate is removed
        self.call(GATE_CREATE, "Criado montado")
        self.open_page("vault/create.html")
        self.wait_state("profile", "step")
        self.type_into("name", "Criado montado")
        self.click("#step-profile button[type=submit]")
        self.wait_state("protection", "step")
        self.type_into("password", PASSWORD)
        self.type_into("password2", PASSWORD)
        self.m.execute("document.querySelector('#step-protection button[type=submit]').click();")
        self.call(GATE_EXPECT)  # the page's creation, which the gate waits for when it ends
        made = harness.wait_until(lambda: self.call(GATE_REACHED), timeout=60)
        self.assertTrue(made, "the page did not make the profile")
        path = Path(made["path"])
        staging = path.with_name(path.name + ".plaintext-migrating")
        made_here["staging"] = staging
        staged = self.staged_mount(path, "16l")
        staging.mkdir(mode=0o700)
        staged.mount()
        self.call(GATE_GO)

        said = msg("err_staging_mounted_inside")
        self.assertIn(".plaintext-migrating", said)
        error = lambda: self.m.execute("return document.getElementById('protection-error').textContent;")  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: error() == said, timeout=120), error())
        self.assertEqual(self.state("step"), "protection")  # no recovery code: nothing was protected
        self.assertEqual(self.m.execute("return document.getElementById('code').dataset.code ?? null;"), None)
        self.shoot("16l-create-staging-mounted-inside")
        # Refused before anything was made: no key file, the profile made for it gone again, nothing started.
        self.assertFalse(staged.box.root.exists())
        self.assertNotIn(made["id"], self.call("return (await P.list()).profiles.map(p => p.id);"))
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        staged.assert_kept()

        staged.release()
        self.tidy_staging(staging)
        self.assertFalse(staging.exists())

    def test_16m_the_phone_pages_pairing_is_refused_beside_a_staged_folder_with_a_file_system_mounted_inside_it(self):
        """#1547: the phone page's start of a pairing, confirmed with the current password, for a protected profile with
        a file system mounted inside its staged folder. The helper's `phone-pair-start` hands it to a phone session
        (spawn_phone_session), which settles the profile first and refuses it as "storage-failed" with the entry and
        what it is beside the code (#1544 review); the helper passes that answer on, and the Shell says it as
        "staging-mounted-inside" (helper()), which phoneStart throws to the page. The page says
        err_staging_mounted_inside, which names the staged folder, as an error, never the words for any
        "storage-failed", and shows no QR code: no phone added, the same key file, the profile closed, nothing started,
        and the folder, the mount and its file as they were.

        As in test_16h and test_16j, the folder is made by the test once the page was read (beside it the first read is
        refused, test_16i): an empty folder of this user's with another container's volume mounted inside it
        (tests/lib/staged_mount.py), no protection's. It is taken away before the profile is read again."""
        msg = lambda key: self.m.execute("return browser.i18n.getMessage(arguments[0]);", [key])  # noqa: E731
        profile_id, _code = self.create_via_api("Celular montado", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        box = storage.Container(path)
        staging = path.with_name(path.name + ".plaintext-migrating")
        self.addCleanup(self.tidy_staging, staging)  # after the mount's clean-up, registered after it
        staged = self.staged_mount(path, "16m")
        self.open_page(f"vault/phone.html?p={profile_id}")
        self.wait_state("idle")
        self.assertTrue(self.m.execute("return !document.getElementById('start-form').hidden;"), "no pairing offered")
        self.assertEqual(self.m.execute("return document.querySelectorAll('#phones button').length;"), 0)
        key_file = box.vault_path.read_bytes()  # as it is once the page read it
        staging.mkdir(mode=0o700)
        staged.mount()
        said = msg("err_staging_mounted_inside")  # the page's own words, in the engine's language
        self.assertIn(".plaintext-migrating", said)
        self.assertNotEqual(said, msg("err_storage_failed"))

        self.type_into("current", PASSWORD)
        self.click("#start-form button[type=submit]")
        # The words first: the page says phoneStarting while it waits, with no QR code yet either.
        self.assertTrue(harness.wait_until(lambda: self.status_text() == said, 120), self.status_text())
        self.assertEqual(self.status_line()["level"], "error")
        self.wait_state("error")
        page = self.m.execute(
            "return {qr: document.querySelector('#qr svg') !== null,"
            " pairing: document.getElementById('pairing').checkVisibility(),"
            " compare: document.getElementById('compare').checkVisibility(),"
            " phones: document.querySelectorAll('#phones button').length};"
        )
        self.assertEqual(page, {"qr": False, "pairing": False, "compare": False, "phones": 0}, page)
        self.shoot("16m-phone-pair-staging-mounted-inside")
        # Refused before anything was made: the same key file, the profile closed and nothing started.
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.assertFalse(box.mounted())
        self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(self.engines(path), [], "started beside the staged folder")
        staged.assert_kept()

        # The folder made here goes before the profile is read again, which would settle it otherwise.
        staged.release()
        self.tidy_staging(staging)
        self.assertFalse(staging.exists())
        status = self.call("return V.status(args[0]);", profile_id)
        self.assertEqual((status["encrypted"], status["locked"]), (True, True), status)
        self.assertEqual(sorted(m["method"] for m in status["methods"]), ["password", "recovery-code"], status)  # no phone
        self.assertEqual(box.vault_path.read_bytes(), key_file)
        self.call("await P.remove(args[0]);", profile_id)

    def test_17_an_unfinished_recovery_code_replacement_is_undone_and_the_unlock_page_says_so(self):
        """#187: a new recovery code never typed back (the page left) is undone by the next unlock with
        the password; the page says so and stays open to be read."""
        profile_id, old_code = self.create_via_api("Troca", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        new_code = self.call("return V.change(args[0], 'new-recovery-code', {current: args[1]});", profile_id, PASSWORD)[
            "recoveryCode"
        ]
        self.assertNotEqual(new_code, old_code)
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(sorted(rows), ["password", "recovery-code"])  # the waiting code is not listed
        self.open_page(f"vault/unlock.html?p={profile_id}")
        self.wait_state("idle")
        handle = self.m.send("WebDriver:GetWindowHandle")["value"]
        self.type_into("password", PASSWORD)
        self.click("#password-form button[type=submit]")
        self.wait_state("unlocked", timeout=60)
        note = self.m.execute("return browser.i18n.getMessage('vaultRecoveryUndone');")
        status = self.status_line()
        self.assertIn(note, self.status_text())
        self.assertEqual(status.get("level"), "warn", status)
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60))
        time.sleep(3)  # longer than the 2.5 s after which a plain success closes its tab
        self.assertIn(handle, self.m.window_handles(), "the page closed before its note could be read")
        self.shoot("unlock-recovery-undone")
        self.stop_instance(path)
        self.assertTrue(harness.wait_until(lambda: not storage.Container(path).mounted(), timeout=30))
        status = self.call("return V.status(args[0]);", profile_id)
        self.assertFalse(any(m.get("unconfirmed") for m in status["methods"]), status)
        for code, opens in ((new_code, False), (old_code, True)):
            with self.subTest(code="new" if code == new_code else "old"):
                answer = self.call(
                    "try { await V.change(args[0], 'add-password', {current: args[1], password: 'a check of the code 99'});"
                    " return 'opened'; } catch (e) { return e.code ?? String(e); }",
                    profile_id,
                    code,
                )
                self.assertEqual(answer == "opened", opens, answer)

    def test_18_a_change_saved_but_not_recorded_says_so_next_to_its_result(self):
        """#177: the helper answers a change with "not-recorded" when the record inside the profile failed.
        The pages show that as a warning next to the result, and a new recovery code is still shown."""
        profile_id, _code = self.create_via_api("Registro", password=PASSWORD, keyring=False)
        tool = Path(self.session.engine.path).parent / "nulavio-tools" / "bin" / "nulavio"
        real = tool.with_name("nulavio.real-by-test")
        os.rename(tool, real)
        # The real helper, whose answer to a change gets the warning it gives when its record failed.
        helper = lambda word: tool.write_text(NOT_RECORDED_HELPER.format(python=sys.executable, real=real, word=word))  # noqa: E731
        helper("not-recorded")
        tool.chmod(0o755)
        warning = self.m.execute("return browser.i18n.getMessage('err_not_recorded');")
        try:
            self.open_page(f"vault/methods.html?p={profile_id}")
            self.wait_state("idle")
            self.click("#add-password")
            self.type_into("new-password", "second pass 33")
            self.type_into("new-password2", "second pass 33")
            self.type_into("current", PASSWORD)
            self.click("#password-form button[type=submit]")
            self.assertTrue(
                harness.wait_until(
                    lambda: (
                        self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]').length;") == 2
                    ),
                    60,
                )
            )
            self.assertTrue(harness.wait_until(lambda: warning in self.status_text(), 10), self.status_text())
            self.assertEqual(self.status_line()["level"], "warn")  # not an error: the change itself was saved
            self.shoot("methods-not-recorded")
            self.type_into("current", PASSWORD)
            self.click("#new-code")
            self.click("dialog[open] button[value=confirm]")
            self.wait_state("code")
            self.assertEqual(self.m.execute("return document.querySelectorAll('#code > li').length;"), 7)  # still shown
            self.assertTrue(harness.wait_until(lambda: warning in self.status_text(), 10), self.status_text())
            self.assertEqual(self.status_line()["level"], "warn")
            # Typed back: the confirmation says it, with the warning.
            new_code = self.m.execute("return document.getElementById('code').dataset.code;")
            groups = new_code.split("-")
            group = "return Number(document.getElementById(arguments[0]).textContent.match(/\\d+/)[0]) - 1;"
            index = lambda label: self.m.execute(group, [label])  # noqa: E731
            self.type_into("group-a", groups[index("group-a-label")])
            self.type_into("group-b", groups[index("group-b-label")])
            self.click("#code-step button[type=submit]")
            self.wait_state("idle")
            replaced = self.m.execute("return browser.i18n.getMessage('methodsCodeReplaced');")
            said = lambda: self.status_text()  # noqa: E731
            self.assertTrue(harness.wait_until(lambda: replaced in said() and warning in said(), 10), said())
            self.assertEqual(self.status_line()["level"], "warn")
            # A method removed: the same.
            self.type_into("current", new_code)
            first = self.m.execute("return document.querySelector('#methods > li[data-method=password]').dataset.envelope;")
            self.click(f"#methods > li[data-envelope='{first}'] button")
            self.click("dialog[open] button[value=confirm]")
            self.assertTrue(
                harness.wait_until(
                    lambda: (
                        self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]').length;") == 1
                    ),
                    60,
                )
            )
            self.assertTrue(harness.wait_until(lambda: warning in self.status_text(), 10), self.status_text())
            self.assertEqual(self.status_line()["level"], "warn")
            # Any other word the helper might write is not passed on: an ordinary result, no warning.
            helper("rm -rf <b>not a word</b>")
            self.click("#add-password")
            self.type_into("new-password", "third pass 44")
            self.type_into("new-password2", "third pass 44")
            self.type_into("current", new_code)
            self.click("#password-form button[type=submit]")
            added = self.m.execute("return browser.i18n.getMessage('methodsPasswordAdded');")
            self.assertTrue(harness.wait_until(lambda: added in self.status_text(), 60), self.status_text())
            self.assertNotIn(warning, self.status_text())
            self.assertNotIn("not a word", self.status_text())
            self.assertEqual(self.status_line()["level"], "ok")
            # The module itself drops it (the page compares with the one word, so it alone proves nothing).
            answer = self.call(
                "return V.change(args[0], 'add-password', {current: args[1], password: 'fourth pass 55'});", profile_id, new_code
            )
            self.assertEqual((answer["done"], answer["warning"]), (True, None), answer)
        finally:
            tool.unlink()
            os.rename(real, tool)

    def test_18b_a_change_that_went_through_is_said_even_when_the_state_cannot_be_read_again(self):
        """#258: after a change that succeeded (here also one saved but not recorded), the page reads the profile
        again. When that read fails, the result, its warning and the failed read are said together: the change
        went through, and the person is told so. The methods page (a password added, a recovery code typed back)
        and the phone page (a phone removed)."""
        tool = Path(self.session.engine.path).parent / "nulavio-tools" / "bin" / "nulavio"
        real = tool.with_name("nulavio.real-by-test")
        flag = tool.with_name("read-fails-once")
        os.rename(tool, real)
        tool.write_text(READ_FAILS_HELPER.format(python=sys.executable, real=real, flag=flag))
        tool.chmod(0o755)
        word = lambda key, *subs: self.m.execute("return browser.i18n.getMessage(arguments[0], arguments[1]);", [key, list(subs)])  # noqa: E731
        warning, unreadable = word("err_not_recorded"), word("err_storage_unavailable")

        def said_together(result_key: str, *subs: str) -> None:
            result = word(result_key, *subs)
            together = lambda: all(part in self.status_text() for part in (result, warning, unreadable))  # noqa: E731
            self.assertTrue(harness.wait_until(together, 60), self.status_text())
            self.assertEqual(self.status_line()["level"], "error")
            self.assertFalse(flag.exists(), "the page did not read the state again")

        try:
            profile_id, _code = self.create_via_api("Releitura", password=PASSWORD, keyring=False)
            self.open_page(f"vault/methods.html?p={profile_id}")
            self.wait_state("idle")
            self.click("#add-password")
            self.type_into("new-password", "second pass 66")
            self.type_into("new-password2", "second pass 66")
            self.type_into("current", PASSWORD)
            self.click("#password-form button[type=submit]")
            said_together("methodsPasswordAdded")
            # A new recovery code, typed back: the confirmation is said with the warning and the failed read.
            self.open_page(f"vault/methods.html?p={profile_id}")
            self.wait_state("idle")
            self.type_into("current", PASSWORD)
            self.click("#new-code")
            self.click("dialog[open] button[value=confirm]")
            self.wait_state("code")
            flag.unlink(missing_ok=True)  # the read after showing the code is not the one this checks
            new_code = self.m.execute("return document.getElementById('code').dataset.code;")
            groups = new_code.split("-")
            group = "return Number(document.getElementById(arguments[0]).textContent.match(/\\d+/)[0]) - 1;"
            index = lambda label: self.m.execute(group, [label])  # noqa: E731
            self.type_into("group-a", groups[index("group-a-label")])
            self.type_into("group-b", groups[index("group-b-label")])
            self.click("#code-step button[type=submit]")
            said_together("methodsCodeReplaced")
            # The phone page: the phone connected in test 08 removed.
            if getattr(type(self), "phone_profile", None) is None:
                self.skipTest("test 08 connected no phone")
            self.open_page(f"vault/phone.html?p={self.phone_profile}")
            self.wait_state("idle")
            self.type_into("current", PASSWORD)
            self.click("#phones button")
            said_together("phoneRemoved", "Pixel de teste")
        finally:
            tool.unlink()
            os.rename(real, tool)
            flag.unlink(missing_ok=True)

    def test_19_a_new_key_ends_what_a_removed_method_could_still_open(self):
        """#204 (ADR 0015): the methods page says how old the profile's key is and whether a method went since;
        "Criar nova chave" copies the profile into a new volume under a new key, says what stopped working, and
        makes the new recovery code right after. The key file from before then opens nothing (the unit tests
        try it with gocryptfs alone)."""
        profile_id, code = self.create_via_api("Chave", password=PASSWORD, keyring=False)
        path = self.profile_path(profile_id)
        add = "return V.change(args[0], 'add-password', {current: args[1], password: 'leaked pass 77'});"
        self.call(add, profile_id, PASSWORD)
        self.open_page(f"vault/methods.html?p={profile_id}")
        self.wait_state("idle")
        word = lambda key, *args: self.m.execute("return browser.i18n.getMessage(arguments[0], arguments[1]);", [key, list(args)])  # noqa: E731
        key_state = lambda: self.m.execute("return document.getElementById('key-state').textContent;")  # noqa: E731
        fresh = word("methodsKeyFresh", "DATE").split("DATE")[0]
        self.assertTrue(key_state().startswith(fresh), key_state())
        self.assertFalse(self.m.execute("return document.getElementById('rekey').disabled;"))
        self.assertTrue(self.m.execute("return document.getElementById('rekey-note').hidden;"))
        self.shoot("19-key-fresh", "#key")
        # A password removed: the result says what a removal leaves, and so does the key's own line from then on.
        leaked = self.m.execute("return document.querySelectorAll('#methods > li[data-method=password]')[1].dataset.envelope;")
        self.type_into("current", PASSWORD)
        self.click(f"#methods > li[data-envelope='{leaked}'] button")
        asked = self.m.execute("return document.querySelector('dialog[open]').textContent;")
        self.assertIn(word("methodRemoveBody", "X").split("X")[1].strip(), asked)
        self.click("dialog[open] button[value=confirm]")
        keeps = word("methodRemovedKeeps")
        self.assertTrue(harness.wait_until(lambda: keeps in self.status_text(), 60), self.status_text())
        stale = word("methodsKeyStale", "DATE").split("DATE")[1]
        self.assertTrue(key_state().endswith(stale), key_state())
        self.shoot("19-key-stale", "#key")
        # Without the current secret nothing starts; the dialog says what stays and what goes.
        self.click("#rekey")
        self.assertTrue(harness.wait_until(lambda: self.m.execute("return Boolean(document.querySelector('dialog[open]'));"), 20))
        body = self.m.execute("return document.querySelector('dialog[open] #dialog-body').textContent;")
        self.assertRegex(body, r"\(\d+([.,]\d)?\s?MB\)")
        self.shoot("19-rekey-dialog")
        self.click("dialog[open] button[value=confirm]")
        self.assertTrue(self.m.execute("return document.getElementById('current-error').textContent.length > 0;"))
        self.assertEqual(self.m.execute("return document.activeElement.id;"), "current")
        # With it: the new key, what stopped working, and the new recovery code to type back.
        self.type_into("current", PASSWORD)
        self.click("#rekey")
        self.assertTrue(harness.wait_until(lambda: self.m.execute("return Boolean(document.querySelector('dialog[open]'));"), 20))
        self.click("dialog[open] button[value=confirm]")
        self.wait_state("code", timeout=180)
        said = self.status_text()
        self.assertIn(word("methodsRekeyDone", "Chave"), said)
        self.assertIn(word("methodsRekeyDropped", word("methodRecovery")), said)
        self.assertIn(word("methodsRekeyNewCode"), said)
        self.assertEqual(self.status_line()["level"], "ok")
        self.assertEqual(self.m.execute("return document.getElementById('current').value;"), "")
        new_code = self.m.execute("return document.getElementById('code').dataset.code;")
        self.assertNotEqual(new_code, code)
        # No code from before opens the profile now, so the page does not say that one still does.
        self.assertEqual(
            self.m.execute("return document.getElementById('code-intro').textContent;"), word("methodsCodeIntroFirst")
        )
        self.shoot("19-rekey-done")
        groups = new_code.split("-")
        index = lambda label: int(self.m.execute(f"return document.getElementById('{label}').textContent.match(/\\d+/)[0];")) - 1  # noqa: E731
        self.type_into("group-a", groups[index("group-a-label")])
        self.type_into("group-b", groups[index("group-b-label")])
        self.click("#code-step button[type=submit]")
        self.wait_state("idle")
        rows = self.m.execute("return [...document.querySelectorAll('#methods > li')].map(li => li.dataset.method);")
        self.assertEqual(sorted(rows), ["password", "recovery-code"])
        self.assertTrue(key_state().startswith(fresh), key_state())
        # The profile: closed all along, opened by the password that was typed and by the new code, not by the old one.
        self.assertFalse(storage.Container(path).mounted())
        status = self.call("return V.status(args[0]);", profile_id)
        self.assertEqual((status["key"]["tracked"], status["key"]["lastRemoval"]), (True, None))
        with_code = "return V.unlock(args[0], 'recovery-code', args[1]).then(r => r.opened, e => e.code);"
        refused = self.call(with_code, profile_id, code)
        self.assertEqual(refused, "wrong-secret")
        self.assertFalse(storage.Container(path).mounted())
        self.assertEqual(self.call(with_code, profile_id, new_code), "launched")
        self.assertTrue(harness.wait_until(lambda: self.instances(path), timeout=60), "the profile did not start")
        # The engine took the profile; stopped at once, the watcher still sees it came and locks again (#277).
        self.assertTrue(
            harness.wait_until(lambda: (path / "lock").is_symlink(), timeout=60), "the engine did not take the profile"
        )
        self.stop_instance(path)
        self.assertTrue(harness.wait_until(lambda: not storage.Container(path).mounted(), timeout=90), "it did not lock again")


NOT_RECORDED_HELPER = """#!{python} -I
import json, subprocess, sys
request = sys.stdin.read()
done = subprocess.run(["{real}", *sys.argv[1:]], input=request, capture_output=True, text=True)
answer = done.stdout
if sys.argv[1:3] == ["vault", "api"]:
    op, parsed = json.loads(request or "{{}}").get("op"), json.loads(answer or "{{}}")
    changes = ("new-recovery-code", "confirm-recovery-code", "add-password", "add-keyring", "remove-method")
    if op in changes and "error" not in parsed:
        answer = json.dumps({{**parsed, "warning": "{word}"}}) + "\\n"
sys.stdout.write(answer)
sys.stderr.write(done.stderr)
sys.exit(done.returncode)
"""


# The real helper, except that a change that went through is answered with "not-recorded" and the next read
# of a profile's state fails once, as a volume that went away right after the change would make it (#258).
READ_FAILS_HELPER = """#!{python} -I
import json, os, subprocess, sys
request = sys.stdin.read()
op = json.loads(request or "{{}}").get("op") if sys.argv[1:3] == ["vault", "api"] else None
if op == "status" and os.path.exists("{flag}"):
    os.unlink("{flag}")
    print(json.dumps({{"error": "storage-unavailable"}}))
    sys.exit(1)
done = subprocess.run(["{real}", *sys.argv[1:]], input=request, capture_output=True, text=True)
answer = done.stdout
changes = ("new-recovery-code", "confirm-recovery-code", "add-password", "add-keyring", "remove-method")
if op in changes and "error" not in json.loads(answer or "{{}}"):
    answer = json.dumps({{**json.loads(answer), "warning": "not-recorded"}}) + "\\n"
    open("{flag}", "w").close()
sys.stdout.write(answer)
sys.stderr.write(done.stderr)
sys.exit(done.returncode)
"""

if __name__ == "__main__":
    unittest.main()
