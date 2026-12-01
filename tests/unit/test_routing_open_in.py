"""NulavioRouting.openIn, the person's explicit choice of a profile, under Node (tests/lib/routing_open_in_driver.mjs).

The link menu's "Open link in profile", a choice on the ask or blocked page and the held-back address opened after an
unlock all go through openIn. It sends the link with the routed flag, so no rule moves it again, and marked
`--nulavio-route-by explicit` (#791), as the engine's "Move tab to profile" is since #785: the receiving profile then
tracks no routed arrival, and its band never says "Aberto pela sua regra" for it, even in the profile the site's rule
names. A rule's own send and the default destination's are still tracked, for their notices (D-UX19, UX6). The real
engine runs this in tests/integration/test_routing.py (test_07b, test_04b, test_24).

openIn and a rule's launch read an interrupted protection beside the profile (`P.plaintext-migrating`, #1023) as the
engine's menus and the chooser do, through the real NulavioProfiles module (#1040); the driver plays the Vault
helper's `status` as tests/lib/profiles_launch_driver.mjs does for the menus (tests/unit/test_profiles_launch.py).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

from node_tool import requires_node  # noqa: E402

MODULE = ROOT / "browser" / "shell" / "modules" / "NulavioRouting.sys.mjs"
ROUTER = ROOT / "browser" / "shell" / "modules" / "NulavioRouter.sys.mjs"
PROFILES = ROOT / "browser" / "shell" / "modules" / "NulavioProfiles.sys.mjs"
REACH = ROOT / "browser" / "shell" / "lib" / "reach.js"
PAGE = ROOT / "browser" / "shell" / "routing" / "page.js"
ROUTED_FLAG = re.search(r'export const ROUTED_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
ROUTE_BY_FLAG = re.search(r'export const ROUTE_BY_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
EXPLICIT = [f"--{ROUTED_FLAG}", f"--{ROUTE_BY_FLAG}", "explicit"]
LINK = ["-new-tab", "https://bank.example/page"]
STARTED_EXPLICIT = ["--profile", "/profiles/other", *EXPLICIT, *LINK]
STARTED_BY_RULE = ["--profile", "/profiles/other", f"--{ROUTED_FLAG}", *LINK]


def drive() -> dict:
    done = subprocess.run(
        ["node", str(ROOT / "tests" / "lib" / "routing_open_in_driver.mjs"), str(MODULE), str(ROUTER), str(PROFILES)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@requires_node
class OpenInTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = drive()

    def test_a_running_profile_gets_the_link_marked_explicit(self):
        case = self.cases["running"]
        self.assertEqual(case["answer"], {"action": "delivered"}, case)
        self.assertEqual(case["sent"], [{"path": "/profiles/other", "args": [*EXPLICIT, *LINK], "activate": True}], case)
        self.assertEqual(case["started"], [], case)

    def test_a_profile_that_is_not_running_starts_with_the_same_marker(self):
        case = self.cases["cold"]
        self.assertEqual(case["answer"], {"action": "started"}, case)
        self.assertEqual(case["sent"], [], case)
        self.assertEqual(case["started"], [["--profile", "/profiles/other", *EXPLICIT, *LINK]], case)

    def test_an_unlocked_protected_profile_gets_it_marked_too(self):
        """The held-back address the unlock page opens once the profile is unlocked (NulavioVault)."""
        case = self.cases["unlocked"]
        self.assertEqual([s["args"] for s in case["sent"]], [[*EXPLICIT, *LINK]], case)

    def test_nothing_is_sent_where_openIn_refuses_or_stays(self):
        self.assertEqual(self.cases["current"]["answer"], {"action": "current"})
        for name, code in (("locked", "locked"), ("agent", "agent-route"), ("not_web", "invalid-url")):
            with self.subTest(name):
                self.assertEqual(self.cases[name]["error"], code, self.cases[name])
        for name in ("current", "locked", "agent", "not_web"):
            with self.subTest(name):
                self.assertEqual((self.cases[name]["sent"], self.cases[name]["started"]), ([], []), self.cases[name])

    def test_with_nothing_staged_the_vault_helper_is_never_asked(self):
        for name in ("running", "cold", "unlocked", "current", "locked", "agent", "not_web"):
            with self.subTest(name):
                self.assertEqual((self.cases[name]["helper"], self.cases[name]["logged"]), ([], []), self.cases[name])

    def test_the_receiving_profile_does_not_track_it_as_a_routed_arrival(self):
        """What openIn sent, handed to the other profile's command-line handler: the flags are taken, the link is left
        for the browser to open, and no arrival is tracked, so arrivedBy() credits it to no rule."""
        received = self.cases["received"]["open_in"]
        self.assertEqual(received["left"], LINK, received)
        self.assertFalse(received["tracked"], received)
        self.assertEqual(received["listened"], [], received)

    def test_a_rules_send_and_the_default_destinations_are_still_tracked(self):
        for name in ("rule", "default"):
            with self.subTest(name):
                received = self.cases["received"][name]
                self.assertEqual(received["left"], LINK, received)
                self.assertTrue(received["tracked"], received)
                self.assertEqual(received["listened"], ["TabOpen"], received)


@requires_node
class OpenInInterruptedProtectionTest(unittest.TestCase):
    """#1040: openIn read only the lock state and refused only "locked". With a protection's files staged at
    `P.plaintext-migrating`, a profile that reads as plain (stopped before `P.vault` was written) or as unlocked (a
    launcher killed during the copy, its volume still mounted at P) got an engine on P or on the half-copied volume."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()

    def assert_nothing_sent(self, case: dict) -> None:
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)
        self.assertIsNone(case["answer"], case)

    def test_the_helper_settles_it_first_and_an_undone_profile_takes_the_link(self):
        case = self.cases["staged_plain_undone"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual((case["answer"], case["started"], case["sent"]), ({"action": "started"}, [STARTED_EXPLICIT], []), case)
        case = self.cases["staged_unlocked_undone"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual(case["answer"], {"action": "delivered"}, case)
        self.assertEqual([s["args"] for s in case["sent"]], [[*EXPLICIT, *LINK]], case)

    def test_a_finished_protection_is_locked_and_refused_as_locked(self):
        """Finished by `status`: the profile is locked, and openIn's caller offers the unlock page, as for any locked one."""
        case = self.cases["staged_unlocked_finished"]
        self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], False, "locked"), case)
        self.assert_nothing_sent(case)

    def test_a_protection_the_helper_does_not_settle_is_refused(self):
        """Left as it was (another run holds the protection's lock), refused (another file system at P), or the helper
        failed (the Vault's tools missing): "migrating", which the pages word (err_migrating), and nothing sent."""
        expected = {
            "staged_plain_left": "migrating",
            "staged_unlocked_left": "migrating",
            "staged_plain_refused": "storage-failed",
            "staged_tools_missing": "helper-failed",
        }
        for name, code in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], True, "migrating"), case)
                self.assert_nothing_sent(case)
                self.assertEqual(case["logged"], [f"Nulavio profiles: interrupted protection {code}"], case)

    def test_anything_but_a_folder_at_the_staging_path_is_refused_without_the_helper(self):
        """#1032: the helper's undo would take a file or a link there for the profile's files."""
        for name in ("staged_file", "staged_link"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "migrating"), case)
                self.assert_nothing_sent(case)

    def test_a_locked_profile_with_a_file_or_link_staged_is_refused_before_its_lock_is_read(self):
        """No engine: settledForLaunch refuses it before #reachable reads the lock, so openIn answers "migrating", not
        "locked", and the pages offer no unlock page, whose `status` would take that entry for the profile's files."""
        for name in ("staged_file_locked", "staged_link_locked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "migrating"), case)
                self.assert_nothing_sent(case)

    def test_a_profile_that_is_open_already_is_reused_without_the_helper(self):
        """Its engine gets the link through the remote service, as today; `status` would undo under that engine."""
        case = self.cases["staged_open"]
        self.assertEqual((case["helper"], case["staged"], case["started"]), ([], True, []), case)
        self.assertEqual(case["answer"], {"action": "delivered"}, case)
        self.assertEqual([s["args"] for s in case["sent"]], [[*EXPLICIT, *LINK]], case)
        case = self.cases["staged_plain_stale_lock"]  # a lock left by a crash is no engine: settled as any profile
        self.assertEqual((case["helper"], case["staged"], case["started"]), (["status"], False, [STARTED_EXPLICIT]), case)

    def test_an_open_profile_whose_engine_does_not_answer_gets_no_engine_beside_it(self):
        """As the menus since #1043: settled again first; while its lock names a live process nothing starts; once the
        process is gone, it is settled as any profile."""
        case = self.cases["staged_open_silent"]
        self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "migrating"), case)
        self.assert_nothing_sent(case)
        case = self.cases["staged_open_exits"]
        self.assertEqual((case["helper"], case["staged"], case["started"]), (["status"], False, [STARTED_EXPLICIT]), case)
        case = self.cases["staged_open_exits_left"]
        self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], True, "migrating"), case)
        self.assert_nothing_sent(case)

    def test_a_live_lock_beside_a_profile_that_reads_as_locked_is_refused_not_offered_the_unlock_page(self):
        """An engine runs only on a plain or unlocked profile, so that lock names another process; "locked" would make the
        link menu open the unlock page, whose `status` reaches the undo (#1043 review, round 3)."""
        for name in ("staged_open_locked", "staged_file_open_locked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "migrating"), case)
                self.assert_nothing_sent(case)

    def test_a_profile_deleted_while_it_is_settled_gets_nothing(self):
        """#1066 review, round 2: the helper's `status` can take a while, and the person can delete the profile in
        Settings meanwhile (or delete it and make another that gets its id). The profile resolved before it is no longer
        in the group as it was: "invalid-profile", as for one that was never there, and nothing is sent or started on
        its folder, and no unlock page is offered for it (finished: it would read as locked)."""
        for name in ("staged_deleted", "staged_id_reused", "staged_deleted_finished", "staged_open_exits_deleted"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], False, "invalid-profile"), case)
                self.assert_nothing_sent(case)


@requires_node
class RuleLaunchInterruptedProtectionTest(unittest.TestCase):
    """#1040: a rule's launch (here a navigation typed in the address bar, which the rule sends to the other profile)
    read only the lock state too. It settles first now, or holds the link on the blocked page ("could not be opened"),
    whose "Try again" goes through openIn."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["rule"]

    def assert_held(self, case: dict) -> None:
        self.assertTrue(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], ["routing/blocked.html"]), case)

    def test_without_anything_staged_a_rule_launches_or_offers_the_unlock_page_as_before(self):
        case = self.cases["plain"]
        self.assertEqual((case["started"], case["pages"], case["helper"]), ([STARTED_BY_RULE], [], []), case)
        case = self.cases["locked"]
        self.assertEqual((case["started"], case["sent"], case["helper"]), ([], [], []), case)
        self.assertEqual(case["pages"], ["vault/unlock.html"], case)

    def test_the_helper_settles_it_first(self):
        case = self.cases["staged_plain_undone"]
        self.assertEqual((case["helper"], case["staged"], case["pages"]), (["status"], False, []), case)
        self.assertEqual(case["started"], [STARTED_BY_RULE], case)
        case = self.cases["staged_unlocked_undone"]
        self.assertEqual((case["helper"], case["staged"], case["pages"]), (["status"], False, []), case)
        self.assertEqual([s["args"] for s in case["sent"]], [[f"--{ROUTED_FLAG}", *LINK]], case)
        for name in ("staged_unlocked_finished", "staged_open_exits_finished"):  # finished: locked, so the unlock page
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
                self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], ["vault/unlock.html"]), case)

    def test_a_protection_that_cannot_be_settled_holds_the_link_without_an_engine(self):
        for name in ("staged_plain_left", "staged_unlocked_left", "staged_tools_missing"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], True), case)
                self.assert_held(case)
        for name in (
            "staged_file",
            "staged_link",
            "staged_file_locked",
            "staged_link_locked",
            "staged_open_silent",
            "staged_open_locked",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), ([], True), case)
                self.assert_held(case)

    def test_a_profile_that_is_open_already_gets_the_link_without_the_helper(self):
        case = self.cases["staged_open"]
        self.assertEqual((case["helper"], case["staged"], case["started"], case["pages"]), ([], True, [], []), case)
        self.assertEqual([s["args"] for s in case["sent"]], [[f"--{ROUTED_FLAG}", *LINK]], case)

    def test_a_profile_deleted_while_it_is_settled_holds_the_link_as_missing(self):
        """#1066 review, round 2: held on the blocked page as for a destination that is gone ("missing"), with no engine
        on the deleted profile's folder and no unlock page for it."""
        for name in ("staged_deleted", "staged_id_reused", "staged_deleted_finished"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
                self.assert_held(case)
                self.assertEqual(case["why"], ["missing"], case)


# lib/reach.js against a fake `browser`: openIn answers each case's way; what was asked is recorded. The module is
# read as a data: address, which is always a module.
REACH_DRIVER = r"""
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const { openOrUnlock } = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const out = {};
for (const [name, answer, withVault] of [
  ["sent", null, true], ["migrating", "migrating", true], ["locked", "locked", true], ["locked_no_vault", "locked", false],
]) {
  const calls = [];
  globalThis.browser = {
    nulavioRouting: { async openIn(id, href) { calls.push(["openIn", id, href]); if (answer) throw new Error(answer); } },
    nulavioVault: withVault ? { async openUnlockPage(id, href) { calls.push(["openUnlockPage", id, href]); } } : undefined,
  };
  let error = null;
  try { await openOrUnlock(7, "https://bank.example/page"); } catch (e) { error = e.message; }
  out[name] = { calls, error };
}
console.log(JSON.stringify(out));
"""


@requires_node
class CommandLineDestinationsTest(unittest.TestCase):
    """#1066 review, F6: the links of one command line from another app were sent one after the other, so a slow
    `status` for one destination's interrupted protection held the links for every other destination; on main they
    were all sent at once. Each destination now has its own chain, and one destination's links stay in order."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["command_line"]

    def test_another_destinations_link_is_sent_while_one_status_is_held(self):
        case = self.cases["other_destination"]
        self.assertEqual(case["while_held"], ["helper status", "send /profiles/third"], case)
        self.assertEqual(case["calls"][-2:], ["send /profiles/other", "start /profiles/other"], case)
        self.assertEqual((case["helper"], case["pages"], case["logged"]), (["status"], [], []), case)

    def test_two_links_to_the_same_staged_profile_settle_it_once_in_order(self):
        case = self.cases["same_destination"]
        self.assertEqual(case["while_held"], ["helper status"], case)
        self.assertEqual(case["helper"], ["status"], case)
        links = [args[-1] for args in case["started"]]
        self.assertEqual(links, ["https://bank.example/page", "https://bank.example/other"], case)
        self.assertEqual((case["pages"], case["logged"]), ([], []), case)

    # #1066 review, round 6: with one chain per destination, the unlock and blocked pages that a destination's chain
    # opened here came out after the sites that stay ([a, b, unlock, unlock, c, d]); on main every tab opened here
    # follows the command line's order.
    MIXED_ORDER = ("https://a.example/1", "{page}", "https://b.example/2", "{page}", "https://c.example/3", "https://d.example/4")

    def assert_order(self, name, page, why):
        case = self.cases[name]
        expected = [entry.format(page=page) for entry in self.MIXED_ORDER]
        self.assertEqual(case["opened"], expected, case)
        self.assertEqual(case["why"][1::2][:2], [why, why], case)
        self.assertEqual((case["sent"], case["started"], case["logged"]), ([], [], []), case)

    def test_unlock_pages_open_in_command_line_order(self):
        self.assert_order("order_locked", "vault/unlock.html", None)

    def test_blocked_pages_open_in_command_line_order_in_an_agents_engine(self):
        self.assert_order("order_driven", "routing/blocked.html", "agent")

    def test_blocked_pages_open_in_command_line_order_for_deleted_destinations(self):
        self.assert_order("order_missing", "routing/blocked.html", "missing")

    def test_a_held_status_delays_later_tabs_here_but_not_another_destinations_send(self):
        case = self.cases["order_held"]
        self.assertEqual(case["while_held"], ["helper status", "send /profiles/third"], case)
        self.assertEqual(case["opened_while_held"], ["https://a.example/1"], case)
        self.assertEqual(case["opened"], ["https://a.example/1", "vault/unlock.html", "https://b.example/2"], case)
        sent = [s["path"] for s in case["sent"]]
        self.assertEqual((sent, case["started"], case["logged"]), (["/profiles/third"], [], []), case)


@requires_node
class HeldLinkPageSendTest(unittest.TestCase):
    """#1040 review (OpenCodeReview, round 1): the ask and blocked pages' "Unlock and open" opened the unlock page
    without routing's reading, so a profile routing refused (a file or a link at its staging path, #1032) reached the
    Vault helper's `status` and its undo there; and the default destination's "Try again" failed `locked` with no way
    on once a protection held there finished. Every send now goes through openIn, and only `locked` opens the unlock
    page."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", REACH_DRIVER, str(REACH)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.cases = json.loads(done.stdout)

    def test_a_link_routing_takes_opens_no_unlock_page(self):
        self.assertEqual(self.cases["sent"], {"calls": [["openIn", 7, "https://bank.example/page"]], "error": None})

    def test_a_refusal_is_the_pages_to_show_and_opens_no_unlock_page(self):
        self.assertEqual(self.cases["migrating"], {"calls": [["openIn", 7, "https://bank.example/page"]], "error": "migrating"})
        self.assertEqual(self.cases["locked_no_vault"]["error"], "locked")

    def test_only_a_profile_routing_reads_as_locked_gets_its_unlock_page_with_the_link(self):
        self.assertEqual(
            self.cases["locked"]["calls"],
            [["openIn", 7, "https://bank.example/page"], ["openUnlockPage", 7, "https://bank.example/page"]],
        )
        self.assertIsNone(self.cases["locked"]["error"])


class HeldLinkPageSourceTest(unittest.TestCase):
    """page.js itself runs only in the engine (tests/integration/test_routing.py): that every send of a held link goes
    through openOrUnlock, and none opens the unlock page on its own, is read from its source."""

    def test_the_pages_send_only_through_it(self):
        page = PAGE.read_text(encoding="utf-8")
        self.assertIn('import { openOrUnlock } from "../lib/reach.js";', page)
        self.assertNotIn("openUnlockPage", page)
        self.assertNotIn("routing.openIn(", page)
        self.assertIn("await openOrUnlock(rule.profileId, url.href);", page)  # "Open in …", "Try again", "Unlock and open"
        self.assertIn("await openOrUnlock(chosen.id, url.href);", page)  # the default destination's "Try again"


# #1067: the link menu's "Open link in profile" (background.js) through lib/reach.js's openFromLinkMenu, against a
# fake `browser`: openIn answers each case's way, and what was asked is recorded, the refusal shown included.
LINK_MENU_DRIVER = r"""
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const { openFromLinkMenu } = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const logged = [];
console.error = (...args) => logged.push(args.map(a => a?.message ?? String(a)).join(" "));
const out = {};
for (const [name, answer, { vault = true, unlock = null, tab = 3, shows = null } = {}] of [
  ["sent", null],
  ["locked", "locked"],
  ["migrating", "migrating"],
  ["agent_route", "agent-route"],
  ["invalid_profile", "invalid-profile"],
  ["launch_failed", "unexpected"],
  ["staging_refused", "staging-refused"],
  ["locked_no_vault", "locked", { vault: false }],
  ["unlock_page_failed", "locked", { unlock: "busy" }],
  ["not_a_code", "Type error for parameter url (Value must be a string) for nulavioRouting.openIn."],
  ["no_tab", "migrating", { tab: null }],
  ["showing_fails", "migrating", { shows: "invalid-tab" }],
]) {
  const calls = [];
  logged.length = 0;
  globalThis.browser = {
    nulavioRouting: {
      async openIn(id, href) { calls.push(["openIn", id, href]); if (answer) throw new Error(answer); },
      async showRefusal(tabId, code) {
        calls.push(["showRefusal", tabId, code]);
        if (shows) throw new Error(shows);
        return true;
      },
    },
    nulavioVault: vault
      ? { async openUnlockPage(id, href) { calls.push(["openUnlockPage", id, href]); if (unlock) throw new Error(unlock); } }
      : undefined,
  };
  let error = null;
  try { await openFromLinkMenu(7, "https://bank.example/page", tab); } catch (e) { error = e.message; }
  out[name] = { calls, error, logged: [...logged] };
}
console.log(JSON.stringify(out));
"""

OPEN = ["openIn", 7, "https://bank.example/page"]
UNLOCK = ["openUnlockPage", 7, "https://bank.example/page"]
BACKGROUND = ROOT / "browser" / "shell" / "background.js"
ROUTING_PARENT = ROOT / "browser" / "shell" / "experiments" / "routing" / "parent.js"
ROUTING_SCHEMA = ROOT / "browser" / "shell" / "experiments" / "routing" / "schema.json"
LOCALES = ROOT / "browser" / "shell" / "_locales"


@requires_node
class LinkMenuRefusalTest(unittest.TestCase):
    """#1067: "Open link in profile" handled only `locked` (the unlock page); every other refusal of openIn went to
    the console, and the person's click did nothing. It goes through openOrUnlock now, as the held-link pages do, and
    a refusal is shown in the window of the tab the menu was opened in, with the page's own message for the code
    (err_*, as lib/ui.js errorText words it)."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", LINK_MENU_DRIVER, str(REACH)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.cases = json.loads(done.stdout)

    def test_a_link_sent_or_an_unlock_page_shows_nothing(self):
        self.assertEqual(self.cases["sent"]["calls"], [OPEN])
        self.assertEqual(self.cases["locked"]["calls"], [OPEN, UNLOCK])
        for name in ("sent", "locked"):
            with self.subTest(name):
                self.assertEqual((self.cases[name]["error"], self.cases[name]["logged"]), (None, []))

    def test_each_refusal_is_shown_in_the_menus_tab_with_its_code(self):
        for name, code in (
            ("migrating", "migrating"),
            ("agent_route", "agent-route"),
            ("invalid_profile", "invalid-profile"),
            ("launch_failed", "unexpected"),
            ("staging_refused", "staging-refused"),  # #1069 (PR #1121): shown once its err_ message is there
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["calls"], [OPEN, ["showRefusal", 3, code]], case)
                self.assertIsNone(case["error"], case)
                self.assertEqual(case["logged"], [code], case)  # still logged, as before

    def test_a_locked_profile_without_its_unlock_page_says_so(self):
        case = self.cases["locked_no_vault"]
        self.assertEqual(case["calls"], [OPEN, ["showRefusal", 3, "locked"]], case)
        case = self.cases["unlock_page_failed"]
        self.assertEqual(case["calls"], [OPEN, UNLOCK, ["showRefusal", 3, "busy"]], case)

    def test_a_message_that_is_not_a_code_is_shown_as_unexpected(self):
        """A message that is not one of the Shell's codes (a schema's own error) would not pass showRefusal's schema:
        the notice would be lost again. It is sent as `unexpected`."""
        case = self.cases["not_a_code"]
        self.assertEqual(case["calls"], [OPEN, ["showRefusal", 3, "unexpected"]], case)

    def test_without_a_tab_or_a_window_it_is_logged_and_nothing_throws(self):
        case = self.cases["no_tab"]
        self.assertEqual((case["calls"], case["error"], case["logged"]), ([OPEN], None, ["migrating"]), case)
        case = self.cases["showing_fails"]
        self.assertEqual(case["calls"], [OPEN, ["showRefusal", 3, "migrating"]], case)
        self.assertEqual((case["error"], case["logged"]), (None, ["migrating", "invalid-tab"]), case)


@requires_node
class RefusalBarTest(unittest.TestCase):
    """#1067: NulavioRouting.showRefusal, the bar in that window (its notification box, as the Shell's other bars:
    NulavioAccountRules, NulavioWhatsNew), with the message for the code from the extension's own locale."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["refusal"]

    def test_the_bar_says_the_pages_message_for_the_code(self):
        for name, key in (
            ("migrating", "err_migrating"),
            ("agent_route", "err_agent_route"),
            ("invalid_profile", "err_invalid_profile"),
            ("locked", "err_locked"),
            ("staging_refused", "err_staging_refused"),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["answers"], [True], case)
                self.assertEqual(case["asked"], [key], case)
                [bar] = case["bars"]
                self.assertEqual(bar["value"], "nulavio-open-in-refused", case)
                self.assertTrue(bar["label"], case)
                self.assertEqual(bar["priority"], 6, "shown as a warning")
                self.assertEqual((bar["buttons"], bar["closed"]), ([], False), "a notice: only its close button")

    def test_an_unknown_code_or_text_says_something_went_wrong(self):
        self.assertEqual(self.cases["unknown"]["asked"], ["err_no_such_code", "err_unexpected"])
        self.assertEqual(self.cases["unknown"]["bars"][0]["label"], "Something went wrong.")
        # Not a code: never made into a message key.
        self.assertEqual(self.cases["not_a_code"]["asked"], ["err_unexpected"])
        self.assertEqual(self.cases["not_a_code"]["bars"][0]["label"], "Something went wrong.")

    def test_a_second_refusal_replaces_the_first(self):
        bars = self.cases["again"]["bars"]
        shown = [(b["label"], b["closed"]) for b in bars]
        self.assertEqual(shown, [("That profile was not opened: protection", True), ("An agent uses this window", False)])

    def test_overlapping_refusals_leave_one_bar(self):
        # The engine's appendNotification waits before it inserts a window's first bar: a second refusal meanwhile
        # still replaces the first, so no older bar is left behind the newer one (OCR review of #1133, round 1).
        case = self.cases["overlapping"]
        self.assertEqual(case["answers"], [True, True], case)
        open_bars = [b["label"] for b in case["bars"] if not b["closed"]]
        self.assertEqual(open_bars, ["An agent uses this window"], case)

    def test_no_window_shows_nothing(self):
        for name in ("no_window", "closed_window"):
            with self.subTest(name):
                self.assertEqual((self.cases[name]["answers"], self.cases[name]["bars"]), ([False], []))

    def test_a_tab_being_moved_gets_the_bar_in_its_new_window(self):
        """A tab being moved to a new window has no wrapper until that window has adopted it (the engine's
        gBrowserInit.isAdoptingTab): the bridge read `.window` of nothing then, and the refusal was only logged. The
        lookup is asked again until the move settles (OCR review of #1133, round 2)."""
        here, moving = self.cases["tab_here"], self.cases["tab_moving"]
        self.assertEqual((here["shown"], here["lookups"], here["slept"]), (True, 1, 0), here)
        self.assertEqual((moving["shown"], moving["lookups"]), (True, 3), moving)
        self.assertEqual(moving["bars"], [{"label": "That profile was not opened: protection", "closed": False}])

    def test_a_tab_closed_or_never_settled_shows_nothing(self):
        closed = self.cases["tab_closed"]
        self.assertEqual((closed["shown"], closed["lookups"], closed["slept"], closed["bars"]), (False, 1, 0, []))
        # Bounded: a tab that never settles is given up after a few seconds, as a closed one.
        never = self.cases["tab_never_settles"]
        self.assertEqual((never["shown"], never["bars"]), (False, []), never)
        self.assertGreater(never["lookups"], 1)
        self.assertLessEqual(never["slept"], 5000)


class LinkMenuRefusalSourceTest(unittest.TestCase):
    """background.js and the bridge run only in the engine (tests/integration/test_routing.py, test_14c): what they
    hand over is read from their source."""

    def test_the_menu_sends_through_reach_with_the_tab(self):
        background = BACKGROUND.read_text(encoding="utf-8")
        self.assertIn('import { openFromLinkMenu } from "./lib/reach.js";', background)
        self.assertIn("openFromLinkMenu(profileId, info.linkUrl, tab?.id)", background)
        self.assertNotIn("openUnlockPage", background)

    def test_the_bridge_takes_the_tabs_window_and_the_extensions_messages(self):
        bridge = ROUTING_PARENT.read_text(encoding="utf-8")
        # null for a closed tab, undefined for one being moved: NulavioRouting.tabWindow tells them apart.
        self.assertIn("routing.tabWindow(() => context.extension.tabManager.get(tabId, null))", bridge)
        self.assertIn("context.extension.localizeMessage(key)", bridge)
        self.assertNotIn("getMostRecentWindow", bridge, "never another window than the menu's")
        schema = json.loads(ROUTING_SCHEMA.read_text(encoding="utf-8"))
        [show] = [f for f in schema[0]["functions"] if f["name"] == "showRefusal"]
        self.assertEqual([p["name"] for p in show["parameters"]], ["tabId", "code"])
        self.assertEqual(show["parameters"][0]["type"], "integer")
        self.assertEqual(show["parameters"][1]["pattern"], "^[a-z][a-z-]{0,63}$")

    def test_the_codes_shown_have_their_message_in_both_locales(self):
        for locale in ("en", "pt_BR"):
            messages = json.loads((LOCALES / locale / "messages.json").read_text(encoding="utf-8"))
            for key in ("err_migrating", "err_agent_route", "err_invalid_profile", "err_locked", "err_unexpected"):
                with self.subTest(locale=locale, key=key):
                    self.assertTrue(messages[key]["message"])


if __name__ == "__main__":
    unittest.main()
