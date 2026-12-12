"""Encrypted profiles with the real engine (S5, ADR 0006). Needs gocryptfs and FUSE.

Track A: a launcher profile is created encrypted, unlocked, used by the engine
(a unique address is visited), locked again; then nothing readable is left on
disk, and an engine started directly on the locked profile writes nothing.
Track B (Nulavio build): a profile of the browser's own group is encrypted; the
profile selector shows it locked, switching refuses, and a typed address that
routing would send there stops with an explanation instead of starting it.
Artificial passwords only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
from marionette import Marionette

from nulavio_launcher import profile
from nulavio_launcher.vault import sodium, storage
from nulavio_launcher.vault.core import Vault

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "artificial password 7"
READY = sodium.available() and storage.tools_available()


def contains(directory: Path, needle: bytes) -> bool:
    return any(needle in p.read_bytes() for p in directory.rglob("*") if p.is_file())


def force_cleanup(tmp: Path) -> None:
    for mountpoint in sorted(storage.mounted_paths()):
        if mountpoint.startswith(str(tmp)):
            subprocess.run(["fusermount3", "-u", "-z", mountpoint], check=False, capture_output=True)
    for dirpath, _dirs, _files in os.walk(tmp):
        os.chmod(dirpath, 0o700)
    shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(READY and harness.engine_available(), "needs gocryptfs, FUSE, libsodium and a Gecko engine")
class EncryptedLauncherProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-vault-itest-"))
        self.addCleanup(force_cleanup, self.tmp)
        self.env = {**os.environ, "NULAVIO_HOME": str(self.tmp / "home")}
        self.profile_dir = self.tmp / "home" / "data" / "profiles" / "work"
        self.box = storage.Container(self.profile_dir)

    def nulavio(self, *args, stdin: str = "") -> subprocess.CompletedProcess:
        # As bytes, not text=True, so a carriage return in the engine's path from the dry run comes back whole (#1006).
        return harness.run_captured([str(ROOT / "bin" / "nulavio"), *args], env=self.env, input=stdin, timeout=300)

    def test_profile_data_is_unreadable_when_locked(self):
        created = self.nulavio("vault", "create", "work", "--password-stdin", stdin=f"{PASSWORD}\n{PASSWORD}\n")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(self.nulavio("vault", "unlock", "work", "--password-stdin", stdin=PASSWORD + "\n").returncode, 0)
        command = harness.engine_command(self.nulavio("run", "--dry-run", "--profile", "work").stdout)
        prefs = dict(harness.TEST_PREFS)
        with open(self.profile_dir / "user.js", "a", encoding="utf-8") as handle:
            handle.write("".join(f"user_pref({k!r}, {harness.Session._js(v)});\n".replace("'", '"') for k, v in prefs.items()))
        token = f"vault-{uuid.uuid4().hex[:12]}"
        with harness.FixtureServer() as fx:
            engine = subprocess.Popen(
                [*command, "--marionette", "--headless", "--new-instance"],
                env={**self.env, "MOZ_HEADLESS": "1"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            port_file = self.profile_dir / "MarionetteActivePort"
            self.assertTrue(harness.wait_until(lambda: port_file.exists() and port_file.read_text().strip(), timeout=90))
            client = Marionette(int(port_file.read_text().strip())).connect()
            client.new_session()
            client.navigate(fx.url(f"/page/{token}"))
            self.assertEqual(client.execute("return document.title;"), token)
            client.quit()
            engine.wait(60)
        self.assertTrue(contains(self.profile_dir, token.encode()))  # history is in the profile while unlocked
        locked = self.nulavio("vault", "lock", "work")
        self.assertEqual(locked.returncode, 0, locked.stderr)
        self.assertEqual(list(self.profile_dir.iterdir()), [])
        self.assertFalse(contains(self.box.root, token.encode()), "the visited address is readable on disk")

        # An engine started directly on the locked profile cannot write plaintext there.
        direct = subprocess.Popen(
            [command[0], "--profile", str(self.profile_dir), "--headless", "--no-remote", "about:blank"],
            env={**self.env, "MOZ_HEADLESS": "1"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            direct.wait(20)
        except subprocess.TimeoutExpired:
            direct.kill()
            direct.wait()
        self.assertEqual(list(self.profile_dir.iterdir()), [])
        self.assertFalse(self.box.mounted())

    def test_a_link_where_a_protection_sets_files_aside_is_named_and_moving_it_away_opens_the_profile(self):
        """#1069: a plain profile with a link that leads nowhere at `P.plaintext-migrating` (left by a restore or a sync
        tool) is refused since #1032, and `nulavio run` and `nulavio vault status` said only that the encrypted storage
        could not be opened or checked. They say, in one line, which entry was not recognized as a protection's files and
        that it is moved away when no protection was interrupted; once it is moved, the profile runs."""
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": self.env["NULAVIO_HOME"]}):
            profile.create("work")  # plain, as `nulavio setup` makes it, without its plan and add-ons
        (self.profile_dir / "kept.txt").write_text("the profile's own file")
        staging = self.profile_dir.with_name("work.plaintext-migrating")
        staging.symlink_to(self.tmp / "gone")
        quoted = profile.shell_quoted(staging)  # as bash reads it back
        for args in (("run", "--dry-run", "--profile", "work"), ("vault", "status", "work")):
            with self.subTest(args[0]):
                done = self.nulavio(*args)
                self.assertEqual(done.returncode, 1, done.stdout)
                lines = done.stderr.splitlines()
                self.assertEqual(len(lines), 1, lines)
                # The words of #1131 (round 2, round 3): nothing was deleted, and the entry is moved away only when no
                # protection of this profile was interrupted; otherwise, or when the person does not know, nothing is.
                self.assertTrue(lines[0].startswith(f"nulavio: nothing was deleted: {quoted} is a link, "), lines)
                self.assertIn(f"If no protection of this profile was interrupted, move {quoted} away, keep it", lines[0])
                self.assertIn("If one was, or you do not know, move nothing", lines[0])
                self.assertTrue(staging.is_symlink())
                self.assertEqual((self.profile_dir / "kept.txt").read_text(), "the profile's own file")
        listed = self.nulavio("vault", "status")
        self.assertEqual(listed.returncode, 1, listed.stderr)
        self.assertIn(f"{quoted} is a link, ", listed.stdout)
        staging.unlink()
        done = self.nulavio("run", "--dry-run", "--profile", "work")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.profile_dir / "kept.txt").read_text(), "the profile's own file")


SHELL = "resource://builtin-addons/nulavio-shell/modules"
PRELUDE = (
    f'const R = ChromeUtils.importESModule("{SHELL}/NulavioRouting.sys.mjs").NulavioRouting;'
    f'const P = ChromeUtils.importESModule("{SHELL}/NulavioProfiles.sys.mjs").NulavioProfiles;'
    'const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")'
    ".SelectableProfileService;"
)
TYPE_JS = """
const [text] = arguments;
gURLBar.focus();
gURLBar.select();
const tip = Cc["@mozilla.org/text-input-processor;1"].createInstance(Ci.nsITextInputProcessor);
if (!tip.beginInputTransactionForTests(window)) {
  throw new Error("could not start an input transaction");
}
for (const ch of text) {
  const event = ch === "\\n"
    ? new KeyboardEvent("", {key: "Enter", code: "Enter", keyCode: 13})
    : new KeyboardEvent("", {key: ch});
  tip.keydown(event);
  tip.keyup(event);
}
"""


@unittest.skipUnless(READY and harness.nulavio_engine(), "needs gocryptfs, FUSE, libsodium and the Nulavio build")
class LockedGroupProfileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.vault_id = cls.call("return P.create({templateId: 'banking', name: 'Cofre'});")["ok"]
        cls.path = Path(cls.call("return (await SPS.getProfile(args[0])).path;", cls.vault_id)["ok"])
        box = storage.Container(cls.path)
        box.root.mkdir(mode=0o700)
        vault = Vault.create(box.vault_path)
        vault.add_password(PASSWORD, {"ops": 1, "mem": 8 * 1024 * 1024})
        storage.encrypt_existing(cls.path, vault)  # saves the key file itself (#411)
        vault.lock()
        cls.box = box

    @classmethod
    def tearDownClass(cls):
        try:
            # The engines first, those on a volume too, then each volume, then the folder (harness, #1038).
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    @classmethod
    def call(cls, body: str, *args):
        script = (
            "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
            f"(async () => {{ {PRELUDE} {body} }})()"
            ".then(v => done({ok: v ?? null}), e => done({error: e?.code ?? String(e)}));"
        )
        cls.m.set_context("chrome")
        try:
            result = cls.m.execute_async(script, list(args))
        finally:
            cls.m.set_context("content")
        return result

    def unlock_tabs(self) -> list[str]:
        return [
            u
            for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")
            if "/vault/unlock.html" in u and f"p={self.vault_id}" in u
        ]

    def test_engine_profile_menus_ask_to_unlock_instead_of_starting_it(self):
        """The engine's own Profiles lists (app menu, menu bar) and "Move tab to profile" start a profile through
        SelectableProfileService.launchInstance. For a locked protected profile they open the unlock page here and
        start no engine on its folder, also when that folder is writable (as a profile mounted by an earlier version
        leaves it after a crash)."""
        url = self.server.url("/page/moved-to-the-vault")
        os.chmod(self.path, 0o700)
        try:
            self.m.chrome("gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [self.vault_id])
            self.assertTrue(harness.wait_until(lambda: len(self.unlock_tabs()) == 1, timeout=20), self.unlock_tabs())
            self.m.chrome(
                "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
                " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);",
                [self.vault_id, url],
            )
            self.assertTrue(harness.wait_until(lambda: len(self.unlock_tabs()) == 2, timeout=20), self.unlock_tabs())
            # The page's address names the profile and the id of the held link; the link is read from the routing module.
            held = [u.split("h=", 1)[1] for u in self.unlock_tabs() if "h=" in u]
            links = [self.call("return R.held(args[0], 'vault/unlock.html').u;", h).get("ok") or "" for h in held]
            self.assertTrue(any("moved-to-the-vault" in link for link in links), (self.unlock_tabs(), links))
            time.sleep(2)  # an engine started anyway would have its process and first files by now
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
            self.assertEqual(self.server.requests_to("/page/moved-to-the-vault"), [])
        finally:
            for pid in self.session.processes_for(self.path):
                os.kill(pid, 9)
            harness.wait_until(lambda: not self.session.processes_for(self.path), timeout=10)
            for item in list(self.path.iterdir()):
                shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
            os.chmod(self.path, 0o500)
            self.m.chrome(
                "for (const tab of [...gBrowser.tabs]) {"
                " if (tab.linkedBrowser.currentURI.spec.includes('/vault/unlock.html')) { gBrowser.removeTab(tab); } }"
            )

    def test_direct_start_observes_the_migration_lock(self):
        """A direct --profile launch goes through patch 0017 even without the chooser or launcher (#1037)."""
        folder = self.session.tmp / "direct"
        folder.mkdir(mode=0o700)
        staging = folder.with_name("direct.plaintext-migrating")
        marker = folder / "kept.txt"
        marker.write_text("keep")
        image = self.session.tmp / "direct.png"

        def launch():
            # --screenshot makes a successful direct start exit by itself.
            return self.session._run("--no-remote", "--profile", str(folder), "--screenshot", str(image), "about:blank")

        def refused(reason):
            done = launch()
            self.assertNotEqual(done.returncode, 0, done.stderr)
            self.assertIn(reason, done.stderr)
            self.assertFalse(image.exists())

        # A development package can still have the older engine. The from-tree build must carry patch 0017.
        if harness.built_from_this_tree():
            active = "Nulavio: profile protection or recovery is in progress"
            fd = storage._migration_lock(folder, wait=False)
            self.assertIsNotNone(fd)
            try:
                refused(active)
                self.assertEqual(list(folder.iterdir()), [marker])
                folder.rename(staging)
                refused(active)
                self.assertFalse(folder.exists())
            finally:
                storage._release(folder, fd)
            refused("Nulavio: profile has an unsettled or unreadable protection state")
            self.assertFalse(folder.exists())
            self.assertEqual(list(staging.iterdir()), [staging / marker.name])
            self.assertEqual((staging / marker.name).read_text(), "keep")
            staging.rename(folder)

        done = launch()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertGreater(image.stat().st_size, 0)
        self.assertEqual(marker.read_text(), "keep")

    def test_engine_profile_menus_still_start_a_profile_without_a_password(self):
        """The lock check in front of launchInstance lets every other profile start as the engine meant."""
        plain = self.call("return P.create({templateId: 'banking', name: 'Livre'});")["ok"]
        path = Path(self.call("return (await SPS.getProfile(args[0])).path;", plain)["ok"])
        try:
            self.m.chrome("gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [plain])
            self.assertTrue(harness.wait_until(lambda: self.session.processes_for(path), timeout=30))
            self.assertEqual(
                [u for u in self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);") if "/vault/unlock.html" in u],
                [],
            )
        finally:
            for pid in self.session.processes_for(path):
                os.kill(pid, 15)
            harness.wait_until(lambda: not self.session.processes_for(path), timeout=30)
            self.call("await P.remove(args[0]);", plain)

    def test_selector_shows_locked_switching_refuses_and_delete_drops_the_keys(self):
        profiles = self.call("return (await P.list()).profiles;")["ok"]
        cofre = next(p for p in profiles if p["id"] == self.vault_id)
        self.assertEqual((cofre["encrypted"], cofre["locked"]), (True, True))
        self.assertEqual(self.call("return P.switchTo(args[0]);", self.vault_id), {"error": "locked"})
        self.assertEqual(
            self.call("return R.openIn(args[0], args[1]);", self.vault_id, self.server.url("/page/x")), {"error": "locked"}
        )
        time.sleep(2)
        self.assertEqual(self.session.processes_for(self.path), [])
        self.assertEqual(list(self.path.iterdir()), [])
        # Deleting a locked protected profile drops its keys first, then the profile. It was not the last profile
        # without a password, which is what remove() answers since #289.
        self.assertEqual(self.call("return P.remove(args[0]);", self.vault_id), {"ok": {"lastUnprotected": False}})
        self.assertFalse(self.box.root.exists())
        self.assertFalse(any(p["id"] == self.vault_id for p in self.call("return (await P.list()).profiles;")["ok"]))

    def test_routing_default_destination_locked_asks_to_unlock_instead_of_starting_it(self):
        """UX6: a locked profile as the default destination for links from other apps asks to unlock it here."""
        self.assertEqual(self.call("await R.setFallback(args[0]); return R.fallback();", self.vault_id), {"ok": self.vault_id})
        try:
            # This instance receives links from other apps: the group's default profile. The link arrives as
            # a remote command line does (an instance cannot send one to itself), through the same handler.
            self.call(
                "const S = ChromeUtils.importESModule('resource:///modules/profiles/SelectableProfileService.sys.mjs')"
                ".SelectableProfileService; await S.setDefaultProfileForGroup(); return true;"
            )
            url = self.server.url("/page/default-to-the-vault")
            self.call(
                "const line = Cu.createCommandLine([args[0]], null, Ci.nsICommandLine.STATE_REMOTE_EXPLICIT);"
                "R.handleCommandLine(line); return line.length;",
                url,
            )
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            self.assertTrue(
                harness.wait_until(
                    lambda: any("/vault/unlock.html" in u and f"p={self.vault_id}" in u for u in tabs()), timeout=20
                ),
                tabs(),
            )
            time.sleep(1)
            self.assertEqual(self.server.requests_to("/page/default-to-the-vault"), [])
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
        finally:
            self.call("await R.setFallback(0);")

    def test_routing_to_a_locked_profile_asks_to_unlock_instead_of_starting_it(self):
        rule = self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});", self.vault_id
        )["ok"]
        try:
            self.m.navigate("about:blank")
            self.m.chrome("if (window.gDialogBox?.isOpen) { window.gDialogBox.dialog?.close(); }")
            self.m.chrome(TYPE_JS, [self.server.url("/page/to-the-vault")])
            time.sleep(0.3)
            self.m.chrome(TYPE_JS.replace("gURLBar.select();", ""), ["\n"])
            tabs = lambda: self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")  # noqa: E731
            self.assertTrue(
                harness.wait_until(
                    lambda: any("/vault/unlock.html" in u and f"p={self.vault_id}" in u for u in tabs()), timeout=20
                ),
                tabs(),
            )
            time.sleep(1)
            self.assertEqual(self.server.requests_to("/page/to-the-vault"), [])
            self.assertEqual(self.session.processes_for(self.path), [])
            self.assertEqual(list(self.path.iterdir()), [])
        finally:
            self.call("await R.removeRule(args[0]);", rule)


if __name__ == "__main__":
    unittest.main()
