"""A page opened in a new profile's first seconds, before uBlock Origin is ready (#875): a measurement.

On a new profile's first start the build's policy installs uBlock Origin from addons.mozilla.org, and uBlock Origin
then loads its lists. A request made before that is not filtered, and the requests made while it loads them are held
back and then let through: filtered since 1.78, filtered or not up to 1.77.4 (docs/security/residual-risks.md, R91).
This module measures that window on the real first start of a new profile, with the first-run sequence on as a person
gets it, in the two ways a person can reach a page that early:

- `test_01`: a link from another app starts the browser, so the page loads while the browser starts;
- `test_02`: the person chooses "Use the defaults" on the welcome as soon as it shows and opens a page at once.

The page asks for an image that uBlock Origin's default lists block by its address (`/adbanners/*`, the case
`test_engine_slice.py` 08 checks) beside a control image that no list blocks. Each reading counts the requests that
reached the local server; a reading where the control image never came says nothing and fails. While the early tab
is left alone, a new tab is opened again and again with a new address until the image is blocked there: that is the
moment the filter is ready for a new page. Then the early tab is checked, in this order (each step hides the one
before it): an image added to the page it shows, a new address in the same tab, a reload.

The new tab's content-filter line (#898): before each new tab's page the Shell's reading of uBlock Origin
(`NulavioPrivacy.filter()`, the one the line shows) is recorded, and no page it let through may follow a reading that
said it filters. A new tab opened after the early page and left open must turn to "active" by itself once the filter
is ready, and in `test_02` the new tab the person sees before opening the page is read too.

What is asserted holds however fast the network is: uBlock Origin is installed, a new tab is filtered within
`READY_WITHIN` seconds of the start, a page asked for while uBlock Origin holds requests is filtered when it lets them
go (its toolbar button says when it holds them: `asked_while_held`), and once a new tab is filtered, nothing the test
asks for afterwards leaves, in new tabs or in the early tab (R91 says so). Whether the first page's image left, and
how long each part of the window lasted, is recorded and not asserted: a JSON file per run in NULAVIO_TEST_ARTIFACTS
and one line on stderr (a case that stops before its end, failed or skipped, still writes what it measured, with
`complete` false). The times depend on the network, addons.mozilla.org and the machine, and the residual-risk entry
gives what the runs measured. What uBlock Origin hides inside a page (by element, not by request) is not measured
here.

Two traces come from the browser's own clocks: the new tab's line and uBlock Origin's toolbar button. Each takes its
clock's zero when its script runs, somewhere between the test sending the Marionette command and its answer, so each
of their times is a span on the test's clock, `at: [earliest, latest]`, from the reading before it that still saw the
state before (`after`) to its own (tests/lib/trace_clock.py: `placed`). An entry no reading came before has no
earliest (null): the state was already there when its trace began. The record keeps each trace's `*_base` span. A time
the test took itself, a fixture request or a probe, is a point. `order` compares two times and says "unordered" when
they are closer than their spans: that is how the record is read, and `line_vs_toolbar` uses it, setting each
"active" of the line against the own icon of the start of uBlock Origin running then, which it names.

It needs the network, as a first start does: without it uBlock Origin is never installed, and the module is skipped
and says so, or fails where the run requires the network (NULAVIO_REQUIRE_NETWORK=1).
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
from first_start_record import active_at_first_answer, asked_while_held, save, startup_error
from trace_clock import ceil2, floor2, line_vs_toolbar, placed, said_active

UBLOCK = "uBlock0@raymondhill.net"
READY_WITHIN = 180  # seconds after the engine process started: a new tab is filtered by then
READING = 20  # seconds a reading may take before it says nothing
# Seconds uBlock Origin held a first start's requests at most in R91's runs: a control image came at 31.0 s. The page
# given on the command line was requested before the hold (1.0-1.2 s, 9 of 9), but if it ever is held, the wait for it
# covers the hold, as `navigate()` does for the other pages, so that the run records it instead of failing (#913).
HELD = 35
AFTER_READY = 5  # rounds of (a new tab, an image added to the early page) once the filter is ready

ADDON = """
const done = arguments[arguments.length - 1];
const {AddonManager} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
AddonManager.getAddonByID(arguments[0]).then(
  a => done(a ? {active: a.isActive, version: a.version} : null), e => done({error: String(e)}));
"""
# Where uBlock Origin's install was when Marionette first answered (in the runs of 2026-11-27 it was always active).
FIRST_ANSWER = """
const done = arguments[arguments.length - 1];
const {AddonManager} = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
Promise.all([AddonManager.getAddonByID(arguments[0]), AddonManager.getAllInstalls()]).then(([addon, all]) => done({
  active: addon ? addon.isActive : null,
  installs: all.filter(install => /ublock/i.test(install.sourceURI?.spec ?? "")).map(install => install.state),
}), e => done({error: String(e)}));
"""
# What the new tab's content-filter line shows: uBlock Origin installed, active, and whether it filters yet (#898).
FILTER = """return ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioPrivacy.sys.mjs")
  .NulavioPrivacy.filter();"""
NEWTAB = "return WebExtensionPolicy.getByID('shell@nulavio.net').getURL('newtab/newtab.html');"
LINE = """const dd = document.querySelector('#status [data-status=filter]');
return dd?.dataset.level ? {level: dd.dataset.level, text: dd.textContent} : null;"""
# The same line in a tab left open, each change with `t`, its seconds after this script ran on the page's monotonic
# clock, and `after`, the reading before it, which still saw the line as it was (null for a line that already had a
# level when the watch began). The page's observer is called after the script that changed the line has run, so its
# time is only the latest; the line is also read every 100 ms (a background tab's timers may run less often) so that
# `after` is close. The test places them on its own clock (`placed`). Also what the page said in its polite status line
# (#filter-now) when the watch began and by the end. Set up in one call that does not wait, so the probes after it
# start at once; read with LINE_TRACE.
LINE_WATCH = """
const base = performance.now();
window.nulavioSaidAtWatch = document.getElementById('filter-now')?.textContent ?? null;
const dd = document.querySelector('#status [data-status=filter]');
const seen = (window.nulavioLineTrace = []);
let previous = null;
const note = () => {
  const t = (performance.now() - base) / 1000;
  const last = seen[seen.length - 1];
  if (dd.dataset.level && (!last || last.level !== dd.dataset.level || last.text !== dd.textContent)) {
    seen.push({t, after: previous, level: dd.dataset.level, text: dd.textContent});
  }
  previous = t;
};
note();
setInterval(note, 100);
new MutationObserver(note).observe(dd, {attributes: true, childList: true, characterData: true, subtree: true});
"""
LINE_TRACE = """return {trace: window.nulavioLineTrace ?? null, said_at_watch: window.nulavioSaidAtWatch ?? null,
  announced: document.getElementById('filter-now')?.textContent ?? null};"""
# uBlock Origin's toolbar button, every 100 ms from Marionette's first answer, each change with `t`, its seconds after
# this script ran on the window's monotonic clock, and `after`, the last sample before it that could read the button
# (null when none could: the first, or only "unreadable" ones before; null too when it reads again what that sample
# read, after "unreadable" ones, since the button did not change), so the change came after it (#898); from a new start
# on, at least the sample just before it, readable or not, since that one still saw the start before (OpenCodeReview
# rounds 1 and 2 on #1008). The test places them on its own clock (`placed`). "loading" from the start of its
# background, "own" once its request listener took over, and its badge "!" when a request went out while it had no
# listener (vAPI.Net in its js/vapi-background.js). A new `start` is a new start of the add-on. The Shell keeps the
# add-on manager's word where it cannot read the button (ublockReady() in NulavioPrivacy.sys.mjs returns null), so the
# trace says "unreadable", with the error and going on, both for a button that throws when read and for an engine
# without the browserAction API ("no browserActionFor"); "none" is the Shell's false: no add-on yet (`start` 0: the
# Shell reads it as not active before it looks at the API), or a readable API that gives no button yet.
# Read-only; it shows what NulavioPrivacy.filterReady() reads.
TRACE_START = """
const win = Services.wm.getMostRecentWindow("navigator:browser");
const { ExtensionParent } = ChromeUtils.importESModule("resource://gre/modules/ExtensionParent.sys.mjs");
const [id] = arguments, base = win.performance.now();
const trace = (win.nulavioFilterTrace = []);
let last = "", seen = null, starts = 0, previous = null, readable = "", sampled = null;
const look = () => {
  const t = (win.performance.now() - base) / 1000;
  const policy = WebExtensionPolicy.getByID(id);
  const ext = policy?.extension ?? null;
  const began = Boolean(ext && ext !== seen);
  if (began) { seen = ext; starts++; previous = sampled; }
  let data = null, error = null;
  if (ext) {
    try {
      const browserActionFor = ExtensionParent.apiManager.global.browserActionFor;
      if (typeof browserActionFor !== "function") {
        error = "no browserActionFor";
      } else {
        data = browserActionFor(ext)?.action?.getContextData(null) ?? null;
      }
    } catch (e) {
      error = String(e);
    }
  }
  const loading = data && JSON.stringify(data.icon ?? null).includes("-loading.");
  const icon = error ? "unreadable" : !data ? "none" : !Object.hasOwn(data, "icon") ? "manifest" : loading ? "loading" : "own";
  const now = {active: Boolean(policy?.active), icon, badge: data ? data.badgeText : null, start: starts, ...(error && {error})};
  const key = JSON.stringify(now);
  if (key !== last) { last = key; trace.push({t, after: key === readable ? null : previous, ...now}); }
  if (!error) { previous = t; readable = key; }
  sampled = t;
};
look();
win.nulavioFilterTraceTimer = win.setInterval(look, 100);
"""
TRACE_READ = """
const win = Services.wm.getMostRecentWindow("navigator:browser");
return win?.nulavioFilterTrace ?? null;
"""
IMAGES_DONE = "return document.readyState === 'complete' && [...document.images].every(i => i.complete);"
ADD_IMAGES = """
for (const src of arguments) { const image = new Image(); image.src = src; document.body.append(image); }
"""
# The window around the page while the first run is staged (test_firstrun_stage.py).
STAGED = "return document.documentElement.hasAttribute('nulavio-stage');"
# The new tab's own mark while a first-run card is its question (newtab.js, show()).
PAGE_STAGED = "return document.documentElement.hasAttribute('data-stage');"


def control(n: str) -> str:
    return f"/assets/control.png?n={n}"


def ad(n: str) -> str:
    return f"/adbanners/nulavio-test.png?n={n}"


def seconds_since_start(pid: int) -> float:
    """How long ago the process started, from the kernel's own record (/proc/<pid>/stat, field 22)."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    started = int(fields[19]) / os.sysconf("SC_CLK_TCK")
    return float(Path("/proc/uptime").read_text().split()[0]) - started


@unittest.skipUnless(harness.nulavio_engine(), "uBlock Origin comes with the Nulavio build's policies (NULAVIO_ENGINE)")
class FirstStartFilterWindowTest(unittest.TestCase):
    def setUp(self):
        self.server = harness.FixtureServer().__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.session = harness.GeckoProfileSession(name="Pessoal")
        self.addCleanup(self.session.cleanup)  # stops the engine and removes the temporary home
        self.artifacts = harness.artifacts_dir()  # kept after the run: the session's temporary home is removed
        self.counter = 0
        self.record: dict = {"complete": False}
        self.saved: str | None = None
        self.last_control = 0.0  # unrounded seconds since the start: the deadline is decided on it
        self.addCleanup(self.save)  # added last, so it runs first: whatever was measured is kept, even on a failure

    # -- clock and readings ---------------------------------------------------------------------------------
    def started(self) -> None:
        """Set the clock's zero to the moment the engine process started."""
        since = seconds_since_start(self.session.process.pid)
        self.zero = time.monotonic() - since
        self.m.set_context("chrome")
        try:
            asked = self.now()
            sample = self.m.execute_async(FIRST_ANSWER, [UBLOCK])
            answered = self.now()
            reading = sample if isinstance(sample, dict) else {"error": startup_error(sample)}
            self.record["ublock_at_first_answer"] = {"at": asked, **reading}
            # Already active then: that is when it was, not the first poll of `wait_for_the_filter`, which comes after
            # the first page's reading (#913). Only the version is looked up there.
            self.record["ublock_active_at"] = active_at_first_answer(sample, answered)
            self.toolbar_base = self.bracket(lambda: self.m.execute(TRACE_START, [UBLOCK]))
            self.record["ublock_trace_base"] = self.toolbar_base
        finally:
            self.m.set_context("content")
        # A startup sample that failed leaves the run without uBlock Origin's state at the start: the case fails, and
        # the cleanup keeps what it measured, with `complete` false (#913).
        error = startup_error(sample)
        if error is not None:
            raise AssertionError(f"could not measure: uBlock Origin's state at Marionette's first answer: {error}")

    def bracket(self, call) -> list[float]:
        """Run a Marionette call whose script takes a browser clock's zero, and return when it ran on the test's clock:
        [earliest, latest], from before the command was sent to after its answer came."""
        before = self.elapsed()
        call()
        return [floor2(before), ceil2(self.elapsed())]

    def toolbar_trace(self) -> object:
        """The toolbar trace, placed; as the browser gave it if TRACE_START's answer never came (no `toolbar_base`)."""
        return placed(self.m.chrome(TRACE_READ), getattr(self, "toolbar_base", None))

    def elapsed(self, moment: float | None = None) -> float:
        return (time.monotonic() if moment is None else moment) - self.zero

    def now(self, moment: float | None = None) -> float:
        """Seconds since the start, rounded for the record; decisions use `elapsed`."""
        return round(self.elapsed(moment), 2)

    def fresh(self, tag: str) -> str:
        self.counter += 1
        return f"{tag}{self.counter}"

    def read(self, n: str, asked: float, times: int = 1, ads_before: int = 0) -> dict:
        """One reading for `n`, asked for at `asked` (seconds since the start): when the control image reached the
        server (its `times`-th request), whether the image the lists block did too (more than `ads_before` times)
        and when it did, and when every image of the current page was done. Raises when the control image never
        came: such a reading says nothing."""
        if not harness.wait_until(lambda: len(self.server.hit_times(control(n))) >= times, timeout=READING):
            raise AssertionError(f"could not measure: the control image {control(n)} was not requested; {self.server.hits[-6:]}")
        if not harness.wait_until(lambda: self.m.execute(IMAGES_DONE), timeout=READING):
            raise AssertionError(f"could not measure: the page's images did not finish for n={n}")
        done = self.now()
        ads = self.server.hit_times(ad(n))
        self.last_control = self.elapsed(self.server.hit_times(control(n))[times - 1])
        return {
            "asked": asked,
            "requested": round(self.last_control, 2),
            "leaked": len(ads) > ads_before,
            "leaked_at": self.now(ads[ads_before]) if len(ads) > ads_before else None,
            "done": done,
        }

    def addon(self) -> dict | None:
        self.m.set_context("chrome")
        try:
            state = self.m.execute_async(ADDON, [UBLOCK])
        finally:
            self.m.set_context("content")
        if state and "error" in state:
            raise AssertionError(state["error"])
        return state

    def probe(self, into: list) -> None:
        """A new tab with a new address: is the image blocked there? The reading goes into `into` as soon as it is
        made, before the tab is closed: a failure while closing it does not lose it."""
        n = self.fresh("p")
        handle = self.m.new_tab()
        self.m.switch_to(handle)
        # What the new tab's line says now: "active" unless the reading is false (null, an unreadable button, leaves
        # the add-on manager's word, so "active" when it is active: filter() is false when it is not).
        ready = self.m.chrome(FILTER).get("ready")
        asked = self.now()
        self.m.navigate(self.server.url(f"/ads-fixture?n={n}"))
        into.append({**self.read(n, asked), "shell_ready": ready, "shell_says_active": ready is not False})
        if ready is not False and self.record.get("shell_ready_at") is None:
            self.record["shell_ready_at"] = asked
        self.m.send("WebDriver:CloseWindow")
        self.m.switch_to(self.early)

    # -- the measurement ------------------------------------------------------------------------------------
    def wait_for_the_filter(self) -> None:
        """New tabs, one after another, until two in a row are filtered; the early tab is not touched. The first of
        the two counts if its control image came before `READY_WITHIN`: the second then only confirms it."""
        probes, present, installed, streak = [], False, None, 0
        self.record["probes"] = probes  # filled as it goes: a failure keeps the probes made

        def before_the_deadline() -> bool:
            return self.elapsed() < READY_WITHIN or (streak == 1 and self.last_control < READY_WITHIN)

        def look_at_the_addon() -> None:
            nonlocal present, installed
            state = self.addon()
            present = present or state is not None
            if state and state["active"]:
                self.record["ublock_version"] = state["version"]
                if installed is None:  # the time is when it was first seen active (#913)
                    installed = self.now()
            self.record["ublock_active_at"] = installed

        # Active at Marionette's first answer: its time is that answer's (`started`), and only the version is read here.
        installed = self.record.get("ublock_active_at")
        while streak < 2 and before_the_deadline():
            if installed is None or "ublock_version" not in self.record:
                look_at_the_addon()
            self.probe(probes)
            streak = streak + 1 if not probes[-1]["leaked"] else 0
        if installed is None or "ublock_version" not in self.record:
            look_at_the_addon()  # it may have appeared or become active during the last probe
        if installed is None:
            # Installed but never active is a broken activation, not a missing network: it fails everywhere.
            self.assertFalse(present, f"uBlock Origin was installed by the policy but not active in {READY_WITHIN} s")
            message = f"uBlock Origin was not installed by the policy in {READY_WITHIN} s (no network?)"
            if os.environ.get("NULAVIO_REQUIRE_NETWORK") == "1":
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        self.assertEqual(streak, 2, f"a new tab was still not filtered {READY_WITHIN} s after the start: {probes[-4:]}")
        leaks = [p["leaked_at"] for p in probes if p["leaked"]]
        self.record["last_new_tab_leaked_at"] = leaks[-1] if leaks else None
        self.record["new_tab_filtered_at"] = probes[-2]["requested"]

    def check_the_early_tab(self, n: str) -> None:
        """Once the filter is ready for new tabs: the early tab's page, then a new address in it, then a reload."""
        same_document, later_probes = [], []
        self.record["new_tabs_after_ready"] = later_probes  # filled as it goes, as the probes are
        self.record["early_page_after_ready"] = same_document
        for _ in range(AFTER_READY):
            self.probe(later_probes)
            late = self.fresh(f"{n}-late")
            asked = self.now()
            self.m.execute(ADD_IMAGES, [control(late), ad(late)])
            same_document.append(self.read(late, asked))
        address = self.fresh("e")
        asked = self.now()
        self.m.navigate(self.server.url(f"/ads-fixture?n={address}"))
        self.record["early_tab_new_address"] = self.read(address, asked)
        # A reload asks for the same images again (the server says no-store): the second request of each counts.
        before, asked = len(self.server.hit_times(ad(address))), self.now()
        self.m.send("WebDriver:Refresh")
        self.record["early_tab_reload"] = self.read(address, asked, times=2, ads_before=before)

    def save(self) -> None:
        """Write the record once: from `finish`, or as a cleanup when the case stopped before it (a failure, a
        skip), with `complete` false and what was measured until then, or when the write in `finish` failed."""
        if self.saved:
            return
        case = self.record.get("case", "unknown")
        if "ublock_trace" not in self.record and getattr(self, "m", None) is not None:
            # A case that stopped early keeps uBlock Origin's toolbar trace too, if Marionette can still read it.
            try:
                self.record["ublock_trace"] = self.toolbar_trace()
            except Exception as e:  # the record is kept whatever the browser can still say
                self.record["ublock_trace"] = {"unreadable": str(e)}
        # Saved once written, not before: a write that fails in `finish` is tried again by the cleanup (#913). The name
        # is taken exclusively and the file renamed into it once written (tests/lib/first_start_record.py).
        self.saved = save(self.artifacts, case, time.strftime("%Y%m%dT%H%M%S"), self.record)
        if not self.record["complete"]:
            print(f"\nfirst-start-filter {case}: stopped before the end, partial record {self.saved}", file=sys.stderr)

    def finish(self) -> None:
        self.record["ublock_trace"] = self.toolbar_trace()
        # The tab left open against the toolbar: two browser clocks, so "unordered" when closer than their spans (#946).
        self.record["line_vs_toolbar"] = line_vs_toolbar(self.record.get("status_tab_line"), self.record["ublock_trace"])
        self.record["engine"] = self.m.chrome("return Services.appinfo.version + ' ' + Services.appinfo.appBuildID;")
        self.record["complete"] = True
        self.save()
        case, name, r = self.record["case"], self.saved, self.record

        def word(entry: dict) -> str:
            return f"LEAKED@{entry['leaked_at']}s" if entry["leaked"] else f"blocked@{entry['requested']}s"

        def said(c: dict) -> str:
            # Which start the own icon came from, and whether the line said it in that one (#1007), or that it never did.
            return said_active(c, r.get("status_tab_line"))

        print(
            f"\nfirst-start-filter {case}: first page asked@{r['first_page']['asked']}s {word(r['first_page'])},"
            f" uBlock Origin at the first answer {r['ublock_at_first_answer']}, active@{r['ublock_active_at']}s,"
            f" last new tab leaked@{r['last_new_tab_leaked_at']}s, new tab filtered@{r['new_tab_filtered_at']}s,"
            f" early page after ready {[word(e) for e in r['early_page_after_ready']]},"
            f" new address {word(r['early_tab_new_address'])}, reload {word(r['early_tab_reload'])};"
            f" the tab left open {said(r['line_vs_toolbar'])}, last {said(r['line_vs_toolbar']['last'])}"
            f" ({r['line_vs_toolbar']['starts']} starts in the toolbar trace);"
            f" new tabs after ready leaked {sum(p['leaked'] for p in r['new_tabs_after_ready'])}"
            f"/{len(r['new_tabs_after_ready'])}; uBlock Origin {r.get('ublock_version')}, engine {r['engine']}; {name}",
            file=sys.stderr,
        )
        # Raises when the toolbar trace could not be read. A run that asked for nothing during the hold says so: how
        # long the hold lasts depends on the network, so that alone is no failure.
        asked_held = asked_while_held(r)
        said_held = f"{len(asked_held)} pages asked for" if asked_held else "NOT CHECKED, no page was asked for"
        print(f"first-start-filter {case}: {said_held} while uBlock Origin held requests; {name}", file=sys.stderr)
        # What R91 says of the time after the window: once a new tab is filtered, everything is, the early tab too.
        after = [*r["new_tabs_after_ready"], *r["early_page_after_ready"], r["early_tab_new_address"], r["early_tab_reload"]]
        self.assertEqual([e for e in after if e["leaked"]], [], f"a request left after the filter was ready: {name}")
        # #898: a page asked for while uBlock Origin holds requests is filtered when it lets them go (since 1.78).
        held = [e for e in asked_held if e["leaked"]]
        self.assertEqual(held, [], f"a request uBlock Origin held while it loaded its lists was let go unfiltered: {name}")
        # #898: the new tab's line says "active" only once uBlock Origin filters, and says it once it does.
        probes = [*r["probes"], *r["new_tabs_after_ready"]]
        said_ready = [p for p in probes if p["shell_says_active"] and p["leaked"]]
        self.assertEqual(said_ready, [], f"the Shell said uBlock Origin filtered before a page it let through: {name}")
        still = [p for p in r["new_tabs_after_ready"] if not p["shell_says_active"]]
        self.assertEqual(still, [], f"still 'loading' once it filters: {name}")
        line = r.get("newtab_line_at_first_page")
        if line is not None and r["first_page"]["leaked"]:
            self.assertNotEqual(line["level"], "ok", f"the new tab said 'active' before a page it let through: {name}")

    # -- a new tab left open (#898) ---------------------------------------------------------------------------
    def open_status_tab(self) -> None:
        """A new tab of the Shell, opened once the early page is read and left open: its content-filter line is read
        again by the page itself until uBlock Origin filters, without a reload. Its line is traced from here, without
        waiting for it, so the probes start at once."""
        self.status_tab = self.m.new_tab()
        self.m.switch_to(self.status_tab)
        self.m.navigate(self.m.chrome(NEWTAB))
        self.line_base = self.bracket(lambda: self.m.execute(LINE_WATCH))
        self.record["status_tab_line_base"] = self.line_base
        self.m.switch_to(self.early)

    def read_status_tab(self) -> None:
        self.m.switch_to(self.status_tab)
        version = [self.record.get("ublock_version")]
        self.active_words = self.m.execute("return browser.i18n.getMessage('filterActive', [arguments[0]]);", version)
        turned = harness.wait_until(lambda: (lambda x: x if x and x["level"] == "ok" else None)(self.m.execute(LINE)), timeout=5)
        self.record["status_tab_after_ready"] = {"at": self.now(), **(turned or self.m.execute(LINE) or {})}
        line = self.m.execute(LINE_TRACE)
        self.record["status_tab_line"] = placed(line["trace"], self.line_base)
        self.record["status_tab_opened"] = (self.record["status_tab_line"] or [None])[0]
        self.record["status_tab_announced"] = line["announced"]
        self.record["status_tab_said_at_watch"] = line["said_at_watch"]
        self.m.switch_to(self.early)

    def assert_status_tab_turned(self) -> None:
        r = self.record
        self.assertEqual(r["status_tab_after_ready"].get("text"), self.active_words,
                         "the new tab left open did not turn to 'active' once it filtered")  # fmt: skip
        # It says so to a screen reader once, and only a real change: a tab that opened 'active' announces nothing. A
        # change said before the watch began (an install event right after the first reading) is a change too.
        if r["status_tab_said_at_watch"] or any(entry["level"] != "ok" for entry in r["status_tab_line"] or []):
            announced = r["status_tab_announced"] or ""
            self.assertTrue(announced.endswith(self.active_words), f"the change to 'active' was not announced: {announced!r}")
        else:
            self.assertEqual(r["status_tab_announced"], "", "the new tab announced its first reading")

    def find_tab(self, address: str) -> str:
        for handle in self.m.window_handles():
            self.m.switch_to(handle)
            if address in self.m.current_url():
                return handle
        raise AssertionError(f"no tab shows {address}")

    # -- the two ways to an early page ----------------------------------------------------------------------
    def test_01_a_link_from_another_app_that_starts_the_browser(self):
        self.record["case"] = "link"
        n = self.fresh("s")
        self.m = self.session.start(self.server.url(f"/ads-fixture?n={n}"), first_run=True)
        self.started()
        if not harness.wait_until(lambda: self.server.count(control(n)) >= 1, timeout=HELD + READING):
            raise AssertionError(f"could not measure: the address given at the start never loaded; {self.server.hits[-6:]}")
        self.early = self.find_tab(f"/ads-fixture?n={n}")
        self.record["first_page"] = self.read(n, asked=0.0)
        self.open_status_tab()
        self.wait_for_the_filter()
        self.check_the_early_tab(n)
        self.read_status_tab()
        self.finish()
        self.assert_status_tab_turned()

    def test_02_a_page_opened_as_soon_as_the_welcome_lets_the_person_through(self):
        self.record["case"] = "welcome"
        self.m = self.session.start(first_run=True)
        self.started()
        self.early = self.m.send("WebDriver:GetWindowHandle")["value"]
        # Shown and painted: the new tab stays `visibility: hidden` until it has its final shape (pages.css).
        skip = "return Boolean(document.getElementById('firstrun-skip')?.checkVisibility({ visibilityProperty: true }));"
        shown = harness.wait_until(lambda: self.m.execute(skip), timeout=READING)
        self.assertTrue(shown, "could not measure: the welcome of a new profile did not show")
        self.record["welcome_shown_at"] = self.now()
        self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#firstrun-skip")})

        # Ended on both sides: the page leaves its stage once the click's handler is done, and the window after it.
        def ended() -> bool:
            return not self.m.execute(PAGE_STAGED) and not self.m.chrome(STAGED)

        self.assertTrue(harness.wait_until(ended, timeout=READING), "the welcome did not end")
        self.record["welcome_ended_at"] = self.now()
        # The new tab the person sees before going to the page: its content-filter line (#898).
        line = harness.wait_until(lambda: self.m.execute(LINE), timeout=READING)
        self.assertTrue(line, "the new tab's content-filter line did not show before the page was opened")
        self.record["newtab_line_at_first_page"] = {"at": self.now(), **line}
        n = self.fresh("s")
        asked = self.now()
        self.m.navigate(self.server.url(f"/ads-fixture?n={n}"))
        self.record["first_page"] = self.read(n, asked)
        self.open_status_tab()
        self.wait_for_the_filter()
        self.check_the_early_tab(n)
        self.read_status_tab()
        self.finish()
        self.assert_status_tab_turned()


if __name__ == "__main__":
    unittest.main()
