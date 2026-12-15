"""Close and Cancel on a Shell page that is its window's only tab (#700, #720). Nulavio build only.

Closing a window's only tab would close the window, so these pages open a new tab there instead. They
used to load ``about:newtab`` into their own tab with ``tabs.update``, which the engine refuses from an
extension page: the button did nothing and the page stayed. Each page here is opened alone in a
window of its own, in the state that shows its Close or Cancel button, and the button must leave
that window open on the new-tab page, without the Shell page.

The pages for a held link (``routing/ask.html``, ``routing/blocked.html``) do the same (#720): "Don't
open", and "Open in …" once the link went to the other profile, used to remove their tab whatever else
was in the window, which closed the window, and the browser with its last window. The routing module
holds a link for them as it does for a real one, and the call that would open another profile is
replaced by a recorder, so nothing is started.

The permission request (``ai/request.html``) and the unlock page (``vault/unlock.html``) close only
after a real answer or unlock; they use the same function (``tests/unit/test_shell.py``), and
``test_ai_ui`` and ``test_vault_ui`` close them in a window with other tabs.

Two Shell pages that are a window's only tabs and close at the same moment (a page's timer, another's click)
used to count each other from their own documents, and the window closed (#741). The background now decides
every close, one at a time per window: the window stays, on one new tab.

A Shell page whose tab has started loading another page when its close is decided keeps its tab (#1394, #1433): a
load that has started, though its address has not changed yet, refuses the close. The fixture holds that load
before its headers, so the address stays the Shell page's while the close runs. The engine reports that load to the
background before the page's close message arrives, so the closer's look has to see the tab loading: with #1431's
event watch alone (it listens from the moment the close is asked), or before it, the tab was removed with the load
in it.
"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
from marionette import MarionetteError

# Page, the state it shows when opened bare, and the button that closes it in that state.
PAGES = (
    ("guard/review.html", None, "#close"),
    ("vault/create.html", None, "#cancel"),
    ("warning/warning.html", "missing", "#delete"),  # no download: only "Close tab" is left
    ("passwords/lookalike.html", "invalid", "#go-real"),  # no site to compare: only "Close tab" is left
)

# A held-link page, what the routing module holds for it, and the button that closes it. No rule, or a rule
# whose profile is in this browser: "Don't open" is the quiet button, "Open in …" the primary one.
HELD = (
    ("routing/ask.html", {}, "#actions .button--quiet"),
    ("routing/blocked.html", {"why": "missing"}, "#actions .button--quiet"),
    ("routing/ask.html", {"rule": True}, "#actions .button--primary"),
)
ROUTING = 'const R = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioRouting.sys.mjs").NulavioRouting;'
PROFILES = 'const P = ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs").NulavioProfiles;'

NEW_TAB_URL = """
const {AboutNewTab} = ChromeUtils.importESModule("resource:///modules/AboutNewTab.sys.mjs");
return AboutNewTab.newTabURL;
"""

OPEN_WINDOW = """
const w = OpenBrowserWindow();
await new Promise(resolve => {
  const seen = subject => {
    if (subject === w) {
      Services.obs.removeObserver(seen, "browser-delayed-startup-finished");
      resolve();
    }
  };
  Services.obs.addObserver(seen, "browser-delayed-startup-finished");
});
return w.browsingContext.id;
"""

WINDOW_TABS = """
const [id] = arguments;
const w = [...Services.wm.getEnumerator("navigator:browser")].find(w => w.browsingContext.id === id);
return w && !w.closed ? w.gBrowser.tabs.map(t => t.linkedBrowser.currentURI.spec) : null;
"""

ADD_TAB = """
const [id, url] = arguments;
const w = [...Services.wm.getEnumerator("navigator:browser")].find(w => w.browsingContext.id === id);
w.gBrowser.addTab(url, {triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()});
"""

# Click `selector` at the time `at` (ms since the epoch): pages scheduled with the same `at` click together.
CLICK_AT = """
const [selector, at] = arguments;
setTimeout(() => document.querySelector(selector).click(), Math.max(0, at - Date.now()));
"""

CLOSE_WINDOW = """
const [id] = arguments;
const w = [...Services.wm.getEnumerator("navigator:browser")].find(w => w.browsingContext.id === id);
if (w && !w.closed) { w.close(); }
"""

PAGE_STATE = """
const [selector] = arguments;
return document.readyState === "complete" && Boolean(document.querySelector(selector))
  ? (document.documentElement.dataset.state ?? document.body.dataset.state ?? "") : null;
"""


# Set the page's address and click its close button in one script, so the load has started when the close runs.
LEAVE_AND_CLOSE = """
const [url, selector] = arguments;
location.href = url;
document.querySelector(selector).click();
"""

# The level of the page's last status message: "error" once closeOwnTab says the tab could not be closed.
STATUS_LEVEL = "return document.getElementById('status')?.dataset.level ?? null;"

PAGE_TITLE = "return document.readyState === 'complete' ? document.title : null;"

HELD_PATH = "/held-page"


class HeldServer(harness.FixtureServer):
    """`HELD_PATH` answers only once `release` is set: the request is held before any header is sent, so the engine
    has started the load but has not committed the new address. Bounded, so a request never holds a server thread
    for good; the test sets `release` in a `finally` all the same."""

    HOLD = 60

    def __init__(self):
        super().__init__()
        self.asked = threading.Event()
        self.release = threading.Event()

    def route(self, raw: str):
        if raw.partition("?")[0] == HELD_PATH:
            self.asked.set()
            self.release.wait(self.HOLD)
            return b"<!doctype html><title>held-page</title><p id=name>held-page</p>", "text/html; charset=utf-8", {}
        return super().route(raw)


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        "(async () => {" + body + "})().then(v => done({ok: v ?? null}), e => done({error: String(e)}));"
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
class LastTabCloseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.main = cls.m.window_handles()[0]
        cls.base = cls.m.chrome("return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('');")
        cls.new_tab = cls.m.chrome(NEW_TAB_URL)

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def open_alone(self, page: str) -> int:
        """`page` as the only tab of a new browser window; returns the window's browsing context id.
        Marionette's own NewWindow is not supported in Nulavio, so the window is opened as the menu does."""
        self.m.switch_to(self.main)
        before = set(self.m.window_handles())
        window = chrome_async(self.m, OPEN_WINDOW)
        self.addCleanup(self.m.chrome, CLOSE_WINDOW, [window])
        created = harness.wait_until(lambda: [h for h in self.m.window_handles() if h not in before], timeout=15)
        self.assertEqual(len(created or []), 1, f"no new window: {created}")
        self.m.switch_to(created[0])
        self.m.navigate(self.base + page)
        return window

    def close_alone(self, page: str, state: str | None, button: str, query: str = "") -> None:
        opened = self.open_alone(page + query)
        # Wait for the expected state itself (a page may show "loading" first), or, for a page with no state,
        # for the page and its button: an empty state is falsy, and would make the wait run out its timeout.
        if state:
            reached = harness.wait_until(lambda: self.m.execute(PAGE_STATE, [button]) == state, timeout=20)
            self.assertTrue(reached, f"{page} did not reach its {state} state: {self.m.execute(PAGE_STATE, [button])}")
        else:
            loaded = harness.wait_until(lambda: self.m.execute(PAGE_STATE, [button]) is not None, timeout=20)
            self.assertTrue(loaded, f"{page} did not load")
        # The window opened for this case, by its id: a page an earlier failed case left open has the same path.
        alone = self.m.chrome(WINDOW_TABS, [opened])
        self.assertEqual(alone, [self.base + page + query], f"{page}{query} is not its window's only tab: {alone}")
        self.m.execute("document.querySelector(arguments[0]).click();", [button])
        self.m.switch_to(self.main)  # the page's tab goes away: drive from a tab that stays
        self.settled_on_new_tab(opened, f"{page}: {button}")

    def settled_on_new_tab(self, opened: int, what: str) -> None:
        # The new-tab page, by the address the override gives it (or its about: name while it loads).
        new_tab = {self.new_tab, "about:newtab"}

        def settled():
            tabs = self.m.chrome(WINDOW_TABS, [opened])
            return tabs if tabs and len(tabs) == 1 and tabs[0] in new_tab else None

        tabs = harness.wait_until(settled, timeout=20) or self.m.chrome(WINDOW_TABS, [opened])
        self.assertIsNotNone(tabs, f"{what} closed the window")
        self.assertEqual(len(tabs), 1, f"{what} left {tabs}")
        self.assertIn(tabs[0], new_tab, f"{what} left {tabs}, not the new-tab page")

    def test_01_close_or_cancel_in_a_windows_only_tab_leaves_the_window_on_a_new_tab(self):
        self.assertTrue(
            self.new_tab.startswith("moz-extension://") and self.new_tab.endswith("/newtab/newtab.html"), self.new_tab
        )
        for page, state, button in PAGES:
            with self.subTest(page=page):
                self.close_alone(page, state, button)

    def test_02_a_held_link_page_in_a_windows_only_tab_leaves_the_window_on_a_new_tab(self):
        other = chrome_async(self.m, PROFILES + "return P.create({name: 'Bancos'});")
        other_path = chrome_async(
            self.m,
            'const {SelectableProfileService} = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs");'
            "return (await SelectableProfileService.getProfile(args[0])).path;",
            [other],
        )
        # A recorder instead of what would start the other profile; put back when the test ends.
        chrome_async(
            self.m,
            ROUTING + "R.__calls = []; R.openIn = async (...a) => { R.__calls.push(a); return {action: 'delivered'}; };",
        )
        self.addCleanup(chrome_async, self.m, ROUTING + "delete R.openIn; delete R.__calls;")
        rule = chrome_async(
            self.m,
            ROUTING + "return R.addRule({site: 'held.example', match: 'host', action: 'ask', profileId: args[0]});",
            [other],
        )
        self.addCleanup(chrome_async, self.m, ROUTING + "await R.removeRule(args[0]);", [rule])
        for page, record, button in HELD:
            with self.subTest(page=page, button=button):
                held = chrome_async(
                    self.m,
                    ROUTING + "return R.hold(args[0], {u: 'https://held.example/page', r: args[1], why: args[2]});",
                    [page, rule if record.get("rule") else None, record.get("why")],
                )
                self.close_alone(page, None, button, f"?h={held}")
        # Only "Open in Bancos" forwards the held link and its bound profile directory.
        calls = chrome_async(self.m, ROUTING + "return R.__calls;")
        self.assertEqual(calls, [[other, "https://held.example/page", other_path]])

    def close_two_at_once(self) -> None:
        (first, _, first_button), (second, _, second_button) = PAGES[0], PAGES[1]  # neither shows a state
        before = set(self.m.window_handles())
        opened = self.open_alone(first)
        self.m.chrome(ADD_TAB, [opened, self.base + second])
        both = harness.wait_until(lambda: len(self.m.chrome(WINDOW_TABS, [opened]) or []) == 2, timeout=15)
        self.assertTrue(both, f"no second tab: {self.m.chrome(WINDOW_TABS, [opened])}")
        buttons = {self.base + first: first_button, self.base + second: second_button}
        handles = {}

        def loaded():
            # Marionette's handle list can lag behind the tabs (tests/lib/marionette.py): read it again each time,
            # until both pages are loaded behind handles of their own.
            for handle in set(self.m.window_handles()) - before - set(handles.values()):
                self.m.switch_to(handle)
                href = self.m.execute("return location.href;")
                if href in buttons and self.m.execute(PAGE_STATE, [buttons[href]]) is not None:
                    handles[href] = handle
            return set(handles) == set(buttons)

        harness.wait_until(loaded, timeout=30)
        self.assertEqual(set(handles), set(buttons), f"the pages did not load: {handles}")
        at = self.m.execute("return Date.now();") + 1500
        for href, handle in handles.items():
            self.m.switch_to(handle)
            self.m.execute(CLICK_AT, [buttons[href], at])
        self.m.switch_to(self.main)  # both tabs go away: drive from a tab that stays
        self.settled_on_new_tab(opened, f"{first} and {second} closing at once")

    def test_03_two_shell_pages_closing_at_once_leave_their_window_on_a_new_tab(self):
        for attempt in range(3):  # a race: several tries, each in a window of its own
            with self.subTest(attempt=attempt):
                self.close_two_at_once()

    def test_04_a_close_refused_while_the_tab_starts_loading_another_page_keeps_the_tab(self):
        """#1433: the page sets its address and clicks Close in one script, in a window with one other tab, while
        the new page's response is held before its headers. The close is refused, the tab stays in its window, and
        it loads the new page once the response is let through. With #1431's tab-closer.js, or the one before it, the
        tab is removed."""
        page, _, button = PAGES[0]  # guard/review.html, #close
        server = HeldServer().__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        origin = f"http://127.0.0.1:{server.port}"
        # Test profile only: an HTTPS-Only exception for the fixture's site, as a person gives one; the protection
        # stays on.
        chrome_async(
            self.m,
            "const p = Services.scriptSecurityManager.createContentPrincipalFromOrigin(args[0]);"
            "Services.perms.addFromPrincipal(p, 'https-only-load-insecure', Ci.nsIPermissionManager.ALLOW_ACTION);",
            [origin],
        )
        self.addCleanup(
            chrome_async,
            self.m,
            "const p = Services.scriptSecurityManager.createContentPrincipalFromOrigin(args[0]);"
            "Services.perms.removeFromPrincipal(p, 'https-only-load-insecure');",
            [origin],
        )
        held, other = server.url(HELD_PATH), server.url("/page/other")
        try:
            before = set(self.m.window_handles())
            opened = self.open_alone(page)
            created = [h for h in self.m.window_handles() if h not in before]
            self.assertEqual(len(created), 1, f"no handle for {page}: {created}")
            handle = created[0]
            loaded = harness.wait_until(lambda: self.m.execute(PAGE_STATE, [button]) is not None, timeout=20)
            self.assertTrue(loaded, f"{page} did not load")
            self.m.chrome(ADD_TAB, [opened, other])
            both = harness.wait_until(
                lambda: sorted(self.m.chrome(WINDOW_TABS, [opened]) or []) == sorted([self.base + page, other]), timeout=15
            )
            self.assertTrue(both, f"no second tab: {self.m.chrome(WINDOW_TABS, [opened])}")
            self.assertNotEqual(self.m.execute(STATUS_LEVEL), "error", f"{page} shows an error before its close")

            self.m.execute(LEAVE_AND_CLOSE, [held, button])

            def decided():
                # Removed: the page's tab left the window. Refused: the page, still there while the load is held,
                # says it could not close.
                self.m.switch_to(self.main)
                tabs = self.m.chrome(WINDOW_TABS, [opened])
                if tabs is None or self.base + page not in tabs:
                    return ("removed", tabs)
                try:
                    self.m.switch_to(handle)
                    level = self.m.execute(STATUS_LEVEL)
                except MarionetteError as error:
                    # The tab went away between the read above and this one (the closer without the watch removes it
                    # a few round trips after the click): that is a removal too, not a broken test.
                    if "no such window" not in str(error) and "discarded" not in str(error):
                        raise
                    self.m.switch_to(self.main)
                    return ("removed", self.m.chrome(WINDOW_TABS, [opened]))
                return ("refused", tabs) if level == "error" else None

            outcome = harness.wait_until(decided, timeout=20)
            self.m.switch_to(self.main)
            self.assertIsNotNone(outcome, f"the close was not decided: {self.m.chrome(WINDOW_TABS, [opened])}")
            self.assertEqual(outcome[0], "refused", f"the tab was removed while it loaded another page: {outcome[1]}")
            self.assertEqual(sorted(outcome[1]), sorted([self.base + page, other]), outcome[1])
            # The held page was asked for and the tab still shows the Shell page: the load had started and is held.
            self.assertTrue(harness.wait_until(server.asked.is_set, timeout=10), "the held page was never asked for")
            self.assertEqual(self.m.chrome(WINDOW_TABS, [opened]).count(self.base + page), 1)
        finally:
            server.release.set()  # never leave the request, and the server, hanging

        # Let through, the load goes on in the same tab, in the same window, next to the other tab.
        arrived = harness.wait_until(
            lambda: sorted(self.m.chrome(WINDOW_TABS, [opened]) or []) == sorted([held, other]), timeout=20
        )
        self.assertTrue(arrived, f"the tab did not load the held page: {self.m.chrome(WINDOW_TABS, [opened])}")
        self.m.switch_to(handle)
        try:
            self.assertEqual(harness.wait_until(lambda: self.m.execute(PAGE_TITLE), timeout=15), "held-page")
        finally:
            self.m.switch_to(self.main)


if __name__ == "__main__":
    unittest.main()
