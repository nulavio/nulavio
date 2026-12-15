"""The Shell's check in front of the engine's own profile launches, under Node (tests/lib/profiles_launch_driver.mjs).

The engine's app menu and menu bar Profiles lists and "Move tab to profile" start another profile through
SelectableProfileService.launchInstance, which NulavioProfiles.guardLaunches wraps: a locked protected profile gets
the unlock page instead, an engine an agent drives starts no other profile at all, and the addresses a tab is moved
with carry the routed flag, so the other profile's rules do not send them back (#715). A profile's window alone is
sent or started by the Shell with the command line Firefox 161.0.1's launchInstance uses (#1334): the engine's own
launchInstance never runs under the guard. The real engine runs the same menus in
tests/integration/test_vault_profiles.py and tests/integration/test_routing.py.

In an engine an agent drives, the engine's other ways of starting a profile are closed too: the chooser opened from
such a window (patch 0011 asks chooser.mjs before every launch) refuses before it reads or unlocks anything
(tests/lib/chooser_launch_driver.mjs), and the Shell's start blocks about:profiles and switches off restoring a
backup, both of which start a profile through Services.startup.createInstanceWithProfile, before it tells the Bridge
the engine is ready (tests/lib/agent_engine_driver.mjs).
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

MODULE = ROOT / "browser" / "shell" / "modules" / "NulavioProfiles.sys.mjs"
ENGINE_LOCK = ROOT / "browser" / "shell" / "modules" / "NulavioEngineLock.sys.mjs"
CHOOSER = ROOT / "browser" / "shell" / "chooser" / "chooser.mjs"
# The mount table layouts at a profile's folder that the chooser and the launcher are both checked against (#1513).
MOUNT_LAYOUTS = ROOT / "tests" / "lib" / "mount_layouts.json"
AGENT_NETWORK = ROOT / "browser" / "shell" / "modules" / "NulavioAgentNetwork.sys.mjs"
ROUTER = ROOT / "browser" / "shell" / "modules" / "NulavioRouter.sys.mjs"
# The flag NulavioRouting.handleCommandLine takes as "sent by routing or by an explicit choice: open here".
ROUTED_FLAG = re.search(r'export const ROUTED_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
# With it, who sent the command line: "explicit" means the person chose the profile, so its band credits no rule.
ROUTE_BY_FLAG = re.search(r'export const ROUTE_BY_FLAG = "([^"]+)";', ROUTER.read_text(encoding="utf-8")).group(1)
EXPLICIT = [f"--{ROUTED_FLAG}", f"--{ROUTE_BY_FLAG}", "explicit"]
# A profile's window alone, as SelectableProfileService.launchInstance(profile, []) does it in Firefox 161.0.1: the
# activation flag to a running instance (sendCommandLine(path, args, true)), or an engine started on the folder.
ACTIVATE = ["--profiles-activate"]
WINDOW_SENT = [{"path": "/profiles/other", "args": ACTIVATE, "activate": True}]
WINDOW_STARTED = ["--profile", "/profiles/other", *ACTIVATE]


def drive(driver: str, module: Path, *extra: str) -> dict:
    done = subprocess.run(
        ["node", str(ROOT / "tests" / "lib" / driver), str(module), *extra],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


@requires_node
class ProfilesLaunchGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = drive("profiles_launch_driver.mjs", MODULE, ROUTED_FLAG, ROUTE_BY_FLAG)

    def test_a_profile_without_a_password_starts_as_the_engine_meant(self):
        """Its window alone: the engine's activation flag to its running instance, as the engine's launchInstance
        sends it, by the Shell itself (#1334)."""
        self.assertEqual(
            self.cases["plain"],
            {
                "launched": 0,
                "sent": WINDOW_SENT,
                "started": [],
                "unlockPages": 0,
                "unlockCalls": [],
                "logged": [],
                "helper": [],
                "staged": False,
            },
        )

    def test_a_moved_tab_reaches_the_running_profile_with_the_routed_flag(self):
        """#715: "Move tab to profile" is the person's explicit choice, first in ADR 0003's precedence (R21). The
        addresses go to the running instance as the engine sends them, behind the flag that routing never moves."""
        case = self.cases["moved_running"]
        self.assertEqual(case["launched"], 0, case)
        self.assertEqual(case["started"], [], case)
        self.assertEqual(case["unlockPages"], 0, case)
        self.assertEqual(case["logged"], [], case)
        args = [*EXPLICIT, "-new-tab", "https://example.org/a", "-new-tab", "https://example.org/b"]
        self.assertEqual(case["sent"], [{"path": "/profiles/other", "args": args, "activate": True}], case)

    def test_a_moved_tab_starts_a_profile_that_is_not_running_with_the_routed_flag(self):
        """No running instance: a new engine on the profile's folder, an argument list with the same flag."""
        case = self.cases["moved_cold"]
        self.assertEqual(case["launched"], 0, case)
        self.assertEqual(case["sent"], [], case)
        args = ["--profile", "/profiles/other", *EXPLICIT, "-new-tab", "https://example.org/moved"]
        self.assertEqual(case["started"], [args], case)

    def test_a_moved_tab_to_an_unlocked_protected_profile_carries_the_flag_too(self):
        case = self.cases["moved_unlocked"]
        self.assertEqual(case["launched"], 0, case)
        self.assertEqual(case["unlockPages"], 0, case)
        self.assertEqual([s["args"][:3] for s in case["sent"]], [EXPLICIT], case)

    def test_a_locked_or_unreadable_profile_gets_the_unlock_page_and_no_engine(self):
        for name in ("locked", "unreadable"):
            with self.subTest(name):
                self.assertEqual(self.cases[name]["launched"], 0)
                self.assertEqual(self.cases[name]["sent"], [])
                self.assertEqual(self.cases[name]["started"], [])
                self.assertEqual(self.cases[name]["unlockPages"], 1)

    def test_the_unlock_page_names_the_profile_checked_and_says_when_it_is_gone(self):
        """#1105: the unlock page for a moved tab is bound to the directory whose lock was read. OpenCodeReview round
        2 on #1130: when that profile was deleted (or its id given to a new one) meanwhile, the Vault refuses the page
        with the link, and the menu's handoff only logged it; on main the page opened and said the profile was gone.
        It opens again, bound to that directory with no link, so it says so."""
        case = self.cases["locked"]
        self.assertEqual(case["unlockCalls"], [["other", "https://example.org/moved", "/profiles/other"]], case)
        case = self.cases["locked_gone"]
        self.assertEqual(
            case["unlockCalls"],
            [["other", "https://example.org/moved", "/profiles/other"], ["other", None, "/profiles/other"]],
            case,
        )
        self.assertEqual((case["unlockPages"], case["logged"], case.get("error")), (1, [], None), case)
        self.assertEqual((case["sent"], case["started"], case["launched"]), ([], [], 0), case)

    def test_an_engine_an_agent_drives_starts_no_other_profile_from_the_engines_menus(self):
        """The same refusal as switchTo and openTemporary (agent-window), whatever the other profile's lock state:
        a started engine would inherit the agent's environment, and the unlock page would lead to one."""
        for name in ("agent_plain", "agent_unlocked", "agent_locked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["launched"], 0, case)
                self.assertEqual(case["sent"], [], case)
                self.assertEqual(case["started"], [], case)
                self.assertEqual(case["unlockPages"], 0, case)
                self.assertEqual(case["logged"], ["Nulavio profiles: launch agent-window"], case)

    def assert_nothing_started(self, case: dict) -> None:
        self.assertEqual(case["launched"], 0, case)
        self.assertEqual(case["sent"], [], case)
        self.assertEqual(case["started"], [], case)

    def test_an_interrupted_protection_is_settled_by_the_helper_before_the_menus_start_the_profile(self):
        """#1033: with `P.plaintext-migrating` beside it, a profile that reads as plain (stopped before `P.vault` was
        written), as unlocked (a launcher killed during the copy, its volume still mounted at P) or as unreadable went
        from the Shell's menus straight to the engine (or to the unlock page), on P or on the half-copied volume. The
        helper's `status` settles it first, as in the chooser (#1028); the profile is then read again: undone, it
        starts; finished, it is locked and gets the unlock page."""
        for name in ("staged_plain_undone", "staged_unlocked_undone", "staged_unreadable_undone"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
                outcome = (case["launched"], case["sent"], case["unlockPages"], case["logged"])
                self.assertEqual(outcome, (0, WINDOW_SENT, 0, []), case)
        case = self.cases["staged_unlocked_finished"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assert_nothing_started(case)
        self.assertEqual(case["unlockPages"], 1, case)
        case = self.cases["staged_moved_cold_undone"]  # "Move tab to profile": the addresses go once it is settled
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        args = ["--profile", "/profiles/other", *EXPLICIT, "-new-tab", "https://example.org/moved"]
        self.assertEqual(case["started"], [args], case)

    def test_an_interrupted_protection_the_helper_does_not_settle_is_never_started_from_the_menus(self):
        """Left as it was (another run holds the protection's lock), refused (another file system at P), or the helper
        failed (the Vault's tools missing): nothing is started or sent, and no unlock page opens; the refusal is
        logged. A tab moved there is not sent either."""
        expected = {
            "staged_plain_left": "migrating",
            "staged_unlocked_left": "migrating",
            "staged_moved_cold_left": "migrating",
            "staged_plain_refused": "storage-failed",
            "staged_tools_missing": "helper-failed",
        }
        for name, code in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], True), case)
                self.assert_nothing_started(case)
                self.assertEqual(case["unlockPages"], 0, case)
                self.assertEqual(case["logged"], [f"Nulavio profiles: interrupted protection {code}"], case)

    def test_anything_but_a_folder_at_the_staging_path_is_refused_from_the_menus_without_the_helper(self):
        """The helper's undo took what is at `P.plaintext-migrating` for the profile's files (#1032): a file or a link
        there is not handed to it, and no unlock page opens, whose `status` would reach the same undo. A link that leads
        nowhere is one too, read with lstat as the launcher reads it, which refuses all three now. So is an entry whose
        look-up fails (EIO): only "not found" is nothing there (#1068 review, round 1)."""
        for name in ("staged_file", "staged_link", "staged_dangling", "staged_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                self.assert_nothing_started(case)
                self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)

    def test_a_staged_profile_that_is_already_open_is_reused_from_the_menus_without_the_helper(self):
        """An engine has the profile open (its lock names a live process): reused, as the chooser does, and the helper
        is not asked, whose undo would run under that engine. Only reached through the remote service (its window
        alone: the engine's activation flag), never started anew when that fails, as the engine's own launchInstance
        would (#1043 review). A lock left by a crash is no engine."""
        for name in ("staged_plain_open", "staged_file_open", "staged_unreadable_open"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"], case["launched"], case["started"]), ([], True, 0, []), case)
                self.assertEqual(case["sent"], WINDOW_SENT, case)
        case = self.cases["staged_moved_open"]
        self.assertEqual((case["helper"], case["staged"], case["started"]), ([], True, []), case)
        self.assertEqual([s["args"][:3] for s in case["sent"]], [EXPLICIT], case)
        case = self.cases["staged_plain_stale_lock"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual((case["launched"], case["sent"]), (0, WINDOW_SENT), case)

    def test_a_staged_profile_whose_engine_does_not_answer_is_not_started_beside_it(self):
        """#1043 review: open when it was looked at, its engine did not answer when it was reached (it exited meanwhile,
        or its remote service is not there). The engine's own launch, or the moved tab's fallback, then started a new
        engine on P with the protection's files still staged. Settled again first: while the lock still names a live
        process nothing is started (logged "migrating"); once that process is gone, it is settled as any profile."""
        for name in ("staged_plain_open_silent", "staged_moved_open_silent"):
            with self.subTest(name):
                case = self.cases[name]
                self.assert_nothing_started(case)
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)
        case = self.cases["staged_plain_open_exits"]  # undone once its engine is gone, then started as the engine meant
        self.assertEqual((case["helper"], case["staged"], case["launched"], case["logged"]), (["status"], False, 0, []), case)
        self.assertEqual((case["sent"], case["started"]), ([], [WINDOW_STARTED]), case)
        case = self.cases["staged_moved_open_exits_left"]  # gone, and the protection still not settled: not started
        self.assertEqual((case["helper"], case["staged"]), (["status"], True), case)
        self.assert_nothing_started(case)
        self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)

    def test_a_staged_profile_that_reads_as_locked_beside_a_live_lock_gets_no_unlock_page(self):
        """#1043 review, round 3: a lock naming a live process took the profile for open ("reuse") before the file at
        the staging path was looked at, and a profile that read as locked or unreadable then got the unlock page, whose
        `status` reaches the undo that takes that file for the profile's files (#1032). An engine runs on a plain or
        unlocked profile only: nothing is started or opened, and the refusal is logged."""
        for name in ("staged_file_open_locked", "staged_plain_open_locked", "staged_plain_open_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                self.assert_nothing_started(case)
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                # The unreadable one logs the failed read first, as any profile whose lock state cannot be read.
                self.assertEqual(case["logged"][-1], "Nulavio profiles: interrupted protection migrating", case)

    def test_a_live_process_that_is_not_the_profile_s_engine_does_not_hold_it_back(self):
        """#1052: the menus took any live process the lock named for the profile's engine, so a staged profile whose
        crashed engine's PID went to another process (not an engine, a browser of another profile, a browser's child
        process) or whose engine was not reaped yet (a zombie) was refused ("migrating") until that process exited.
        Read as the launcher reads it (NulavioEngineLock), such a lock is no engine: the profile is settled as one left
        by a crash and started, and one that reads as locked once settled gets its unlock page. A fork server's child
        with a whole title is one too: from the executable's name to the next "/" its title is longer than a file's
        name can be (ENAMETOOLONG), which is no file either (#1448 review)."""
        for name in (
            "staged_plain_reused_pid",
            "staged_plain_other_profile",
            "staged_plain_content_process",
            "staged_plain_content_whole_title",
            "staged_plain_zombie",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case["helper"], case["staged"], case["launched"], case["logged"]), (["status"], False, 0, []), case
                )
                self.assertEqual(case["started"], [WINDOW_STARTED], case)
        case = self.cases["staged_moved_reused_pid"]
        self.assertEqual((case["helper"], case["staged"], case["logged"]), (["status"], False, []), case)
        self.assertEqual([args[:2] + args[2:5] for args in case["started"]], [["--profile", "/profiles/other", *EXPLICIT]], case)
        case = self.cases["staged_locked_reused_pid"]
        self.assertEqual((case["helper"], case["staged"], case["unlockPages"], case["logged"]), (["status"], False, 1, []), case)
        self.assert_nothing_started(case)

    def test_a_live_process_that_may_be_the_profile_s_engine_still_holds_it_back(self):
        """#1052: what may be the profile's engine stays it: a thread-group leader that ended while its other threads
        run (it shows as a zombie), and an engine started after the lock with no profile in its command line (the
        engine's start-up chooser starts one so). It does not answer here, so nothing is started beside it."""
        for name in ("staged_plain_zombie_leader", "staged_plain_unnamed_engine"):
            with self.subTest(name):
                case = self.cases[name]
                self.assert_nothing_started(case)
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)

    def test_another_profile_on_a_mount_that_does_not_answer_is_not_looked_at(self):
        """#1086: to tell whether a later process is another profile's engine, the Shell looked at the folder its
        command line names (nsIFile, on the main thread). On a network mount whose server no longer answers, that look
        does not return, and the window stopped responding while the menus read a staged profile's lock. That folder is
        looked at now only on local file systems as the mount table shows them, with no link on the way: one on the
        hung mount, a link that leads there, or a volume whose encrypted folder is there is not looked at, and the
        process is kept for the engine (nothing started, as for any process that may be it); so it is when the mount
        table cannot be read. One on a volume whose encrypted folder is local, or in a folder of the root file system,
        is still another profile's engine, and the staged profile is settled."""
        for name in (
            "staged_plain_other_profile_hung_mount",
            "staged_plain_other_profile_link_to_hung_mount",
            "staged_plain_other_profile_on_hung_volume",
            "staged_plain_other_profile_no_table",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("hungLooks", []), [], case)
                self.assert_nothing_started(case)
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)
        for name in ("staged_plain_other_profile_on_volume", "staged_plain_other_profile_on_local_folder"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case["helper"], case["staged"], case["launched"], case["logged"]), (["status"], False, 0, []), case
                )
                self.assertEqual(case["started"], [WINDOW_STARTED], case)

    def test_an_unlocked_profile_is_held_from_just_before_its_engine_starts(self):
        """#1108: the menus read the profile as unlocked and started an engine on it with nothing of the Vault's in
        between, so an auto-lock watcher that unmounted it meanwhile left that engine the bare, read-only folder. The
        Vault's tools now hold it (under the state lock the watcher unmounts under) just before the start, after the
        send that found no engine, and not for an engine reached (delivered) or a plain profile."""
        moved = ["--profile", "/profiles/other", *EXPLICIT, "-new-tab", "https://example.org/moved"]
        for name, started in (("unlocked_cold", WINDOW_STARTED), ("moved_unlocked_cold", moved)):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["holds"], [{"path": "/profiles/other", "started": 0}], case)
                self.assertEqual((case["started"], case["sent"]), ([started], []), case)
                self.assertEqual((case["unlockPages"], case["logged"]), (0, []), case)
        self.assertEqual(self.cases["moved_unlocked"]["holds"], [], self.cases["moved_unlocked"])
        self.assertEqual(self.cases["plain_cold"]["holds"], [], self.cases["plain_cold"])
        self.assertEqual(self.cases["plain_cold"]["started"], [WINDOW_STARTED], self.cases["plain_cold"])

    def test_an_unlocked_profile_the_watcher_unmounts_before_its_start_gets_the_unlock_page_and_no_engine(self):
        """#1108: the watcher unmounts the volume after the menus read the profile as unlocked and before the engine is
        started (here as the send that finds no engine runs). On main the engine was started on the bare folder. The
        hold reads it as locked: nothing is started, and the launch is an unlock, as for a profile read as locked."""
        for name, url in (
            ("unlocked_unmounted_before_start", None),
            ("moved_unlocked_unmounted_before_start", "https://example.org/moved"),
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["started"], case["sent"], case["launched"]), ([], [], 0), case)
                self.assertEqual(case["holds"], [{"path": "/profiles/other", "started": 0}], case)
                self.assertEqual(case["unlockCalls"], [["other", url, "/profiles/other"]], case)
                self.assertEqual(case["unlockPages"], 1, case)
                self.assertEqual(case["logged"], ["Nulavio profiles: locked before its start locked"], case)

    def test_a_hold_that_is_refused_starts_nothing_and_one_without_the_tools_starts_as_before(self):
        """#1108: a hold the Vault's tools refuse (another change to the profile, or the watcher's own unmount, holds
        its state lock past the hold's wait) starts nothing and opens no unlock page; without the tools (an unlocked
        profile never needed them to start) it is started unheld, as before."""
        case = self.cases["unlocked_hold_busy"]
        self.assertEqual((case["started"], case["sent"], case["unlockPages"]), ([], [], 0), case)
        self.assertEqual(case["logged"], ["Nulavio profiles: launch hold-busy"], case)
        case = self.cases["unlocked_no_tools"]
        self.assertEqual((case["started"], case["unlockPages"], case["logged"]), ([WINDOW_STARTED], 0, []), case)
        self.assertEqual(len(case["holds"]), 1, case)

    # #1464: a launch from the menus refused for each of these reasons, and the code the profile panel and Settings
    # (switchTo) fail with for it, whose words (err_<code>) they show.
    MENU_REFUSALS = (
        ("unlocked_hold_busy", "hold-busy"),
        ("unlocked_hold_storage_failed", "storage-failed"),
        ("unlocked_hold_hold_failed", "hold-failed"),
        ("unlocked_hold_helper_failed", "helper-failed"),
        ("unlocked_hold_mounted_inside", "staging-mounted-inside"),  # #1532
        ("staged_plain_left", "migrating"),
        ("staged_tools_missing", "migrating"),
        ("staged_file", "staging-refused"),
        ("staged_folder_refused", "staging-refused"),
        ("staged_folder_unproven", "staging-unproven"),
        ("staged_profile_folder_refused", "profile-folder-refused"),
        ("staged_mounted_inside", "staging-mounted-inside"),  # #1493
        ("staged_deleted_refused", "not-found"),
    )

    def test_a_launch_the_menus_refuse_says_why_in_the_words_of_the_profile_panel(self):
        """#1464: the app menu's and the menu bar's Profiles lists, "Move tab to profile" and the chooser opened from a
        running profile go through guardLaunches, which only logged a refusal: nothing started, and the person saw
        nothing. Each refusal now shows one bar, with no buttons, in the browser window used last, with the message the
        profile panel and Settings show for the same code (the Shell's err_<code>), and still starts nothing."""
        messages = json.loads((ROOT / "browser" / "shell" / "_locales" / "en" / "messages.json").read_text(encoding="utf-8"))
        for name, code in self.MENU_REFUSALS:
            with self.subTest(name, code=code):
                case = self.cases[name]
                self.assert_nothing_started(case)
                self.assertEqual(case["unlockPages"], 0, case)
                words = messages[f"err_{code.replace('-', '_')}"]["message"]
                bar = {"value": "nulavio-launch-refused", "label": words, "priority": "warning-medium", "buttons": 0}
                self.assertEqual(case.get("bars"), [{**bar, "open": True}], case)

    def test_the_menus_refusals_are_the_codes_the_profile_panel_fails_with(self):
        """#1464: the same refusal reaches the panel and Settings as that code, so both say the same words."""
        same = {
            "unlocked_hold_busy": "switch_unlocked_hold_busy",
            "unlocked_hold_storage_failed": "switch_unlocked_hold_storage_failed",
            "unlocked_hold_hold_failed": "switch_unlocked_hold_hold_failed",
            "unlocked_hold_helper_failed": "switch_unlocked_hold_failed",
            "unlocked_hold_mounted_inside": "switch_unlocked_hold_mounted_inside",  # #1532
            "staged_plain_left": "switch_staged_left",
            "staged_tools_missing": "switch_staged_tools_missing",
            "staged_file": "switch_staged_file",
            "staged_folder_refused": "switch_staged_folder_refused",
            "staged_folder_unproven": "switch_staged_folder_unproven",
            "staged_profile_folder_refused": "switch_staged_profile_folder_refused",
            "staged_mounted_inside": "switch_staged_mounted_inside",
            "staged_deleted_refused": "switch_staged_deleted_refused",
        }
        for name, code in self.MENU_REFUSALS:
            with self.subTest(name):
                self.assertEqual(self.cases[same[name]].get("error"), code, self.cases[same[name]])

    def test_a_refusal_the_shell_has_no_words_for_is_said_as_unexpected_and_a_launch_shows_no_bar(self):
        """#1464: a code with no err_ message is said as the panel says it (err_unexpected); with no browser window
        open nothing is shown and the refusal stays logged; a launch that starts, reaches or unlocks a profile shows no
        bar."""
        messages = json.loads((ROOT / "browser" / "shell" / "_locales" / "en" / "messages.json").read_text(encoding="utf-8"))
        case = self.cases["unlocked_hold_unknown_code"]
        self.assertEqual([bar["label"] for bar in case["bars"]], [messages["err_unexpected"]["message"]], case)
        case = self.cases["unlocked_hold_busy_no_window"]
        self.assertNotIn("bars", case)
        self.assertEqual((case["started"], case["logged"]), ([], ["Nulavio profiles: launch hold-busy"]), case)
        for name in ("plain", "plain_cold", "moved_cold", "unlocked_cold", "unlocked_no_tools", "locked", "unreadable"):
            with self.subTest(name):
                self.assertNotIn("bars", self.cases[name])

    def test_two_refusals_at_once_leave_one_bar(self):
        """#1464: the engine puts a window's bar in place only after a wait; the second refusal waits for the first's
        bar and replaces it, rather than standing beside it."""
        case = self.cases["refused_twice"]
        self.assertEqual([bar["open"] for bar in case["bars"]], [False, True], case)
        self.assert_nothing_started(case)

    def test_a_refusal_shows_in_the_initiating_window_even_if_another_gains_focus(self):
        """#1464 review: the refusal bar binds to the browser window where the launch began, so focusing another window
        while the Vault check is pending still shows the notice in the initiating window, and falls back to the most
        recent window only if the initiating window closed meanwhile."""
        messages = json.loads((ROOT / "browser" / "shell" / "_locales" / "en" / "messages.json").read_text(encoding="utf-8"))
        moved = self.cases["refused_after_focus_change"]
        self.assertEqual([bar["label"] for bar in moved.get("bars", [])], [messages["err_migrating"]["message"]], moved)
        self.assertEqual(moved["otherBars"], [], moved)
        self.assert_nothing_started(moved)
        closed = self.cases["refused_after_origin_closed"]
        self.assertNotIn("bars", closed)
        self.assertEqual([bar["label"] for bar in closed["otherBars"]], [messages["err_migrating"]["message"]], closed)
        self.assert_nothing_started(closed)

    def test_an_engine_program_on_a_mount_that_does_not_answer_is_not_looked_at(self):
        """#1448: two more looks went beyond /proc, at the engine program's own file system: nsIFile's `target` on
        /proc/<pid>/exe also looks at the file it leads to, and a fork server's child's title, which starts with the
        executable's path, was looked up as a file. For a program installed on a network mount whose server no longer
        answers, neither returns, on the main thread. The executable's path is read now from the link's text alone,
        and the title is looked up only as another profile's folder is (#1086): a child of a program on the hung mount,
        on a network mount that answers, or with a mount table that cannot be read is kept for the engine, with no look
        at that mount. Another profile's engine run from the hung mount, whose own folder is local, is still told
        apart, and the staged profile is settled."""
        for name in (
            "staged_plain_content_on_hung_mount",
            "staged_plain_content_on_network_mount",
            "staged_plain_content_no_table",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("hungLooks", []), [], case)
                self.assert_nothing_started(case)
                self.assertEqual((case["helper"], case["staged"], case["unlockPages"]), ([], True, 0), case)
                self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection migrating"], case)
        case = self.cases["staged_plain_other_profile_engine_on_hung_mount"]
        self.assertEqual(case["hungLooks"], [], case)
        self.assertEqual((case["helper"], case["staged"], case["launched"], case["logged"]), (["status"], False, 0, []), case)
        self.assertEqual(case["started"], [WINDOW_STARTED], case)


@requires_node
class SwitchToTest(unittest.TestCase):
    """The profile panel's "Open" and Settings' (NulavioProfiles.switchTo), against the same stand-ins."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive("profiles_launch_driver.mjs", MODULE, ROUTED_FLAG, ROUTE_BY_FLAG)

    def test_a_plain_profile_is_launched_and_a_locked_one_refused_as_before(self):
        case = self.cases["switch_plain"]
        self.assertEqual((case.get("answer"), case["launched"], case["helper"]), ({"action": "launched"}, 0, []), case)
        self.assertEqual((case["sent"], case["started"]), (WINDOW_SENT, []), case)
        case = self.cases["switch_locked"]
        self.assertEqual((case.get("error"), case["launched"], case["unlockPages"]), ("locked", 0, 0), case)

    def test_an_unlocked_profile_the_watcher_unmounts_before_its_start_is_said_to_be_locked(self):
        """#1108, for the profile panel and Settings: the volume unmounted between the look and the start fails with
        "locked", as a profile read as locked does, with nothing started; a hold refused otherwise fails with its code
        (the helper's "busy" as "hold-busy", whose words say what it means there, #1464)."""
        case = self.cases["switch_unlocked_unmounted_before_start"]
        self.assertEqual((case.get("error"), case["started"], case["unlockPages"]), ("locked", [], 0), case)
        for name, code in (
            ("switch_unlocked_hold_busy", "hold-busy"),
            ("switch_unlocked_hold_failed", "helper-failed"),
            ("switch_unlocked_hold_storage_failed", "storage-failed"),
            ("switch_unlocked_hold_hold_failed", "hold-failed"),
            ("switch_unlocked_hold_mounted_inside", "staging-mounted-inside"),  # #1532
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case.get("error"), case["started"], case["unlockPages"]), (code, [], 0), case)

    def test_an_interrupted_protection_is_settled_before_the_lock_state_is_read(self):
        """#1043 review: a protection stopped after its key file was written reads as locked until `status` undoes it.
        switchTo() read the lock state first and refused ("locked") without settling it; it settles it now, and the
        profile, plain again, starts."""
        case = self.cases["switch_staged_locked_undone"]
        self.assertEqual((case.get("answer"), case["helper"], case["staged"]), ({"action": "launched"}, ["status"], False), case)
        self.assertEqual((case["launched"], case["sent"]), (0, WINDOW_SENT), case)

    def test_a_lock_whose_pid_another_process_got_does_not_refuse_the_profile(self):
        """#1052: a staged profile whose lock names a process that got its crashed engine's PID, or an engine not reaped
        yet, failed with "migrating" until that process exited. It is settled and launched now."""
        for name in ("switch_staged_reused_pid", "switch_staged_zombie"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case.get("answer"), case["helper"], case["staged"], case["launched"]),
                    ({"action": "launched"}, ["status"], False, 0),
                    case,
                )
                self.assertEqual(case["started"], [WINDOW_STARTED], case)

    def test_a_refused_launch_is_an_error_the_panel_shows_not_launched(self):
        """#1043 review: when the guard refused a staged profile (a protection running, the helper failing, a file at
        the staging path, an open engine that does not answer), switchTo() still answered "launched", and the panel
        and Settings said the profile was opening. It fails with "migrating" now, which both word."""
        for name in ("switch_staged_left", "switch_staged_tools_missing", "switch_staged_open_silent"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("error"), "migrating", case)
                self.assertNotIn("answer", case)
                self.assertEqual((case["launched"], case["sent"], case["started"], case["unlockPages"]), (0, [], [], 0), case)
                self.assertTrue(case["staged"], case)
        # The same code comes from a file or a link at the staging path, or a look there that failed, with no
        # protection behind it: the words do not say one was left unfinished, only what could not be done (#1043
        # review, round 4).
        unconfirmed = {"en": ("unfinished", "left"), "pt_BR": ("ficou por terminar", "ficou")}
        for locale in ("en", "pt_BR"):
            with self.subTest(locale):
                messages = ROOT / "browser" / "shell" / "_locales" / locale / "messages.json"
                words = json.loads(messages.read_text(encoding="utf-8"))
                self.assertIn("err_migrating", words)
                for claim in unconfirmed[locale]:
                    self.assertNotIn(claim, words["err_migrating"]["message"])

    def test_a_file_or_a_link_at_the_staging_path_is_said_to_be_moved_away(self):
        """#1069: a file or a link at `P.plaintext-migrating` is no protection's, and the launcher refuses it until it is
        moved away; the panel and Settings said only "migrating", which asks the person to wait for a protection that is
        not there. switchTo() fails with "staging-refused" now, whose words say what to move. An entry that cannot be
        looked up may be the protection's own folder: it stays "migrating", never said to be moved away."""
        for name in ("switch_staged_file", "switch_staged_link", "switch_staged_dangling", "switch_staged_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                expected = "migrating" if name == "switch_staged_unreadable" else "staging-refused"
                self.assertEqual(case.get("error"), expected, case)
                self.assertNotIn("answer", case)
                self.assertEqual((case["helper"], case["launched"], case["started"], case["unlockPages"]), ([], 0, [], 0), case)
                self.assertTrue(case["staged"], case)
        for locale in ("en", "pt_BR"):
            with self.subTest(locale):
                messages = ROOT / "browser" / "shell" / "_locales" / locale / "messages.json"
                words = json.loads(messages.read_text(encoding="utf-8"))["err_staging_refused"]["message"]
                self.assertIn(".plaintext-migrating", words)
                self.assertNotIn("nulavio vault", words)  # bare `vault status` would undo through a protection's folder

    def test_a_folder_the_helper_refuses_at_the_staging_path_is_said_with_the_helper_s_code(self):
        """#1186: a folder at `P.plaintext-migrating` that the helper refuses (another user's, a mount, one beside a P
        that holds files; one whose protected copy is unproven; one beside a profile folder that is a file, a link or
        another user's) was "migrating" in the panel and Settings: #settled dropped the helper's code, and the second
        look found a folder. Each is said now with the helper's code, whose words (err_*) are the chooser's. Any other
        code of the helper's stays "migrating"; nothing is started, and the menus log the helper's code as before."""
        expected = {
            "switch_staged_folder_refused": "staging-refused",
            "switch_staged_folder_unproven": "staging-unproven",
            "switch_staged_profile_folder_refused": "profile-folder-refused",
            "switch_staged_mounted_inside": "staging-mounted-inside",  # a mount inside the staged folder (#1493)
            "switch_staged_locked_folder_refused": "staging-refused",
            "switch_staged_other_code": "migrating",
        }
        for name, code in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("error"), code, case)
                self.assertNotIn("answer", case)
                self.assertEqual((case["helper"], case["launched"], case["started"], case["sent"]), (["status"], 0, [], []), case)
                self.assertEqual((case["unlockPages"], case["staged"]), (0, True), case)
                logged = "in-use" if name == "switch_staged_other_code" else code
                self.assertEqual(case["logged"], [f"Nulavio profiles: interrupted protection {logged}"], case)
        case = self.cases["staged_folder_refused"]  # the menus: nothing started, no unlock page, the code logged
        self.assertEqual((case["helper"], case["launched"], case["started"], case["unlockPages"]), (["status"], 0, [], 0), case)
        self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection staging-refused"], case)
        for locale in ("en", "pt_BR"):
            with self.subTest(locale):
                messages = ROOT / "browser" / "shell" / "_locales" / locale / "messages.json"
                words = json.loads(messages.read_text(encoding="utf-8"))
                for code in ("staging-refused", "staging-unproven", "profile-folder-refused", "staging-mounted-inside"):
                    self.assertIn(f"err_{code.replace('-', '_')}", words)

    def test_the_reading_of_settled_decides_the_refusal_not_a_second_look(self):
        """#1132: #settled read the staging path, and #launchChecked looked again to choose between "staging-refused"
        and "migrating". What #settled read, or the helper's code, decides now. A file there moved away while the
        profile's lock was looked at was "migrating" (the second look found nothing): it is the file #settled refused.
        A link left there by a `status` that failed for another reason was "staging-refused" (the second look found the
        link): the helper's code decided, so it is "migrating", whose words do not ask to move what may be the
        protection's own folder."""
        case = self.cases["switch_staged_file_moved_meanwhile"]
        self.assertEqual((case.get("error"), case["helper"]), ("staging-refused", []), case)
        self.assertEqual((case["launched"], case["started"], case["staged"]), (0, [], False), case)
        case = self.cases["switch_staged_refused_then_link"]
        self.assertEqual((case.get("error"), case["helper"]), ("migrating", ["status"]), case)
        self.assertEqual((case["launched"], case["started"]), (0, []), case)
        self.assertEqual(case["logged"], ["Nulavio profiles: interrupted protection storage-failed"], case)

    def test_what_it_answers_is_what_one_reading_decided(self):
        """#1062: switchTo() read the lock state, then handed the launch to the guard, which read it again. A profile
        that locked in between got the unlock page from the guard while switchTo() answered "launched", and the panel
        and Settings said it was opening. One reading decides now, and the answer is what was done with it."""
        case = self.cases["switch_locks_meanwhile"]
        self.assertEqual(
            (case.get("answer"), case["launched"], case["sent"], case["unlockPages"], case["lockReads"]),
            ({"action": "launched"}, 0, WINDOW_SENT, 0, 1),
            case,
        )
        # Never an unlock page the panel did not ask for: a locked profile is said ("locked"), and one whose state
        # cannot be read is a failure, not taken for locked.
        for name in ("switch_locked", "switch_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertNotIn("answer", case)
                self.assertEqual((case["launched"], case["unlockPages"], case["unlockCalls"]), (0, 0, []), case)
        self.assertNotEqual(self.cases["switch_unreadable"]["error"], "locked")

    def test_a_staged_profile_beside_a_live_lock_is_refused_as_the_guard_refuses_it(self):
        """#1062, #1043 review round 3: a staged profile whose lock names a live process and that reads as locked or
        cannot be read is no engine on it, and the guard refuses it ("migrating", no unlock page). switchTo() read the
        lock state itself first and failed with "locked", or with the lock state's own error, before the guard ran."""
        for name in ("switch_staged_open_locked", "switch_staged_open_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("error"), "migrating", case)
                self.assertNotIn("answer", case)
                self.assertEqual((case["helper"], case["staged"]), ([], True), case)
                self.assertEqual((case["launched"], case["sent"], case["started"], case["unlockPages"]), (0, [], [], 0), case)

    def test_a_profile_deleted_while_it_is_settled_is_said_to_be_gone(self):
        """#1062 (comments; routing's #1066 review): the helper's `status` can take a while, and the person can delete
        the profile in Settings meanwhile, or delete it and make another that gets its id. switchTo() then failed with
        "migrating" (`status` failed) or "locked" (it finished) for a profile that is no longer there: "not-found" now,
        and nothing is sent, started or opened for it."""
        for name in ("switch_staged_deleted_refused", "switch_staged_heir_refused", "switch_staged_deleted_finished"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case.get("error"), "not-found", case)
                self.assertNotIn("answer", case)
                self.assertEqual(case["helper"], ["status"], case)
                self.assertEqual((case["launched"], case["sent"], case["started"], case["unlockPages"]), (0, [], [], 0), case)
        # A list that cannot be read confirms nothing: the refusal stays what it was.
        case = self.cases["switch_staged_refused_lookup_fails"]
        self.assertEqual((case.get("error"), case["helper"], case["staged"]), ("migrating", ["status"], True), case)

    def test_a_second_reading_after_an_engine_that_did_not_answer_still_answers_the_panel(self):
        """#1062: an engine taken for open that does not answer is read again; `status` then finishes the protection and
        the profile reads as locked. The panel is told "locked" on that reading too, and no unlock page opens for it."""
        case = self.cases["switch_staged_open_exits_finished"]
        self.assertEqual(case.get("error"), "locked", case)
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual((case["launched"], case["started"], case["unlockPages"], case["unlockCalls"]), (0, [], 0, []), case)


@requires_node
class OneStartInFlightTest(unittest.TestCase):
    """#1093: launches of one closed profile from the engine's menus at nearly the same time each found no engine
    answering (the first was still starting) and each started one. A start now stays in flight for the profile's
    directory until its engine answers or a deadline passes; the launches meanwhile wait for it and are sent there.
    The same with routing's launches beside them: tests/unit/test_routing_open_in.py (OneStartInFlightTest)."""

    MOVED = (*EXPLICIT, "-new-tab", "https://example.org/moved")

    @classmethod
    def setUpClass(cls):
        cls.cases = drive("profiles_launch_driver.mjs", MODULE, ROUTED_FLAG, ROUTE_BY_FLAG)

    def test_moving_two_tabs_to_a_closed_profile_starts_one_engine(self):
        case = self.cases["moved_twice"]
        self.assertEqual(case["started"], [["--profile", "/profiles/other", *self.MOVED]], case)
        self.assertEqual([s["args"] for s in case["sent"]], [list(self.MOVED)], case)
        self.assertEqual((case["started_at"], case["launched"], case["logged"]), ([1, 1], 0, []), case)

    def test_its_window_while_it_starts_is_not_a_second_start(self):
        """Its window alone (the menus' Profiles lists, the profile panel's "Open") through the engine's own
        launchInstance would start a second engine: while a start is in flight it waits for that engine."""
        for name in ("window_while_starting", "switch_while_starting"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["started"], [["--profile", "/profiles/other", *self.MOVED]], case)
                self.assertEqual([s["args"] for s in case["sent"]], [["--profiles-activate"]], case)
                self.assertEqual((case["started_at"], case["launched"], case["logged"]), ([1, 1], 0, []), case)
        self.assertEqual(self.cases["switch_while_starting"]["answers"][1], {"action": "launched"})

    def test_a_start_begun_while_a_launch_checks_the_profile_is_not_started_again(self):
        """#1106: routing's launch reads the lock state again after nothing answered and before it starts an engine
        (sendOrStart's beforeStart). A tab moved to the profile meanwhile starts it: once its check is done, routing's
        launch waits for that engine and is sent there, rather than start a second one."""
        case = self.cases["checked_while_moved_starts"]
        self.assertEqual(case["started"], [["--profile", "/profiles/other", *self.MOVED]], case)
        self.assertEqual([s["args"] for s in case["sent"]], [["--checked"]], case)
        self.assertEqual(case["answers"], ["delivered", "launched"], case)
        self.assertEqual((case["started_at"], case["launched"], case["logged"]), ([1, 1], 0, []), case)

    def test_an_engine_that_never_answers_holds_the_next_launch_until_the_deadline_only(self):
        case = self.cases["moved_twice_never_answers"]
        self.assertEqual(case["started_at"], [1, 1, 2], case)  # after 14 s still one; after the 15 s deadline, two
        self.assertEqual(case["started"], [["--profile", "/profiles/other", *self.MOVED]] * 2, case)
        self.assertEqual((case["sent"], case["launched"], case["logged"]), ([], 0, []), case)

    def test_a_launch_while_its_window_starts_it_is_not_a_second_start(self):
        """#1093 review: its window alone (the menus' Profiles lists, the profile panel's "Open") went through the
        engine's own launchInstance, which starts the engine, and nothing held it as a start in flight: a moved tab,
        its window again or a second "Open" meanwhile found no engine answering and started a second one. Since #1334
        the Shell starts it itself, held as any start of its own."""
        cases = (("moved_while_window_starts", [list(self.MOVED)]), ("window_twice", [ACTIVATE]), ("switch_twice", [ACTIVATE]))
        for name, sent in cases:
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["launched"], 0, case)  # never the engine's own launchInstance
                self.assertEqual((case["started"], case["started_at"]), ([WINDOW_STARTED], [1, 1]), case)
                self.assertEqual([s["args"] for s in case["sent"]], sent, case)
                self.assertEqual(case["logged"], [], case)
        self.assertEqual(self.cases["switch_twice"]["answers"], [{"action": "launched"}] * 2)

    def test_a_window_whose_engine_never_answers_holds_the_next_launch_until_the_deadline_only(self):
        case = self.cases["moved_while_window_never_answers"]
        self.assertEqual(case["started_at"], [1, 1, 2], case)  # after 14 s still one; after the 15 s deadline, two
        self.assertEqual(case["started"], [WINDOW_STARTED, ["--profile", "/profiles/other", *self.MOVED]], case)
        self.assertEqual((case["sent"], case["launched"], case["logged"]), ([], 0, []), case)

    def test_waiting_for_an_engine_that_never_answers_adds_one_blocked_send_at_most(self):
        """#1093 review: a send through the remote service is synchronous, and to an engine that has taken its bus name
        but does not answer it holds the window until D-Bus's timeout (25 s in the driver). The launches that waited
        sent to it every 250 ms, once more when the wait ended and again when read anew: eight such sends for three
        moved tabs. Before #1093 each of the two later tabs made one; now one more for the start in flight, no more."""
        case = self.cases["moved_thrice_stalls"]
        self.assertEqual(len(case["blocked"]), 3, case)
        self.assertEqual(case["answers"], ["launched"] * 3, case)
        self.assertEqual((len(case["started"]), case["sent"], case["logged"]), (3, [], []), case)

    def test_a_profile_deleted_while_a_launch_waits_is_not_started_again(self):
        """#1093 review: a launch whose wait for a start ended without an answer read the profile again from the object
        it began with, beside the old directory only. Deleted meanwhile (its engine had exited), or its id given to a
        new profile elsewhere, it read as a closed plain profile and an engine was started on the old directory, which
        the engine's --profile creates anew: an empty profile outside the group, and switchTo() said "launched"."""
        for name in ("moved_twice_deleted", "moved_twice_heir"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["started"], [["--profile", "/profiles/other", *self.MOVED]], case)
                self.assertEqual(case["started_at"], [1, 1], case)
                self.assertEqual(case["answers"], ["launched", "launched"], case)  # the menus' launch: logged
                self.assertEqual(len(case["logged"]), 1, case)
                self.assertIn("not-found", case["logged"][0], case)
        case = self.cases["switch_while_starting_deleted"]
        self.assertEqual((case["started"], case["sent"]), ([["--profile", "/profiles/other", *self.MOVED]], []), case)
        self.assertEqual(case["launched"], 0, case)  # nor through the engine's own launchInstance
        self.assertEqual(case["answers"], ["launched", {"error": "not-found"}], case)

    def test_a_send_that_fails_slowly_does_not_end_the_wait(self):
        """A loaded bus: the sends fail after 300 ms while the engine starts. The second tab sends less often, still
        waits for that engine and is sent there once it answers; no second engine."""
        case = self.cases["moved_twice_slow_bus"]
        self.assertEqual((case["started_at"], len(case["started"]), case["blocked"]), ([1, 1], 1, []), case)
        self.assertEqual([s["args"] for s in case["sent"]], [list(self.MOVED)], case)

    def test_the_mark_of_an_engine_that_did_not_answer_does_not_outlive_it(self):
        """#1093 review, round 2: a send that failed slowly (an engine holding the bus name and not answering) kept every
        launch quiet while a start was in flight for four times as long, also once that engine was gone: a launch that
        then found nothing at the name started a healthy engine, and a second one sent nothing to it and was told
        "waited" at the 15 s deadline. A send that fails at once (nothing at the name) ends the mark."""
        case = self.cases["stalled_then_healthy"]
        self.assertEqual([(r["answer"], r["after"]) for r in case["stalled"]], [("started", 0), ("waited", 25000)], case)
        self.assertEqual([(r["answer"], r["after"]) for r in case["looked"]], [("started", 0), ("delivered", 500)], case)
        self.assertEqual(([s["args"] for s in case["sent"]], case["started"]), ([["--d"]], 2), case)
        self.assertEqual((len(case["blocked"]), case["logged"]), (1, []), case)

    def test_a_window_that_reaches_its_engine_ends_the_mark_and_one_that_blocks_keeps_it(self):
        """The same mark, that engine answering again: its window from the menus went through the engine's own
        launchInstance, which sends to it first, and was held as a start in flight, so a tab moved there meanwhile was
        held until the deadline (#1093 review, round 2). Since #1334 the window is the Shell's own send, which reaches
        the engine, ends the mark and holds nothing: the tab is sent now. When the window's send blocks, the mark
        stays, the engine it then starts is a start in flight, and the tab sends nothing more to that directory."""
        case = self.cases["stalled_then_window"]
        self.assertEqual([(r["answer"], r["after"]) for r in case["looked"]], [("delivered", 0)], case)
        self.assertEqual([s["args"] for s in case["sent"]], [ACTIVATE, ["--moved"]], case)
        self.assertEqual((case["launched"], case["started"], len(case["blocked"])), (0, 1, 1), case)
        case = self.cases["stalled_window_still_stalls"]
        self.assertEqual([(r["answer"], r["after"]) for r in case["looked"]], [("waited", 15000)], case)
        self.assertEqual(case["sent"], [], case)
        # The second send, and the window's own; the window's start beside the first one's.
        self.assertEqual((case["launched"], case["started"], len(case["blocked"])), (0, 2, 2), case)

    def test_a_window_of_a_running_profile_holds_nothing_once_it_answers(self):
        case = self.cases["moved_after_window_running"]
        self.assertEqual([s["args"] for s in case["sent"]], [ACTIVATE, list(self.MOVED)], case)
        self.assertEqual((case["started"], case["launched"], case["started_at"]), ([], 0, [0]), case)

    def test_a_window_brought_forward_and_then_closed_holds_nothing(self):
        """#1334: its window from the menus' Profiles lists or the panel's "Open" went through the engine's own
        launchInstance, which does not say whether it reached a running engine or started one, so the Shell held a
        start in flight either way. A profile whose window was only brought forward, then closed within 15 s, made
        its next launch (its window, a moved tab, "Open") wait for the deadline before anything started. The window is
        the Shell's own send now: reaching the running engine, it holds nothing, and the next launch starts it."""
        moved = ["--profile", "/profiles/other", *self.MOVED]
        expected = {
            "window_forward_then_closed": (WINDOW_STARTED, "launched"),
            "window_forward_then_moved": (moved, "launched"),
            "switch_forward_then_closed": (WINDOW_STARTED, {"action": "launched"}),
        }
        for name, (started, answer) in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["started_at"], [1, 1], case)  # at once, not after the 15 s
                self.assertEqual(case["forward"], {"sent": WINDOW_SENT, "started": []}, case)  # brought forward
                self.assertEqual((case["started"], case["sent"]), ([started], WINDOW_SENT), case)
                self.assertEqual((case["answers"][1], case["launched"], case["logged"]), (answer, 0, []), case)


@requires_node
class ChooserLaunchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = drive("chooser_launch_driver.mjs", CHOOSER)

    def test_a_person_s_chooser_starts_a_plain_profile_and_asks_for_a_locked_one_s_secret(self):
        self.assertEqual(self.cases["plain"]["answer"], True)
        self.assertEqual(self.cases["plain"]["dialogs"], [])
        locked = self.cases["locked"]
        self.assertEqual(locked["helper"], ["status"])
        self.assertEqual(locked["dialogs"], [{"headline": "nulavio-chooser-headline", "password": True}])
        self.assertEqual(locked["answer"], False)  # the person went back

    def test_in_an_engine_an_agent_drives_the_chooser_refuses_before_it_reads_or_unlocks_anything(self):
        """Patch 0011 runs beforeLaunch before the engine's guarded launchInstance: a locked profile would be unlocked
        there and then left without an engine. Refused first, whatever the profile's lock state, with a notice."""
        for name in ("agent_plain", "agent_locked"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["answer"], False, case)
                self.assertEqual(case["reads"], 0, case)
                self.assertEqual(case["helper"], [], case)
                self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-agent-headline", "password": False}], case)
                self.assertEqual(case["logged"], ["Nulavio chooser: launch agent-window"], case)

    def test_an_unlocked_profile_with_nothing_staged_starts_without_the_vault_s_tools(self):
        case = self.cases["unlocked"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        # #1108: from a running profile's chooser the launch goes to the engine's launchInstance, which the Shell's
        # menus guard and hold there; a hold here would keep theirs from the lock.
        self.assertEqual(case["holds"], 0, case)
        # At start-up the tools hold it; without them it starts unheld, as before.
        case = self.cases["startup_unlocked_no_tools"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["holds"]), (True, [], [], 1), case)

    def test_at_start_up_an_unlocked_profile_is_held_before_the_engine_starts_it(self):
        """#1108: at start-up the chooser answers and the engine starts the profile itself, with nothing of the Shell in
        between. An auto-lock watcher that unmounted the volume in that moment left the engine the bare, read-only
        folder. The Vault's tools now hold the profile, under the state lock the watcher unmounts under, before the
        chooser answers; a plain profile is not held."""
        case = self.cases["startup_unlocked"]
        self.assertEqual((case["answer"], case["holds"], case["dialogs"], case["logged"]), (True, 1, [], []), case)
        case = self.cases["startup_plain"]
        self.assertEqual((case["answer"], case["holds"]), (True, 0), case)
        case = self.cases["startup_locked_unlocked"]
        self.assertEqual((case["answer"], case["helper"], case["holds"]), (True, ["status", "unlock"], 1), case)

    def test_at_start_up_a_profile_the_watcher_unmounts_after_the_chooser_s_look_is_asked_for_as_locked(self):
        """#1108: the watcher unmounts the volume just after the chooser read it as open (here, as its read of the mount
        table returns). On main the chooser answered true and the engine started on the bare folder. The hold reads it
        as locked, and the chooser asks for its secret as for a locked profile; once unlocked there it is held, and
        started."""
        asked = [{"headline": "nulavio-chooser-headline", "password": True}]
        case = self.cases["startup_unlocked_unmounted"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["holds"]), (False, ["status"], asked, 1), case)
        self.assertEqual(case["logged"], ["Nulavio chooser: locked before its start locked"], case)
        case = self.cases["startup_unlocked_unmounted_unlocked_again"]
        self.assertEqual((case["answer"], case["helper"], case["holds"]), (True, ["status", "unlock"], 2), case)
        self.assertEqual(case["dialogs"], asked, case)

    def test_at_start_up_a_hold_that_is_refused_says_why_and_starts_nothing(self):
        """#1108: another change to the profile (or the watcher's own unmount) holding the state lock past the hold's
        wait gets words of its own; so do tools that did not answer, which were said to be missing before (#1464); any
        other refusal is said as an unexpected error. A profile unlocked here whose volume is gone again by its hold is
        said to have locked again."""
        for name, headline in (
            ("startup_unlocked_busy", "busy-headline"),
            ("startup_unlocked_helper_failed", "helper-failed-headline"),
            ("startup_unlocked_failed", "unread-headline"),
        ):
            with self.subTest(name):
                case = self.cases[name]
                notice = [{"headline": f"nulavio-chooser-{headline}", "password": False}]
                self.assertEqual((case["answer"], case["dialogs"], case["holds"]), (False, notice, 1), case)
        case = self.cases["startup_unlocked_busy"]
        self.assertEqual(case["described"][0]["description"], "nulavio-chooser-busy", case)
        case = self.cases["startup_unlocked_helper_failed"]
        self.assertEqual(case["described"][0]["description"], "nulavio-chooser-helper-failed", case)
        case = self.cases["startup_locked_unlocked_gone_again"]
        said = {"headline": "nulavio-chooser-headline", "password": False}
        self.assertEqual((case["answer"], case["dialogs"][-1], case["holds"]), (False, said, 1), case)
        self.assertEqual(case["described"][-1]["description"], "nulavio-chooser-locked-again", case)

    def test_at_start_up_a_hold_refused_for_a_mount_inside_the_staged_folder_gets_the_notice_that_names_it(self):
        """#1532: the hold before the engine starts (#1108) settles the profile too, and meets a file system mounted at
        a folder inside the staged folder there when it came after the chooser's look. Its "storage-failed" was said as
        an unexpected error; the helper says the entry and what it is beside it now, NulavioVault's helper says it as
        "staging-mounted-inside", and the chooser shows the notice that names the staged folder and says to move
        nothing, as for the same refusal met by its `status` (#1493). Nothing is started."""
        case = self.cases["startup_unlocked_mounted_inside"]
        headline = "nulavio-chooser-staging-mounted-inside-headline"
        self.assertEqual((case["answer"], case["holds"]), (False, 1), case)
        self.assertEqual(case["dialogs"], [{"headline": headline, "password": False}], case)
        args = [f["args"] for f in case["formatted"] if f["id"] == "nulavio-chooser-staging-mounted-inside"]
        self.assertEqual(args, [{"entry": "/profiles/other.plaintext-migrating", "folder": "/profiles/other"}], case)

    def test_the_mount_table_is_read_with_a_bound_and_one_past_it_is_not_taken_as_read(self):
        """#1080: /proc's files stat as empty, and without maxBytes the engine reads no more than that, so the chooser
        never saw a volume mounted and took every unlocked profile for a locked one (the driver reads as the engine does
        now). A busy table is read in full; one that fills the bound may have been cut short: the profile's state is
        then not known, and it is not started, as any profile whose state cannot be read."""
        case = self.cases["unlocked_busy_table"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        case = self.cases["unlocked_table_past_bound"]
        self.assertEqual(case["helper"], [], case)
        unread = [{"headline": "nulavio-chooser-unread-headline", "password": False}]
        self.assertEqual((case["answer"], case["dialogs"]), (False, unread), case)

    def test_another_file_system_at_the_folder_is_never_taken_for_the_open_volume(self):
        """#1096 review: with the mount table read, any mount at P with a copy of the volume's record read as unlocked,
        and the profile started on it. As `nulavio run` (mount_kinds, #984): unlocked only with a gocryptfs volume alone
        at P; another file system there, alone, over the volume or under it, is not started and not handed to the
        helper. The card still counts the profile as a protected one, without a lock, as for a table that fills the
        bound, so the start-up checkbox does not become a choice again."""
        unread = [{"headline": "nulavio-chooser-unread-headline", "password": False}]
        for name in ("unlocked_foreign", "unlocked_foreign_over_volume", "unlocked_foreign_under_volume"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, [], unread), case)
        self.assertEqual(self.cases["cards_unlocked"]["states"], {"other": {"protected": True, "locked": False, "label": None}})
        self.assertEqual(self.cases["cards_unlocked"]["mustChoose"], "nulavio-chooser-must-choose")
        for name in ("cards_table_past_bound", "cards_foreign"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["states"], {"other": {"protected": True, "locked": None, "label": None}}, case)
                self.assertEqual(case["mustChoose"], "nulavio-chooser-must-choose", case)
                self.assertEqual(case["reads"], 1, case)  # the files are read once: the card is from one look

    def test_the_launcher_s_rule_for_the_volume_seen_at_the_folder_is_the_chooser_s(self):
        """#1495, after #992: the launcher takes a volume at P for the open profile only when it is the mount a handle on
        P reaches (its mnt_id in /proc/self/fdinfo), serves the whole volume (mount root "/") and has no other row of
        the whole volume under it at P; `status` reads anything else as covered or another file system there, and
        `nulavio run`, the Bridge and an unlock refuse it. The chooser read the table's last uncovered row at P alone,
        so a bind mount of one of the volume's folders (alone or over the volume), the whole volume bind-mounted over
        itself (#1096 review, round 3, had it open, as the launcher did then) and a volume hidden by a file system
        mounted over the parent folder read as open, and without the Vault's tools (whose hold refuses them) the
        profile was started on them. Now each is not started and not handed to the helper, as
        another file system at P, and its card shows a protected profile without a lock. So is a handle that reached a
        row covered since, one whose mount cannot be read, and one that cannot be taken."""
        unread = [{"headline": "nulavio-chooser-unread-headline", "password": False}]
        for name in (
            "unlocked_folder_bind",
            "unlocked_folder_bind_over_volume",
            "unlocked_volume_over_itself",
            "unlocked_hidden_above",
            "unlocked_reached_covered",
            "unlocked_reach_unread",
            "unlocked_no_handle",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, [], unread), case)
                self.assertEqual(case["logged"], ["Nulavio chooser: lock state Error: its folder could not be checked"], case)
                self.assertEqual(case["leaked"], 0, case)
        case = self.cases["cards_volume_over_itself"]
        self.assertEqual(case["states"], {"other": {"protected": True, "locked": None, "label": None}}, case)
        self.assertEqual(case["mustChoose"], "nulavio-chooser-must-choose", case)
        # The volume alone at P, the one reached: open. The handle is taken on P (its links followed, as the table names
        # it) with O_PATH | O_CLOEXEC before the table is read, as the launcher's _look_at_mountpoint() takes it: a mount
        # made after the handle was taken is in the table and is not what it reached. It is let go only once the table is
        # read (the launcher lets its own go before), so the id it reached cannot be freed and reused meanwhile.
        case = self.cases["unlocked"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["logged"]), (True, [], [], []), case)
        self.assertEqual(case["handles"], [{"path": "/profiles/other", "flags": 0o12000000, "mode": 0}], case)
        self.assertEqual(case["events"], ["open", "fdinfo", "table", "close"], case)
        self.assertEqual(case["leaked"], 0, case)
        case = self.cases["unlocked_linked_parent_resolved"]
        self.assertEqual(case["handles"][0]["path"], "/data/profiles/other", case)
        # Two peers of the volume at P (a folder above P bind-mounted over itself on a shared mount tree): neither is
        # under the other, and the one a lookup of P reaches is open, though it is not the table's last row.
        case = self.cases["unlocked_volume_peers"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["logged"]), (True, [], [], []), case)
        for name, case in self.cases.items():
            if "leaked" in case:
                with self.subTest(name):
                    self.assertEqual(case["leaked"], 0, case)  # every handle on P is let go

    def test_another_encrypted_folder_s_volume_at_the_folder_is_never_taken_for_the_open_profile(self):
        """#1455: the chooser took any gocryptfs volume alone at P for the profile's open volume, by the mount table's
        type field alone, so a volume of another encrypted folder there (another profile's, any other gocryptfs
        folder) with a copy of the volume's record in it was started, and the engine wrote into it. As the launcher's
        own_volume_refusal (#801) and mount_kinds (#1438): only the volume seen at P, served from this profile's own
        P.vault/cipher, is open. Another one alone there, or over the profile's own, is not started and not handed to
        the helper, as another file system at P; under the profile's own it is hidden, and the profile is open. The
        card still counts the profile as a protected one, without a lock."""
        unread = [{"headline": "nulavio-chooser-unread-headline", "password": False}]
        for name in (
            "unlocked_foreign_volume",
            "unlocked_foreign_volume_over_own",
            "unlocked_sibling_volume",
            "unlocked_linked_parent_foreign",
            "unlocked_spaced_foreign_volume",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, [], unread), case)
                self.assertEqual(case["logged"], ["Nulavio chooser: lock state Error: its folder could not be checked"], case)
        case = self.cases["cards_foreign_volume"]
        self.assertEqual(case["states"], {"other": {"protected": True, "locked": None, "label": None}}, case)
        self.assertEqual(case["mustChoose"], "nulavio-chooser-must-choose", case)
        # The profile's own volume seen at P, whatever is under it, and named with its parent folder as given or
        # resolved (gocryptfs keeps the path it was given): open, as the launcher's _own_source() reads it.
        for name in ("unlocked_foreign_volume_under_own", "unlocked_linked_parent_as_given", "unlocked_linked_parent_resolved"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["logged"]), (True, [], [], []), case)

    def test_the_chooser_reads_every_shared_mount_layout_as_the_launcher_does(self):
        """#1513: the chooser's mounted() is a port of the launcher's #992 rule (#1495), and each side had fixtures of
        its own, so a change to one could pass its own tests while the other kept the old reading. Every layout of
        tests/lib/mount_layouts.json, which test_vault_storage.py checks own_volume_refusal() against too, is read here
        as the cards read it for a profile whose files read as unlocked: open is unlocked, "not open" locked, and
        refused (mounted() threw) a protected profile without a lock."""
        layouts = json.loads(MOUNT_LAYOUTS.read_text(encoding="utf-8"))["layouts"]
        self.assertGreater(len(layouts), 0)
        self.assertEqual(sorted(self.cases["layouts"]), sorted(layout["name"] for layout in layouts))  # none dropped
        cards = {
            "open": {"protected": True, "locked": False, "label": None},
            "not open": {"protected": True, "locked": True, "label": "nulavio-chooser-locked"},
            "refused": {"protected": True, "locked": None, "label": None},
        }
        for layout in layouts:
            verdict = layout.get("differs", {}).get("chooser", layout["verdict"])
            with self.subTest(layout["name"], verdict=verdict):
                self.assertIn(verdict, cards)
                case = self.cases["layouts"][layout["name"]]
                self.assertEqual(case["states"], {"other": cards[verdict]}, case)
                self.assertEqual(case["reads"], 1, case)
                self.assertEqual(case["leaked"], 0, case)
                if verdict == "refused":
                    self.assertIsNotNone(case["reason"], case)  # mounted() itself refused it
                    self.assertEqual(case["logged"], ["Nulavio chooser: lock state Error: its folder could not be checked"], case)
                else:
                    self.assertEqual((case["reason"], case["logged"]), (None, []), case)

    def test_a_folder_whose_name_has_a_space_is_found_and_settled_where_it_is(self):
        """#1096 review, round 3: the mount table escapes a space in a mount point (\\040); the driver wrote it raw, and
        put the staging folder beside the usual profile whatever the case's path. An unlocked profile there starts, and
        a staged one is handed to the helper."""
        case = self.cases["unlocked_spaced"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        case = self.cases["staged_spaced_refused"]
        self.assertEqual(case["helper"], ["status"], case)
        migrating = [{"headline": "nulavio-chooser-migrating-headline", "password": False}]
        self.assertEqual((case["answer"], case["dialogs"], case["staged"]), (False, migrating, True), case)

    def test_a_mount_table_that_cannot_be_read_leaves_a_protected_profile_protected(self):
        """#1096 review, round 2: a read of the mount table that fails (the engine's rejection, with no word of the
        profile) dropped the profile from the cards, as one whose files could not be read, so a group of protected
        profiles could have the start-up checkbox turned off. Its files said it is protected: it stays so, its lock
        state unknown, and it is not started."""
        case = self.cases["cards_table_unreadable"]
        self.assertEqual(case["states"], {"other": {"protected": True, "locked": None, "label": None}}, case)
        self.assertEqual(case["mustChoose"], "nulavio-chooser-must-choose", case)
        case = self.cases["unlocked_table_unreadable"]
        unread = [{"headline": "nulavio-chooser-unread-headline", "password": False}]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, [], unread), case)

    def test_the_mount_table_is_compared_byte_for_byte_as_the_launcher_does(self):
        """#1096 review, round 2: decoded with replacement, a name whose byte is not UTF-8 read as one with U+FFFD in
        its place. Byte for byte, as the launcher's os.fsdecode: a tmpfs at that other folder does not stop the
        profile's open volume from being started, and a volume there does not make the profile read as open, so it
        is asked for its secret."""
        case = self.cases["unlocked_twin_other"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        case = self.cases["unlocked_twin_volume"]
        self.assertEqual(case["helper"], ["status"], case)
        asked = [{"headline": "nulavio-chooser-headline", "password": True}]
        self.assertEqual((case["answer"], case["dialogs"]), (False, asked), case)

    def test_an_interrupted_protection_is_settled_by_the_helper_before_the_profile_starts(self):
        """#1023: with `P.plaintext-migrating` beside it, a profile that reads as plain (stopped before `P.vault` was
        written) or as unlocked (a launcher killed during the copy, its volume still mounted at P) went straight to the
        engine. The helper's `status` settles the protection first; once undone, the profile is read again and starts."""
        for name in ("staged_plain_undone", "staged_unlocked_undone"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["helper"], ["status"], case)
                self.assertFalse(case["staged"], case)
                self.assertEqual((case["answer"], case["dialogs"]), (True, []), case)

    def test_an_interrupted_protection_the_helper_does_not_settle_is_never_started(self):
        """Left as it was (another run holds the protection's lock), refused (another file system at P) or with the
        Vault's tools missing: a notice, and no engine on P or on the half-copied volume."""
        migrating = [{"headline": "nulavio-chooser-migrating-headline", "password": False}]
        expected = {
            "staged_plain_running": migrating,
            "staged_unlocked_running": migrating,
            "staged_plain_refused": migrating,
            "staged_unlocked_refused": migrating,
            "staged_tools_missing": [{"headline": "nulavio-chooser-unavailable-headline", "password": False}],
        }
        for name, dialogs in expected.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["helper"], ["status"], case)
                self.assertEqual((case["answer"], case["dialogs"]), (False, dialogs), case)
                self.assertTrue(case["staged"], case)

    def test_a_protection_stopped_before_its_key_file_was_written_is_settled_too(self):
        """#1028 review: `P.vault` made, its key file not yet written, the files in staging. The lock state cannot be read
        there, and the chooser refused before it looked for staging, every time; staging is looked for first now."""
        case = self.cases["staged_keyless_undone"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual((case["answer"], case["dialogs"]), (True, []), case)

    def test_a_protection_that_finishes_while_the_chooser_looks_never_starts_the_locked_folder(self):
        """#1028 review: read as unlocked (the copy's volume mounted), then finished (unmounted, staging removed) before
        staging was looked for, the profile started on its locked folder. Finished during `status`, the stale unlocked
        answer then sent the person back as unreadable: the profile is read again and its secret asked for."""
        case = self.cases["staged_unlocked_finished_on_read"]
        self.assertEqual(case["answer"], False, case)
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-migrating-headline", "password": False}], case)
        case = self.cases["staged_unlocked_finished_meanwhile"]
        self.assertEqual((case["helper"], case["staged"]), (["status", "status"], False), case)
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-headline", "password": True}], case)
        self.assertEqual(case["answer"], False, case)  # the person went back

    def test_a_staged_profile_that_is_already_open_is_reused_without_the_helper(self):
        """#1028 review, round 2: with the profile open already (the Shell's menus started it, #1033), `status` undid the
        protection under the live engine: it unmounted and deleted P and lost what the session wrote. On main the click
        only reused the instance; it does so again, and the helper is not asked. A lock left by a crash is no engine."""
        case = self.cases["staged_plain_open"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        self.assertTrue(case["staged"], case)
        case = self.cases["staged_plain_stale_lock"]
        self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
        self.assertEqual((case["answer"], case["dialogs"]), (True, []), case)
        for name in ("staged_file_open", "staged_unreadable_open"):
            case = self.cases[name]
            self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, [], []), case)
        # Only the staged step is skipped: read as locked, it is asked for its secret as on main.
        case = self.cases["staged_locked_open"]
        self.assertEqual(case["helper"], ["status"], case)
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-headline", "password": True}], case)
        self.assertEqual(case["answer"], False, case)  # the person went back

    def test_a_live_process_that_is_not_the_profile_s_engine_is_no_open_profile(self):
        """#1052: the chooser took any live process its lock named for the profile's engine, and started a staged
        profile without settling it (on the half-copied files) when that process was not its engine. Read as the
        launcher reads it (NulavioEngineLock): a process that got the crashed engine's PID (not an engine, an engine of
        another profile, a browser's child process) or an engine not reaped yet is none, and the profile is settled
        first. What may be its engine is still reused as it is: a leader whose other threads run, an engine started
        with no profile in its command line, a wrapper on this profile."""
        for name in (
            "staged_plain_reused_pid",
            "staged_plain_other_profile",
            "staged_plain_content_process",
            "staged_plain_zombie",
            "staged_unlocked_zombie",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, ["status"], False, []), case
                )
        for name in ("staged_plain_zombie_leader", "staged_plain_unnamed_engine", "staged_plain_wrapper"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, [], True, []), case)

    def test_what_the_command_line_cannot_tell_keeps_the_engine_and_what_is_gone_is_not(self):
        """#1074 review. Kept for the engine, as the launcher keeps it: an engine whose command line names another
        profile whose own lock does not name it (a link it was started through that leads elsewhere now, a restart
        onto this profile), one installed in a folder whose name holds " -contentproc ", a wrapper whose command line
        is longer than the bound read (cut, it hid the profile), an engine whose profile argument is not UTF-8 (decoded
        with a stand-in character it named another folder), and a later process whose lock's time cannot be read. Not
        kept: the engine reaped while it was read (it was kept, and the staged profile started unsettled)."""
        for name in (
            "staged_plain_retargeted",
            "staged_plain_install_path",
            "staged_plain_long_wrapper",
            "staged_plain_lossy",
            "staged_plain_lock_time_unread",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, [], True, []), case)
        case = self.cases["staged_plain_reaped"]
        self.assertEqual((case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, ["status"], False, []), case)

    def test_only_positive_evidence_makes_a_live_process_another_one(self):
        """#1074 review, round 2: what made a live process no engine of this profile was the absence of something, and a
        live engine read so had its staged profile settled (the launcher's undo) under it. Kept now:
        - an engine run with no argument by a path holding " -contentproc " that is not its executable's path (a
          relative one, one an update removed), taken for a fork server's child; a child's one string starts with its
          own executable's path (the engine starts its children by it), and is no file;
        - an engine whose command line names another profile whose lock names its PID but was made before it started
          (a stale lock of the crashed process that had that PID);
        - an executable of another name on this profile by `--profile=<folder>`;
        - a Firefox on its default profile whose executable an update replaced, beside a file named "firefox (deleted)".
          The Shell cannot tell it from that file's own process (its file APIs give no file identity), so an executable
          whose own name ends in " (deleted)" is kept too: it was settled in round 1;
        - an engine whose second argument is U+FEFF then "-contentproc" (decoded per argument, the mark was dropped);
        - round 3: an engine whose command line names another profile whose stale lock naming its PID is replaced, just
          after that PID is read, by a recent one naming another PID: the PID of one with the time of the other. That
          case pins the order (time read before the PID);
        - round 4: the other way round, a recent lock naming another PID replaced, just after its time is read, by a
          stale one naming this PID. That case pins the second read of the time, after the PID;
        - round 3 of OpenCodeReview: an engine run with no argument by a file named as a fork server's child's title,
          removed since: the same one string, but the process ran exec (no PF_FORKNOEXEC), as no child does.
        A fork server's child is still none."""
        for name in (
            "staged_plain_relative_title",
            "staged_plain_removed_title",
            "staged_plain_title_file",
            "staged_plain_title_exec",
            "staged_plain_stale_other",
            "staged_plain_replaced_other",
            "staged_plain_replaced_early_other",
            "staged_plain_custom_inline",
            "staged_plain_deleted_beside_literal",
            "staged_plain_literal_deleted",
            "staged_plain_bom",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, [], True, []), case)
        # A fork server's child, with a short title and with a whole one (#1448 review: an entry of it is longer than a
        # file's name can be, which is no file either), the engine program's folders there.
        for name in ("staged_plain_fork_child", "staged_plain_fork_child_whole_title"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, ["status"], False, []), case
                )

    def test_another_executable_is_dropped_only_when_it_names_no_profile_and_reads_whole(self):
        """#1074 review, round 4. On main the Shell took any live process for the engine. Another executable (a renamed
        engine, a wrapper) that started after the lock stays the engine now unless it shows it is not this profile's:
        kept when an argument is not UTF-8 (an alias of P whose name has such a byte), when it spells P another way
        (`P/.`, `P/`, a link to P, P as a bare argument), and when it names another profile (that profile may be P under
        a link). Kept, the chooser reuses the staged profile as it is, as main did. Only one that names no profile,
        every argument decoded, is a later process, and the staged profile is settled: a dangling `--profile` names
        none."""
        for name in (
            "staged_plain_renamed_lossy",
            "staged_plain_renamed_dot",
            "staged_plain_renamed_slash",
            "staged_plain_renamed_link",
            "staged_plain_renamed_other",
            "staged_plain_renamed_positional",
        ):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, [], True, []), case)
        for name in ("staged_plain_renamed_no_profile", "staged_plain_renamed_dangling"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(
                    (case["answer"], case["helper"], case["staged"], case["dialogs"]), (True, ["status"], False, []), case
                )

    def test_an_unfinished_copy_s_volume_is_never_started_on_a_lock_that_names_a_live_process(self):
        """#1096 review, round 3: read as unlocked beside staging, P is the protection's copy, still mounted. A lock
        copied into it from a crashed engine whose PID another process got (#1052) read as an open engine, and once the
        mount table was read the chooser started the engine on the unfinished volume, whose undo would later drop what
        it wrote. On main the table read as empty, so the profile went to the helper, which tells an engine from a
        reused PID (Profile.running_pid). It goes there again: refused while an engine has it open, undone otherwise.
        With #1074 the Shell reads the lock as the launcher does, but it still keeps for the engine what it cannot tell
        apart (an executable named "firefox (deleted)", say, which only the launcher's stat tells from a replaced
        engine): such a profile still goes to the helper, never reused on the unfinished volume."""
        case = self.cases["staged_unlocked_open"]
        self.assertEqual(case["helper"], ["status"], case)
        migrating = [{"headline": "nulavio-chooser-migrating-headline", "password": False}]
        self.assertEqual((case["answer"], case["dialogs"], case["staged"]), (False, migrating, True), case)
        for name in ("staged_unlocked_reused_pid", "staged_unlocked_kept_by_the_shell"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["helper"], case["staged"]), (["status"], False), case)
                self.assertEqual((case["answer"], case["dialogs"]), (True, []), case)

    def test_anything_but_a_folder_at_the_staging_path_is_refused_without_the_helper(self):
        """#1028 review: the helper's undo takes what is at `P.plaintext-migrating` for the profile's files, deletes P and
        renames it there. A file or a link there is not a protection's: refused with the notice, the helper not asked.
        A link that leads nowhere is one too, read with lstat as the launcher reads it (#1032), and so is an entry whose
        look-up fails (EIO): only "not found" is nothing there (#1068 review, round 1)."""
        for name in ("staged_file", "staged_link", "staged_dangling", "staged_unreadable"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["reads"]), (False, [], 0), case)
                # #1069: a file or a link is said as such, for the person to move it away; an entry that cannot be
                # looked up may be the protection's own folder, and keeps the notice of an unfinished protection.
                headline = "migrating" if name == "staged_unreadable" else "staging-refused"
                self.assertEqual(case["dialogs"], [{"headline": f"nulavio-chooser-{headline}-headline", "password": False}], case)
                self.assertTrue(case["staged"], case)

    def test_a_folder_the_helper_refuses_as_no_protections_is_said_as_a_file_or_a_link_is(self):
        """#1069: the chooser reads another user's folder, or a file system mounted there, as a folder, and asks the
        helper, which refuses it ("staging-refused"): the same notice as for a file or a link, not "migrating"."""
        case = self.cases["staged_folder_not_a_protections"]
        self.assertEqual((case["answer"], case["helper"], case["reads"], case["staged"]), (False, ["status"], 0, True), case)
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-staging-refused-headline", "password": False}], case)

    def test_a_folder_whose_records_match_gets_the_notice_that_says_to_keep_both(self):
        """#1206 review, round 3: a staged folder whose records match this profile's protection, beside a protected copy
        that cannot be shown to be complete ("staging-unproven"), may be the only copy that opens: not the notice that
        says it was not recognized and to move it away, nor the one that says to try again in a moment."""
        case = self.cases["staged_folder_unproven"]
        self.assertEqual((case["answer"], case["helper"], case["reads"], case["staged"]), (False, ["status"], 0, True), case)
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-staging-unproven-headline", "password": False}], case)

    def test_a_folder_beside_a_refused_profile_folder_gets_the_notice_that_names_that_folder(self):
        """#1192: the helper refuses a folder at the staging path when the profile's own folder is a file, a link or
        another user's empty folder ("profile-folder-refused"). Moving the entry away is no fix there, so neither the
        notice that says to move it away nor the one that says to try again in a moment: one of its own, which names
        the profile's folder and the entry, each written out as the entry is (#1164)."""
        case = self.cases["staged_folder_profile_folder_refused"]
        self.assertEqual((case["answer"], case["helper"], case["reads"], case["staged"]), (False, ["status"], 0, True), case)
        headline = "nulavio-chooser-profile-folder-refused-headline"
        self.assertEqual(case["dialogs"], [{"headline": headline, "password": False}], case)
        args = [f["args"] for f in case["formatted"] if f["id"] == "nulavio-chooser-profile-folder-refused"]
        self.assertEqual(args, [{"entry": "/profiles/other.plaintext-migrating", "folder": "/profiles/other"}], case)
        case = self.cases["staged_folder_profile_folder_refused_bidi"]
        args = [f["args"] for f in case["formatted"] if f["id"] == "nulavio-chooser-profile-folder-refused"]
        written = "/home/me/data\\u202eatad/other"
        self.assertEqual(args, [{"entry": f"{written}.plaintext-migrating", "folder": written}], case)

    def test_a_folder_with_a_file_system_mounted_inside_it_gets_the_notice_that_names_it(self):
        """#1493: the helper refuses a staged folder with a file system mounted at a folder inside it as
        "storage-failed" (#991), which the chooser said as "migrating" (try again in a moment), naming neither that
        folder nor what to do; NulavioVault's helper says it as "staging-mounted-inside" now, from what the helper says
        beside it. Its notice names the entry, and nothing is unlocked or started. Any other "storage-failed" there
        stays "migrating" (staged_plain_refused)."""
        case = self.cases["staged_folder_mounted_inside"]
        self.assertEqual((case["answer"], case["helper"], case["reads"], case["staged"]), (False, ["status"], 0, True), case)
        headline = "nulavio-chooser-staging-mounted-inside-headline"
        self.assertEqual(case["dialogs"], [{"headline": headline, "password": False}], case)
        args = [f["args"] for f in case["formatted"] if f["id"] == "nulavio-chooser-staging-mounted-inside"]
        self.assertEqual(args, [{"entry": "/profiles/other.plaintext-migrating", "folder": "/profiles/other"}], case)

    def test_a_staging_refusal_met_by_the_locked_profile_s_status_gets_its_notice(self):
        """#1132: an entry at the staging path that came after the chooser's own look (a restore writing it meanwhile)
        is refused by the helper's `status` for the locked profile. That handler said "unexpected"; it shows the notice
        of the helper's code now, as for one the chooser read itself, and nothing is unlocked or started."""
        kinds = {
            "locked_staging_refused": "staging-refused",
            "locked_staging_unproven": "staging-unproven",
            "locked_profile_folder_refused": "profile-folder-refused",
            "locked_staging_mounted_inside": "staging-mounted-inside",
        }
        for name, kind in kinds.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"]), (False, ["status"]), case)
                self.assertEqual(case["dialogs"], [{"headline": f"nulavio-chooser-{kind}-headline", "password": False}], case)
                args = [f["args"] for f in case["formatted"] if f["id"] == f"nulavio-chooser-{kind}"]
                self.assertEqual(args, [{"entry": "/profiles/other.plaintext-migrating", "folder": "/profiles/other"}], case)

    def test_a_staging_refusal_met_by_the_unlock_step_replaces_the_step_with_its_notice(self):
        """#1132: the unlock step's `unlock`, refused at the staging path while the step was up, said "unexpected" under
        the password field. The step is closed now and the notice of the helper's code shown in its place: one dialog at
        a time, nothing left up behind it, and the launch is not made. Any other refusal stays in the step, as before."""
        unlock = {"headline": "nulavio-chooser-headline", "password": True}
        kinds = {
            "unlock_staging_refused": "staging-refused",
            "unlock_staging_unproven": "staging-unproven",
            "unlock_profile_folder_refused": "profile-folder-refused",
            "unlock_staging_mounted_inside": "staging-mounted-inside",
        }
        for name, kind in kinds.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"]), (False, ["status", "unlock"]), case)
                notice = {"headline": f"nulavio-chooser-{kind}-headline", "password": False}
                self.assertEqual(case["dialogs"], [unlock, notice], case)
                self.assertEqual((case["beneath"], case["leftOpen"]), ([[], []], []), case)
                args = [f["args"] for f in case["formatted"] if f["id"] == f"nulavio-chooser-{kind}"]
                self.assertEqual(args, [{"entry": "/profiles/other.plaintext-migrating", "folder": "/profiles/other"}], case)
        case = self.cases["unlock_refused_otherwise"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status", "unlock"], [unlock]), case)
        self.assertEqual(case["leftOpen"], ["nulavio-chooser-headline"], case)

    def test_open_after_an_unlock_note_says_an_unread_lock_state_and_never_asks_again(self):
        """#1099: after an unlock that settled a recovery code replacement (#187), the note's "Open" reads the lock
        state again, and took any error of that reading for "locked": the step said "locked again" and asked for the
        secret a second time, for a profile not known to be locked (a mount table that cannot be read, fills its bound,
        or has another file system at the folder). That is an error now, said as one: "could not be read" in the step,
        no field to type a secret in, only "Back", and nothing is started; so is a profile whose files read as plain by
        then. Still unlocked, it opens; locked again meanwhile, the step is offered again, with the note after its
        words (#1398): it dropped the note, the one place that says which recovery code opens the profile now, and its
        step to record the change, and the next unlock does not repeat them once the replacement is finished or
        undone."""
        note = {"headline": "nulavio-chooser-headline", "password": True}
        case = self.cases["note_open"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (True, ["status", "unlock"], [note]), case)
        self.assertEqual((case["reopened"], case["leftOpen"]), ([], []), case)  # opened at once, nothing left up
        again = {
            "headline": "nulavio-chooser-headline",
            "level": "warn",
            "password": True,
            "recovery": False,
            "submit": True,
            "back": True,
        }
        locked_again = {
            "note_locked_again": "nulavio-chooser-locked-again nulavio-chooser-recovery-finished",
            "note_undone_unrecorded_locked_again": (
                "nulavio-chooser-locked-again nulavio-chooser-recovery-undone nulavio-chooser-not-recorded"
            ),
        }
        for name, status in locked_again.items():
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status", "unlock"], [note]), case)
                self.assertEqual(case["reopened"], [{**again, "status": status}], case)
        # The error comes first in the step's status line and the note stays after it (#1099 review): what the note
        # says of the replacement still holds, so never "unexpected", whose "Nothing was changed" would not say it.
        unread = {
            "headline": "nulavio-chooser-unread-headline",
            "status": "nulavio-chooser-open-unread nulavio-chooser-recovery-finished",
            "level": "error",
            "password": False,
            "recovery": False,
            "submit": False,
            "back": True,
        }
        for name in ("note_table_unreadable", "note_table_past_bound", "note_foreign", "note_foreign_volume"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status", "unlock"], [note]), case)
                self.assertEqual(case["reopened"], [unread], case)
                self.assertEqual(case["leftOpen"], ["nulavio-chooser-unread-headline"], case)  # closed by "Back" alone
                self.assertIn("Nulavio chooser: lock state Error: its folder could not be checked", case["logged"], case)
        # Read as plain by then: not locked either, so not asked again; nothing to log, the reading did not fail.
        case = self.cases["note_plain"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status", "unlock"], [note]), case)
        self.assertEqual((case["reopened"], case["logged"]), ([unread], []), case)
        # Whatever the note said, and its "not recorded" with its step to record the change, stay too.
        case = self.cases["note_undone_unrecorded_unread"]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status", "unlock"], [note]), case)
        status = "nulavio-chooser-open-unread nulavio-chooser-recovery-undone nulavio-chooser-not-recorded"
        self.assertEqual(case["reopened"], [{**unread, "status": status}], case)

    def test_the_words_for_an_unread_lock_state_after_a_settled_replacement(self):
        """#1099 review: the error that replaces a note's "Open" says the profile was not opened and why, in both
        locales, and never that nothing was changed: the note after it says what the unlock settled."""
        said = {"en-US": ("did not open it", "still unlocked"), "pt-BR": ("não o abriu", "ainda está desbloqueado")}
        for locale, words in said.items():
            with self.subTest(locale):
                text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
                values = dict(line.split(" = ", 1) for line in text.splitlines() if line.startswith("nulavio-chooser-"))
                message = values["nulavio-chooser-open-unread"]
                for word in words:
                    self.assertIn(word, message)
                for unsaid in ("Nothing was changed", "Nada foi alterado"):
                    self.assertNotIn(unsaid, message)

    def test_another_file_system_at_a_locked_profile_s_folder_is_refused_before_its_secret_is_asked(self):
        """#1107: a profile whose files read as locked, with another file system at its folder (SSHFS, a bind mount),
        is answered by the helper's `status` with `other_mount`. The chooser ignored it and asked for the secret, which
        the helper's `unlock` checked and then refused to mount on with words that did not say why. It is refused with
        a notice of its own now, before any secret is asked, alone at the folder or over the volume, naming the folder
        as the other notices name a path."""
        notice = [{"headline": "nulavio-chooser-other-mount-headline", "password": False}]
        for name in ("locked_other_mount", "locked_other_mount_over_volume"):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual((case["answer"], case["helper"], case["dialogs"]), (False, ["status"], notice), case)
                args = [f["args"] for f in case["formatted"] if f["id"] == "nulavio-chooser-other-mount"]
                self.assertEqual(args, [{"folder": "/profiles/other"}], case)
                self.assertEqual(case["logged"], ["Nulavio chooser: launch other-mount"], case)

    def test_a_locked_profile_is_never_held_back_by_the_mount_table(self):
        """#1107: the mount table is read only for a profile whose files say unlocked. One whose files say locked is
        asked for its secret, and its card shows it locked, without reading the table: a table that cannot be read does
        not make a locked profile unopenable, and the helper's `status` is what says what is at its folder."""
        case = self.cases["locked_table_unreadable"]
        asked = [{"headline": "nulavio-chooser-headline", "password": True}]
        self.assertEqual((case["answer"], case["helper"], case["dialogs"], case["tables"]), (False, ["status"], asked, 0), case)
        case = self.cases["cards_locked_table_unreadable"]
        self.assertEqual(case["states"], {"other": {"protected": True, "locked": True, "label": "nulavio-chooser-locked"}}, case)
        self.assertEqual((case["tables"], case["logged"]), (0, []), case)

    def test_a_bidi_control_in_the_entry_s_path_is_shown_written_out_never_as_a_live_control(self):
        """#1164: a right-to-left override in the profile's parent folder (NULAVIO_HOME, XDG_DATA_HOME), drawn as it is,
        draws the rest of the path, `.plaintext-migrating` too, reversed, and a person looks for another name. Both
        notices that name the entry (`$entry`) get it written out as `\\u202e`, the path otherwise as it is; Fluent puts it
        into the sentence with its own isolation, which the chooser leaves on (it never sets useIsolating)."""
        bidi = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        for name, kind in (("staged_file_bidi", "staging-refused"), ("staged_folder_unproven_bidi", "staging-unproven")):
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["dialogs"], [{"headline": f"nulavio-chooser-{kind}-headline", "password": False}], case)
                entries = [f["args"]["entry"] for f in case["formatted"] if f["id"] == f"nulavio-chooser-{kind}"]
                self.assertEqual(entries, ["/home/me/data\\u202eatad/other.plaintext-migrating"], case)
                self.assertEqual([c for c in entries[0] if c in bidi], [], entries)
        # A path with none is given as it is.
        case = self.cases["staged_file"]
        entries = [f["args"]["entry"] for f in case["formatted"] if f["id"] == "nulavio-chooser-staging-refused"]
        self.assertEqual(entries, ["/profiles/other.plaintext-migrating"], case)
        chooser = CHOOSER.read_text(encoding="utf-8")
        self.assertNotIn("useIsolating", chooser)
        self.assertIn("{ entry: visiblePath(entry), folder: visiblePath(profile.path) }", chooser)

    def test_every_character_that_is_not_printable_in_the_entry_s_path_is_written_out_and_a_backslash_doubled(self):
        """#1310: past the bidi controls (#1164), a line feed, U+0085 and U+2029 (paragraph separators, which also end
        Fluent's isolate early), U+2028, C1 controls, non-ASCII spaces and zero-width and other format characters were
        shown as they are. Both notices now get each character the launcher's printable() writes out
        (str.isprintable() is false) as `\\uXXXX`, one beyond U+FFFF as `\\u{XXXXX}`, and a backslash doubled, so that
        the text `\\u202e` in a folder's name is never read as the control. A space, an accented letter, an emoji or
        another script stays as it is."""
        shown = (
            r"/home/me/a\u2028b\u200bc\\d\\u202ee/f\u000ag\u0085h\u009bi\u00adj\u00a0k\ufeffl\u{e0001}m"
            "/other.plaintext-migrating"
        )
        notices = (("staged_file_invisible", "staging-refused"), ("staged_folder_unproven_invisible", "staging-unproven"))
        for name, kind in notices:
            with self.subTest(name):
                case = self.cases[name]
                self.assertEqual(case["dialogs"], [{"headline": f"nulavio-chooser-{kind}-headline", "password": False}], case)
                entries = [f["args"]["entry"] for f in case["formatted"] if f["id"] == f"nulavio-chooser-{kind}"]
                self.assertEqual(entries, [shown], case)
                self.assertEqual([c for c in entries[0] if not c.isprintable()], [], entries)
        # The text `\u202e` in a name and the control are shown apart (#1164's case writes the control as `\u202e`).
        self.assertIn(r"\\u202ee/", shown)
        formatted = self.cases["staged_file_bidi"]["formatted"]
        bidi = [f["args"]["entry"] for f in formatted if f["id"] == "nulavio-chooser-staging-refused"]
        self.assertEqual(bidi, [r"/home/me/data\u202eatad/other.plaintext-migrating"])
        case = self.cases["staged_file_printable"]
        entries = [f["args"]["entry"] for f in case["formatted"] if f["id"] == "nulavio-chooser-staging-refused"]
        self.assertEqual(entries, ["/home/me/caf\u00e9 \U0001f600 \u05d0/other.plaintext-migrating"], case)

    def test_a_lone_surrogate_in_the_entry_s_path_is_written_as_its_own_value(self):
        """#1310 review: a lone surrogate, high or low, is written as its own `\\ud800`-`\\udfff` value, one escape
        each, a low one before a high one too (no pair). Not the launcher's `\\xNN` for a PEP 383 byte (printable()):
        the chooser has no bytes to name, only the path's code points."""
        case = self.cases["staged_file_surrogates"]
        self.assertEqual(case["dialogs"], [{"headline": "nulavio-chooser-staging-refused-headline", "password": False}], case)
        entries = [f["args"]["entry"] for f in case["formatted"] if f["id"] == "nulavio-chooser-staging-refused"]
        self.assertEqual(entries, [r"/home/me/a\ud800b\udc80c\udfff\udbffd/other.plaintext-migrating"], case)

    def test_every_notice_dialog_is_described_by_its_text_in_both_locales(self):
        """#1146: a notice's text is in the dialog before it opens, so its live region announces nothing, and focus goes
        to "Back": a screen reader that reads the dialog's name and the focused control would not read it. Every notice
        dialog the chooser shows has that text as its accessible description (aria-describedby, one element with that
        id in the document), and each notice's words are there in both locales."""
        notices = {
            "agent-headline": "agent-window",
            "unread-headline": "unexpected",
            "migrating-headline": "migrating",
            "unavailable-headline": "storage-missing",
            "gone-headline": "gone",
            "staging-refused-headline": "staging-refused",
            "staging-unproven-headline": "staging-unproven",
            "profile-folder-refused-headline": "profile-folder-refused",
            "staging-mounted-inside-headline": "staging-mounted-inside",  # a mount inside the staged folder (#1493)
            "other-mount-headline": "other-mount",
            "busy-headline": "busy",  # the hold refused while another change holds the profile (#1108)
            "helper-failed-headline": "helper-failed",  # the tools did not answer the hold (#1464)
            "headline": "locked-again",  # a profile unlocked here and gone again by its hold (#1108)
        }
        shown = set()
        for name, case in self.cases.items():
            for dialog in case.get("described", []):
                if dialog["password"]:
                    continue
                with self.subTest(name, headline=dialog["headline"]):
                    headline = dialog["headline"].removeprefix("nulavio-chooser-")
                    self.assertIn(headline, notices)
                    expected = f"nulavio-chooser-{notices[headline]}"
                    self.assertEqual((dialog["status"], dialog["description"]), (expected, expected))
                    shown.add(headline)
        self.assertEqual(shown, set(notices))  # every notice, so none is left out of the check
        gone = self.cases["locked_gone"]
        self.assertEqual((gone["answer"], gone["helper"]), (False, ["status"]), gone)
        self.assertEqual(gone["dialogs"], [{"headline": "nulavio-chooser-gone-headline", "password": False}], gone)
        for locale in ("en-US", "pt-BR"):
            text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
            values = dict(line.split(" = ", 1) for line in text.splitlines() if line.startswith("nulavio-chooser-"))
            for headline, body in notices.items():
                with self.subTest(locale, notice=body):
                    self.assertTrue(values.get(f"nulavio-chooser-{headline}", "").strip())
                    self.assertTrue(values.get(f"nulavio-chooser-{body}", "").strip())

    def test_the_words_for_a_folder_whose_records_match_say_to_keep_both_folders(self):
        """#1206 review, round 3: the chooser's notice and the pages' error, in both locales. They say that the records
        match this profile's protection, that the protected copy could not be shown to be complete, that nothing was
        deleted, and to keep both folders and move neither, then point to the docs. Never "not recognized", nor a step
        to move the entry away."""
        said = {
            "en-US": ("Nothing was deleted.", "match this profile's interrupted protection", "could not be shown to be "
                      "complete, so Nulavio left both as they are.", "Keep both folders and move neither:",
                      "may hold the only copy of the profile's files that opens."),
            "pt-BR": ("Nada foi apagado.", "batem com a proteção interrompida deste perfil", "não foi possível confirmar "
                      "que a cópia protegida", "então o Nulavio deixou as duas como estão.",
                      "Mantenha as duas pastas onde estão e não mova nenhuma delas:",
                      "pode ter a única cópia dos arquivos do perfil que ainda abre."),
        }  # fmt: skip
        docs = {
            "en-US": "See “An interrupted protection” in Nulavio's Vault documentation "
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
            "pt-BR": "Veja “An interrupted protection” na documentação do Vault do Nulavio "
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
        }
        unsaid = {
            "en-US": ("not recognized", "away", "If no protection", "try again", "Try again", "nulavio vault"),
            "pt-BR": ("reconhecido", "para outro lugar", "Se nenhuma proteção", "tente de novo", "Tente de novo",
                      "nulavio vault"),
        }  # fmt: skip
        for locale, folder in (("en-US", "en"), ("pt-BR", "pt_BR")):
            text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
            lines = text.splitlines()
            notice = next(line for line in lines if line.startswith("nulavio-chooser-staging-unproven ="))
            headline = next(line for line in lines if line.startswith("nulavio-chooser-staging-unproven-headline ="))
            refused = next(line for line in lines if line.startswith("nulavio-chooser-staging-refused-headline ="))
            self.assertEqual(headline.split(" = ", 1)[1], refused.split(" = ", 1)[1])  # "This profile was not opened"
            self.assertIn("{ $entry }", notice)
            messages = json.loads(
                (ROOT / "browser" / "shell" / "_locales" / folder / "messages.json").read_text(encoding="utf-8")
            )
            for name, line in (("chooser", notice), ("pages", messages["err_staging_unproven"]["message"])):
                with self.subTest(locale, words=name):
                    for words in said[locale]:
                        self.assertIn(words, line)
                    self.assertTrue(line.endswith(docs[locale]), line)
                    for words in unsaid[locale]:
                        self.assertNotIn(words, line)

    def test_the_staging_refused_notice_names_the_entry_and_no_command(self):
        """#1069: the notice says which entry to move away (`$entry`, the path), in both locales, and names no
        `nulavio vault` command, as the notice of an unfinished protection does not (#1028 review)."""
        for locale in ("en-US", "pt-BR"):
            with self.subTest(locale):
                text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
                line = next(line for line in text.splitlines() if line.startswith("nulavio-chooser-staging-refused ="))
                self.assertIn("{ $entry }", line)
                self.assertNotIn("nulavio vault", line)

    def test_the_staging_refused_words_are_minimal_and_give_no_recipe_for_an_interrupted_protection(self):
        """#1131 review, round 2. The words had grown a recipe for every rare state (retry after unmounting, compare the
        two folders, put one in place of the other), and each step opened a new way to lose the profile's files or
        P.vault: a stale undo over an older copy, a key file with no volume, a nonempty locked mount point (#1181). Now:
        nothing was deleted and both were left; the steps (unmount first, move away and keep, try again; never
        unmounting alone, #1121 review) only for an entry that no interrupted protection left; for an interrupted one,
        move nothing and see the docs. The chooser's notice and the pages' error, in both locales."""
        # #1163: unmounting comes before the move (a mount point cannot be renamed while mounted, EBUSY), the words
        # promise no profile that opens ("try again", never "open the profile again"), and "both" no longer presumes a
        # profile's folder that may not be there. No exception invites an undo on a guess: for an interrupted
        # protection, or when the person does not know, move nothing.
        said = {
            "en-US": ("Nothing was deleted.", "was not recognized as this profile's files set aside by a protection, so "
                      "Nulavio left everything as it is.", "If no protection of this profile was interrupted, first unmount ",
                      " if something is mounted on it; then move it away, keep it, and try again."),
            "pt-BR": ("Nada foi apagado.", "não foi reconhecido como o conjunto de arquivos deste perfil guardado à parte "
                      "por uma proteção, então o Nulavio deixou tudo como está.",
                      "Se nenhuma proteção deste perfil foi interrompida, primeiro desmonte ",
                      ", se houver algo montado nele; depois mova-o para outro lugar, guarde-o e tente de novo."),
        }  # fmt: skip
        interrupted = {
            "en-US": "If one was, or you do not know, move nothing and see \u201cAn interrupted protection\u201d in "
            "Nulavio's Vault documentation (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
            "pt-BR": "Se alguma foi interrompida, ou se você não sabe, não mova nada e veja \u201cAn interrupted "
            "protection\u201d na documentação do Vault do Nulavio (https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
        }
        unsaid = {
            "en-US": ("place of the other", "which of the two", "compare", "or unmount it", "Nothing was changed",
                      "can be used again", "is not this profile's files", "nulavio vault", "both", "unless",
                      "open the profile again", "unmount it first)"),
            "pt-BR": ("no lugar da outra", "qual das duas", "compare", "ou desmonte-o", "Nada foi alterado",
                      "pode ser usado de novo", "não é o conjunto", "nulavio vault", "os dois", "a menos que",
                      "abra o perfil de novo", "desmonte-o antes)"),
        }  # fmt: skip
        for locale, folder in (("en-US", "en"), ("pt-BR", "pt_BR")):
            text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
            notice = next(line for line in text.splitlines() if line.startswith("nulavio-chooser-staging-refused ="))
            messages = json.loads(
                (ROOT / "browser" / "shell" / "_locales" / folder / "messages.json").read_text(encoding="utf-8")
            )
            for name, line in (("chooser", notice), ("pages", messages["err_staging_refused"]["message"])):
                with self.subTest(locale, words=name):
                    for words in said[locale]:
                        self.assertIn(words, line)
                    self.assertTrue(line.endswith(interrupted[locale]), line)  # nothing after it: no retry promised
                    for words in unsaid[locale]:
                        self.assertNotIn(words, line)
                    self.assertLess(line.index(said[locale][2]), line.index(said[locale][3]))  # unmount, then move

    def test_the_words_for_a_refused_profile_folder_name_it_and_give_no_step_to_move_the_entry(self):
        """#1192: a folder at the staging path refused because the profile's own folder is a file, a link or another
        user's folder ("profile-folder-refused"). The chooser's notice (with both paths) and the pages' error (with
        neither, as for the other codes), in both locales: they say that nothing was deleted, what is in place of the
        profile's folder, that moving the entry does not fix it, and to move nothing and see the docs, which say to ask
        for help. No step to move the entry away, unmount it or try again."""
        said = {
            "en-US": ("Nothing was deleted.", "a file, a link or a folder of another user's, which no protection leaves "
                      "there", "was not taken for this profile's files set aside by a protection, and Nulavio left "
                      "everything as it is.", "away does not fix ", ": move nothing, and see"),
            "pt-BR": ("Nada foi apagado.", "um arquivo, um link ou uma pasta de outro usuário, o que nenhuma proteção "
                      "deixa ali", "não foi tomado como o conjunto de arquivos deste perfil guardado à parte por uma "
                      "proteção, e o Nulavio deixou tudo como está.", "para outro lugar não conserta ",
                      ": não mova nada e veja"),
        }  # fmt: skip
        docs = {
            "en-US": "see \u201cAn interrupted protection\u201d in Nulavio's Vault documentation "
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
            "pt-BR": "veja \u201cAn interrupted protection\u201d na documentação do Vault do Nulavio "
            "(https://github.com/nulavio/nulavio/blob/main/docs/architecture/vault-and-unlock.md#an-interrupted-protection).",
        }
        unsaid = {
            "en-US": ("keep it", "try again", "Try again", "If no protection", "unmount", "both", "nulavio vault"),
            "pt-BR": ("guarde-o", "tente de novo", "Tente de novo", "Se nenhuma proteção", "desmonte", "os dois",
                      "nulavio vault"),
        }  # fmt: skip
        for locale, folder in (("en-US", "en"), ("pt-BR", "pt_BR")):
            text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
            lines = text.splitlines()
            notice = next(line for line in lines if line.startswith("nulavio-chooser-profile-folder-refused ="))
            headline = next(line for line in lines if line.startswith("nulavio-chooser-profile-folder-refused-headline ="))
            refused = next(line for line in lines if line.startswith("nulavio-chooser-staging-refused-headline ="))
            self.assertEqual(headline.split(" = ", 1)[1], refused.split(" = ", 1)[1])  # "This profile was not opened"
            self.assertIn("{ $entry }", notice)
            self.assertIn("{ $folder }", notice)
            page = json.loads((ROOT / "browser" / "shell" / "_locales" / folder / "messages.json").read_text(encoding="utf-8"))
            for name, line in (("chooser", notice), ("pages", page["err_profile_folder_refused"]["message"])):
                with self.subTest(locale, words=name):
                    for words in said[locale]:
                        self.assertIn(words, line)
                    self.assertTrue(line.endswith(docs[locale]), line)
                    for words in unsaid[locale]:
                        self.assertNotIn(words, line)

    def test_the_unfinished_protection_notice_names_no_command_that_misses_the_profile(self):
        """#1028 review: bare `nulavio vault status` settles only the launcher's own profiles, not one made in the browser,
        and run on a staging path that is not a folder it would undo through it. The notice names no command."""
        for locale in ("en-US", "pt-BR"):
            with self.subTest(locale):
                text = (ROOT / "browser" / "shell" / "l10n" / locale / "nulavio" / "chooser.ftl").read_text(encoding="utf-8")
                line = next(line for line in text.splitlines() if line.startswith("nulavio-chooser-migrating ="))
                self.assertNotIn("nulavio vault", line)


@requires_node
class AgentEngineProfilePagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = drive("agent_engine_driver.mjs", AGENT_NETWORK)

    def test_a_person_s_engine_is_left_as_it_is(self):
        self.assertEqual(self.cases["person"], {"armed": False, "events": [], "values": {}})

    def test_an_agent_s_engine_blocks_about_profiles_and_restoring_before_the_bridge_may_use_it(self):
        """about:profiles' "Launch profile in new browser" and restoring a backup start a profile through
        Services.startup.createInstanceWithProfile, which no check of the Shell's stands in front of."""
        case = self.cases["agent"]
        events = case["events"]
        self.assertIs(case["armed"], True)
        self.assertIn("block about:profiles", events)
        self.assertIs(case["values"]["browser.backup.restore.enabled"], False)
        restore = "browser.backup.restore.enabled"
        self.assertLess(events.index(f"default {restore}=false"), events.index(f"lock {restore}"))
        # A tab already at the page (either address) is loaded again, so the block reaches it; other tabs are left.
        self.assertEqual(
            [e for e in events if e.startswith("reload ")],
            ["reload about:profiles", "reload chrome://global/content/aboutProfiles.xhtml"],
        )
        # All of it before READY_FILE, the Bridge's sign that the engine may be used.
        self.assertEqual(events[-1], "write /profile/nulavio-ai-guard")

    def test_an_engine_where_restoring_is_locked_on_is_never_used_for_an_agent(self):
        case = self.cases["agent_restore_locked_on"]
        self.assertEqual(case["armed"], "error: browser.backup.restore.enabled is locked to another value")
        self.assertFalse([e for e in case["events"] if e.startswith("write ")])


@requires_node
class EngineLockCommandLineTest(unittest.TestCase):
    """#1463: bounded /proc/<pid>/cmdline reads in NulavioEngineLock.sys.mjs, off IOUtils' global serial queue."""

    @classmethod
    def setUpClass(cls):
        cls.cases = drive("engine_lock_driver.mjs", ENGINE_LOCK)

    def test_a_hung_command_line_keeps_the_process_and_leaves_ioutils_free(self):
        """A /proc/<pid>/cmdline read that does not finish within 2 s keeps the process for the engine without touching
        IOUtils' global serial queue, so the fallback IOUtils.exists("/proc/<pid>") and later IOUtils calls still run."""
        case = self.cases["hung_cmdline_keeps_process_and_leaves_ioutils_free"]
        self.assertIsNone(case["beforeBound"], case)
        self.assertIs(case["result"], True, case)
        self.assertEqual(case["settledAt"], 2000, case)
        self.assertIs(case["ioAlive"], True, case)
        self.assertEqual(case["ioCmdlineReads"], [], case)
        # Initial existence check + catch-block fallback + explicit post-timeout probe.
        self.assertEqual(case["ioExistsCount"], 3, case)
        self.assertEqual((case["copiesStarted"], case["canceledCopies"], case["deferOpenChecked"]), (1, 1, 1), case)

    def test_an_abandoned_read_skips_further_reads_until_it_finishes_then_recovers(self):
        """While a timed-out read has not yet left StreamTrans (no onStopRequest), later checks start no new copy and
        fail safe immediately; once onStopRequest arrives, normal reading resumes."""
        case = self.cases["abandoned_read_skips_later_reads_until_it_finishes_then_recovers"]
        self.assertIs(case["first"], True, case)
        self.assertEqual(case["copiesAfterFirst"], 1, case)
        self.assertIs(case["second"], True, case)
        self.assertEqual(case["secondAt"], 0, case)
        self.assertEqual(case["copiesAfterSecond"], 1, case)
        self.assertIs(case["third"], False, case)
        self.assertEqual(case["copiesAfterThird"], 1, case)
        self.assertIs(case["recovered"], False, case)
        self.assertEqual(case["copiesAfterRecovery"], 2, case)
        self.assertEqual(case["ioCmdlineReads"], [], case)

    def test_concurrent_reads_serialize_and_share_the_bound_on_a_hang(self):
        """Concurrent callers do not queue parallel copies: fast reads finish in turn, and when the first hangs the
        waiting caller keeps the process at the same 2 s deadline without starting a second copy."""
        fast = self.cases["concurrent_fast_reads_serialize_and_both_resolve"]
        self.assertEqual(fast["answers"], [False, False], fast)
        self.assertEqual((fast["copiesStarted"], fast["maxConcurrentCopies"]), (2, 1), fast)
        self.assertLess(fast["doneAt"], 2000, fast)

        hung = self.cases["concurrent_reads_when_first_hangs_share_bound_and_skip_second_copy"]
        self.assertEqual(hung["answers"], [True, True], hung)
        self.assertEqual((hung["doneAt"], hung["copiesStarted"], hung["maxConcurrentCopies"]), (2000, 1, 1), hung)

    def test_slow_within_bound_long_command_line_and_error_fallbacks(self):
        """A slow read that finishes within 2 s still resolves; a command line over 64 KiB keeps the process and frees
        the slot; reaped, unreadable and exists-error fallbacks keep or drop as before and free the slot."""
        slow = self.cases["slow_cmdline_within_bound_still_resolves"]
        self.assertEqual((slow["settled"], slow["value"], slow["error"]), (True, False, None), slow)
        self.assertEqual((slow["copiesStarted"], slow["ioCmdlineReads"]), (1, []), slow)

        big = self.cases["long_cmdline_over_bound_keeps_process_and_frees_slot"]
        self.assertEqual((big["longAnswer"], big["nextAnswer"], big["copiesStarted"]), (True, False, 2), big)
        self.assertEqual(big["canceledCopies"], 1, big)
        self.assertEqual(big["bytesCopied"], 65536, big)

        errs = self.cases["errors_and_exists_fallback"]
        self.assertEqual(
            (errs["reaped"], errs["unreadable"], errs["existsFailed"], errs["afterErrors"]),
            (False, True, True, False),
            errs,
        )
        self.assertEqual(errs["copiesStarted"], 4, errs)


if __name__ == "__main__":
    unittest.main()
