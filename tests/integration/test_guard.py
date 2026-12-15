"""Nulavio Guard at run time (Nulavio build): changes made to a profile outside the browser.

The test closes the browser, changes the closed profile the way tools and
generic malware do, starts it again and checks what Guard reports, then
undoes or keeps each change through the review page. Only artificial data:
a throwaway certificate authority made for this test (its key is never
used), a native-messaging manifest pointing to /usr/bin/true, a smart-card
module with no reader, a pinned extension from the launcher's own cache. Where
the run requires the network (NULAVIO_REQUIRE_NETWORK=1: the release rehearsal and
the monthly AddressSanitizer run) and no cache has one, the pinned package is
downloaded and checked against the lock first, so those parts run there too (#135).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness

from nulavio_launcher import extensions

MODULE = 'ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioGuard.sys.mjs").NulavioGuard'
# A module that loads without hardware or a daemon; its certificates are not in the profile's own store.
PKCS11 = next(
    (
        p
        for p in (Path("/usr/lib64/pkcs11/p11-kit-trust.so"), Path("/usr/lib/x86_64-linux-gnu/pkcs11/p11-kit-trust.so"))
        if p.exists()
    ),
    None,
)
HOST_NAME = "net.nulavio.guard_test"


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


PINNED = ("proton-pass", "keepassxc-browser", "bitwarden")  # never uBlock Origin: installed by policy
FETCHED = Path(tempfile.mkdtemp(prefix="nv-guard-xpi-"))  # this run's download, if it needs one
TEST_LOCK = Path(__file__).resolve().parents[1] / "fixtures" / "guard" / "extensions.test-lock.json"


def cached_extension():
    """A pinned extension already in a local cache. Where the run requires the network and none is
    there, the first one is downloaded into this run's own directory and checked against the lock;
    a download that fails fails the test instead of skipping what it checks (#135)."""
    lock = extensions.load_lock()
    for key in PINNED:
        path = in_cache(lock[key])
        if path:
            return lock[key], path
    if os.environ.get("NULAVIO_REQUIRE_NETWORK") != "1":
        return None, None
    entry = lock[PINNED[0]]
    return entry, fetch(entry)


def in_cache(entry):
    """The package in a local cache, if one has it with the lock's SHA-256."""
    caches = [Path(os.environ["NULAVIO_TEST_XPI_CACHE"])] if os.environ.get("NULAVIO_TEST_XPI_CACHE") else []
    for cache in (*caches, Path.home() / ".cache" / "nulavio" / "xpi", FETCHED / "cache" / "xpi"):
        path = cache / f"{entry.sha256}.xpi"
        if path.is_file() and extensions.sha256_file(path) == entry.sha256:
            return path
    return None


def fetch(entry):
    with mock.patch.dict(os.environ, {"NULAVIO_HOME": str(FETCHED)}):  # never the person's own cache
        return extensions.fetch(entry)


def signed_versions():
    """Proton Pass as the product lock pins it and the other signed version that only the tests' lock pins
    (#245; older or later, whichever AMO has), each with its package: from a local cache, or downloaded and
    checked against the locks where the run requires the network. None where neither is the case."""
    pair = (extensions.load_lock()["proton-pass"], extensions.load_lock(TEST_LOCK)["proton-pass-next"])
    found = [in_cache(entry) for entry in pair]
    if not all(found):
        if os.environ.get("NULAVIO_REQUIRE_NETWORK") != "1":
            return None
        found = [fetch(entry) for entry in pair]
    return list(zip(pair, found, strict=True))


@unittest.skipUnless(harness.nulavio_engine(), "Guard runs in the Nulavio build's Shell (NULAVIO_ENGINE)")
class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.profile = cls.session.profile_dir
        cls.home = Path(cls.session.env["HOME"])
        cls.shots = harness.artifacts_dir() / "guard"
        cls.shots.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def guard(self, body: str, *args):
        return chrome_async(self.m, f"const G = {MODULE}; {body}", args)

    def shell_url(self) -> str:
        return self.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")

    def bar(self) -> str:
        return self.m.chrome(
            "const n = gNotificationBox.getNotificationWithValue('nulavio-guard'); return n ? n.messageText.textContent : '';"
        )

    def open_review(self) -> None:
        self.m.navigate(self.shell_url() + "guard/review.html")
        self.assertTrue(
            harness.wait_until(lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), 15)
        )

    def cards(self) -> dict:
        return {
            c["kind"] + ":" + c["id"].split(":", 1)[1]: c
            for c in self.m.execute(
                "return [...document.querySelectorAll('#findings > li')].map(li => ({id: li.dataset.findingId,"
                " kind: li.dataset.kind, title: li.querySelector('h2').textContent,"
                " detail: li.querySelector('.finding__detail').textContent,"
                " actions: [...li.querySelectorAll('button')].map(b => b.dataset.action)}));"
            )
        }

    def click(self, finding_id: str, action: str) -> None:
        before = int(self.m.execute("return Number(document.body.dataset.count);"))
        place = self.m.execute(
            'const card = document.querySelector(`#findings > li[data-finding-id="${CSS.escape(arguments[0])}"]`);'
            'const button = card.querySelector(`button[data-action="${arguments[1]}"]`);'
            "button.focus(); button.click();"  # as from the keyboard: the button has the focus when it is pressed
            "return [...document.querySelectorAll('#findings > li')].indexOf(card);",
            [finding_id, action],
        )
        self.assertTrue(
            harness.wait_until(lambda: int(self.m.execute("return Number(document.body.dataset.count);")) < before, 30)
        )
        # Audit 2026-11 S-05: the keyboard stays in the review. It goes to the title of the finding that took this
        # one's place (the previous one after the last), and to "Fechar" when none is left. To the title, not to a
        # button: Enter pressed once more must not undo or keep the next change, which nobody has read yet.
        focus = self.m.execute(
            "const a = document.activeElement, cards = [...document.querySelectorAll('#findings > li')];"
            "const card = a.closest('#findings > li');"
            "return {left: cards.length, place: cards.indexOf(card), title: Boolean(card) && a === card.querySelector('h2'),"
            " id: a.id, tag: a.localName};"
        )
        if focus["left"]:
            self.assertEqual((focus["place"], focus["title"], focus["tag"]), (min(place, focus["left"] - 1), True, "h2"), focus)
            enter = [{"type": "keyDown", "value": "\ue007"}, {"type": "keyUp", "value": "\ue007"}]
            self.m.send("WebDriver:PerformActions", {"actions": [{"type": "key", "id": "keys", "actions": enter}]})
            self.m.send("WebDriver:ReleaseActions")
            time.sleep(0.5)
            count = int(self.m.execute("return Number(document.body.dataset.count);"))
            self.assertEqual(count, focus["left"], "Enter pressed again settled a finding nobody had looked at")
        else:
            self.assertEqual(focus["id"], "close", focus)

    def shoot(self, name: str) -> None:
        for scheme in ("light", "dark"):
            self.m.execute(
                "document.documentElement.dataset.theme = arguments[0]; document.body.style.display = 'none';"
                "document.body.offsetHeight; document.body.style.display = ''; return document.body.offsetHeight;",
                [scheme],
            )
            time.sleep(0.3)
            (self.shots / f"{name}-{scheme}.png").write_bytes(self.m.screenshot_png(full=True))
        self.m.execute("delete document.documentElement.dataset.theme;")

    # -- tests -------------------------------------------------------------------------

    def test_01_first_start_records_and_reports_nothing(self):
        record = self.profile / "nulavio-guard.json"
        self.assertTrue(harness.wait_until(record.exists, timeout=30), "no Guard record")
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        result = self.guard("return await G.check();")
        self.assertIn(result["state"], ("first", "clean"), result)
        self.assertEqual(result["findings"], [])
        self.assertEqual(self.bar(), "")
        data = json.loads(record.read_text())
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["pending"], [])
        self.assertIn("extensions", data["snapshot"])

    def test_02_changes_made_while_closed_are_reported_and_undone_or_kept(self):
        self.session.stop()
        # -- what tools and malware leave behind, on a closed profile --
        with open(self.profile / "prefs.js", "a", encoding="utf-8") as prefs_js:
            prefs_js.write('user_pref("network.proxy.type", 1);\nuser_pref("network.proxy.http", "127.0.0.1");\n')
        with open(self.profile / "user.js", "a", encoding="utf-8") as user_js:  # it holds the test's Marionette prefs
            user_js.write('user_pref("browser.safebrowsing.malware.enabled", false);\n')
        hosts = self.home / ".mozilla" / "native-messaging-hosts"
        hosts.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": HOST_NAME,
            "description": "test",
            "path": "/usr/bin/true",
            "type": "stdio",
            "allowed_extensions": ["x@y"],
        }
        (hosts / f"{HOST_NAME}.json").write_text(json.dumps(manifest))
        expected = {"pref-changed:network.proxy.type", "pref-changed:network.proxy.http", "userjs-changed:user.js"}
        expected.add(f"host-added:{hosts / f'{HOST_NAME}.json'}")
        entry, xpi = cached_extension()
        if xpi:
            (self.profile / "extensions").mkdir(exist_ok=True)
            shutil.copyfile(xpi, self.profile / "extensions" / entry.xpi_name)
            expected.add(f"extension-added:{entry.id}")
        tools = shutil.which("certutil") and shutil.which("openssl")
        if tools:
            ca = self.session.tmp / "ca"
            ca.mkdir()
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "2",
                 "-subj", "/CN=Nulavio Guard Test CA", "-keyout", str(ca / "key.pem"), "-out", str(ca / "ca.pem")],
                check=True, capture_output=True,
            )  # fmt: skip
            add_ca = ["certutil", "-A", "-d", f"sql:{self.profile}", "-n", "Nulavio Guard Test CA", "-t", "C,,"]
            subprocess.run([*add_ca, "-i", str(ca / "ca.pem")], stdin=subprocess.DEVNULL, check=True, capture_output=True)
            (ca / "key.pem").unlink()
        if shutil.which("modutil") and PKCS11:
            module = ["-add", "Nulavio Guard Test Module", "-libfile", str(PKCS11)]
            add_module = ["modutil", "-dbdir", f"sql:{self.profile}", *module]
            # modutil asks to press Enter before changing a database; answer it, never wait on a terminal.
            subprocess.run([*add_module, "-force"], input="\n", text=True, check=True, capture_output=True)
            expected.add("module-added:Nulavio Guard Test Module")

        self.m = type(self).m = self.session.restart()
        self.assertTrue(harness.wait_until(lambda: "Nulavio Guard" in self.bar(), timeout=30), "no Guard bar")
        if xpi:  # the engine registers a sideloaded extension a little after start-up; it joins the list then
            wanted = f"extension-added:{entry.id}"
            self.assertTrue(harness.wait_until(lambda: any(f["id"] == wanted for f in self.guard("return G.findings();")), 30))
        findings = {f["id"]: f for f in self.guard("return G.findings();")}
        if tools:
            roots = [f for f in findings.values() if f["kind"] == "root-added"]
            self.assertEqual(len(roots), 1, findings.keys())
            self.assertIn("Nulavio Guard Test CA", roots[0]["after"]["subject"])
            expected.add(roots[0]["id"])
        self.assertTrue(expected <= set(findings), f"missing: {expected - set(findings)}")
        self.assertIn(f"{len(findings)} mudança", self.bar())
        self.assertFalse(findings["pref-changed:browser.safebrowsing.malware.enabled"]["after"])
        self.assertEqual(findings["pref-changed:network.proxy.type"]["before"], None)
        self.assertTrue(findings["pref-changed:network.proxy.type"]["undoable"])
        self.assertFalse(findings["userjs-changed:user.js"]["undoable"])

        # -- the review page --
        self.open_review()
        cards = self.cards()
        self.assertEqual(len(cards), len(findings))
        self.assertEqual(cards["pref-changed:network.proxy.type"]["actions"], ["undo", "keep"])
        self.assertEqual(cards[f"host-added:{hosts / f'{HOST_NAME}.json'}"]["actions"], ["reveal", "keep"])
        self.assertIn("/usr/bin/true", cards[f"host-added:{hosts / f'{HOST_NAME}.json'}"]["detail"])
        self.shoot("review")

        self.click("pref-changed:network.proxy.type", "undo")
        self.click("pref-changed:network.proxy.http", "undo")
        self.assertFalse(self.m.chrome("return Services.prefs.prefHasUserValue('network.proxy.type');"))
        if tools:
            root = next(i for i in findings if i.startswith("root-added:"))
            self.click(root, "undo")
            gone = self.guard(
                "const db = Cc['@mozilla.org/security/x509certdb;1'].getService(Ci.nsIX509CertDB);"
                "return !(await db.getCerts()).some(c => c.sha256Fingerprint === args[0]);",
                root.split(":", 1)[1],
            )
            self.assertTrue(gone)
        if xpi:
            self.click(f"extension-added:{entry.id}", "undo")
            self.assertIsNone(self.guard("return (await AddonManager.getAddonByID(args[0]))?.id ?? null;", entry.id))
        if "module-added:Nulavio Guard Test Module" in findings:
            self.click("module-added:Nulavio Guard Test Module", "undo")
        for remaining in list(self.cards().values()):
            self.click(remaining["id"], "keep")
        self.assertEqual(self.m.execute("return document.body.dataset.state;"), "empty")
        self.assertTrue(harness.wait_until(lambda: self.bar() == "", timeout=10))

        # -- next start: what was undone stays undone; what was kept is not reported again --
        self.m = type(self).m = self.session.restart()
        result = self.guard("return await G.check();")
        self.assertEqual(result["findings"], [], result["findings"])
        self.assertFalse(self.m.chrome("return Services.prefs.prefHasUserValue('network.proxy.type');"))

    def test_03_changes_made_in_the_browser_are_not_reported(self):
        self.m.chrome("Services.prefs.setIntPref('network.cookie.cookieBehavior', 4);")
        self.m.chrome("Services.prefs.setBoolPref('signon.rememberSignons', false);")
        time.sleep(2)  # the record follows the session's own changes
        self.m = type(self).m = self.session.restart()
        result = self.guard("return await G.check();")
        self.assertEqual(result["findings"], [], result["findings"])
        self.assertEqual(self.bar(), "")
        # The Shell's event page starts with the browser on later starts too (the profile icon is its work).
        script = "return document.getElementById('shell_nulavio_net-BAP')?.getAttribute('tooltiptext') ?? '';"
        self.assertTrue(harness.wait_until(lambda: "Pessoal" in self.m.chrome(script), timeout=20), self.m.chrome(script))

    def test_04_an_update_the_engine_held_for_this_start_is_not_a_change_made_outside(self):
        # What counts as held: an update of an installed extension, in the engine's "postponed" state. Nothing else.
        held = self.guard(
            """
            const installs = [
              { state: AddonManager.STATE_POSTPONED, existingAddon: { id: "held@x" }, version: "2.0" },
              { state: AddonManager.STATE_DOWNLOADING, existingAddon: { id: "downloading@x" }, version: "9" },
              { state: AddonManager.STATE_POSTPONED, existingAddon: null, version: "1" },
            ];
            return G.constructor.heldUpdates(installs);
            """
        )
        self.assertEqual(held, {"held@x": "2.0"})
        kept = self.guard(
            """
            const ext = (version, active = true) => ({ name: "X", version, active, foreign: false, policy: false });
            const kind = "extension-changed";
            const changed = (id, before, after) => ({ id: `${kind}:${id}`, kind, key: id, before, after });
            const findings = [
              changed("held@x", ext("1.0"), ext("2.0")),                 // the version the engine held: the browser's own update
              changed("other@x", ext("1.0"), ext("2.1")),                // another version than the one held
              changed("on@x", ext("1.0", false), ext("2.0", true)),      // the held version, but also turned on while closed
              changed("unknown@x", ext("1.0"), ext("2.0")),              // nothing was held for it
              changed("swapped@x", ext("1.0"), ext("2.0")),              // the held version, but not the file the engine held
              changed("unread@x", ext("1.0"), ext("2.0")),               // the held version, and no digest to compare
              changed("old@x", ext("1.0"), ext("2.0")),                  // a record that only names the version
              { id: "extension-added:held@x", kind: "extension-added", key: "held@x", after: ext("2.0") },
              { id: "pref-changed:network.proxy.type", kind: "pref-changed", key: "network.proxy.type", before: null, after: 1 },
            ];
            const kept = (version, digest) => ({ version, digest });
            const expected = { "held@x": kept("2.0", "aa"), "other@x": kept("2.0", "aa"), "on@x": kept("2.0", "aa"),
                               "swapped@x": kept("2.0", "aa"), "unread@x": kept("2.0", null), "old@x": "2.0" };
            const installed = { "held@x": "aa", "other@x": "aa", "on@x": "aa", "swapped@x": "bb", "unread@x": null,
                                "old@x": "aa" };
            return G.constructor.withoutHeldUpdates(findings, expected, installed).map(f => f.id);
            """
        )
        self.assertEqual(
            kept,
            [
                "extension-changed:other@x",
                "extension-changed:on@x",
                "extension-changed:unknown@x",
                "extension-changed:swapped@x",
                "extension-changed:unread@x",
                "extension-changed:old@x",
                "extension-added:held@x",
                "pref-changed:network.proxy.type",
            ],
        )
        # A difference found while the browser runs: made outside it, or the browser's own doing?
        outside = self.guard(
            """
            const ext = (version, active = true, foreign = false) => ({ name: "X", version, active, foreign, policy: false });
            const added = (id, foreign) => ({ id: `extension-added:${id}`, kind: "extension-added", key: id,
                                              after: ext("1.0", false, foreign) });
            const changed = id => ({ id: `extension-changed:${id}`, kind: "extension-changed", key: id,
                                     before: ext("1.0"), after: ext("2.0") });
            const removed = id => ({ id: `extension-removed:${id}`, kind: "extension-removed", key: id, before: ext("1.0") });
            const is = finding => G.constructor.madeOutside(finding, new Set(["mine@x"]));
            return {
              placed: is(added("placed@x", true)),         // another program placed it
              placedAsMine: is(added("mine@x", true)),     // and it stays so, whatever the browser did meanwhile
              installed: is(added("mine@x", false)),       // installed in the browser
              replaced: is(changed("theirs@x")),           // another version, and the browser did not update it
              updated: is(changed("mine@x")),              // the browser updated it
              deleted: is(removed("theirs@x")),
              uninstalled: is(removed("mine@x")),
              bare: G.constructor.madeOutside(changed("theirs@x")),
            };
            """
        )
        self.assertEqual(
            outside,
            {"placed": True, "placedAsMine": True, "installed": False, "replaced": True, "updated": False, "deleted": True,
             "uninstalled": False, "bare": True},
        )  # fmt: skip
        record = self.profile / "nulavio-guard.json"
        self.assertEqual(json.loads(record.read_text())["expected"], {}, "the record says what the engine holds: nothing now")

        def start_with(change) -> list:
            """Close, let `change` edit the record as if the last session had left it so, and start again."""
            self.session.stop()
            data = json.loads(record.read_text())
            change(data)
            record.write_text(json.dumps(data))
            self.m = type(self).m = self.session.restart()
            return self.guard("return (await G.check()).findings;")

        def later_window() -> str:
            """What the bar says in a window opened now."""
            return chrome_async(
                self.m,
                """
                const win = OpenBrowserWindow();
                let text = "";
                for (let i = 0; i < 100 && !text; i++) {
                  await new Promise(r => setTimeout(r, 100));
                  text = win.gNotificationBox?.getNotificationWithValue("nulavio-guard")?.messageText?.textContent ?? "";
                }
                win.close();
                return text;
                """,
            )

        # The bar says what waits now. Two settings changed while closed: counted. One is settled: the bar names the
        # one left, in this window and in one opened afterwards, and goes when nothing waits.
        proxy, host = "pref-changed:network.proxy.type", "pref-changed:network.proxy.http"
        findings = start_with(
            lambda data: data["snapshot"]["prefs"].update({"network.proxy.type": 1, "network.proxy.http": "192.0.2.1"})
        )
        self.assertEqual({f["id"] for f in findings}, {proxy, host})
        self.assertTrue(harness.wait_until(lambda: "2 mudanças" in self.bar(), timeout=30), self.bar())
        self.guard("await G.resolve(args[0], 'keep');", host)
        one = "uma mudança feita fora do Nulavio desde a última vez que ele rodou. Configuração de proteção alterada."
        self.assertTrue(harness.wait_until(lambda: one in self.bar(), timeout=10), self.bar())
        self.assertIn(one, later_window())
        self.guard("await G.resolve(args[0], 'keep');", proxy)
        self.assertTrue(harness.wait_until(lambda: self.bar() == "", timeout=10), "the bar stayed with nothing waiting")

        # The rest needs a real extension in the profile.
        entry, xpi = cached_extension()
        if not xpi:  # only where the network is not required (NULAVIO_REQUIRE_NETWORK=1 downloads it)
            self.skipTest("no pinned extension in the local cache: the held update over real restarts was not tried")
        placed = self.profile / "extensions" / entry.xpi_name
        self.session.stop()
        placed.parent.mkdir(exist_ok=True)
        shutil.copyfile(xpi, placed)
        self.m = type(self).m = self.session.restart()
        added, changed, removed = (f"extension-{what}:{entry.id}" for what in ("added", "changed", "removed"))
        waiting = lambda: [f["id"] for f in self.guard("return G.findings();")]  # noqa: E731
        # Nothing else changed while it was closed, so nothing else makes the Guard look again: the engine reads the
        # extensions folder after the start-up check, and the Guard has to hear that it did.
        if not harness.wait_until(lambda: added in waiting(), 30):
            data = json.loads(record.read_text())
            self.fail(f"the extension placed in the profile was not reported; the record: {data['snapshot']['extensions']}")
        self.guard("await G.resolve(args[0], 'keep');", added)
        version = self.guard("return (await AddonManager.getAddonByID(args[0])).version;", entry.id)

        def start_as_if(seen: str, held: dict) -> list:
            """The last session saw version `seen` and noted `held`; this start finds the real one."""

            def change(data):
                data["snapshot"]["extensions"][entry.id]["version"] = seen
                data["expected"] = held

            return start_with(change)

        # The engine held exactly this version and this file for this start: nothing to report, no bar.
        digest = hashlib.sha256(placed.read_bytes()).hexdigest()
        self.assertEqual(start_as_if("0.0.1", {entry.id: {"version": version, "digest": digest}}), [])
        self.assertEqual(self.bar(), "")
        self.assertEqual(json.loads(record.read_text())["snapshot"]["extensions"][entry.id]["version"], version)
        # It held this version but another file: what is there now is not what the engine held. Reported.
        swapped = start_as_if("0.0.1", {entry.id: {"version": version, "digest": "0" * 64}})
        self.assertEqual([f["id"] for f in swapped], [changed])
        self.guard("await G.resolve(args[0], 'keep');", changed)
        # It held another version: what is there now did not come from the engine. Reported, and named in the bar.
        findings = start_as_if("0.0.1", {entry.id: {"version": "0.0.2", "digest": digest}})
        self.assertEqual([f["id"] for f in findings], [changed])
        self.assertTrue(harness.wait_until(lambda: "Nulavio Guard" in self.bar(), timeout=30), "no Guard bar")
        name = findings[0]["after"]["name"]
        self.assertIn(f"Extensão alterada: {name}", self.bar())
        self.assertIn("uma mudança", self.bar())
        self.guard("await G.resolve(args[0], 'undo');", changed)  # undone: the extension is taken out
        self.assertTrue(harness.wait_until(lambda: self.bar() == "", timeout=10), "the bar stayed with nothing waiting")
        self.assertTrue(harness.wait_until(lambda: not placed.exists(), timeout=10), "undone, and the file is still there")

        # While the browser runs. What the browser itself does to an extension is followed and not reported:
        # installed, turned off and on again, removed and the removal undone.
        in_record = lambda: json.loads(record.read_text())["snapshot"]["extensions"].get(entry.id)  # noqa: E731
        mine = "const addon = await AddonManager.getAddonByID(args[0]); "
        self.guard(
            """
            const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
            file.initWithPath(args[0]);
            await (await AddonManager.getInstallForFile(file)).install();
            """,
            str(xpi),
        )
        self.assertTrue(harness.wait_until(lambda: (in_record() or {}).get("active") is True, timeout=10), in_record())
        self.guard(mine + "await addon.disable();", entry.id)
        self.assertTrue(harness.wait_until(lambda: in_record()["active"] is False, timeout=10), in_record())
        self.guard(mine + "await addon.enable();", entry.id)
        self.assertTrue(harness.wait_until(lambda: in_record()["active"] is True, timeout=10), in_record())
        self.guard(mine + "await addon.uninstall(true);", entry.id)  # as about:addons does: it can still be undone
        self.assertTrue(harness.wait_until(lambda: in_record()["active"] is False, timeout=10), in_record())
        self.guard(mine + "addon.cancelUninstall();", entry.id)
        self.assertTrue(harness.wait_until(lambda: in_record()["active"] is True, timeout=10), in_record())
        self.assertEqual(waiting(), [])
        self.assertEqual(self.bar(), "")
        # Its file deleted by another program: not the browser's doing. Reported at the Guard's next look, which a
        # setting changed in the browser brings about, and not taken into the record unseen.
        self.assertTrue(placed.exists(), "the engine keeps an installed extension somewhere else than expected")
        placed.unlink()
        self.m.chrome("Services.prefs.setBoolPref('signon.rememberSignons', true);")
        self.assertTrue(harness.wait_until(lambda: removed in waiting(), timeout=20), waiting())
        self.assertTrue(harness.wait_until(lambda: f"Extensão removida: {name}" in self.bar(), timeout=10), self.bar())
        self.guard("await G.resolve(args[0], 'keep');", removed)
        self.assertTrue(harness.wait_until(lambda: self.bar() == "", timeout=10), "the bar stayed with nothing waiting")

    def test_05_another_file_is_reported_whatever_version_the_engine_says(self):
        """#136: a replaced package was noticed by the version the engine reports, so another file under the same
        version was never seen, and neither was one renamed into place while the browser runs (the engine kept
        reporting the old version: measured for #136 with two signed versions, which this test does not have).
        The record keeps the package's SHA-256, and a difference in it is reported like a difference in version.
        Here the other file is the same package with one more byte: the same version, another digest."""
        rules = self.guard(
            """
            const ext = (digest, version = "1.0") => ({ name: "X", version, active: true, foreign: false, policy: false,
                                                        ...(digest === undefined ? {} : { digest }) });
            const kinds = (before, after) =>
              G.constructor.compare({ extensions: { "x@x": before } }, { extensions: { "x@x": after } }).map(f => f.kind);
            return {
              same: kinds(ext("aa"), ext("aa")),
              other: kinds(ext("aa"), ext("bb")),                 // another file, the same version
              unreadable: kinds(ext("aa"), ext(null)),            // it had a file, and it can no longer be read
              version: kinds(ext("aa"), ext("bb", "2.0")),
              oldRecord: kinds(ext(undefined), ext("bb")),        // a record from before digests were kept
              noFile: kinds(ext(null), ext(null)),                // never one file to read (unpacked)
            };
            """
        )
        # What the browser itself did to an extension while the start-up check was at work is not reported by it
        # (review of #264): only that extension's findings go, and the look that follows takes the result.
        own = self.guard(
            """
            const f = (kind, key, after) => ({ id: `${kind}:${key}`, kind, key, after });
            const findings = [
              f("extension-changed", "mine@x"), f("extension-changed", "theirs@x"), f("extension-removed", "mine@x"),
              f("pref-changed", "mine@x"), f("root-added", "aa"),
              f("extension-added", "mine@x", { foreign: false }),   // installed in the browser as it started
              f("extension-added", "placed@x", { foreign: true }),  // placed by another program, then switched on here
            ];
            return G.constructor.withoutOwnDoings(findings, new Set(["mine@x", "placed@x"])).map(x => x.id);
            """
        )
        kept = ["extension-changed:theirs@x", "pref-changed:mine@x", "root-added:aa", "extension-added:placed@x"]
        self.assertEqual(own, kept)
        reported = {name for name, kinds in rules.items() if kinds == ["extension-changed"]}
        self.assertEqual(reported, {"other", "unreadable", "version"}, rules)
        self.assertEqual([rules[name] for name in ("same", "oldRecord", "noFile")], [[], [], []], rules)
        entry, xpi = cached_extension()
        if not xpi:  # only where the network is not required (NULAVIO_REQUIRE_NETWORK=1 downloads it)
            self.skipTest("no pinned extension in the local cache: a replaced package over real restarts was not tried")
        record = self.profile / "nulavio-guard.json"
        placed = self.profile / "extensions" / entry.xpi_name
        changed = f"extension-changed:{entry.id}"
        in_record = lambda: json.loads(record.read_text())["snapshot"]["extensions"].get(entry.id) or {}  # noqa: E731
        waiting = lambda: {f["id"]: f for f in self.guard("return G.findings();")}  # noqa: E731
        on_disk = lambda: hashlib.sha256(placed.read_bytes()).hexdigest()  # noqa: E731
        install = """
            const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
            file.initWithPath(args[0]);
            await (await AddonManager.getInstallForFile(file)).install();
            """

        def look() -> None:
            """A setting changed in the browser brings about the Guard's next look."""
            flip = "const p = 'signon.rememberSignons'; Services.prefs.setBoolPref(p, !Services.prefs.getBoolPref(p, false));"
            self.m.chrome(flip)

        def replace_with_one_more_byte() -> str:
            """As a program replaces a file: written next to it, then renamed into place. The package still opens."""
            other = placed.with_name(placed.name + ".new")
            other.write_bytes(placed.read_bytes() + b"\0")
            os.replace(other, placed)
            return on_disk()

        # Installed in the browser: followed, with the digest of the file the engine put in the profile.
        self.guard(install, str(xpi))
        self.assertTrue(harness.wait_until(lambda: in_record().get("digest") == on_disk(), timeout=20), in_record())
        version, original = in_record()["version"], in_record()["digest"]
        self.assertEqual(waiting(), {})

        # Replaced while the browser runs by a file under the same version: the Guard's next look reports the
        # file. Before #136 nothing looked at the file itself, in this session or after it.
        replaced = replace_with_one_more_byte()
        self.assertNotEqual(replaced, original)
        look()
        self.assertTrue(harness.wait_until(lambda: changed in waiting(), timeout=20), f"not reported: {in_record()}")
        finding = waiting()[changed]
        self.assertEqual((finding["before"]["version"], finding["after"]["version"]), (version, version))
        self.assertEqual((finding["before"]["digest"], finding["after"]["digest"]), (original, replaced))
        name = finding["after"]["name"]
        self.assertTrue(harness.wait_until(lambda: f"Extensão alterada: {name}" in self.bar(), timeout=10), self.bar())
        self.open_review()
        card = self.cards()[changed]
        self.assertIn("arquivo substituído", card["detail"])
        self.assertNotIn("→", card["detail"], "two equal versions with an arrow read as nothing changed")
        self.shoot("05-file-replaced")
        self.click(finding["id"], "keep")
        self.assertEqual(in_record()["digest"], replaced)

        # The next start finds what the record has: nothing more to report.
        self.session.stop()
        self.m = type(self).m = self.session.restart()
        self.assertEqual(self.guard("return (await G.check()).findings;"), [])
        # Changed in one byte while closed: reported at the next start, whatever version the engine reports.
        self.session.stop()
        closed = replace_with_one_more_byte()
        self.m = type(self).m = self.session.restart()
        findings = {f["id"]: f for f in self.guard("return (await G.check()).findings;")}
        self.assertIn(changed, findings, findings)
        self.assertEqual((findings[changed]["before"]["digest"], findings[changed]["after"]["digest"]), (replaced, closed))
        self.guard("await G.resolve(args[0], 'keep');", changed)

        # What the browser itself does is still followed: the same version installed again in the browser is
        # another file than the one in the record, and nothing is reported.
        self.guard(install, str(xpi))
        self.assertTrue(harness.wait_until(lambda: in_record().get("digest") == original, timeout=20), in_record())
        self.assertEqual(waiting(), {})
        self.assertEqual(self.bar(), "")
        self.guard("await (await AddonManager.getAddonByID(args[0])).uninstall();", entry.id)
        self.assertTrue(harness.wait_until(lambda: not in_record(), timeout=20), in_record())
        self.assertEqual(waiting(), {})

    def test_06_another_signed_version_put_in_place_while_closed_is_reported(self):
        """#245: the case #76 measured by hand. A signed package of the extension is replaced, while the browser is
        closed, by another signed version of it (Proton Pass 1.41.1 by 1.43.1, both from AMO). The Guard reports it at the
        next start by the file. Measured on 160.0-0.4: at that moment the engine still reports 1.41.1; it takes 1.43.1
        a moment later, and the record follows it. Since #822 the product pins 1.44.0, AMO's newest, so the other
        version is the older 1.43.1: the file is what counts, not which way the version moves."""
        versions = signed_versions()
        if not versions:  # only where the network is not required (NULAVIO_REQUIRE_NETWORK=1 downloads them)
            self.skipTest(
                "no two signed versions of Proton Pass in a local cache (NULAVIO_TEST_XPI_CACHE, or NULAVIO_REQUIRE_NETWORK=1 "
                "to download them): a version replaced while closed was not tried"
            )
        (pinned, pinned_xpi), (another, another_xpi) = versions
        # Whatever the two locks pin, as long as it is one extension in two versions (the test lock moves with the product's).
        self.assertEqual(pinned.id, another.id)
        self.assertNotEqual(pinned.version, another.version)
        record = self.profile / "nulavio-guard.json"
        placed = self.profile / "extensions" / pinned.xpi_name
        changed = f"extension-changed:{pinned.id}"
        in_record = lambda: json.loads(record.read_text())["snapshot"]["extensions"].get(pinned.id) or {}  # noqa: E731
        self.guard(
            """
            const file = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
            file.initWithPath(args[0]);
            await (await AddonManager.getInstallForFile(file)).install();
            """,
            str(pinned_xpi),
        )
        self.assertTrue(harness.wait_until(lambda: in_record().get("digest") == pinned.sha256, timeout=20), in_record())
        self.assertEqual(in_record()["version"], pinned.version)

        # As a program does it: the other version written next to the package, then renamed into its place.
        self.session.stop()
        other = placed.with_name(placed.name + ".new")
        shutil.copyfile(another_xpi, other)
        os.replace(other, placed)
        self.m = type(self).m = self.session.restart()
        findings = {f["id"]: f for f in self.guard("return (await G.check()).findings;")}
        self.assertIn(changed, findings, findings)
        before, after = findings[changed]["before"], findings[changed]["after"]
        # The file is what the Guard goes by (#136): another digest, whatever version the engine reports yet.
        self.assertEqual((before["digest"], after["digest"]), (pinned.sha256, another.sha256))
        self.assertEqual(before["version"], pinned.version)
        engine = lambda: self.guard("return (await AddonManager.getAddonByID(args[0]))?.version ?? null;", pinned.id)  # noqa: E731
        print(f"at the start: the engine reports {engine()}, the Guard's finding says {after['version']}", file=sys.stderr)
        self.assertIn(after["version"], (pinned.version, another.version))
        # #337: once the engine has taken the file in, the waiting finding says its version too, and so does the card.
        # #351: the review page, opened at once, before that, shows it without being reopened.
        self.open_review()
        arrow = f"{pinned.version} → {another.version}"
        first, engine_then = self.cards()[changed]["detail"], engine()
        print(f"the page opened with {first!r}, the engine reporting {engine_then}", file=sys.stderr)
        if after["version"] == pinned.version and engine_then == pinned.version:
            self.assertNotIn(arrow, first)  # the case #351 is about: the card can only change while the page is open
        waiting = lambda: {f["id"]: f for f in self.guard("return G.findings();")}.get(changed, {})  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: engine() == another.version, timeout=20), engine())
        self.assertTrue(harness.wait_until(lambda: waiting().get("after", {}).get("version") == another.version, 20), waiting())
        self.assertTrue(harness.wait_until(lambda: arrow in self.cards()[changed]["detail"], 10), self.cards()[changed])
        detail = self.cards()[changed]["detail"]
        self.assertNotIn("arquivo substituído", detail)
        self.shoot("06-version-replaced")
        # #351, deterministic: the finding kept elsewhere (as from another review tab), with this page open. The page
        # takes it off without being reloaded: only the onChanged listener can do that.
        self.m.execute("window.nvNotReloaded = true;")
        self.guard("await G.resolve(args[0], 'keep');", changed)
        self.assertTrue(harness.wait_until(lambda: changed not in self.cards(), 10), "the open page kept a resolved finding")
        self.assertTrue(self.m.execute("return window.nvNotReloaded === true;"), "the page was reloaded")
        self.assertEqual(in_record()["digest"], another.sha256)
        self.assertTrue(harness.wait_until(lambda: in_record().get("version") == another.version, timeout=20), in_record())
        self.guard("await (await AddonManager.getAddonByID(args[0])).uninstall();", pinned.id)
        self.assertTrue(harness.wait_until(lambda: not in_record(), timeout=20), in_record())

    def test_07_the_shells_own_start_up_update_of_the_fingerprinting_set_is_not_reported(self):
        """#654: with "let sites see my motion and contrast preferences" on, the Shell writes the engine's set again
        from the build's default at each start (NulavioFingerprinting's applyAccessibility). After a build whose
        default changed, that is Nulavio's own change, not one made outside the browser: the Guard's record keeps the
        set the Shell held as its own. A set changed while the browser was closed is still reported, also when the
        Shell then takes the three entries out of it, and so are a person's set the Shell writes over because only its
        memory of its set (a setting the Guard does not watch) was changed in the closed profile to name it, and this
        build's set with that memory copied into the closed profile, which the Shell finds there and does not write."""
        share, overrides, written = (
            "nulavio.fingerprinting.shareAccessibility",
            "privacy.fingerprintingProtection.overrides",
            "nulavio.fingerprinting.overridesWritten",
        )
        finding = f"pref-changed:{overrides}"
        record = self.profile / "nulavio-guard.json"
        in_record = lambda: json.loads(record.read_text())["snapshot"]["prefs"].get(overrides)  # noqa: E731
        owned = lambda: json.loads(record.read_text()).get("owned", {}).get(overrides)  # noqa: E731
        user_set = f"return Services.prefs.prefHasUserValue('{overrides}') ? Services.prefs.getStringPref('{overrides}') : null;"
        reported = lambda: {f["id"]: f for f in self.guard("return (await G.check()).findings;")}.get(finding)  # noqa: E731

        def clean_up():
            if self.session.client is None:
                return  # a start failed: no browser to clean up, and the error is the start's
            self.m.chrome("for (const pref of arguments) Services.prefs.clearUserPref(pref);", [share, overrides, written])
            if any(f["id"] == finding for f in self.guard("return G.findings();")):
                self.guard("await G.resolve(args[0], 'keep');", finding)

        self.addCleanup(clean_up)
        self.guard("await G.check();")  # the start-up check is done and the record exists, also when this test runs alone
        # The setting on, in the browser: the Shell writes the set from this build's default.
        self.m.chrome("Services.prefs.setBoolPref(arguments[0], true);", [share])
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(user_set) is not None, 5), "the Shell wrote no set")
        current = self.m.chrome(user_set)
        items = current.split(",")
        self.assertGreaterEqual(len(items), 3, current)
        self.assertTrue(harness.wait_until(lambda: owned() == current, timeout=20), owned())  # the Shell told its set
        # As an earlier build left it: the Shell's own set, made from a default with one entry fewer, in the profile
        # and in its memory, and the record keeping it as Nulavio's (what that build's Shell told the Guard). Written
        # in the browser, so the record follows it (a change made in the browser is not reported).
        earlier = ",".join(items[:-1])
        self.m.chrome(
            "Services.prefs.setStringPref(arguments[0], arguments[2]); Services.prefs.setStringPref(arguments[1], arguments[2]);",
            [written, overrides, earlier],
        )
        self.guard("G.ownPrefValue(args[0], args[1]);", overrides, earlier)
        self.assertTrue(harness.wait_until(lambda: (in_record(), owned()) == (earlier, earlier), timeout=20), record.read_text())

        # -- the next start, as with a build whose default changed: the Shell writes the set again, and says so --
        self.m = type(self).m = self.session.restart()
        self.assertEqual(self.m.chrome(user_set), current, "the Shell did not write the set again: nothing was tested")
        self.assertIsNone(reported())
        self.assertTrue(harness.wait_until(lambda: (in_record(), owned()) == (current, current), timeout=20), record.read_text())

        # -- a set written into the closed profile, as a program does: reported --
        def start_with(value: str, name: str = overrides) -> None:
            self.session.stop()
            with open(self.profile / "prefs.js", "a", encoding="utf-8") as prefs_js:
                prefs_js.write(f"user_pref({json.dumps(name)}, {json.dumps(value)});\n")
            self.m = type(self).m = self.session.restart()

        outside = ",".join(items[1:])
        start_with(outside)
        self.assertEqual(self.m.chrome(user_set), outside)
        self.assertEqual((reported() or {}).get("after"), outside, self.guard("return G.findings();"))
        self.guard("await G.resolve(args[0], 'keep');", finding)
        self.assertTrue(harness.wait_until(lambda: in_record() == outside, timeout=20), in_record())

        # -- and one the Shell then writes again (it takes out an accessibility entry put in it): still reported --
        start_with(earlier + ",+CSSPrefersContrast")
        self.assertEqual(self.m.chrome(user_set), earlier, "the Shell did not take the entry out: nothing was tested")
        found = reported()
        self.assertIsNotNone(found, self.guard("return G.findings();"))
        self.assertEqual((found["before"], found["after"]), (outside, earlier))
        self.guard("await G.resolve(args[0], 'keep');", finding)
        self.assertTrue(harness.wait_until(lambda: (in_record(), owned()) == (earlier, None), timeout=20), record.read_text())

        # -- the person's set, kept, and only the Shell's memory changed in the closed profile to name it: the Shell
        # writes the build's set over the person's, and that is still reported (OpenCodeReview on #825) --
        start_with(earlier, written)
        self.assertEqual(self.m.chrome(user_set), current, "the Shell did not write its set: nothing was tested")
        found = reported()
        self.assertIsNotNone(found, self.guard("return G.findings();"))
        self.assertEqual((found["before"], found["after"]), (earlier, current))
        self.guard("await G.resolve(args[0], 'keep');", finding)

        # -- this build's set and the Shell's memory of it copied into the closed profile, over the earlier set the
        # record kept as Nulavio's: the Shell finds its set there and writes nothing, and the change is still reported
        # (OpenCodeReview on #825, round 3) --
        self.m.chrome(
            "Services.prefs.setStringPref(arguments[0], arguments[2]); Services.prefs.setStringPref(arguments[1], arguments[2]);",
            [written, overrides, earlier],
        )
        self.guard("G.ownPrefValue(args[0], args[1], args[1]);", overrides, earlier)
        self.assertTrue(harness.wait_until(lambda: (in_record(), owned()) == (earlier, earlier), timeout=20), record.read_text())
        self.session.stop()
        with open(self.profile / "prefs.js", "a", encoding="utf-8") as prefs_js:
            for name in (overrides, written):
                prefs_js.write(f"user_pref({json.dumps(name)}, {json.dumps(current)});\n")
        self.m = type(self).m = self.session.restart()
        self.assertEqual(self.m.chrome(user_set), current)
        found = reported()
        self.assertIsNotNone(found, self.guard("return G.findings();"))
        self.assertEqual((found["before"], found["after"]), (earlier, current))

    def test_08_restore_previous_search_engines(self):
        """#896: replace only Gecko's search settings in a closed profile. Review the change and reopen the profile."""
        previous = {"default": "Previous regular", "private": "Previous private"}
        changed = {"default": "Current regular", "private": "Current private"}
        card_id = "search-changed:search"
        store = self.profile / "search.json.mozlz4"
        record = self.profile / "nulavio-guard.json"

        def search(script, *args):
            return self.guard(
                'const {SearchService: S} = ChromeUtils.importESModule("moz-src:///toolkit/components/search/SearchService.sys.mjs");'
                "await S.init();" + script,
                *args,
            )

        def configure(defaults, available, removed):
            search(
                """
                const [defaults, available, removed] = args;
                for (const name of [...Object.values(defaults), ...available]) {
                  if (!S.getEngineByName(name)) {
                    await S.addUserEngine({name, url: "https://127.0.0.1/?q={searchTerms}"});
                  }
                }
                await S.setDefault(S.getEngineByName(defaults.default), S.CHANGE_REASON.USER);
                await S.setDefaultPrivate(S.getEngineByName(defaults.private), S.CHANGE_REASON.USER_PRIVATE_SPLIT);
                for (const name of removed) {
                  const engine = S.getEngineByName(name);
                  if (engine) await S.removeEngine(engine, S.CHANGE_REASON.USER);
                }
                """,
                defaults,
                available,
                removed,
            )

        def restart():
            self.m = type(self).m = self.session.restart()
            self.guard("await G.check();")

        def persisted():
            state = json.loads(record.read_text())
            pending = next((f for f in state["pending"] if f["id"] == card_id), None)
            return state["snapshot"]["search"], pending

        def word(key, *subs):
            return self.m.execute("return browser.i18n.getMessage(arguments[0], arguments[1]);", [key, list(subs)])

        def detail(parts):
            lines = []
            for part in parts:
                difference = f"{previous[part]} → {changed[part]}"
                lines.append(difference if part == "default" else word("guardSearchPrivate", difference))
            return "\n".join(lines)

        def undo():
            selector = f'[data-finding-id="{card_id}"] [data-action="undo"]'
            self.m.send("WebDriver:ElementClick", {"id": self.m.find_element(selector)})

        def open_from_bar():
            button = 'gNotificationBox.getNotificationWithValue("nulavio-guard")'
            self.assertTrue(
                harness.wait_until(lambda: self.m.chrome(f"return {button} && !{button}._clickjackingDelayActive;"), 10)
            )
            tabs = set(self.m.window_handles())
            self.m.chrome(f'{button}.buttonContainer.querySelector(".notification-button").click();')
            self.assertTrue(harness.wait_until(lambda: set(self.m.window_handles()) - tabs, 10))
            self.m.switch_to((set(self.m.window_handles()) - tabs).pop())
            self.assertTrue(
                harness.wait_until(lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), 15)
            )

        def run_case(missing, message):
            # Both files are written by Gecko in this profile, including its default-engine verification hashes.
            configure(changed, [name for part, name in previous.items() if part not in missing], [previous[p] for p in missing])
            self.session.stop()
            changed_file = store.read_bytes()
            restart()
            configure(previous, [], [])
            self.assertTrue(harness.wait_until(lambda: persisted() == (previous, None), 15), persisted())
            self.session.stop()
            store.write_bytes(changed_file)
            restart()
            self.assertEqual(persisted()[1]["before"], previous)
            self.assertEqual(persisted()[1]["after"], changed)
            open_from_bar()
            cards = self.cards()
            self.assertEqual(cards[card_id]["detail"], detail(previous))
            self.assertEqual(cards[card_id]["actions"], ["undo", "keep"])
            expected = word(message)
            if not missing and len(cards) == 1:
                expected += " " + word("guardAllReviewed")
            undo()
            status = lambda: self.m.execute("return document.getElementById('status').textContent;")  # noqa: E731
            self.assertTrue(harness.wait_until(lambda: status() == expected, 15), status())
            restored = {part: changed[part] if part in missing else name for part, name in previous.items()}
            actual = "return {default: (await S.getDefault()).name, private: (await S.getDefaultPrivate()).name};"
            self.assertEqual(search(actual), restored)
            residual = detail(missing) if missing else None
            visible = lambda: self.cards().get(card_id, {}).get("detail")  # noqa: E731
            self.assertTrue(harness.wait_until(lambda: visible() == residual, 10), self.cards())
            case = "-".join(missing) or "full"
            (self.shots / f"search-restore-{case}.png").write_bytes(self.m.screenshot_png())
            print(f"missing={missing} defaults={restored} card={residual!r} status={status()!r}", file=sys.stderr)
            saved_defaults, pending = persisted()
            self.assertEqual(saved_defaults, restored)
            if missing:
                self.assertEqual((pending["before"], pending["after"]), (previous, restored))
            else:
                self.assertIsNone(pending)
            restart()
            self.assertEqual(search(actual), restored)
            self.assertEqual(persisted(), (saved_defaults, pending))
            self.open_review()
            self.assertEqual(visible(), residual)
            if missing:
                undo()
                self.assertTrue(harness.wait_until(lambda: status() == word("err_engine_gone"), 10), status())
                self.assertEqual(search(actual), restored)
                self.assertEqual(persisted(), (saved_defaults, pending))
                self.click(card_id, "keep")

        self.guard("await G.check();")
        for missing, message in [
            (["default"], "err_engine_gone_default"),
            (["private"], "err_engine_gone_private"),
            ([], "guardUndone"),
            (["default", "private"], "err_engine_gone"),
        ]:
            with self.subTest(missing=missing):
                run_case(missing, message)


def tearDownModule():
    shutil.rmtree(FETCHED, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
