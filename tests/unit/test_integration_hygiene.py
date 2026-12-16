"""What every integration test keeps to: it removes what it put in /tmp, and it leaves the protections on.

Each engine session makes a temporary home there (about 180 MB once uBlock Origin and its lists are in it), and /tmp is
often a tmpfs: a module that only stops its session leaves the home behind at every run, the device fills, and other
modules then fail for no reason of their own."""

from __future__ import annotations

import ast
import re
import textwrap
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SESSION = re.compile(r"harness\.(?:GeckoProfileSession|Session)\(")
CLEANUP = re.compile(r"\.cleanup\(\)|add(?:Class)?Cleanup\([^)]*\.cleanup\b")

# Invariant I1 (REVIEW.md): the prefs of a protection. A test may read one; a line that
# names one in any other way (a setter, a prefs file, a dictionary of prefs, an argument handed to a script) is
# looked at as a write, since the name is all that such a line needs to carry. Clearing one is a write too: it
# drops a value the profile had of its own, and what is left is whatever the default is.
PROTECTION = (
    r"(?:security\.sandbox\.|security\.(?:tls|ssl|cert_pinning|OCSP|pki|mixed_content)\.|security\.enterprise_roots"
    r"|xpinstall\.signatures\.|extensions\.blocklist\.|extensions\.update\.|browser\.safebrowsing\.|services\.settings\."
    r"|app\.update\.|dom\.security\.https_only_mode|fission\.autostart)"
)
NAMES_PROTECTION = re.compile(PROTECTION)
READS_PROTECTION = re.compile(
    r"(?:get(?:Bool|Int|Char|String)Pref|prefHasUserValue|prefIsLocked|self\.pref)\(\s*\\?['\"]"
    + PROTECTION
    + r"[\w.\-]*\\?['\"]"
)
# The tests (and the capture scene) whose subject is what the browser says of a protection that is off. Nothing
# else may write one.
SHOWN_OFF = {
    # The Guard reports a Safe Browsing pref that something switched off in user.js while the profile was closed.
    ("test_guard.py", "test_02_changes_made_while_closed_are_reported_and_undone_or_kept"),
    # The welcome lists a protection that is off (HTTPS-Only) with its warning, not only what is fine.
    ("test_firstrun_stage.py", "test_01b_the_welcome_says_so_when_a_protection_is_off"),
    # The site's capture of the Guard's finding (scripts/site, run through tests/integration/capture_site_shots.py):
    # the same change as test_guard's, in the scene's throwaway profile; the picture is the Guard's card for it (#908).
    ("capture_site.py", "scene_guard"),
}
# Tests that name a protection's pref without a getter on the same line, and only compare it: looked at one by one.
NAMED_TO_COMPARE = {
    # The appearance options change no setting that is a protection: the names say which settings must be among
    # the ones compared before and after.
    ("test_appearance.py", "test_05_walking_every_option_changes_only_its_own_prefs"),
}


# A window opened with any options, which may make it private (#1418): only harness.open_private_window opens one, and
# the calls named below, where the module or test opens it in a way the helper cannot. Each is named by the function,
# method or module-level assignment it is in, with how many such calls that one holds, and why: a second call in a
# named test is a new site, not one already looked at.
OPENS_WITH_OPTIONS = re.compile(r"OpenBrowserWindow\(\s*[^\s)]")
OPENS_A_WINDOW_ITSELF = {
    # The window's first painted frame is the subject (#599, #605): read before its delayed start-up, which the
    # helper waits past. The script waits for the start-up itself afterwards, and no handle is taken.
    ("test_window_band.py", "FIRST_FRAME"): 1,
    # Opened, waited for until started and read in one chrome script, which closes it: no handle and no navigation.
    ("test_window_band.py", "test_05_guard_count_survives_dismissal_and_private_windows"): 1,
    # Read from the first window's chrome (`w !== window`) until its band has taken its started state (#544): no
    # handle, no navigation, and the helper would move Marionette into the window these scripts read from outside.
    ("test_window_frame.py", "test_04_a_band_that_states_something_keeps_its_fill_and_its_line"): 1,
    ("test_window_frame.py", "test_05_more_contrast_and_forced_colours_keep_the_cards_edge"): 1,
}


def windows_opened_with_options(text: str) -> Counter:
    """How many calls to OpenBrowserWindow with options a module holds, by what each is in: a function at the top of
    the module, a method of a class there (a function nested in either counts as it), or the name a top-level
    assignment binds. A call in no such statement (a class body, an `if __name__` block, a bare expression) is
    counted under None, so that it shows up rather than under the name of whatever came before it."""
    spans = []
    for node in ast.parse(text).body:
        functions = node.body if isinstance(node, ast.ClassDef) else [node]
        for function in functions:
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                spans.append((function.name, function.lineno, function.end_lineno))
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name):
                spans.append((targets[0].id, node.lineno, node.end_lineno))
    found = Counter()
    for number, line in enumerate(text.splitlines(), 1):
        calls = len(OPENS_WITH_OPTIONS.findall(line))
        if calls:
            found[next((name for name, first, last in spans if first <= number <= last), None)] += calls
    return found


def names_a_protection_other_than_to_read_it(line: str) -> bool:
    return bool(NAMES_PROTECTION.search(READS_PROTECTION.sub("", line)))


class IntegrationHygieneTest(unittest.TestCase):
    def test_every_module_that_starts_a_session_cleans_one_up(self):
        modules = sorted((ROOT / "tests" / "integration").glob("test_*.py"))
        self.assertTrue(modules)
        leaving = []
        for module in modules:
            text = module.read_text(encoding="utf-8")
            if SESSION.search(text) and not CLEANUP.search(text):
                leaving.append(module.name)
        self.assertEqual(leaving, [], "these start an engine session and never call its cleanup()")

    def test_a_wait_for_a_page_reads_the_document_only_when_it_is_there(self):
        # While a page is being replaced the document has no root element for a moment, and
        # `document.documentElement.dataset` then throws instead of answering "not yet": the wait ends
        # in an error on a fast machine (the first nightly rehearsal of main, test_vault_ui 05).
        racy = re.compile(r"return document\.documentElement\.dataset\.ready")
        found = []
        for module in sorted((ROOT / "tests").rglob("*.py")):
            if module == Path(__file__).resolve():
                continue
            for number, line in enumerate(module.read_text(encoding="utf-8").splitlines(), 1):
                if racy.search(line):
                    found.append(f"{module.relative_to(ROOT)}:{number}")
        self.assertEqual(found, [], "write document.documentElement?.dataset.ready")

    def test_a_private_window_is_opened_through_the_harness(self):
        """#1364, #1418: a module that opened a private window by itself took any new handle, or navigated before the
        window had finished starting (#873). harness.open_private_window waits for it and takes its own window's
        handle. Every integration module and helper is read, not a list of them: a call that passes
        OpenBrowserWindow anything at all may open a private one (the options can be a variable), so each such call is
        either gone or named in OPENS_A_WINDOW_ITSELF with the reason."""
        found = {}
        for module in sorted([*(ROOT / "tests" / "integration").glob("*.py"), *(ROOT / "tests" / "lib").glob("*.py")]):
            if module.name == "harness.py":
                continue  # the helper itself
            for inside, count in windows_opened_with_options(module.read_text(encoding="utf-8")).items():
                found[(module.name, inside)] = count
        unexpected = sorted(f"{site}: {n}" for site, n in found.items() if OPENS_A_WINDOW_ITSELF.get(site) != n)
        self.assertEqual(
            found, OPENS_A_WINDOW_ITSELF, f"open the private window with harness.open_private_window(self.m): {unexpected}"
        )
        self.assertIn("def open_private_window(", (ROOT / "tests" / "lib" / "harness.py").read_text(encoding="utf-8"))

    def test_the_private_window_pattern_sees_each_way_of_opening_one(self):
        for line in (
            "self.m.chrome('OpenBrowserWindow({ private: true });')",
            "const win=OpenBrowserWindow({private:true});",
            '"const win = OpenBrowserWindow({private: true});"',
            "      win = OpenBrowserWindow(features);",
            "const w=OpenBrowserWindow({options});",  # an f-string's options, private or not
            "OpenBrowserWindow( {private: true} )",
        ):
            self.assertTrue(OPENS_WITH_OPTIONS.search(line), line)
        for line in ("const win = OpenBrowserWindow();", 'self.m.chrome("OpenBrowserWindow();")', "OpenBrowserWindow( )"):
            self.assertFalse(OPENS_WITH_OPTIONS.search(line), line)

    def test_each_call_is_counted_under_what_it_is_in(self):
        """A named test or constant covers the calls it held when it was looked at, and no more: a second call in it,
        or a call in a statement that comes after it, is seen (#1418 review)."""
        module = textwrap.dedent(
            '''
            FIRST_FRAME = f"""
            const first = OpenBrowserWindow(features);
            """
            helper = 'OpenBrowserWindow({private: true}); OpenBrowserWindow(options)'  # two calls on one line


            def open_one(m):
                def inner():
                    return "OpenBrowserWindow({private: true})"
                return m.chrome(inner())


            class WindowTest(unittest.TestCase):
                LABEL = "OpenBrowserWindow({private: true})"

                def test_05_x(self):
                    self.m.chrome("OpenBrowserWindow({private: true});")
                    self.m.chrome("OpenBrowserWindow({private: true});")

                async def test_06_y(self):
                    self.m.chrome("OpenBrowserWindow();")


            if __name__ == "__main__":
                print("OpenBrowserWindow({private: true})")
            '''
        )
        self.assertEqual(
            windows_opened_with_options(module),
            # a class body and an `if __name__` block are in nothing that can be named, so they are not hidden
            # under FIRST_FRAME or a test above them
            Counter({"FIRST_FRAME": 1, "helper": 2, "open_one": 1, "test_05_x": 2, None: 2}),
        )

    def test_a_protection_is_switched_off_only_where_that_is_what_the_test_shows(self):
        """I1: no test weakens a protection to get a page loaded or a step done. The one exception is a test whose
        subject is the browser's own answer to a protection that is off; those are named here, each on its
        throwaway profile, and a new one is a change to this list that a reviewer sees. (Whether such a test puts
        the pref back is that test's to show on the engine, as test_firstrun_stage 01b does; it is not read here.)"""
        found = set()
        # The site's capture tools drive the same throwaway profiles, from tests/integration's capture cases.
        folders = (ROOT / "tests" / "integration", ROOT / "tests" / "lib", ROOT / "scripts" / "site")
        for module in sorted(path for folder in folders for path in folder.glob("*.py")):
            inside = None
            for line in module.read_text(encoding="utf-8").splitlines():
                named = re.match(r"\s*def (\w+)\(", line)
                if named:
                    inside = named.group(1)
                if names_a_protection_other_than_to_read_it(line):
                    found.add((module.name, inside))
        self.assertEqual(found, SHOWN_OFF | NAMED_TO_COMPARE)
        # The ways a test here writes a pref are all seen: a setter, a prefs file, the harness's dictionary of
        # prefs, a name handed to a script as an argument, a pref put on the default branch.
        for line in (
            "self.m.chrome(\"Services.prefs.setBoolPref('dom.security.https_only_mode', false);\")",
            "user_js.write('user_pref(\"browser.safebrowsing.malware.enabled\", false);\\n')",
            "Services.prefs.setIntPref('security.sandbox.content.level', 0)",
            'prefs.write("user_pref(\\"xpinstall.signatures.required\\", false);")',
            'harness.PROFILE_TEST_PREFS.update({"dom.security.https_only_mode": False})',
            'self.m.chrome("Services.prefs.setBoolPref(arguments[0], false);", ["dom.security.https_only_mode"])',
            "defaults.setBoolPref('app.update.auto', false); Services.prefs.lockPref('app.update.auto');",
            'PREFS = {"services.settings.server": "http://127.0.0.1:1/"}',
            # Clearing drops a value the profile had of its own (the launcher's baseline in user.js, say).
            "Services.prefs.clearUserPref('dom.security.https_only_mode');",
            "for (const n of ['network.dns.localDomains', 'dom.security.https_only_mode']) Services.prefs.clearUserPref(n);",
            # A read and a write on one line: the read does not hide the write.
            "if (Services.prefs.getBoolPref('fission.autostart')) Services.prefs.setBoolPref('fission.autostart', false);",
        ):
            self.assertTrue(names_a_protection_other_than_to_read_it(line), line)
        for line in (
            "self.assertTrue(self.pref('dom.security.https_only_mode'))",
            " sbLists: d.getStringPref('browser.safebrowsing.provider.google5.lists'),",
            'const v5 = Services.prefs.getBoolPref("browser.safebrowsing.provider.google5.enabled", false);',
            "Services.prefs.setBoolPref('nulavio.immersive.enabled', true);",
            'Services.prefs.setIntPref("network.trr.mode", 5);',  # a choice of the person's, tested as one (DNS)
        ):
            self.assertFalse(names_a_protection_other_than_to_read_it(line), line)


if __name__ == "__main__":
    unittest.main()
