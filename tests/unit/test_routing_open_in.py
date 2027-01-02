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

Profile ids can be reused: a profile deleted, and a new one that got its id (#1105, #1075). A rule carries its
destination's path, openIn and the Vault's calls take the path their caller checked, and the unlock page's held link
holds the path of the profile it was opened for; the real NulavioVault module runs in the driver for that.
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
VAULT = ROOT / "browser" / "shell" / "modules" / "NulavioVault.sys.mjs"
REACH = ROOT / "browser" / "shell" / "lib" / "reach.js"
PAGE = ROOT / "browser" / "shell" / "routing" / "page.js"
BACKGROUND = ROOT / "browser" / "shell" / "background.js"
UNLOCK_PAGE = ROOT / "browser" / "shell" / "vault" / "unlock.js"
SETTINGS_PANES = ROOT / "browser" / "shell" / "settings" / "native" / "panes.mjs"
ROUTED_FLAG = re.search(r'export const ROUTED_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
ROUTE_BY_FLAG = re.search(r'export const ROUTE_BY_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
EXPLICIT = [f"--{ROUTED_FLAG}", f"--{ROUTE_BY_FLAG}", "explicit"]
LINK = ["-new-tab", "https://bank.example/page"]
STARTED_EXPLICIT = ["--profile", "/profiles/other", *EXPLICIT, *LINK]
# The menus' window alone, started by the Shell as Firefox 161.0.1's launchInstance starts it (#1334).
STARTED_WINDOW = ["--profile", "/profiles/other", "--profiles-activate"]
STARTED_BY_RULE = ["--profile", "/profiles/other", f"--{ROUTED_FLAG}", *LINK]
HEIR = "/profiles/new"  # the new profile that got profile 2's id after it was deleted (#1105)


def drive() -> dict:
    from nulavio_launcher.vault import storage

    # storage.MOUNTED_INSIDE as the helper writes it beside "storage-failed" (#1532), so that the Shell's copy cannot
    # drift from it.
    driver = ROOT / "tests" / "lib" / "routing_open_in_driver.mjs"
    done = subprocess.run(
        ["node", str(driver), str(MODULE), str(ROUTER), str(PROFILES), str(VAULT), storage.MOUNTED_INSIDE],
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

    def test_a_profile_that_locks_as_the_link_is_sent_gets_no_engine_started(self):
        """#1106: read as unlocked, its engine exits as the link is sent and its Vault locks the profile. Its lock state
        is read again before an engine is started: openIn answers "locked" (its callers open the unlock page), and no
        engine is started on the locked folder."""
        case = self.cases["locks_on_send"]
        self.assertEqual(case["error"], "locked", case)
        self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)

    def test_an_unlocked_profile_is_held_and_one_the_watcher_unmounts_before_its_start_gets_no_engine(self):
        """#1108: read as unlocked, with nothing answering, an engine was started on the profile with nothing of the
        Vault's in between: an auto-lock watcher that unmounted the volume meanwhile left it the bare, read-only folder.
        The Vault's tools hold it now before the start (`hold-for-engine`), and a volume gone by then is "locked": no
        engine, and its callers open the unlock page."""
        case = self.cases["unlocked_cold"]
        self.assertEqual((case["answer"], case["tool"]), ({"action": "started"}, ["hold-for-engine"]), case)
        self.assertEqual(case["started"], [["--profile", "/profiles/other", *EXPLICIT, *LINK]], case)
        case = self.cases["unmounted_before_start"]
        self.assertEqual((case["error"], case["tool"]), ("locked", ["hold-for-engine"]), case)
        self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)

    def test_a_hold_the_helper_refuses_as_busy_is_hold_busy_and_starts_nothing(self):
        """#1464: the helper's "busy" for the hold means that another change holds the profile's state lock, which
        err_busy's words (files still in use) do not say: the real holdForStart answers "hold-busy" for it, the code
        the menus, the panel, Settings and the chooser show in words of its own. Any other refusal is passed on as the
        helper said it. Either way, no engine is started."""
        for name, code in (
            ("hold_busy", "hold-busy"),
            ("hold_storage_failed", "storage-failed"),
            ("hold_other_what", "storage-failed"),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["tool"]), (code, ["hold-for-engine"]), case)
                self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)

    def test_a_hold_refused_for_a_mount_inside_the_staged_folder_is_staging_mounted_inside_and_starts_nothing(self):
        """#1532: the hold meets a file system mounted at a folder inside the staged folder when it settles the profile,
        and the helper says the entry and what it is beside "storage-failed" now. The real holdForStart, through the
        real NulavioVault helper, says it as "staging-mounted-inside", whose words name that folder and say to move
        nothing, as for the same refusal met by `status` (#1493); the link menu's bar and the pages show them. Nothing
        is started, and no unlock page is offered."""
        case = self.cases["hold_mounted_inside"]
        self.assertEqual((case["error"], case["tool"]), ("staging-mounted-inside", ["hold-for-engine"]), case)
        self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)

    def test_a_profile_deleted_as_its_lock_is_read_again_gets_no_engine_started(self):
        """#1106 review: nothing answered, and the profile is deleted in Settings (or its id given to a new profile)
        while its lock state is read again before the start. That read still says "plain", so the profile is looked up
        again too, as #reachable does: "invalid-profile", and no engine is started on the deleted profile's path."""
        for name in ("deleted_before_start", "id_reused_before_start"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["error"], "invalid-profile", case)
                self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)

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


HELD_LINE = [{"left": [], "preventDefault": True}]  # a command line whose links the receiving side took (#1377)


@requires_node
class StartingWindowTest(unittest.TestCase):
    """#1377: a routed link that the remote service delivers to an engine whose window has not finished starting (a
    profile's engine that another launch started, #1093). The engine opened it at once as a new selected tab, and the
    window's delayed start-up then loaded the home page into that tab: the window was left with ['about:blank',
    'about:home'] and the link was lost (test_profiles.py test_07b, rehearsal of #1371). Now the receiving side takes
    the link off the command line and opens it there once the window's start-up and its first load are done; a command
    line with other than web addresses in it (moved tabs) goes to the browser's own handler then. The driver plays
    browser-init.js and the browser's command-line handler; the real engine runs this in
    tests/integration/test_routing.py (test_06d)."""

    A, B, C, D = (f"https://{name}.example/page" for name in "abcd")
    OPENED = "module where=3 flags=2 system=true info=null"  # OPEN_NEWTAB, OPEN_EXTERNAL, the system principal
    WORKING_DIR = "/home/person/Downloads"  # the delivered command lines' working directory (the driver's)

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["starting"]

    def test_a_link_before_the_delayed_start_up_opens_after_the_home_page(self):
        for name in ("rule", "explicit", "default"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["received"], HELD_LINE, case)
                self.assertEqual(case["tabs"], ["about:home", self.A], case)
                self.assertEqual(case["log"], ["first about:home", f"tab {self.A}"], case)
                # As the engine opens a link from the remote service: a new tab, external, the system principal.
                self.assertEqual(case["how"], [self.OPENED], case)
                self.assertEqual((case["engineLines"], case["newWindows"], case["logged"]), ([], [], []), case)

    def test_the_bands_arrival_tracking_is_on_when_the_held_tab_opens(self):
        # D-UX19 and UX6 for a rule's and the default destination's links; none for the person's own choice (#791).
        self.assertEqual(self.cases["rule"]["noted"], [True], self.cases["rule"])
        self.assertEqual(self.cases["default"]["noted"], [True], self.cases["default"])
        self.assertEqual(self.cases["explicit"]["noted"], [False], self.cases["explicit"])

    def test_held_links_open_in_the_order_they_came(self):
        """Two command lines before the delayed start-up (the first with two links), and one after it while the first
        load still waits for session restore's answer: all after that load, in order."""
        case = self.cases["in_order"]
        self.assertEqual(case["received"], HELD_LINE * 3, case)
        self.assertEqual(case["log"], ["first about:home", *(f"tab {url}" for url in (self.A, self.B, self.C, self.D))], case)
        self.assertEqual(case["tabs"], ["about:home", self.A, self.B, self.C, self.D], case)

    def test_a_link_after_the_delayed_start_up_waits_for_a_first_load_still_to_come(self):
        case = self.cases["after_start_up"]
        self.assertEqual(case["received"], HELD_LINE, case)
        self.assertEqual(case["tabs"], ["about:home", self.A], case)

    def test_a_window_still_opening_gets_the_link_after_its_first_load(self):
        """Not tracked yet: the engine would wait for its delayed start-up only, not for a first load that waits for
        session restore's answer."""
        case = self.cases["pending"]
        self.assertEqual(case["received"], HELD_LINE, case)
        self.assertEqual(case["tabs"], ["about:home", self.A], case)

    def test_a_window_closed_before_its_start_up_leaves_the_links_to_the_engine(self):
        """Its delayed start-up never comes: the links go to the browser's own handler, in order, and never to Nulavio's
        again (they are not routed a second time)."""
        case = self.cases["closed"]
        self.assertEqual(case["received"], HELD_LINE, case)
        self.assertEqual(case["engineLines"], [["-new-tab", self.A, "-new-tab", self.B]], case)
        self.assertEqual(case["engineDirs"], [self.WORKING_DIR], case)
        self.assertEqual(case["newWindows"], [self.A, self.B], case)
        self.assertEqual(case["log"], [], case)

    def test_held_links_that_cannot_be_opened_in_their_window_are_not_dropped(self):
        """The wait for the window fails (here its listener throws): the links go to the browser's own handler."""
        case = self.cases["broken"]
        self.assertEqual(case["received"], HELD_LINE, case)
        self.assertEqual(case["engineLines"], [["-new-tab", self.A, "-new-tab", self.B]], case)
        self.assertEqual(case["logged"], ["Nulavio routing: a link held for a starting window Error: the window went away"], case)

    def test_moved_tabs_that_are_not_all_web_pages_open_after_the_home_page_through_the_engine(self):
        """The engine's "Move tab to profile" sends each moved tab's address as it is (an about: or file: page among
        them). Such a command line is held as well, and then handed whole to the browser's own handler, in its order and
        with its working directory: the engine resolves and checks those values (its shouldLoadURI), never this module
        with the system principal (#1377 review). Before, it was left to the engine at once, and the home page replaced
        the last of its tabs."""
        newtab = "about:newtab"
        for name, values in (("moved_mixed", [self.A, newtab, self.B]), ("moved_not_web", [newtab])):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["received"], HELD_LINE, case)
                self.assertEqual(case["engineLines"], [[arg for value in values for arg in ("-new-tab", value)]], case)
                self.assertEqual(case["engineDirs"], [self.WORKING_DIR], case)
                self.assertEqual(case["log"], ["first about:home", *(f"tab {value}" for value in values)], case)
                self.assertEqual(case["tabs"], ["about:home", *values], case)
                self.assertEqual(case["how"], ["handler"] * len(values), case)
                self.assertEqual(case["noted"], [False] * len(values), case)  # the person's own choice (#791)
                self.assertEqual((case["newWindows"], case["logged"]), ([], []), case)

    def test_moved_tabs_with_other_than_web_pages_keep_their_place_among_held_links(self):
        case = self.cases["mixed_in_order"]
        self.assertEqual(case["received"], HELD_LINE * 3, case)
        opened = [self.A, "about:newtab", self.B, self.C]
        self.assertEqual(case["log"], ["first about:home", *(f"tab {url}" for url in opened)], case)
        self.assertEqual(case["how"], [self.OPENED, "handler", "handler", self.OPENED], case)
        self.assertEqual(case["engineLines"], [["-new-tab", "about:newtab", "-new-tab", self.B]], case)

    def test_moved_tabs_for_a_window_closed_before_its_start_up_go_the_engines_way(self):
        case = self.cases["moved_mixed_closed"]
        self.assertEqual(case["received"], HELD_LINE, case)
        self.assertEqual(case["engineLines"], [["-new-tab", self.A, "-new-tab", "about:newtab"]], case)
        self.assertEqual(case["engineDirs"], [self.WORKING_DIR], case)
        self.assertEqual(case["newWindows"], [self.A, "about:newtab"], case)

    def test_other_command_lines_are_left_to_the_engine(self):
        """A window that has started, no window at all, the command line that starts this instance (its links are the
        first window's own), and one with anything but -new-tab pairs: left as they came."""
        for name, left in (
            ("started", ["-new-tab", self.A]),
            ("no_window", ["-new-tab", self.A]),
            ("initial", ["-new-tab", self.A]),
            ("not_only_new_tabs", ["-new-tab", self.A, "-new-window", self.B]),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["received"], [{"left": left, "preventDefault": False}], case)
                self.assertEqual(case["engineLines"], [], case)
        self.assertEqual(self.cases["started"]["tabs"], ["about:home", self.A], self.cases["started"])
        self.assertEqual(self.cases["no_window"]["newWindows"], [self.A], self.cases["no_window"])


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
        """#1032: the helper's undo would take a file or a link there for the profile's files. #1186: refused as
        "staging-refused" (err_staging_refused: move it away and keep it), as the panel and the chooser say it, not
        "migrating" (try again in a moment), which no wait helps."""
        for name in ("staged_file", "staged_link"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "staging-refused"), case)
                self.assert_nothing_sent(case)

    def test_a_locked_profile_with_a_file_or_link_staged_is_refused_before_its_lock_is_read(self):
        """No engine: settledForLaunch refuses it before #reachable reads the lock, so openIn answers its refusal
        ("staging-refused" since #1186), not "locked", and the pages offer no unlock page, whose `status` would take
        that entry for the profile's files."""
        for name in ("staged_file_locked", "staged_link_locked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), ([], True, "staging-refused"), case)
                self.assert_nothing_sent(case)

    def test_a_folder_the_helper_refuses_at_the_staging_path_is_said_with_the_helper_s_code(self):
        """#1186: a folder there that the helper's `status` refuses for what it is was "migrating": routing dropped the
        helper's code. openIn fails with that code now, which the link menu's bar and the ask, blocked and unlock pages
        word with its err_* message; a locked profile is refused so too, never offered the unlock page. A profile
        deleted while `status` ran is still "invalid-profile"."""
        expected = {
            "staged_folder_refused": "staging-refused",
            "staged_folder_unproven": "staging-unproven",
            "staged_profile_folder_refused": "profile-folder-refused",
            "staged_mounted_inside": "staging-mounted-inside",  # a mount inside the staged folder (#1493)
            "staged_folder_refused_locked": "staging-refused",
            "staged_folder_refused_deleted": "invalid-profile",
        }
        for name, code in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], True, code), case)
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

    def test_a_profile_deleted_while_a_failed_settle_ran_is_gone_not_migrating(self):
        """#1062 (#1066 review, round 3): deleted, or its id given to a new profile, while the helper's `status` ran, and
        `status` failed: settledForLaunch() refused it (it answered null then, and "migrating" or the helper's staging
        code since #1186), and openIn failed with "migrating" (the protection could not be settled) for a profile that
        is gone. The profile is read again on that refusal too: "invalid-profile"."""
        for name in ("staged_deleted_refused", "staged_id_reused_refused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], True, "invalid-profile"), case)
                self.assert_nothing_sent(case)
        # A list that cannot be read confirms nothing: the refusal stays "migrating".
        case = self.cases["staged_refused_lookup_fails"]
        self.assertEqual((case["helper"], case["staged"], case["error"]), (["status"], True, "migrating"), case)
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

    def test_a_profile_that_locks_as_the_link_is_sent_offers_the_unlock_page(self):
        """#1106: the rule's launch reads the lock state again before it starts an engine, and the profile locked
        since: no engine on its locked folder, the unlock page as for a profile that read as locked."""
        case = self.cases["locks_on_send"]
        self.assertEqual((case["started"], case["sent"], case["helper"]), ([], [], []), case)
        self.assertEqual(case["pages"], ["vault/unlock.html"], case)

    def test_an_unlocked_profile_the_watcher_unmounts_before_its_start_offers_the_unlock_page(self):
        """#1108: the rule's launch holds an unlocked profile through the Vault's tools before it starts an engine; the
        watcher unmounted it before that start: no engine on the bare folder, the unlock page instead."""
        case = self.cases["unlocked_cold"]
        self.assertEqual((case["started"], case["pages"], case["tool"]), ([STARTED_BY_RULE], [], ["hold-for-engine"]), case)
        case = self.cases["unmounted_before_start"]
        self.assertEqual((case["started"], case["sent"], case["tool"]), ([], [], ["hold-for-engine"]), case)
        self.assertEqual(case["pages"], ["vault/unlock.html"], case)

    def test_a_hold_refused_for_a_mount_inside_the_staged_folder_holds_the_link_with_its_code(self):
        """#1532: the rule's hold refused for a file system mounted inside the staged folder is "staging-mounted-inside"
        (the real holdForStart and NulavioVault helper), which the blocked page says in that refusal's words, as for the
        same refusal met by `status` (#1389, #1493); any other refusal of the hold stays "could not be opened"."""
        case = self.cases["hold_mounted_inside"]
        self.assertEqual((case["helper"], case["tool"], case["why"]), ([], ["hold-for-engine"], ["launch"]), case)
        self.assert_held(case)
        self.assertEqual(case["codes"], ["staging-mounted-inside"], case)
        for name in ("hold_storage_failed", "hold_other_what"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["tool"], case["why"]), ([], ["hold-for-engine"], ["launch"]), case)
                self.assert_held(case)
                self.assertEqual(case["codes"], [None], case)

    def test_a_profile_deleted_as_its_lock_is_read_again_holds_the_link_as_missing(self):
        """#1106 review: deleted, or its id given to a new profile, while the lock state is read again before the
        start: held on the blocked page as for a destination that is gone, with no engine on its path."""
        for name in ("deleted_before_start", "id_reused_before_start"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["helper"], [], case)
                self.assert_held(case)
                self.assertEqual(case["why"], ["missing"], case)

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
                self.assertEqual(case["codes"], [None], "no refusal at the staging path: none is held (#1389)")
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
        # #1186: a folder the helper refuses there, locked or not: held too, never the unlock page. #1389: with the
        # helper's code, which the blocked page says.
        for name, code in (
            ("staged_folder_refused", "staging-refused"),
            ("staged_folder_refused_locked", "staging-refused"),
            ("staged_folder_unproven", "staging-unproven"),
            ("staged_profile_folder_refused", "profile-folder-refused"),
            ("staged_mounted_inside", "staging-mounted-inside"),  # #1493
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["why"]), (["status"], True, ["launch"]), case)
                self.assert_held(case)
                self.assertEqual(case["codes"], [code], case)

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

    def test_a_profile_deleted_while_a_failed_settle_ran_holds_the_link_as_missing(self):
        """#1062 (#1066 review, round 3): held as "launch" (could not be opened) when `status` failed for a profile
        deleted meanwhile; as "missing" now, as when `status` settled it."""
        for name in ("staged_deleted_refused", "staged_id_reused_refused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], True), case)
                self.assert_held(case)
                self.assertEqual(case["why"], ["missing"], case)


@requires_node
class ProfileIdentityTest(unittest.TestCase):
    """#1105: a rule's destination, and the unlock page's held link, were named by the profile's id only. A profile
    deleted and a new one that got its id received the rule's links, and the unlock page offered to open the held link
    there. Rules now carry the destination's path (as the default destination does, FALLBACK_PATH_PREF), and a rule whose
    id names a profile at another path is held as "missing"; rules stored before, without a path, work as before."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["identity"]

    def assert_missing(self, case: dict) -> None:
        self.assertTrue(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], ["routing/blocked.html"]), case)
        self.assertEqual((case["why"], case["helper"]), (["missing"], []), case)

    def test_a_rule_with_its_profiles_path_opens_there(self):
        case = self.cases["rule_bound"]
        self.assertEqual((case["started"], case["pages"]), ([STARTED_BY_RULE], []), case)

    def test_a_rule_whose_id_now_names_another_profile_holds_the_link_as_missing(self):
        """Started, sent to the running heir, or its unlock page: none of them, before anything is read of it."""
        for name in ("rule_reused", "rule_reused_running", "rule_reused_locked"):
            with self.subTest(name):
                self.assert_missing(self.cases[name])

    def test_a_command_line_from_another_app_holds_it_too(self):
        case = self.cases["command_line_reused"]
        self.assertEqual((case["opened"], case["why"]), (["routing/blocked.html"], ["missing"]), case)
        self.assertEqual((case["sent"], case["started"]), ([], []), case)

    def test_rules_stored_without_a_path_work_as_before(self):
        case = self.cases["rule_legacy_reused"]
        self.assertEqual(case["started"], [["--profile", HEIR, f"--{ROUTED_FLAG}", *LINK]], case)

    def test_a_stored_path_that_is_not_a_path_drops_the_rule(self):
        """Dropping only the field would leave the rule bound to whatever profile has the id."""
        case = self.cases["rule_bad_path"]
        self.assertFalse(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)

    def test_an_ask_rule_asks_first_and_reads_or_sends_nothing(self):
        """#1130 review: an "ask" rule goes to its page before any profile is read, as for a deleted destination on
        main; that page offers no profile for a rule state() reads as missing (ListedProfileIdentityTest)."""
        case = self.cases["rule_ask_reused"]
        self.assertTrue(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["pages"], case["helper"]), ([], [], ["routing/ask.html"], []), case)

    def test_the_unlock_and_blocked_pages_hold_the_profile_they_were_opened_for(self):
        case = self.cases["rule_bound_locked"]
        self.assertEqual((case["pages"], case["holds"]), (["vault/unlock.html"], [{"p": 2, "path": "/profiles/other"}]), case)
        case = self.cases["rule_bound_launch_fails"]
        self.assertEqual((case["pages"], case["why"]), (["routing/blocked.html"], ["launch"]), case)
        self.assertEqual(case["holds"], [{"p": 2, "path": "/profiles/other"}], case)

    def test_open_in_sends_to_the_profile_its_caller_checked(self):
        case = self.cases["open_in_checked"]
        self.assertEqual((case["answer"], case["started"]), ({"action": "started"}, [STARTED_EXPLICIT]), case)

    def test_open_in_refuses_a_profile_that_got_the_id_since(self):
        """#1075: the blocked page's "Try again" (the default destination's too) names the profile it rendered. A
        locked heir is refused as gone, not answered "locked", so the page's openOrUnlock opens no unlock page for it;
        and the current profile is no shortcut when it is the heir."""
        for name in ("open_in_reused", "open_in_reused_locked", "open_in_current_reused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["error"], "invalid-profile", case)
                self.assertEqual((case["sent"], case["started"], case["pages"], case["helper"]), ([], [], [], []), case)

    def test_the_current_profile_is_answered_without_another_lookup(self):
        """#1130 review (OpenCodeReview round 2): openIn read the profile before its "current" shortcut, so a caller
        naming this profile got an error when that lookup failed; on main it was answered from the service's record."""
        for name in ("open_in_current_lookup_fails", "open_in_current_checked_lookup_fails"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), (None, {"action": "current"}), case)
                self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)

    def test_open_in_without_a_path_reaches_the_profile_with_the_id_as_before(self):
        case = self.cases["open_in_unchecked_reused"]
        self.assertEqual(case["started"], [["--profile", HEIR, *EXPLICIT, *LINK]], case)


@requires_node
class HeldBudgetTest(unittest.TestCase):
    """OpenCodeReview round 3 on #1130: the engine's menus open the unlock page with no link but the directory they
    checked, and that page's binding went into the store of held links (the newest 64). With the store full, it
    pushed out the oldest held link, so a person who reloaded that ask, blocked or unlock page lost the address; on
    main that menu held nothing. A binding with no link now has a budget of its own."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["held_budget"]

    def test_an_unlock_page_with_no_link_pushes_no_held_link_out(self):
        case = self.cases["binding"]
        self.assertEqual(case["links"], [True] * 64, case["links"])

    def test_the_page_is_still_bound_with_the_store_full(self):
        case = self.cases["binding"]
        self.assertEqual((case["bindings"], case["holds"]), ([True], [{"p": 2, "path": "/profiles/other"}]), case)

    def test_bindings_with_no_link_are_capped_among_themselves(self):
        case = self.cases["bindings_65"]
        self.assertEqual(case["links"], [True] * 64, case["links"])
        self.assertEqual(case["bindings"], [False] + [True] * 64, case["bindings"])

    def test_a_newer_link_still_pushes_out_the_oldest_as_before(self):
        case = self.cases["link"]
        self.assertEqual(case["links"], [False] + [True] * 64, case["links"])


@requires_node
class UnlockPageIdentityTest(unittest.TestCase):
    """#1105, point 3: the unlock page's held link carried the profile's id only, and the page ran the Vault's
    `status`, the unlock and the link's send on whatever profile had that id. The held link now holds the path of the
    profile it was opened for, and the Vault refuses another profile with the id before it asks its helper
    ("not-found", which the page shows as gone); after the unlock, the link goes only to that profile."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["vault"]

    def test_the_unlock_page_holds_the_profiles_path(self):
        for name in ("page_unchecked", "page_checked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["pages"]), (None, ["vault/unlock.html"]), case)
                self.assertEqual(case["holds"], [{"p": 2, "path": "/profiles/other"}], case)
        case = self.cases["page_no_link"]  # no link: nothing is held, as before
        self.assertEqual((case["error"], case["pages"], case["holds"]), (None, ["vault/unlock.html"], [None]), case)

    def test_with_no_link_the_page_is_bound_to_the_directory_its_caller_checked(self):
        """OpenCodeReview round 2 on #1130: the engine's menus pass the directory whose lock they read, and with no link
        the page was opened by id alone, so a profile that got the id meanwhile was offered to unlock. Bound to the
        directory, the page's `status` refuses it as gone (status_reused)."""
        for name in ("page_no_link_checked", "page_no_link_reused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["pages"]), (None, ["vault/unlock.html"]), case)
                self.assertEqual(case["holds"], [{"p": 2, "path": "/profiles/other"}], case)
                self.assertEqual(case["tool"], [], case)

    def test_no_unlock_page_opens_for_a_profile_that_got_the_id_since(self):
        case = self.cases["page_reused"]
        self.assertEqual((case["error"], case["pages"]), ("not-found", []), case)

    def test_the_vault_refuses_the_heir_before_its_helper_is_asked(self):
        for name in ("status_reused", "unlock_reused", "phone_start_reused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["tool"]), ("not-found", []), case)
                self.assertEqual((case["sent"], case["started"]), ([], []), case)

    def test_after_the_unlock_the_link_goes_only_to_the_profile_unlocked(self):
        case = self.cases["unlock_checked"]
        self.assertEqual((case["tool"], case["error"], case["started"]), (["unlock"], None, [STARTED_EXPLICIT]), case)
        self.assertEqual(case["answer"], {"opened": "started"}, case)
        # The unlock worked; the link's send is refused, and that refusal is answered, not a failed unlock (#1389).
        for name in ("unlock_replaced_meanwhile", "unlock_unchecked_replaced_meanwhile", "phone_open_reused"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), (None, {"opened": None, "refused": "invalid-profile"}), case)
                self.assertEqual((case["sent"], case["started"]), ([], []), case)


@requires_node
class RefusedAfterUnlockTest(unittest.TestCase):
    """#1389: NulavioVault.unlock ran the helper's unlock and then, in the same call, the window (routing's openIn with
    a held link, switchTo() without one); the phone's unlock does the same in two steps (phoneOpen). A refusal of that
    window failed the call as a failed unlock does, so the unlock page could not say the profile was unlocked. The
    window's refusal is answered now (`refused`, with no `opened`), and the helper's own refusal fails as before."""

    STAGING = ("staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside")

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["after_unlock"]

    def assert_refused(self, name: str, code: str, unlocked: bool) -> None:
        case = self.cases[name]
        self.assertEqual((case["error"], case["answer"]), (None, {"opened": None, "refused": code}), case)
        self.assertEqual(case["tool"], ["unlock"] if unlocked else [], case)  # phoneOpen: the phone unlocked it
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)

    def test_a_refusal_at_the_staging_path_after_the_unlock_is_answered(self):
        for code in self.STAGING:
            name = code.replace("-", "_")
            for call, unlocked in (("unlock", True), ("phone", False)):
                for link in ("_link", ""):
                    with self.subTest(f"{call}{link}_{name}"):
                        self.assert_refused(f"{call}{link}_{name}", code, unlocked)

    def test_the_other_refusals_of_the_window_are_answered_too(self):
        for call, unlocked in (("unlock", True), ("phone", False)):
            for name, code in (
                ("link_migrating", "migrating"),
                ("migrating", "migrating"),
                ("agent_window", "agent-window"),
                ("locked", "locked"),
                ("not_found", "not-found"),
            ):
                with self.subTest(f"{call}_{name}"):
                    self.assert_refused(f"{call}_{name}", code, unlocked)
        self.assert_refused("unlock_link_agent", "agent-route", True)
        # A failure with no code of the Shell's (here the engine's start) is "unexpected", as the experiment passes it.
        self.assert_refused("unlock_uncoded", "unexpected", True)

    def test_an_opened_window_is_answered_as_before(self):
        for name in ("unlock_launched", "phone_launched"):
            with self.subTest(name):
                self.assertEqual((self.cases[name]["error"], self.cases[name]["answer"]), (None, {"opened": "launched"}))

    def test_what_the_unlock_settled_is_answered_with_the_refusal(self):
        case = self.cases["unlock_settled_then_refused"]
        expected = {"opened": None, "refused": "staging-refused", "settled": "undone", "warning": "not-recorded"}
        self.assertEqual((case["error"], case["answer"]), (None, expected), case)

    def test_the_helpers_own_refusal_still_fails_the_unlock(self):
        case = self.cases["unlock_wrong_secret"]
        self.assertEqual((case["error"], case["answer"], case["tool"]), ("wrong-secret", None, ["unlock"]), case)
        self.assertEqual((case["helper"], case["sent"], case["started"], case["pages"]), ([], [], [], []), case)


@requires_node
class HeldRefusalCodeTest(unittest.TestCase):
    """#1389: a rule's held link keeps the code of a refusal at the staging path for its blocked page, and hold() drops
    any other code, so the page says only words for a refusal that waits for the person."""

    def test_only_a_refusal_at_the_staging_path_is_kept(self):
        codes = drive()["held_codes"]
        kept = ("staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside")
        self.assertEqual({code: codes[code] for code in kept}, {code: code for code in kept})
        for code in ("migrating", "locked", "launch-failed", "<b>", "7", "null"):
            with self.subTest(code):
                self.assertIsNone(codes[code])


@requires_node
class ListedProfileIdentityTest(unittest.TestCase):
    """#1130 review (OpenCodeReview, round 1): state() named a rule's profile without its directory, so the ask and
    blocked pages, when they showed routing's name (the profile list unread), sent by id only, and Settings' rule row
    took the avatar of whichever profile had the id. The Vault's `status` took the colour of the list's profile with
    the id, a newer one if it got the id meanwhile. Each now names the profile by id and directory."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["listed"]

    def test_state_names_the_directory_of_the_profile_it_names(self):
        bound = {"missing": False, "profileName": "Bancos", "profileColor": "sky", "targetPath": "/profiles/other"}
        self.assertEqual(self.cases["state_bound"], [bound])
        self.assertEqual(self.cases["state_legacy"], [bound])
        gone = {"missing": True, "profileName": None, "profileColor": None, "targetPath": None}
        self.assertEqual(self.cases["state_bound_reused"], [gone])
        # A rule stored before names the profile with the id, as before: its directory binds the page's send to it.
        self.assertEqual(
            self.cases["state_legacy_reused"],
            [{"missing": False, "profileName": "Novo", "profileColor": "coral", "targetPath": HEIR}],
        )

    def test_the_vault_status_takes_no_colour_from_a_profile_that_got_the_id_meanwhile(self):
        self.assertEqual(self.cases["status_listed"]["answer"]["color"], "sky")
        case = self.cases["status_replaced_meanwhile"]
        self.assertEqual((case["error"], case["answer"]["color"]), (None, None), case)


@requires_node
class BoundSwitchTest(unittest.TestCase):
    """#1169: the unlock page's window with no link went by the id alone at the end: the Vault's unlock checked the
    directory before its helper and then called switchTo(id), phoneOpen() switched by id, and so did the page's "Open"
    (tests/unit/test_shell.py, VaultUnlockOpenButtonTest). A profile deleted, and its id given to a new one, while the
    helper unlocked, the phone was asked or before the click had the new profile started or brought forward. switchTo()
    takes the directory its caller checked now and refuses another profile with the id as "not-found"; the Vault passes
    it. The Vault's `status` read the profile only before the list and the helper, which reads a missing vault directory
    as not protected, so the page could offer "Open" for a profile that was gone: it reads the profile again after them.
    The real NulavioProfiles and NulavioVault run here."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["bound_switch"]
        # The profile's window alone, brought forward on the profile at the directory checked.
        cls.ACTIVATE = [{"path": "/profiles/other", "args": ["--profiles-activate"], "activate": True}]

    def assert_nothing_opened(self, case: dict) -> None:
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)

    def test_switch_to_with_a_directory_opens_only_the_profile_there(self):
        case = self.cases["switch_checked"]
        self.assertEqual((case["error"], case["answer"], case["sent"]), (None, {"action": "launched"}, self.ACTIVATE), case)
        for name in ("switch_reused", "switch_current_reused", "switch_deleted"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), ("not-found", None), case)
                self.assert_nothing_opened(case)
        case = self.cases["switch_bad_path"]
        self.assertEqual(case["error"], "bad-request", case)
        self.assert_nothing_opened(case)

    def test_switch_to_without_a_directory_goes_by_the_id_as_before(self):
        """The profile panel and Settings name a profile from the list they just read: no directory, as before."""
        case = self.cases["switch_unchecked_reused"]
        self.assertEqual((case["error"], case["answer"]), (None, {"action": "launched"}), case)
        self.assertEqual([sent["path"] for sent in case["sent"]], [HEIR], case)

    def test_the_window_after_an_unlock_with_no_link_is_only_the_profile_unlocked(self):
        for name in ("unlock_no_link", "phone_open_no_link"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), (None, {"opened": "launched"}), case)
                self.assertEqual(case["sent"], self.ACTIVATE, case)
        # Replaced while the helper unlocked (Argon2id, mounting), or before the phone's approval was read: the unlock is
        # answered, its window is refused as gone (#1389), and the new profile is neither started nor brought forward.
        for name, tool in (
            ("unlock_no_link_replaced_meanwhile", ["unlock"]),
            ("unlock_no_link_unchecked_replaced_meanwhile", ["unlock"]),
            ("phone_open_no_link_reused", []),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), (None, {"opened": None, "refused": "not-found"}), case)
                self.assertEqual(case["tool"], tool, case)
                self.assert_nothing_opened(case)
        # The phone's window asked with no directory: by id, as before. The unlock page no longer asks so: one opened
        # with a bare `p` binds itself to the directory its first `status` read (#1169 review; test_shell.py).
        case = self.cases["phone_open_no_link_unchecked_reused"]
        self.assertEqual([sent["path"] for sent in case["sent"]], [HEIR], case)

    def test_status_reads_the_profile_again_after_its_waits(self):
        case = self.cases["status_checked"]
        self.assertEqual((case["error"], case["answer"]["id"], case["answer"]["color"]), (None, 2, "sky"), case)
        # The directory read and checked: a page opened with a bare id binds itself to it (#1169 review).
        self.assertEqual(case["answer"]["path"], "/profiles/other", case)
        for name in (
            "status_replaced_during_helper",
            "status_deleted_during_helper",
            "status_unchecked_deleted_during_helper",
            "status_replaced_during_list",
            "status_deleted_during_list",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["error"], case["answer"]), ("not-found", None), case)
                self.assert_nothing_opened(case)


@requires_node
class HeirProfileTest(unittest.TestCase):
    """#1128: in the profile that got a deleted rule destination's id (the heir), decide() compared the rule's id alone,
    so a link the rule names stayed there as "already here", the band credited it to that rule ("Aberto pela sua
    regra", NulavioRouting.arrivedBy), and the new tab's "Você está em" line (NulavioProfiles.here) counted the rule
    as one of this profile's. The rule names its destination by id and directory there too, as routing does elsewhere
    since #1105: its link is held as missing, the band credits nothing, and the line leaves it out. A rule made for
    this profile, and one stored before #1105 with no directory, are this profile's as before."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["heir"]

    def test_a_link_the_deleted_profiles_rule_names_is_held_as_missing_not_kept_here(self):
        case = self.cases["typed_dead"]
        self.assertTrue(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["helper"]), ([], [], []), case)
        self.assertEqual((case["pages"], case["why"]), (["routing/blocked.html"], ["missing"]), case)

    def test_a_link_from_another_app_is_held_the_same_way(self):
        """mail.example's rule names this profile by its own directory: that link still opens here."""
        case = self.cases["app_dead"]
        self.assertEqual(case["opened"], ["routing/blocked.html", "https://mail.example/inbox"], case)
        self.assertEqual(case["why"], ["missing", None], case)
        self.assertEqual((case["sent"], case["started"]), ([], []), case)

    def test_a_running_instance_takes_that_link_from_the_command_line_and_holds_it(self):
        """The running instance decides when the command line arrives: it takes the link off the command line, so the
        engine does not open it here, and holds it as missing; this profile's own rule's link is left to the engine."""
        case = self.cases["running_app_dead"]
        self.assertEqual(case["left"], ["https://mail.example/inbox"], case)
        self.assertEqual((case["opened"], case["why"]), (["routing/blocked.html"], ["missing"]), case)
        self.assertEqual((case["sent"], case["started"]), ([], []), case)

    def test_an_ask_rule_for_the_deleted_profile_goes_to_its_page(self):
        """As in any other profile: the page offers no profile for a rule state() reads as missing (#1130 review)."""
        case = self.cases["typed_ask_dead"]
        self.assertTrue(case["taken"], case)
        self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], ["routing/ask.html"]), case)

    def test_this_profiles_own_rules_and_rules_without_a_directory_still_keep_the_link_here(self):
        for name in ("typed_own", "typed_legacy"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertFalse(case["taken"], case)
                self.assertEqual((case["sent"], case["started"], case["pages"]), ([], [], []), case)

    def test_the_band_credits_no_rule_made_for_the_deleted_profile(self):
        self.assertIsNone(self.cases["band_dead"])
        self.assertEqual((self.cases["band_own"], self.cases["band_legacy"]), ("mail", "news"))

    def test_the_new_tab_counts_only_this_profiles_rules(self):
        self.assertEqual(self.cases["here"], {"routeCount": 2, "routes": ["mail.example", "news.example"]})


REACH_OPEN_IN = ["openIn", 7, "https://bank.example/page", "/profiles/seven"]

# lib/reach.js against a fake `browser`: openIn answers each case's way; what was asked is recorded. The module is
# read as a data: address, which is always a module.
REACH_DRIVER = r"""
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const { openOrUnlock } = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const out = {};
for (const [name, answer, withVault, path] of [
  ["sent", null, true, "/profiles/seven"], ["migrating", "migrating", true, "/profiles/seven"],
  ["locked", "locked", true, "/profiles/seven"], ["locked_no_vault", "locked", false, "/profiles/seven"],
  ["gone", "invalid-profile", true, "/profiles/seven"], ["locked_unchecked", "locked", true, null],
]) {
  const calls = [];
  globalThis.browser = {
    nulavioRouting: { async openIn(...args) { calls.push(["openIn", ...args]); if (answer) throw new Error(answer); } },
    nulavioVault: withVault ? { async openUnlockPage(...args) { calls.push(["openUnlockPage", ...args]); } } : undefined,
  };
  let error = null;
  try { await openOrUnlock(7, "https://bank.example/page", path); } catch (e) { error = e.message; }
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
        """Since #1093 the second link is not a second start: it waits for the engine the first one started and is
        sent there once that engine answers (before, both links started an engine, one after the other)."""
        case = self.cases["same_destination"]
        self.assertEqual(case["while_held"], ["helper status"], case)
        self.assertEqual(case["helper"], ["status"], case)
        self.assertEqual([args[-1] for args in case["started"]], ["https://bank.example/page"], case)
        self.assertEqual([s["args"][-1] for s in case["sent"]], ["https://bank.example/other"], case)
        self.assertEqual((case["pages"], case["logged"]), ([], []), case)

    def test_the_second_link_starts_an_engine_only_once_the_first_start_is_over(self):
        """#1093: when the engine the first link started never answers (it exited at start-up), the second link is not
        held for good: once the start's deadline passes, it is settled again and starts an engine of its own."""
        case = self.cases["same_destination_never_answers"]
        self.assertEqual(case["helper"], ["status"], case)
        links = [args[-1] for args in case["started"]]
        self.assertEqual(links, ["https://bank.example/page", "https://bank.example/other"], case)
        sends = case["calls"][case["calls"].index("start /profiles/other") + 1 : -1]
        self.assertGreater(len(sends), 1, case)  # it sent again while it waited, before it started
        self.assertEqual(set(sends), {"send /profiles/other"}, case)
        self.assertEqual(case["calls"][-1], "start /profiles/other", case)
        self.assertEqual((case["sent"], case["pages"], case["logged"]), ([], [], []), case)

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

    def test_a_tab_here_waits_for_a_link_that_waits_for_its_profiles_start(self):
        """#1093 review: since a second link to a profile being started waits for that engine, a tab this command
        line opens here after it (at start-up a site that stays, also in a running instance a page that holds a link)
        opens once that link is sent (here, at the engine's next answer), or once the start's deadline passed and the
        link started an engine of its own: 15 s for each link to that profile after the first, as a held `status`
        delays it."""
        stays = "https://a.example/1"
        case = self.cases["stays_behind_a_start"]
        self.assertEqual(case["opened"], [[], [stays]], case)
        self.assertEqual([s["args"][-1] for s in case["sent"]], ["https://bank.example/other"], case)
        self.assertEqual((case["started_links"], case["logged"]), (["https://bank.example/page"], []), case)
        case = self.cases["stays_behind_a_start_never_answers"]
        self.assertEqual(case["opened"], [[], [], [stays]], case)  # not after 14 s; after the 15 s deadline
        self.assertEqual(case["started_links"], ["https://bank.example/page", "https://bank.example/other"], case)
        case = self.cases["stays_behind_two_starts_never_answer"]
        self.assertEqual(case["opened"], [[], [], [], [], [stays]], case)  # after two deadlines, one after the other
        self.assertEqual(len(case["started_links"]), 3, case)
        self.assertEqual((case["sent"], case["logged"]), ([], []), case)
        # In a running instance, a page that holds a link after them (a rule whose destination is gone) waits the same.
        case = self.cases["page_behind_a_start_never_answers"]
        self.assertEqual(case["opened"], [[], [], ["routing/blocked.html"]], case)
        self.assertEqual((case["why"], case["logged"]), (["missing"], []), case)

    def test_a_held_status_delays_later_tabs_here_but_not_another_destinations_send(self):
        case = self.cases["order_held"]
        self.assertEqual(case["while_held"], ["helper status", "send /profiles/third"], case)
        self.assertEqual(case["opened_while_held"], ["https://a.example/1"], case)
        self.assertEqual(case["opened"], ["https://a.example/1", "vault/unlock.html", "https://b.example/2"], case)
        sent = [s["path"] for s in case["sent"]]
        self.assertEqual((sent, case["started"], case["logged"]), (["/profiles/third"], [], []), case)


@requires_node
class OneStartInFlightTest(unittest.TestCase):
    """#1093: two launches of one closed profile at nearly the same time each found no engine answering the remote
    service (the first engine was still starting) and each started one (`started: 2`). A start now stays in flight
    for the profile's directory until its engine answers or a deadline passes, and the launches meanwhile, from
    "Open link in profile", a rule or the engine's menus, wait for that engine and send their links to it."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive()["in_flight"]

    def assert_one_start(self, name, started, sent):
        case = self.cases[name]
        self.assertEqual(case["started"], started, case)
        self.assertEqual([(s["path"], s["args"]) for s in case["sent"]], sent, case)
        self.assertEqual(case["started_at"], [1] * len(case["started_at"]), case)
        self.assertEqual((case["launched"], case["pages"], case["logged"]), ([], [], []), case)

    def test_open_link_in_profile_twice_starts_one_engine(self):
        self.assert_one_start("open_in_twice", [STARTED_EXPLICIT], [("/profiles/other", [*EXPLICIT, *LINK])])
        self.assertEqual(self.cases["open_in_twice"]["answers"], [{"action": "started"}, {"action": "delivered"}])

    def test_three_launches_share_the_one_start(self):
        sent = [("/profiles/other", [*EXPLICIT, *LINK])] * 2
        self.assert_one_start("open_in_three", [STARTED_EXPLICIT], sent)
        answers = self.cases["open_in_three"]["answers"]
        self.assertEqual(answers, [{"action": "started"}, {"action": "delivered"}, {"action": "delivered"}])

    def test_a_rules_launch_and_open_link_in_profile_start_one_engine(self):
        self.assert_one_start("rule_and_open_in", [STARTED_BY_RULE], [("/profiles/other", [*EXPLICIT, *LINK])])

    def test_the_menus_and_open_link_in_profile_start_one_engine(self):
        started = [["--profile", "/profiles/other", *EXPLICIT, "-new-tab", "https://example.org/moved"]]
        self.assert_one_start("menu_and_open_in", started, [("/profiles/other", [*EXPLICIT, *LINK])])

    def test_the_menus_window_waits_for_the_engine_being_started(self):
        """Its window alone, through the engine's own launchInstance, would start a second engine: while a start is in
        flight it is asked for through the remote service once that engine answers."""
        self.assert_one_start("window_while_starting", [STARTED_EXPLICIT], [("/profiles/other", ["--profiles-activate"])])

    def test_open_link_in_profile_waits_for_the_engine_the_menus_window_starts(self):
        """#1093 review: the menus' window alone started the engine through its own launchInstance, which nothing
        held as a start in flight, so "Open link in profile" meanwhile started a second engine. Since #1334 the Shell
        starts it itself (the engine's activation flag), held as any start of its own."""
        case = self.cases["open_in_while_window_starts"]
        self.assertEqual(case["launched"], [], case)  # never the engine's own launchInstance
        self.assertEqual((case["started"], case["started_at"]), ([STARTED_WINDOW], [1, 1]), case)
        self.assertEqual([(s["path"], s["args"]) for s in case["sent"]], [("/profiles/other", [*EXPLICIT, *LINK])], case)
        self.assertEqual((case["answers"][1], case["pages"], case["logged"]), ({"action": "delivered"}, [], []), case)

    def test_a_window_whose_engine_never_answers_holds_open_link_in_profile_until_the_deadline_only(self):
        case = self.cases["open_in_while_window_never_answers"]
        self.assertEqual(case["started_at"], [1, 1, 2], case)  # after 14 s still one; after the 15 s deadline, two
        started = [STARTED_WINDOW, STARTED_EXPLICIT]
        self.assertEqual((case["started"], case["answers"][1], case["launched"]), (started, {"action": "started"}, []), case)
        self.assertEqual((case["sent"], case["pages"], case["logged"]), ([], [], []), case)

    def test_an_engine_that_never_answers_holds_the_next_launch_until_the_deadline_only(self):
        case = self.cases["open_in_twice_never_answers"]
        self.assertEqual(case["started_at"], [1, 1, 2], case)  # after 14 s still one; after the 15 s deadline, two
        self.assertEqual(case["started"], [STARTED_EXPLICIT, STARTED_EXPLICIT], case)
        self.assertEqual(case["answers"], [{"action": "started"}, {"action": "started"}], case)
        self.assertEqual((case["sent"], case["logged"]), ([], []), case)

    def test_after_a_deadline_one_waiter_starts_and_the_others_wait_for_it(self):
        case = self.cases["open_in_three_never_answers"]
        self.assertEqual(case["started_at"], [1, 1, 2, 3], case)
        self.assertEqual(case["started"], [STARTED_EXPLICIT] * 3, case)
        self.assertEqual(case["answers"], [{"action": "started"}] * 3, case)

    def test_other_profiles_do_not_wait(self):
        case = self.cases["other_profiles"]
        self.assertEqual(case["started_at"], [2], case)  # both started before the Shell's clock moved
        self.assertEqual([args[1] for args in case["started"]], ["/profiles/other", "/profiles/third"], case)
        self.assertEqual(case["answers"], [{"action": "started"}, {"action": "started"}], case)

    def test_a_start_that_fails_holds_nothing(self):
        case = self.cases["failed_start"]
        self.assertEqual(case["first"], ["Error: could not start"] * 2, case)
        self.assertEqual((case["third"], case["started"]), ({"action": "started"}, [STARTED_EXPLICIT]), case)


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
        self.assertEqual(self.cases["sent"], {"calls": [REACH_OPEN_IN], "error": None})

    def test_a_refusal_is_the_pages_to_show_and_opens_no_unlock_page(self):
        self.assertEqual(self.cases["migrating"], {"calls": [REACH_OPEN_IN], "error": "migrating"})
        self.assertEqual(self.cases["locked_no_vault"]["error"], "locked")
        # #1075: a profile that got the id since is refused as gone, and its unlock page is not opened either.
        self.assertEqual(self.cases["gone"], {"calls": [REACH_OPEN_IN], "error": "invalid-profile"})

    def test_only_a_profile_routing_reads_as_locked_gets_its_unlock_page_with_the_link(self):
        """Both calls carry the path of the profile the page named (#1105); without one, the module reads none."""
        self.assertEqual(
            self.cases["locked"]["calls"],
            [REACH_OPEN_IN, ["openUnlockPage", 7, "https://bank.example/page", "/profiles/seven"]],
        )
        self.assertIsNone(self.cases["locked"]["error"])
        self.assertEqual(
            self.cases["locked_unchecked"]["calls"],
            [["openIn", 7, "https://bank.example/page"], ["openUnlockPage", 7, "https://bank.example/page"]],
        )


class HeldLinkPageSourceTest(unittest.TestCase):
    """page.js itself runs only in the engine (tests/integration/test_routing.py): that every send of a held link goes
    through openOrUnlock, and none opens the unlock page on its own, is read from its source."""

    def test_the_pages_send_only_through_it(self):
        page = PAGE.read_text(encoding="utf-8")
        self.assertIn('import { openOrUnlock } from "../lib/reach.js";', page)
        self.assertNotIn("openUnlockPage", page)
        self.assertNotIn("routing.openIn(", page)
        self.assertEqual(page.count("openOrUnlock("), 1, "one send, in send()")
        self.assertIn("    await openOrUnlock(profileId, href, path);", page)
        # "Open in …", "Try again", "Unlock and open": bound to the profile the page named (#1105).
        self.assertIn("await send(rule.profileId, url.href, targetPath);", page)
        # The default destination's "Try again", bound to the profile it was held for (#1075).
        self.assertIn("await send(chosen.id, url.href, held.path);", page)

    def test_the_pages_name_only_the_profile_the_link_was_held_for(self):
        """#1105, #1075: a profile is looked up by its id and its path, and a link held as "missing" offers no profile
        at all, whichever profile has the id now. #1130 review: the blocked page binds the rule's "Try again" to the
        profile the link was held for (`held.path`), and routing's name, shown when the list is unread, comes with the
        directory routing read it at (`targetPath`): no button sends by id alone."""
        page = PAGE.read_text(encoding="utf-8")
        self.assertIn('const gone = mode === "blocked" && held.why === "missing";', page)
        self.assertIn(
            "const targetPath = gone || !rule || rule.missing ? null"
            ' : typeof held.path === "string" ? held.path : rule.targetPath;',
            page,
        )
        self.assertIn("const isTarget = p => p.id === rule.profileId && p.path === targetPath;", page)
        self.assertIn("const record = targetPath ? (people?.profiles.find(isTarget) ?? null) : null;", page)
        # OpenCodeReview round 2: routing's name only when the list could not be read; a list read without the
        # profile says it is gone, even if routing's reading a moment before still had it.
        self.assertIn("people === null && targetPath && rule.targetPath === targetPath", page)
        self.assertIn("const name = target?.name ?? null;", page)
        self.assertIn("const chosen = people?.profiles.find(p => p.id === held.p && p.path === held.path) ?? null;", page)

    def test_remember_is_saved_only_once_the_link_went(self):
        """#1130 review: "Remember" made the rule "open in" before the send, so a send refused (the profile replaced
        since) left a rule that sent later links unasked to whichever profile has the id."""
        page = PAGE.read_text(encoding="utf-8")
        start = page.index("async function openThere(")
        body = page[start : page.index("\n}\n", start)]
        sent = body.index("await send(rule.profileId, url.href, targetPath);")
        self.assertLess(sent, body.index('await routing.setRuleAction(rule.id, "open-in");'), body)

    def test_a_choice_not_saved_after_the_link_went_is_said_as_such(self):
        """OpenCodeReview round 2: with "Remember" saved after the send, a rule removed meanwhile made the page show
        the bare "not found" error for a link that had gone, and leave only "Don't open". The page now says the link
        went and the choice was not saved, and names its last button "Close tab"."""
        page = PAGE.read_text(encoding="utf-8")
        start = page.index("async function openThere(")
        body = page[start : page.index("\n}\n", start)]
        guarded = body[body.index("    try {\n") : body.index("    }\n  }\n")]
        self.assertIn('await routing.setRuleAction(rule.id, "open-in");', guarded)
        self.assertIn('announce(t("routingRememberNotSaved", [name, rule.display]), "error");', guarded)
        self.assertIn('document.querySelector("#actions button[data-close]").textContent = t("warnCloseTab");', guarded)
        self.assertIn("return;", guarded)

    def test_a_choice_not_saved_does_not_say_a_locked_profile_got_the_link(self):
        """OpenCodeReview round 3: "Unlock and open" (or a profile that locked since the page drew) sends the link to
        the profile's unlock page, where it waits for the unlock; the words said the profile itself got it."""
        for locale, words in (
            ("en", "(to its unlock page, if it is locked)"),
            ("pt_BR", "(para a página de desbloqueio, se estiver bloqueado)"),
        ):
            with self.subTest(locale):
                messages = json.loads(
                    (ROOT / "browser" / "shell" / "_locales" / locale / "messages.json").read_text(encoding="utf-8")
                )
                self.assertIn(words, messages["routingRememberNotSaved"]["message"])

    def test_a_destination_routing_says_is_gone_loses_its_buttons(self):
        """OpenCodeReview round 2: a send refused because the profile is gone gave the same button back, and every
        click repeated the refusal. The buttons that name the destination carry `data-target`, and that refusal
        takes them away; "open here" and "Don't open" stay."""
        page = PAGE.read_text(encoding="utf-8")
        start = page.index("async function send(")
        body = page[start : page.index("\n}\n", start)]
        self.assertIn('if (e?.message === "invalid-profile" || e?.message === "not-found") {', body)
        self.assertIn('for (const b of document.querySelectorAll("#actions button[data-target]")) {', body)
        self.assertIn("throw e;", body)
        # "Unlock and open", "Open in …", the rule's "Try again" and the default destination's.
        self.assertEqual(page.count("{ target: true }"), 4, page)


# NulavioRouting's rule writes (#writeRules: setRuleAction, addRule, removeRule) under Node, with stand-ins for the
# pref service and the group store (NulavioProfiles.ensureStore, SelectableProfileService.trackPref) whose sharing a
# case makes fail. Each case says what it was answered and what the rules pref holds afterwards.
RULE_WRITES_DRIVER = r"""
const { readFileSync } = await import("node:fs");
const { pathToFileURL } = await import("node:url");
const [routingPath, routerPath] = process.argv.slice(1);
// URIs, the eTLD service and the pref service as tests/lib/popup_site_rule_driver.mjs plays them.
class URI {
  constructor(spec) {
    const url = new URL(spec);
    this.scheme = url.protocol.slice(0, -1);
    this.spec = url.href;
    this.asciiHost = url.hostname;
    this.displayHost = url.hostname;
  }
}
const prefs = new Map();
globalThis.Services = {
  io: { newURI: spec => new URI(spec) },
  eTLD: { getBaseDomainFromHost: host => host.split(".").slice(-2).join(".") },
  prefs: {
    getBoolPref: (name, fallback) => prefs.get(name) ?? fallback,
    getIntPref: (name, fallback) => prefs.get(name) ?? fallback,
    getStringPref(name, fallback) {
      if (prefs.has(name)) return prefs.get(name);
      if (arguments.length > 1) return fallback;
      throw new Error("NS_ERROR_UNEXPECTED");
    },
    setStringPref: (name, value) => prefs.set(name, String(value)),
    prefHasUserValue: name => prefs.has(name),
    clearUserPref: name => prefs.delete(name),
  },
  uuid: { generateUUID: () => ({ toString: () => "{00000000-0000-0000-0000-000000000099}" }) },
};
globalThis.Ci = { nsIURI: URI, nsITimer: { TYPE_ONE_SHOT: 0 } };
// share: what sharing does ("ok", "store" fails ensureStore, "track" fails trackPref); during: a write to the rules pref
// that lands while the sharing runs (another edit here, or one the group brought in).
let share = "ok";
let during = null;
const tracked = [];
const stand = {
  NulavioProfiles: {
    availability: () => ({ available: true, reason: null }),
    ensureStore: async () => {
      if (share === "store") throw new Error("the group store could not be set up");
    },
  },
  SelectableProfileService: {
    getProfile: async id => ({ 2: { id: 2, path: "/profiles/other" } })[id] ?? null,
    trackPref: async name => {
      await null;
      if (during !== null) prefs.set(name, during);
      if (share === "track") throw new Error("the group store could not be written");
      tracked.push(name);
    },
  },
};
globalThis.ChromeUtils = {
  generateQI: () => () => {},
  defineESModuleGetters(lazy, modules) {
    for (const name of Object.keys(modules)) {
      Object.defineProperty(lazy, name, { get: () => stand[name] ?? (() => { throw new Error(`no stand-in for ${name}`); })() });
    }
  },
};
const routerImport = 'from "resource://builtin-addons/nulavio-shell/modules/NulavioRouter.sys.mjs"';
const routerUrl = pathToFileURL(routerPath).href;
const { RULES_PREF } = await import(routerUrl);
const source = readFileSync(routingPath, "utf-8").replace(routerImport, `from ${JSON.stringify(routerUrl)}`);
const { NulavioRouting } = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

const ASK = JSON.stringify([
  { id: "bank", match: "host", value: "bank.example", action: "ask", profileId: 2, profilePath: "/profiles/other" },
]);
const ELSEWHERE = JSON.stringify([{ id: "mail", match: "host", value: "mail.example", action: "stay", profileId: null }]);
async function run(name, { rules = ASK, how = "ok", meanwhile = null, call }) {
  prefs.clear();
  if (rules !== null) prefs.set(RULES_PREF, rules);
  share = how;
  during = meanwhile;
  tracked.length = 0;
  let error = null;
  try {
    await call();
  } catch (e) {
    error = e.message;
  }
  return [name, { error, stored: prefs.has(RULES_PREF) ? JSON.parse(prefs.get(RULES_PREF)) : null, tracked: [...tracked] }];
}
const remember = () => NulavioRouting.setRuleAction("bank", "open-in");
const add = () => NulavioRouting.addRule({ site: "mail.example", match: "host", action: "open-in", profileId: 2 });
console.log(JSON.stringify(Object.fromEntries([
  await run("shared", { call: remember }),
  await run("track_fails", { how: "track", call: remember }),
  await run("store_fails", { how: "store", call: remember }),
  await run("stay_fails", { how: "track", call: () => NulavioRouting.setRuleAction("bank", "stay") }),
  await run("first_rule_fails", { rules: null, how: "track", call: add }),
  await run("edited_meanwhile", { how: "track", meanwhile: ELSEWHERE, call: remember }),
  // Two changes at once (the ask page's "Remember" and a rule added in Settings, say), and the group takes neither.
  await run("two_at_once", { how: "track", call: () => Promise.allSettled([remember(), add()]).then(both => {
    const refused = both.filter(r => r.status === "rejected").map(r => r.reason.message);
    if (refused.length) throw new Error(refused.join(" / "));
  }) }),
])));
"""


# The rules the driver starts with: bank.example asks before it opens in profile 2.
ASK_RULES = [
    {"id": "bank", "match": "host", "value": "bank.example", "action": "ask", "profileId": 2, "profilePath": "/profiles/other"}
]


@requires_node
class RuleWriteNotSharedTest(unittest.TestCase):
    """#1170: setRuleAction wrote the rules pref and then shared it with the group (#writeRules). When the sharing
    failed, the call failed and the ask page said the choice was not saved (routingRememberNotSaved), but this profile
    already read the rule as "open in" and sent the next matching link there without asking, while the group's other
    profiles still asked. A rule write the group did not get is now undone here too, so what the page says is what this
    profile does; an edit the group brought in while the sharing ran is not overwritten."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", RULE_WRITES_DRIVER, str(MODULE), str(ROUTER)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.cases = json.loads(done.stdout)

    def test_a_shared_choice_is_kept(self):
        case = self.cases["shared"]
        self.assertIsNone(case["error"], case)
        self.assertEqual([r["action"] for r in case["stored"]], ["open-in"], case)
        self.assertEqual(case["tracked"], ["nulavio.routing.rules"], case)

    def test_a_choice_the_group_did_not_get_is_not_kept_here(self):
        for name, error in (
            ("track_fails", "the group store could not be written"),
            ("store_fails", "the group store could not be set up"),
            ("stay_fails", "the group store could not be written"),  # "open here" with "Remember"
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["error"], error, case)
                self.assertEqual(case["stored"], ASK_RULES, case)

    def test_without_rules_before_none_are_left(self):
        case = self.cases["first_rule_fails"]
        self.assertEqual(case["error"], "the group store could not be written", case)
        self.assertIsNone(case["stored"], case)

    def test_two_changes_the_group_did_not_take_both_leave_the_rules_as_they_were(self):
        """The second change read the rules the first had written: once the first was undone, the second's undo put
        the first back, and "Remember" said not saved while this profile sent the next link unasked. Rule changes now
        run one after the other."""
        case = self.cases["two_at_once"]
        self.assertEqual(case["error"], " / ".join(["the group store could not be written"] * 2), case)
        self.assertEqual(case["stored"], ASK_RULES, case)

    def test_an_edit_made_while_it_was_shared_is_not_overwritten(self):
        case = self.cases["edited_meanwhile"]
        self.assertEqual(case["error"], "the group store could not be written", case)
        self.assertEqual([r["id"] for r in case["stored"]], ["mail"], case)


def drive_page(case: str) -> dict:
    """One case of the ask or blocked page under Node (tests/lib/routing_page_driver.mjs), in a process of its own."""
    done = subprocess.run(
        ["node", str(ROOT / "tests" / "lib" / "routing_page_driver.mjs"), str(PAGE), case],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@requires_node
class HeldLinkPageDestinationGoneTest(unittest.TestCase):
    """#1170: a send refused because the destination is gone ("invalid-profile": deleted, or its id now names another
    profile; "not-found") took the buttons that name it away (#1130 review), but the route card, the explanation, the
    "why" and the "Remember" hint still named that profile and said that opening there would send later links straight
    there. The page is now drawn as for a missing destination. page.js runs under Node against a stand-in document
    (tests/lib/routing_page_driver.mjs)."""

    def assertDrawnAsMissing(self, shown: dict, explain: str) -> None:
        self.assertEqual(shown["explain"], explain, shown)
        self.assertEqual(shown["route"], {"hidden": True, "to": "", "from": ""}, shown)
        self.assertEqual(shown["why"], {"hidden": True, "text": ""}, shown)
        self.assertFalse(shown["editRules"]["hidden"], shown)
        self.assertNotIn("Bancos", json.dumps({k: v for k, v in shown.items() if k != "calls"}), shown)
        self.assertEqual([b["target"] for b in shown["buttons"]], [False, False], shown)
        # The first button left is described by the explanation, and has the keyboard: the one clicked is gone.
        self.assertEqual(shown["describedBy"], "explain", shown)
        self.assertEqual(shown["focused"], shown["buttons"][0]["text"], shown)

    def test_the_ask_page_stops_naming_a_destination_that_is_gone(self):
        for case, code in (("ask_invalid_profile", "invalid-profile"), ("ask_not_found", "not-found")):
            with self.subTest(case):
                shown = drive_page(case)
                self.assertIn("Bancos", shown["drawn"]["remember"]["hint"], shown["drawn"])
                refused = shown["refused"]
                self.assertDrawnAsMissing(refused, "routingAskMissing bank.example")
                self.assertEqual(refused["status"], f"err_{code.replace('-', '_')}", refused)
                self.assertEqual(refused["remember"], {"hidden": True, "checked": False, "label": "", "hint": ""}, refused)
                self.assertEqual([b["text"] for b in refused["buttons"]], ["routingOpenIn Aqui", "routingDontOpen"])

    def test_open_here_after_it_saves_no_choice_the_page_no_longer_shows(self):
        """With "Remember" checked before the refused send, "Open in Aqui" afterwards opens the link here and does not
        make the rule "stay"."""
        shown = drive_page("ask_invalid_profile")["openedHere"]
        self.assertEqual(
            shown["calls"],
            [["openIn", 2, "https://bank.example/page", "/profiles/other"], ["tabs.update", 7, "https://bank.example/page"]],
        )

    def test_the_blocked_page_stops_naming_it_too(self):
        refused = drive_page("blocked_not_found")["refused"]
        self.assertDrawnAsMissing(refused, "routingBlockedMissing bank.example")
        self.assertEqual([b["text"] for b in refused["buttons"]], ["routingOpenInAnyway Aqui", "routingDontOpen"])

    def test_the_default_destinations_page_stops_naming_it_too(self):
        shown = drive_page("default_invalid_profile")
        self.assertEqual(shown["drawn"]["why"], {"hidden": False, "text": "routingWhyDefault Bancos"}, shown["drawn"])
        self.assertDrawnAsMissing(shown["refused"], "routingBlockedMissingDefault bank.example")

    def test_another_refusal_keeps_the_destination(self):
        """A profile that could not take the link now (here: an interrupted protection, a failed start) is still there:
        the page keeps naming it and offers it again."""
        for case in ("ask_other_refusal", "blocked_other_refusal"):
            with self.subTest(case):
                shown = drive_page(case)
                drawn, refused = shown["drawn"], shown["refused"]
                for part in ("explain", "route", "why", "buttons"):
                    self.assertEqual(refused[part], drawn[part], part)
                if case.startswith("ask"):
                    self.assertFalse(refused["remember"]["hidden"], refused)
                    self.assertTrue(refused["remember"]["checked"], refused)

    def test_an_ask_rule_whose_profile_is_gone_says_so_not_that_the_rule_is_gone(self):
        self.assertEqual(drive_page("ask_rule_missing")["drawn"]["explain"], "routingAskMissing bank.example")
        self.assertEqual(drive_page("ask_rule_gone")["drawn"]["explain"], "routingRuleGone bank.example")

    def test_its_words_exist_in_both_locales(self):
        for locale in ("en", "pt_BR"):
            messages = json.loads(
                (ROOT / "browser" / "shell" / "_locales" / locale / "messages.json").read_text(encoding="utf-8")
            )
            with self.subTest(locale):
                self.assertIn("$HOST$", messages["routingAskMissing"]["message"])


@requires_node
class HeldRefusalPageTest(unittest.TestCase):
    """#1389: a rule's or the default destination's link held because its profile was refused at the staging path
    (`why=launch`) said only that the profile could not be opened; the refusal's own words (what is there, what to
    do) came only from "Try again", which fails the same way. The page says them now, after its own lead."""

    def test_the_blocked_page_says_the_held_refusal(self):
        shown = drive_page("blocked_staging_refused")["drawn"]
        self.assertEqual(shown["explain"], "routingBlockedRefused bank.example Bancos err_staging_refused", shown)
        before = drive_page("blocked_launch")["drawn"]
        self.assertEqual(before["explain"], "routingBlockedLaunch bank.example Bancos", before)
        # "Try again" stays: the words say what to do, and then the profile can be tried again from here.
        self.assertEqual(shown["buttons"], before["buttons"], shown)

    def test_the_default_destinations_page_says_it_too(self):
        shown = drive_page("default_staging_unproven")["drawn"]
        self.assertEqual(shown["explain"], "routingBlockedRefusedDefault bank.example Bancos err_staging_unproven", shown)
        before = drive_page("default_launch")["drawn"]
        self.assertEqual(before["explain"], "routingBlockedLaunchDefault bank.example Bancos", before)
        self.assertEqual(shown["buttons"], before["buttons"], shown)

    def test_a_code_is_said_only_for_a_link_held_as_launch_on_the_blocked_page(self):
        self.assertEqual(drive_page("blocked_locked_with_code")["drawn"]["explain"], "routingBlockedLocked bank.example Bancos")
        self.assertNotIn("err_", drive_page("ask_with_code")["drawn"]["explain"])

    def test_its_words_exist_in_both_locales(self):
        for locale in ("en", "pt_BR"):
            messages = json.loads(
                (ROOT / "browser" / "shell" / "_locales" / locale / "messages.json").read_text(encoding="utf-8")
            )
            for key in ("routingBlockedRefused", "routingBlockedRefusedDefault"):
                with self.subTest(locale=locale, key=key):
                    self.assertEqual(set(messages[key]["placeholders"]), {"host", "profile"})
                    self.assertIn("$HOST$", messages[key]["message"])
                    self.assertIn("$PROFILE$", messages[key]["message"])


class LinkMenuSourceTest(unittest.TestCase):
    """background.js runs in the engine (test_routing's link menu tests); its link-menu section also runs under Node
    (LinkMenuDriverTest). #1130 review: the menu's items were named by profile id only, so a click on an item of a
    menu built before a profile was replaced sent by id alone; and the unlock page's refusal was an unhandled
    rejection."""

    def test_an_item_names_its_profile_by_id_and_directory(self):
        text = BACKGROUND.read_text(encoding="utf-8")
        self.assertIn("const linkItemId = profile => `${LINK_MENU}:${profile.id}:${encodeURIComponent(profile.path)}`;", text)
        self.assertIn("const chosen = linkItemProfile(id);\n    if (!chosen) {\n      return;", text)
        # Nothing the click needs is kept in the page: it may have been suspended since the menu was built.
        self.assertNotIn("linkMenuItems", text)
        self.assertNotIn("Number(id.slice(LINK_MENU.length + 1))", text)

    def test_the_click_sends_the_items_directory_through_reach(self):
        # #1133: through lib/reach.js's openFromLinkMenu, which shows a refusal; the item's directory goes with it.
        text = BACKGROUND.read_text(encoding="utf-8")
        self.assertIn("openFromLinkMenu(chosen.id, info.linkUrl, tab?.id, chosen.path).catch(console.error);", text)


# background.js's link menu section, run under Node with a fake `browser`. Its timer and `list()` answers are the
# driver's to release, so two builds can overlap as they would when the profiles change while a build waits. Each
# "life" is a fresh page (a new context, nothing built, nothing counted) over the same engine menus: the engine keeps
# an event page's menus while the page is suspended, and wakes a fresh one for a click on them. The fake routing's
# openIn answers as the engine's does (NulavioRouting.openIn): a directory that is not the id's own is refused. The
# click goes through lib/reach.js's openFromLinkMenu (#1133), loaded into the same context: a refusal is shown.
LINK_MENU_SECTION_DRIVER = r"""
const vm = await import("node:vm");
const { readFileSync } = await import("node:fs");
const text = readFileSync(process.argv[1], "utf8");
const section = text.slice(text.indexOf('const LINK_MENU = "'), text.indexOf("// -- AI & Automation"));
const reach = readFileSync(process.argv[2], "utf8").replace(/^export /gm, "");
const settle = () => new Promise(resolve => setImmediate(resolve));
const menus = new Map(); // id -> { parentId, title }, as the engine keeps them across lives

function life(answers, group) {
  const lists = []; // list() calls waiting for the driver's answer
  const timers = [];
  const calls = [];
  const listener = { addListener() {} };
  const clicked = { addListener(fn) { clicked.fn = fn; } };
  const browser = {
    runtime: { lastError: null },
    menus: {
      create({ id, parentId = null, title }) {
        if (menus.has(id)) { browser.runtime.lastError = new Error(`duplicate id ${id}`); return id; } // refused
        menus.set(id, { parentId, title });
        return id;
      },
      async remove(id) {
        const gone = new Set([id]);
        for (let more = true; more; ) {
          more = false;
          for (const [each, { parentId }] of menus) {
            if (!gone.has(each) && gone.has(parentId)) { gone.add(each); more = true; }
          }
        }
        for (const each of gone) { menus.delete(each); }
      },
      onClicked: clicked, onShown: listener, onHidden: listener,
    },
    nulavioProfiles: { list: () => new Promise(resolve => lists.push(resolve)), onChanged: listener },
    nulavioRouting: {
      async openIn(id, url, path = null) {
        calls.push(["openIn", id, url, path]);
        if (path !== null && group.get(id) !== path) { throw new Error("invalid-profile"); }
        calls.push(["delivered", id, group.get(id)]);
        return { action: "start" };
      },
      async showRefusal(tabId, code) { calls.push(["showRefusal", tabId, code]); return true; },
    },
    nulavioVault: { async openUnlockPage(...a) { calls.push(["openUnlockPage", ...a]); } },
  };
  const context = vm.createContext({
    browser, t: key => key, console: { error() {} },
    setTimeout: fn => timers.push(fn), clearTimeout: () => timers.splice(0),
  });
  const page = vm.runInContext(`${reach}\n${section}\n;({ rebuild: rebuildLinkMenu })`, context);
  return {
    calls,
    rebuild: page.rebuild,
    fire: async () => { for (const fn of timers.splice(0)) { fn(); } await settle(); },
    answer: async () => { lists.shift()(answers.length > 1 ? answers.shift() : answers[0]); await settle(); },
    pending: () => lists.length,
    click: async id => {
      clicked.fn({ menuItemId: id, linkUrl: "https://example.com/" }, { id: 5, incognito: false });
      await settle();
      await settle();
    },
  };
}

const here = { id: 1, name: "Here", path: "/profiles/here", isCurrent: true };
const listed = (...profiles) => ({ available: true, profiles: [here, ...profiles] });
const work = { id: 2, name: "Work", path: "/profiles/work", isCurrent: false };
const bank = { id: 3, name: "Bank", path: "/profiles/bank", isCurrent: false };
const children = () => [...menus].filter(([, { parentId }]) => parentId === "nulavio-open-link-in").map(([id]) => id);
const itemFor = title => children().find(id => menus.get(id).title === title); // as a person picks it: by its label
const out = {};

// Two builds overlap: the first waits in list() while Bank is deleted, and its answer still lists Bank.
{
  menus.clear();
  const page = life([listed(work, bank), listed(work)], new Map());
  await page.fire(); // the first build, at load: it waits in list()
  page.rebuild(); // the profiles changed meanwhile
  await page.fire(); // a second build is due while the first still waits
  while (page.pending()) { await page.answer(); }
  await settle();
  const parents = [...menus.keys()].filter(id => id === "nulavio-open-link-in").length;
  out.overlap = { children: children(), titles: children().map(id => menus.get(id).title), parents };
}

// The page that built the menu was suspended; a click on its item wakes a fresh page, before that page built anything.
{
  menus.clear();
  const built = life([listed(work, bank)], new Map());
  await built.fire();
  await built.answer();
  const item = itemFor("Work");
  const woken = life([listed(work, bank)], new Map([[2, "/profiles/work"], [3, "/profiles/bank"]]));
  await woken.click(item);
  out.woken = { item, calls: woken.calls };
}

// Work was deleted and a new profile got its id while the page was suspended; the woken page built the menu again
// before the click on the item the earlier page built.
{
  menus.clear();
  const built = life([listed(work, bank)], new Map());
  await built.fire();
  await built.answer();
  const item = itemFor("Work");
  const renamed = { ...work, name: "New", path: "/profiles/new" };
  const woken = life([listed(renamed, bank)], new Map([[2, "/profiles/new"], [3, "/profiles/bank"]]));
  await woken.fire();
  await woken.answer();
  await woken.click(item);
  out.replaced = { item, calls: woken.calls, children: children() };
}

// A woken page builds the menu again, and the one it kept stays whole while the profiles are read: a menu opened
// meanwhile still has the item.
{
  menus.clear();
  const built = life([listed(work)], new Map());
  await built.fire();
  await built.answer();
  const woken = life([listed(bank)], new Map());
  await woken.fire();
  const waiting = woken.pending();
  const during = children().map(id => menus.get(id).title);
  await woken.answer();
  out.reading = { waiting, during, after: children().map(id => menus.get(id).title) };
}

// Items named by an older Shell (by id only, or by build and id) are never sent by id alone.
{
  const woken = life([listed(work)], new Map([[1, "/profiles/here"], [2, "/profiles/work"]]));
  for (const named of ["2", "1:2", "2:%E0%A4%A", "2:relative"]) {
    await woken.click(`nulavio-open-link-in:${named}`);
  }
  out.older = woken.calls;
}
console.log(JSON.stringify(out));
"""


@requires_node
class LinkMenuDriverTest(unittest.TestCase):
    """The link menu's section of background.js under Node (LINK_MENU_SECTION_DRIVER).

    #1130 check, round 2: the item ids carried the build's number, so a build that resumed after a later one had
    started added its own items beside the later build's. Round 3: background.js is an event page, which the engine
    suspends when idle (MV3: never persistent; 30 s by default) and wakes for a click on its menu, which it keeps.
    A click then reached a fresh page with no map of the items, and sent nothing; and once that page had built the
    menu again, an item of the earlier page with the same build number was mapped to whichever profile had the id
    now. An item now names its profile's id and directory itself."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run(
            ["node", "--input-type=module", "-e", LINK_MENU_SECTION_DRIVER, str(BACKGROUND), str(REACH)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        cls.menu = json.loads(done.stdout)

    def test_overlapping_builds_leave_only_the_latest_list(self):
        overlap = self.menu["overlap"]
        self.assertEqual(overlap["titles"], ["Work"], overlap)
        self.assertEqual(overlap["children"], ["nulavio-open-link-in:2:%2Fprofiles%2Fwork"], overlap)
        self.assertEqual(overlap["parents"], 1, overlap)

    def test_the_menu_stays_whole_while_the_profiles_are_read(self):
        # Each wake of the event page builds the menu again; removed before list() answered, a link menu opened in
        # between had no item (162.0.2's first release run, test_routing test_14d).
        self.assertEqual(self.menu["reading"], {"waiting": 1, "during": ["Work"], "after": ["Bank"]})

    def test_a_click_that_wakes_a_fresh_page_still_sends(self):
        woken = self.menu["woken"]
        self.assertEqual(
            woken["calls"],
            [
                ["openIn", 2, "https://example.com/", "/profiles/work"],
                ["delivered", 2, "/profiles/work"],
            ],
            woken,
        )

    def test_a_click_on_an_item_whose_id_is_now_another_profile_sends_nothing(self):
        # Refused by the item's directory, and the refusal is shown in the menu's tab's window (#1133).
        replaced = self.menu["replaced"]
        expected = [["openIn", 2, "https://example.com/", "/profiles/work"], ["showRefusal", 5, "invalid-profile"]]
        self.assertEqual(replaced["calls"], expected, replaced)
        self.assertIn("nulavio-open-link-in:2:%2Fprofiles%2Fnew", replaced["children"], replaced)

    def test_an_item_named_by_an_older_shell_sends_nothing(self):
        self.assertEqual(self.menu["older"], [])


class ReplacedProfileSourceTest(unittest.TestCase):
    """#1130 review: the unlock page kept its "Open" button after a send refused as "invalid-profile" (its profile
    gone, or its id now another's), and Settings' rule row took the avatar of whichever profile had the id."""

    def test_the_unlock_page_reads_itself_again_after_a_refused_send(self):
        text = UNLOCK_PAGE.read_text(encoding="utf-8")
        self.assertIn('const isRefused = e => String(e?.message ?? e) === "invalid-profile";', text)
        self.assertIn(
            'if (!isGone(e) && !isRefused(e)) {\n    setState(state, errorText(e), "error", e);\n'
            "    return;\n  }\n  try {\n    await render();",
            text,
        )
        self.assertIn('setState(state, isRefused(e) ? errorText(e) : t("vaultMethodGone"), "error");', text)

    def test_the_settings_rule_row_shows_the_profile_routing_named(self):
        text = SETTINGS_PANES.read_text(encoding="utf-8")
        self.assertIn("const isTarget = each => each.id === rule.profileId && each.path === rule.targetPath;", text)
        self.assertIn('const target = rule.action === "stay" || rule.missing ? null : targets().find(isTarget);', text)


# #1067: the link menu's "Open link in profile" (background.js) through lib/reach.js's openFromLinkMenu, against a
# fake `browser`: openIn answers each case's way, and what was asked is recorded, the refusal shown included.
LINK_MENU_DRIVER = r"""
const { readFileSync } = await import("node:fs");
const source = readFileSync(process.argv[1], "utf8");
const { openFromLinkMenu } = await import("data:text/javascript;charset=utf-8," + encodeURIComponent(source));
const logged = [];
console.error = (...args) => logged.push(args.map(a => a?.message ?? String(a)).join(" "));
const out = {};
for (const [name, answer, { vault = true, unlock = null, tab = 3, shows = null, path } = {}] of [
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
  // #1105: the menu's item names its profile's directory, and both calls carry it; a profile gone, or whose id now
  // names another, is refused ("invalid-profile" from openIn, "not-found" from the unlock page) and shown.
  ["named_sent", null, { path: "/profiles/seven" }],
  ["named_replaced", "invalid-profile", { path: "/profiles/seven" }],
  ["named_unlock_replaced", "locked", { unlock: "not-found", path: "/profiles/seven" }],
]) {
  const calls = [];
  logged.length = 0;
  globalThis.browser = {
    nulavioRouting: {
      async openIn(id, href, ...rest) { calls.push(["openIn", id, href, ...rest]); if (answer) throw new Error(answer); },
      async showRefusal(tabId, code) {
        calls.push(["showRefusal", tabId, code]);
        if (shows) throw new Error(shows);
        return true;
      },
    },
    nulavioVault: vault
      ? {
          async openUnlockPage(id, href, ...rest) {
            calls.push(["openUnlockPage", id, href, ...rest]);
            if (unlock) throw new Error(unlock);
          },
        }
      : undefined,
  };
  let error = null;
  const named = path === undefined ? [] : [path];
  try { await openFromLinkMenu(7, "https://bank.example/page", tab, ...named); } catch (e) { error = e.message; }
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

    def test_the_items_directory_goes_to_both_calls_and_a_gone_profile_is_shown(self):
        named_open = [*OPEN, "/profiles/seven"]
        named_unlock = [*UNLOCK, "/profiles/seven"]
        self.assertEqual(self.cases["named_sent"]["calls"], [named_open], self.cases["named_sent"])
        case = self.cases["named_replaced"]
        self.assertEqual(case["calls"], [named_open, ["showRefusal", 3, "invalid-profile"]], case)
        case = self.cases["named_unlock_replaced"]
        self.assertEqual(case["calls"], [named_open, named_unlock, ["showRefusal", 3, "not-found"]], case)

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
            ("not_found", "err_not_found"),  # #1105: the unlock page's refusal of a profile whose id is another's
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

    def test_the_wait_for_a_moved_tab_is_limited_in_time_not_in_tries(self):
        """#1167: the lookup was asked 50 times, 100 ms apart, so a main thread that stalled made the wait longer than
        5 s, and the bar could come after it. The limit is a deadline taken when the refusal comes, checked before each
        new lookup: a timer that fires after it ends the wait, even when the tab has settled by then."""
        late = self.cases["tab_settles_after_the_limit"]
        self.assertEqual((late["shown"], late["lookups"], late["bars"]), (False, 1, []), late)
        slowly = self.cases["tab_never_settles_slowly"]
        self.assertEqual((slowly["shown"], slowly["lookups"], slowly["bars"]), (False, 5, []), slowly)

    def test_a_refusal_queued_behind_another_looks_its_tab_up_when_its_turn_comes(self):
        """#1167: a refusal that waited for the window's previous bar used the window it read before it waited."""
        closed = self.cases["queued_tab_closed"]
        self.assertEqual(closed["shown"], [True, False], closed)
        self.assertEqual(closed["first"], [{"label": "That profile was not opened: protection", "closed": False}])
        moved = self.cases["queued_tab_moved"]
        self.assertEqual(moved["shown"], [True, True], moved)
        self.assertEqual(moved["first"], [{"label": "That profile was not opened: protection", "closed": False}])
        self.assertEqual(moved["second"], [{"label": "An agent uses this window", "closed": False}], moved)

    def test_the_bar_left_is_the_last_refusals_whatever_the_lookups_take(self):
        """#1167: the older refusal waited for its tab's new window while the newer one was shown at once, and then
        replaced it. Refusals are shown in the order they came; an older one that never finds its window leaves the
        newer one's bar."""
        waits = self.cases["older_lookup_waits"]
        self.assertEqual(waits["shown"], [True, True], waits)
        self.assertEqual([b["label"] for b in waits["bars"] if not b["closed"]], ["An agent uses this window"], waits)
        self.assertEqual(waits["bars"][-1]["label"], "An agent uses this window", "shown last")
        never = self.cases["older_lookup_never_settles"]
        self.assertEqual(never["shown"], [False, True], never)
        self.assertEqual(never["bars"], [{"label": "An agent uses this window", "closed": False}], never)

    def test_a_broken_bar_does_not_hold_back_the_next_refusal(self):
        """#1167: the refusals of every window share one queue. A bar whose append fails, or never ends (a window
        that goes away while the engine defines the bar's element), is not waited for past the time limit: a later
        refusal in another window is still shown."""
        for name, first in (("after_a_failed_bar", "error: the window went away"), ("after_a_bar_that_never_ends", "pending")):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["first"], first, case)
                self.assertEqual(case["second"], True, case)
                self.assertEqual(case["bars"], [{"label": "An agent uses this window", "closed": False}], case)


class LinkMenuRefusalSourceTest(unittest.TestCase):
    """background.js and the bridge run only in the engine (tests/integration/test_routing.py, test_14c): what they
    hand over is read from their source."""

    def test_the_menu_sends_through_reach_with_the_tab(self):
        background = BACKGROUND.read_text(encoding="utf-8")
        self.assertIn('import { openFromLinkMenu } from "./lib/reach.js";', background)
        self.assertIn("openFromLinkMenu(chosen.id, info.linkUrl, tab?.id, chosen.path)", background)
        self.assertNotIn("openUnlockPage", background)

    def test_the_bridge_takes_the_tabs_window_and_the_extensions_messages(self):
        bridge = ROUTING_PARENT.read_text(encoding="utf-8")
        # null for a closed tab, undefined for one being moved: NulavioRouting.showRefusal tells them apart, and asks
        # when the bar is about to be shown (#1167), not before its turn.
        self.assertRegex(bridge, r"routing\.showRefusal\(\s*\(\) => context\.extension\.tabManager\.get\(tabId, null\),")
        self.assertNotIn("tabWindow", bridge)
        self.assertIn("context.extension.localizeMessage(key)", bridge)
        self.assertNotIn("getMostRecentWindow", bridge, "never another window than the menu's")
        schema = json.loads(ROUTING_SCHEMA.read_text(encoding="utf-8"))
        [show] = [f for f in schema[0]["functions"] if f["name"] == "showRefusal"]
        self.assertEqual([p["name"] for p in show["parameters"]], ["tabId", "code"])
        self.assertEqual(show["parameters"][0]["type"], "integer")
        self.assertEqual(show["parameters"][1]["pattern"], "^[a-z][a-z-]{0,63}$")
        # The link menu's send carries its item's directory through the same bridge (#1105): one that is not the id's
        # own is refused, and that refusal is shown as any other.
        self.assertIn("openIn: call((profileId, url, path) => routing.openIn(profileId, url, path ?? null)),", bridge)
        [open_in] = [f for f in schema[0]["functions"] if f["name"] == "openIn"]
        self.assertEqual([p["name"] for p in open_in["parameters"]], ["profileId", "url", "path"])
        self.assertTrue(open_in["parameters"][2]["optional"])

    def test_the_codes_shown_have_their_message_in_both_locales(self):
        for locale in ("en", "pt_BR"):
            messages = json.loads((LOCALES / locale / "messages.json").read_text(encoding="utf-8"))
            for key in (
                "err_migrating",
                "err_agent_route",
                "err_invalid_profile",
                "err_locked",
                "err_unexpected",
                "err_not_found",
            ):
                with self.subTest(locale=locale, key=key):
                    self.assertTrue(messages[key]["message"])


if __name__ == "__main__":
    unittest.main()
