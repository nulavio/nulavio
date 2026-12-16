"""Smart Profile Routing, M4a (docs/adr/0003-nulavio-profiles-and-routing.md). Nulavio build only.

Decisions are checked on the engine (Public Suffix List, IDN, URL parsing are
the engine's). Links "from another app" are delivered the way the desktop
delivers them: a command line sent through the engine's remote service to the
instance that receives links (here the "Trabalho" profile), over the private
D-Bus bus of harness.GeckoProfileSession. The fixture server counts requests,
and each instance is asked which tabs it has, so the tests show where a link
was loaded and that the wrong profile never requested it.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import harness
import routing_trace
import settings_page

from marionette import MarionetteError

SHELL = "resource://builtin-addons/nulavio-shell/modules"
# Trusted key events into the address bar, as Firefox's own tests type (see test_search.py).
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
PRELUDE = (
    f'const R = ChromeUtils.importESModule("{SHELL}/NulavioRouting.sys.mjs").NulavioRouting;'
    f'const D = ChromeUtils.importESModule("{SHELL}/NulavioRouter.sys.mjs");'
    f'const P = ChromeUtils.importESModule("{SHELL}/NulavioProfiles.sys.mjs").NulavioProfiles;'
    'const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")'
    ".SelectableProfileService;"
)

# #1559: Trabalho's half of the trace (RECEIVER_TRACE_INSTALL below) is put in with a Marionette call into Trabalho just
# before the move. The original test makes none there, and that call waits out a stop of Trabalho's main thread already
# under way, so the double delivery could then not come: it is off unless NULAVIO_TEST_TRACE_1559_RECEIVER=1 (a direct
# tests/run.py run; scripts/release/run_integration.sh does not pass it into its container). Without it the D-Bus
# monitor, Pessoal's records and the fixture's requests still tell one OpenURL from two and who sent each.
TRACE_RECEIVER = os.environ.get("NULAVIO_TEST_TRACE_1559_RECEIVER") == "1"
RECEIVER_OFF = (
    "not traced: off by default, since the call that puts it in before the move waits out a stall"
    " (NULAVIO_TEST_TRACE_1559_RECEIVER=1 puts it in)"
)

# The trace of test_06b's move (#1559, tests/lib/routing_trace.py). Passive: each wrapper calls the method it stands in
# for with the same arguments and `this`, returns what it returns and throws what it throws (the Shell reads a throw of
# sendCommandLine as "not delivered"), and its own bookkeeping is in a try of its own. The records hang on the singleton
# the Shell calls (a Marionette script's globals do not outlive it) and are read only after the moved tab appeared.
# Pessoal: SelectableProfileService.sendCommandLine and execProcess, the two ways the Shell's sendOrStart hands a line
# on (NulavioProfiles.sys.mjs): when each began (Date.now() and ChromeUtils.now()), its arguments, how long it took and
# what it threw.
SENDER_TRACE_INSTALL = """
const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")
  .SelectableProfileService;
if (SPS.__nulavioTrace1559) { return "already there"; }
// The marker first, and each method's own descriptor kept before it is wrapped: SENDER_TRACE_REMOVE undoes whatever
// was done, even when this script stopped partway.
const trace = {records: [], saved: {}};
Object.defineProperty(SPS, "__nulavioTrace1559", {value: trace, configurable: true});
for (const name of ["sendCommandLine", "execProcess"]) {
  const original = SPS[name];
  const wrapper = function (...args) {
    let record = null;
    try {
      record = {what: name, at: Date.now(), mono: ChromeUtils.now(), args: JSON.parse(JSON.stringify(args)), took: null};
      trace.records.push(record);
    } catch {}
    let value;
    try {
      value = original.apply(this, args);
    } catch (e) {
      try {
        record.took = ChromeUtils.now() - record.mono;
        record.threw = String(e?.name || e).slice(0, 200);
        record.result = e?.result ?? null;
      } catch {}
      throw e;
    }
    try { record.took = ChromeUtils.now() - record.mono; } catch {}
    return value;
  };
  trace.saved[name] = Object.getOwnPropertyDescriptor(SPS, name) ?? null;
  Object.defineProperty(SPS, name, {value: wrapper, configurable: true, writable: true});
}
return "installed";
"""
SENDER_TRACE_READ = """
const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")
  .SelectableProfileService;
return SPS.__nulavioTrace1559?.records ?? null;
"""
SENDER_TRACE_REMOVE = """
const SPS = ChromeUtils.importESModule("resource:///modules/profiles/SelectableProfileService.sys.mjs")
  .SelectableProfileService;
const trace = SPS.__nulavioTrace1559;
if (!trace) { return null; }
for (const [name, own] of Object.entries(trace.saved)) {
  if (own) { Object.defineProperty(SPS, name, own); } else { delete SPS[name]; }
}
delete SPS.__nulavioTrace1559;
return trace.records.length;
"""
# Trabalho: each command line NulavioRouting.handleCommandLine receives (Nulavio's command-line handler calls it on the
# singleton for every line, remote ones too), read before it consumes any flag; each TabOpen in every browser window,
# with the stack that opened it, and each window that opens meanwhile; and the gaps over 1 s between the ticks of a
# 200 ms timer, which show whether its main thread stopped (the double delivery needs it stopped for D-Bus's timeout).
RECEIVER_TRACE_INSTALL = """
const R = ChromeUtils.importESModule(arguments[0] + "/NulavioRouting.sys.mjs").NulavioRouting;
const {setInterval} = ChromeUtils.importESModule("resource://gre/modules/Timer.sys.mjs");
if (R.__nulavioTrace1559) { return "already there"; }
const trace = {
  lines: [], tabs: [], windows: [], gaps: [], watched: [], ids: new WeakMap(), next: 1,
  saved: Object.getOwnPropertyDescriptor(R, "handleCommandLine") ?? null, timer: null,
};
// The marker first: RECEIVER_TRACE_COLLECT undoes whatever was done, even when this script stopped partway.
Object.defineProperty(R, "__nulavioTrace1559", {value: trace, configurable: true});
const idOf = win => {
  if (!trace.ids.has(win)) { trace.ids.set(win, trace.next++); }
  return trace.ids.get(win);
};
trace.onTabOpen = event => {
  try {
    trace.tabs.push({ref: new WeakRef(event.target), record: {
      at: Date.now(), mono: ChromeUtils.now(), window: idOf(event.target.ownerGlobal), stack: new Error().stack,
    }});
  } catch {}
};
trace.watch = win => {
  try {
    win.gBrowser.tabContainer.addEventListener("TabOpen", trace.onTabOpen);
    trace.watched.push(new WeakRef(win));
    idOf(win);
  } catch {}
};
for (const win of Services.wm.getEnumerator("navigator:browser")) { trace.watch(win); }
trace.observer = subject => {
  try {
    trace.windows.push({at: Date.now(), mono: ChromeUtils.now(), window: idOf(subject), stack: new Error().stack});
    trace.watch(subject);
  } catch {}
};
Services.obs.addObserver(trace.observer, "browser-delayed-startup-finished");
const original = R.handleCommandLine;
Object.defineProperty(R, "handleCommandLine", {configurable: true, writable: true, value: function (cmdLine) {
  try {
    trace.lines.push({
      at: Date.now(), mono: ChromeUtils.now(), state: cmdLine.state,
      args: Array.from({length: cmdLine.length}, (_, i) => cmdLine.getArgument(i)),
    });
  } catch {}
  return original.apply(this, arguments);
}});
let last = ChromeUtils.now();
trace.timer = setInterval(() => {
  const now = ChromeUtils.now();
  if (now - last > 1000) { trace.gaps.push({at: Date.now(), gap: now - last}); }
  last = now;
}, 200);
return "installed";
"""
# Reads Trabalho's trace and removes all of it (the wrapper, the listeners, the observer, the timer); null when there is
# none (a new instance, or removed already).
RECEIVER_TRACE_COLLECT = """
const R = ChromeUtils.importESModule(arguments[0] + "/NulavioRouting.sys.mjs").NulavioRouting;
const {clearInterval} = ChromeUtils.importESModule("resource://gre/modules/Timer.sys.mjs");
const trace = R.__nulavioTrace1559;
if (!trace) { return null; }
if (trace.timer !== null) { clearInterval(trace.timer); }
try { Services.obs.removeObserver(trace.observer, "browser-delayed-startup-finished"); } catch {}
for (const ref of trace.watched) {
  try { ref.deref()?.gBrowser?.tabContainer.removeEventListener("TabOpen", trace.onTabOpen); } catch {}
}
// Defined before the wrapper, so restoring it undoes the wrapper or changes nothing.
if (trace.saved) { Object.defineProperty(R, "handleCommandLine", trace.saved); } else { delete R.handleCommandLine; }
delete R.__nulavioTrace1559;
const tabs = trace.tabs.map(({ref, record}) => {
  const tab = ref.deref();
  let url = null;
  try { url = tab?.linkedBrowser?.currentURI?.spec ?? null; } catch {}
  return {...record, url, open: Boolean(tab?.isConnected)};
});
return {lines: trace.lines, tabs, windows: trace.windows, gaps: trace.gaps};
"""


def chrome_async(m, body: str, args=()):
    script = (
        "const done = arguments[arguments.length - 1]; const args = Array.from(arguments).slice(0, -1);"
        f"(async () => {{ {PRELUDE} {body} }})().then(v => done({{ok: v ?? null}}), e => done({{error: e?.code ?? String(e)}}));"
    )
    m.set_context("chrome")
    try:
        return m.execute_async(script, list(args))
    finally:
        m.set_context("content")


@unittest.skipUnless(harness.nulavio_engine(), "Smart Profile Routing needs the Nulavio build (NULAVIO_ENGINE)")
class RoutingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = harness.FixtureServer().__enter__()
        cls.session = harness.GeckoProfileSession(name="Pessoal")
        cls.m = cls.session.start()
        cls.others: dict[str, harness.Marionette] = {}
        ids = {}
        for template, name in (("work", "Trabalho"), ("banking", "Bancos")):
            ids[name] = cls.call(f"return P.create({{templateId: '{template}', name: '{name}'}});")
        cls.ids = ids
        cls.ids["Pessoal"] = cls.call("return (await P.current()).id;")
        cls.paths = {name: Path(cls.call("return (await SPS.getProfile(args[0])).path;", pid)) for name, pid in ids.items()}
        for name in ("Trabalho", "Bancos"):
            harness.GeckoProfileSession.enable_marionette(cls.paths[name])
        cls.start_trace()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.stop_trace()
            for client in cls.others.values():
                try:
                    client.quit()
                except (OSError, ConnectionError, MarionetteError):
                    pass
            cls.session.cleanup()
        finally:
            cls.server.__exit__(None, None, None)

    # -- the trace of #1559 (tests/lib/routing_trace.py): never fails a test, says what it could not do ------------

    @classmethod
    def start_trace(cls) -> None:
        """dbus-monitor on the session's private bus, from here to tearDownClass, and the file of each test's times."""
        cls.trace_dir = None
        cls.monitor = routing_trace.BusMonitor(None, Path("/nonexistent"))
        try:
            cls.trace_dir = harness.artifacts_dir() / "routing-1559"
            cls.trace_dir.mkdir(parents=True, exist_ok=True)
            for name in ("dbus-monitor.txt", "06b-trace-running.txt", "06b-trace-cold.txt"):
                (cls.trace_dir / name).unlink(missing_ok=True)  # an earlier run's: a half not reached leaves none
            (cls.trace_dir / "test-times.jsonl").write_text("")
            cls.monitor = routing_trace.BusMonitor(
                cls.session.env.get("DBUS_SESSION_BUS_ADDRESS"), cls.trace_dir / "dbus-monitor.txt"
            )
            started = cls.monitor.start()
            if started is not None:
                cls.session.track(started)  # the session's clean-up kills and reaps it, if tearDownClass did not
        except Exception as e:  # the tests run as they would without it
            cls.monitor.note = f"no D-Bus trace: {e!r}"
        cls.note_times({"class": "start", "wall": time.time(), "dbus": cls.monitor.note})

    @classmethod
    def stop_trace(cls) -> None:
        try:
            cls.monitor.stop()
        except Exception as e:
            cls.monitor.note += f"; not stopped ({e!r})"
        cls.note_times({"class": "end", "wall": time.time(), "dbus": cls.monitor.note})

    @classmethod
    def note_times(cls, entry: dict) -> None:
        """One line of the routing class's times, written as it comes, so a run cut short keeps the ones before."""
        if cls.trace_dir is None:
            return
        try:
            with open(cls.trace_dir / "test-times.jsonl", "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def setUp(self):
        self.began = (time.time(), time.monotonic())

    def tearDown(self):
        ended = (time.time(), time.monotonic())
        self.note_times({"test": self._testMethodName, "start": self.began[0], "end": ended[0], "took": ended[1] - self.began[1]})

    def trace_move(self, receiver) -> dict:
        """Puts the trace in Pessoal (the sender) and in `receiver`, Trabalho's running instance (None: not there, see
        TRACE_RECEIVER), before a move; each one removed at the end of the test whatever happens. The notes say what
        could not be put, and how long each instance took to answer the call that put it (`installs`): a call into an
        instance whose main thread is stopped waits until it runs again, so a long one is itself the finding (the move
        after it may then find Trabalho answering, and the double delivery not come)."""
        notes: dict = {"installs": {}, "receiver": RECEIVER_OFF}
        began = time.monotonic()
        try:
            notes["sender"] = self.m.chrome(SENDER_TRACE_INSTALL)
        except Exception as e:
            notes["sender"] = f"not traced ({e!r})"
        notes["installs"]["Pessoal"] = time.monotonic() - began
        self.addCleanup(self.remove_sender_trace)
        if receiver is not None:
            began = time.monotonic()
            try:
                notes["receiver"] = receiver.chrome(RECEIVER_TRACE_INSTALL, [SHELL])
            except Exception as e:
                notes["receiver"] = f"not traced ({e!r})"
            notes["installs"]["Trabalho"] = time.monotonic() - began
            self.addCleanup(self.collect_receiver_trace, receiver)
        return notes

    def remove_sender_trace(self) -> None:
        with contextlib.suppress(Exception):  # Pessoal's trace goes with its instance
            self.m.chrome(SENDER_TRACE_REMOVE)

    def collect_receiver_trace(self, receiver) -> object:
        """Trabalho's records, with its trace removed; what went wrong instead, as text."""
        try:
            found = receiver.chrome(RECEIVER_TRACE_COLLECT, [SHELL])
        except Exception as e:
            return f"not read ({e!r})"
        return found if found is not None else "not traced (no trace in this instance)"

    @contextlib.contextmanager
    def reported_if_raised(self, half: str, path: str, t0: tuple[float, float], notes: dict, receiver, why: str):
        """Around a move and the wait for its tab: when either raises (the tab never came, an instance stopped
        answering), the move's report is written all the same and its summary added to the error, which goes on as it
        was."""
        try:
            yield
        except Exception as e:
            with contextlib.suppress(Exception):
                e.add_note(self.move_report(half, path, t0, notes, receiver, why))
            raise

    def move_report(self, half: str, path: str, t0: tuple[float, float], notes: dict, receiver, why: str) -> str:
        """The summary of a move begun at `t0` (time.time(), time.monotonic()), read once its tab appeared (or once
        waiting for it raised): written to the artifacts as 06b-trace-<half>.txt, with the raw records (each TabOpen's
        stack among them), and returned for the assertion's message. `why`: Trabalho's line when `receiver` is None.
        Whatever it could not read, it says so."""
        wall, mono = t0
        try:
            sender = self.m.chrome(SENDER_TRACE_READ)
            sender = notes.get("sender") if sender is None else [r for r in sender if (r.get("at") or 0) / 1000 >= wall - 0.1]
        except Exception as e:
            sender = f"not read ({e!r})"
        got = why if receiver is None else self.collect_receiver_trace(receiver)
        try:
            messages = self.monitor.messages()
        except Exception as e:
            messages, self.monitor.note = None, f"{self.monitor.note}; not read ({e!r})"
        address = self.session.env.get("DBUS_SESSION_BUS_ADDRESS")
        try:
            snapshot = routing_trace.bus_snapshot(address) if messages is not None else ({}, {}, None)
        except Exception as e:
            snapshot = ({}, {}, f"no bus snapshot ({e!r})")
        profiles = {"Pessoal": str(self.session.profile_dir), **{name: str(p) for name, p in self.paths.items()}}
        try:
            pid_labels = {pid: name for name, p in profiles.items() for pid in self.session.processes_for(Path(p))}
            if self.session.process is not None:
                pid_labels[self.session.process.pid] = "Pessoal"  # started with -P, so no path among its arguments
        except Exception:
            pid_labels = {}
        try:
            hits = [wall + (when - mono) for when in self.server.hit_times(path)]
        except Exception:
            hits = None
        try:
            summary = routing_trace.summarize(
                path,
                wall,
                bus_note=self.monitor.status(),
                messages=messages,
                snapshot=snapshot,
                profiles=profiles,
                pid_labels=pid_labels,
                sender=sender,
                receiver=got,
                hits=hits,
                installs=notes.get("installs") if half == "running" else None,
            )
        except Exception as e:
            summary = f"trace of {path} (#1559): not summarized ({e!r})"
        if self.trace_dir is not None:
            try:
                raw = {
                    "t0": wall,
                    "notes": notes,
                    "open_url": routing_trace.open_urls(messages, since=wall - 0.1) if messages is not None else None,
                    "snapshot": snapshot,
                    "pid_labels": pid_labels,
                    "sender": sender,
                    "receiver": got,
                }
                text = f"{summary}\n\nraw (times in ms since the epoch in the engines, s in the rest):\n"
                (self.trace_dir / f"06b-trace-{half}.txt").write_text(text + json.dumps(raw, indent=1, default=str))
            except Exception as e:
                summary += f"\n  (06b-trace-{half}.txt not written: {e!r})"
        return summary

    def assert_requested_once_traced(self, path: str, what: str, summary: str) -> None:
        try:
            self.assert_requested_once(path, what)
        except AssertionError as e:
            raise self.failureException(f"{e}\n{summary}") from None

    # -- helpers -----------------------------------------------------------

    @classmethod
    def call(cls, body: str, *args):
        result = chrome_async(cls.m, body, args)
        if "error" in result:
            raise AssertionError(f"routing call failed: {result['error']}")
        return result["ok"]

    def error_of(self, body: str, *args):
        return chrome_async(self.m, body, args).get("error")

    def local(self, path: str) -> str:
        return f"http://localhost:{self.server.port}{path}"

    def instance(self, name: str) -> harness.Marionette:
        """Connect to a profile's instance (started by the browser), once it runs."""
        path = self.paths[name]
        self.assertTrue(harness.wait_until(lambda: self.session.processes_for(path), timeout=60), f"{name} did not start")
        if name not in self.others:
            self.others[name] = harness.GeckoProfileSession.connect(path, timeout=90)
        return self.others[name]

    def start(self, name: str) -> harness.Marionette:
        self.call("return P.switchTo(args[0]);", self.ids[name])
        client = self.instance(name)
        time.sleep(1.5)  # let its profile service load the group's rules
        return client

    def stop(self, name: str) -> None:
        client = self.others.pop(name)
        client.quit()
        path = self.paths[name]
        self.assertTrue(harness.wait_until(lambda: not self.session.processes_for(path), timeout=30))
        (path / "MarionetteActivePort").unlink(missing_ok=True)

    def deliver(self, receiver: str, args: list[str]) -> None:
        """What an external app's link does: a command line for the running instance."""
        self.call(
            "Cc['@mozilla.org/remote;1'].getService(Ci.nsIRemoteService).sendCommandLine(args[0], args[1], false);",
            str(self.paths[receiver]),
            args,
        )

    def tabs(self, client) -> list[str]:
        urls = []
        for handle in client.window_handles():
            client.switch_to(handle)
            try:
                urls.append(client.current_url())
            except MarionetteError:
                urls.append("")
        return urls

    def held_page(self, client, page: str, needle: str) -> bool:
        """Switch `client` to its tab showing `page` (ask or blocked) for an address containing `needle`. The
        page's own address carries only the id of the held link, so the address is read from the page."""
        ready = "return document.documentElement?.dataset.ready === 'true';"
        for handle in client.window_handles():
            client.switch_to(handle)
            try:
                if f"/routing/{page}.html" not in client.current_url():
                    continue
                harness.wait_until(lambda: client.execute(ready), timeout=10)
                if needle in client.execute("return document.getElementById('url').textContent;"):
                    return True
            except MarionetteError:
                continue
        return False

    def own_tabs(self) -> list[str]:
        return self.m.chrome("return gBrowser.browsers.map(b => b.currentURI.spec);")

    def hits(self, path: str) -> int:
        return len(self.server.requests_to(path))

    def assert_requested_once(self, path: str, what: str) -> None:
        """`path` was requested exactly once. When it was not, the message says when each request without a query came
        and which tabs each running profile shows: a second request from another profile's tab and a second load in
        the same one read differently there, and a failure seen once could not be told apart afterwards (#1559)."""
        count = self.hits(path)
        if count == 1:
            return
        times = self.server.hit_times(path)
        after = ", ".join(f"+{when - times[0]:.2f} s" for when in times[1:])
        try:
            shown = {"Pessoal": self.own_tabs(), **{name: self.tabs(client) for name, client in self.others.items()}}
        except (OSError, MarionetteError) as e:  # an instance gone: the count is still the failure to report
            shown = f"not read ({e})"
        self.fail(f"{what} was requested {count} times (after the first: {after or 'none'}); the tabs: {shown}")

    def open_from_link_menu(self, profile: str) -> None:
        """Right-click the page's #go link and choose a profile in its "Open link in profile" item."""
        menu_item = 'document.querySelector("[id$=\\"nulavio-open-link-in\\"]")'
        self.m.context_click("#go")
        shown = harness.wait_until(
            lambda: self.m.chrome(
                "const m = document.getElementById('contentAreaContextMenu');"
                f"const item = {menu_item};"
                "return m.state === 'open' && item && !item.hidden ? item.getAttribute('label') : null;"
            ),
            timeout=10,
        )
        try:
            self.assertTrue(shown, "the link menu has no 'Open link in profile' item")
            target = self.m.chrome(
                f"const item = {menu_item};"
                "const choice = [...item.querySelectorAll('menuitem')].find(i => i.getAttribute('label') === arguments[0]);"
                "if (!choice) { return [...item.querySelectorAll('menuitem')].map(i => i.getAttribute('label')); }"
                "choice.click(); document.getElementById('contentAreaContextMenu').hidePopup(); return 'clicked';",
                [profile],
            )
            self.assertEqual(target, "clicked")
        finally:
            self.m.chrome("document.getElementById('contentAreaContextMenu')?.hidePopup();")

    # -- the decision engine (pure, on the engine's PSL and IDN) -------------

    def test_01_decisions(self):
        cases = self.call(
            """
            const rules = D.parseRules(JSON.stringify([
              {id: "h1", match: "host", value: "mail.example.com", action: "open-in", profileId: 2},
              {id: "d1", match: "domain", value: "example.com", action: "open-in", profileId: 3},
              {id: "s1", match: "host", value: "public.example.com", action: "stay"},
              {id: "i1", match: "domain", value: "xn--bcher-kva.example", action: "ask", profileId: 2},
              {id: "u1", match: "domain", value: "bbc.co.uk", action: "open-in", profileId: 2},
              {id: "ip", match: "host", value: "127.0.0.1", action: "open-in", profileId: 3},
              {id: "bad", match: "host", value: "UPPER.example.com", action: "open-in", profileId: 2},
              {id: "bad2", match: "domain", value: "x.org", action: "open-in"},
            ]));
            const d = (url, extra = {}) => {
              const r = D.decide({url, rules, ...extra});
              return [r.action, r.profileId, r.reason];
            };
            return {
              count: rules.length,
              host: d("https://mail.example.com/inbox"),
              domain: d("https://www.example.com/a?b"),
              caseAndDot: d("HTTPS://WWW.EXAMPLE.COM./x"),
              stayRule: d("https://public.example.com/"),
              idn: d("http://bücher.example/"),
              psl: d("https://news.bbc.co.uk/"),
              suffixOnly: d("https://co.uk/"),
              ip: d("http://127.0.0.1:8080/x"),
              otherIp: d("http://127.0.0.2/"),
              lookalike: d("https://example.com.evil.net/"),
              lookalike2: d("https://evilexample.com/"),
              userinfo: d("https://www.example.com@evil.net/"),
              javascript: d("javascript:alert(1)"),
              data: d("data:text/html,hi"),
              file: d("file:///etc/passwd"),
              about: d("about:config"),
              privateWin: d("https://www.example.com/", {isPrivate: true}),
              disabled: d("https://www.example.com/", {enabled: false}),
              explicit: d("https://mail.example.com/", {explicitProfileId: 3, currentProfileId: 1}),
              explicitHere: d("https://mail.example.com/", {explicitProfileId: 1, currentProfileId: 1}),
              alreadyHere: d("https://www.example.com/", {currentProfileId: 3}),
              garbage: d("not a url"),
            };
            """
        )
        self.assertEqual(cases.pop("count"), 6, "malformed stored rules must be dropped")
        expected = {
            "host": ["open-in", 2, "host"],
            "domain": ["open-in", 3, "domain"],
            "caseAndDot": ["open-in", 3, "domain"],
            "stayRule": ["stay", None, "rule"],
            "idn": ["ask", 2, "domain"],
            "psl": ["open-in", 2, "domain"],
            "suffixOnly": ["stay", None, "no-rule"],
            "ip": ["open-in", 3, "host"],
            "otherIp": ["stay", None, "no-rule"],
            "lookalike": ["stay", None, "no-rule"],
            "lookalike2": ["stay", None, "no-rule"],
            "userinfo": ["stay", None, "no-rule"],
            "javascript": ["stay", None, "scheme"],
            "data": ["stay", None, "scheme"],
            "file": ["stay", None, "scheme"],
            "about": ["stay", None, "scheme"],
            "privateWin": ["stay", None, "private"],
            "disabled": ["stay", None, "disabled"],
            "explicit": ["open-in", 3, "explicit"],
            "explicitHere": ["stay", None, "explicit"],
            "alreadyHere": ["stay", None, "already-here"],
            "garbage": ["stay", None, "invalid-url"],
        }
        for name, want in expected.items():
            with self.subTest(case=name):
                self.assertEqual(cases[name], want)

    def test_02_rule_validation_and_command_lines(self):
        result = self.call(
            """
            const v = input => { try { return D.validateRule(input); } catch (e) { return e.code; } };
            const p = a => { const r = D.parseCommandLine(a); return r.supported ? r.items.map(i => i.value) : null; };
            return {
              host: v({site: "https://Mail.Example.com/path?q", match: "host", action: "open-in", profileId: 2}),
              domainFromSub: v({site: "a.b.Bücher.example", match: "domain", action: "ask", profileId: 2}),
              suffix: v({site: "co.uk", match: "domain", action: "open-in", profileId: 2}),
              localhost: v({site: "localhost", match: "domain", action: "open-in", profileId: 2}),
              ipDomain: v({site: "127.0.0.1", match: "domain", action: "open-in", profileId: 2}),
              noProfile: v({site: "example.com", match: "domain", action: "open-in"}),
              badMatch: v({site: "example.com", match: "regex", action: "stay"}),
              script: v({site: "javascript:alert(1)", match: "host", action: "stay"}),
              spaces: v({site: "exa mple.com", match: "host", action: "stay"}),
              stay: v({site: "public.example.com", match: "host", action: "stay", profileId: 5}),
              bare: p(["https://a.example/"]),
              flags: p(["-new-tab", "https://a.example/", "--url", "https://b.example/", "-new-window", "c.example"]),
              privateWin: p(["-private-window", "https://a.example/"]),
              search: p(["-search", "words"]),
              missing: p(["-new-tab"]),
              flagAsValue: p(["-url", "-private-window"]),
            };
            """
        )
        self.assertEqual(result["host"], {"match": "host", "value": "mail.example.com", "action": "open-in", "profileId": 2})
        self.assertEqual(result["domainFromSub"]["value"], "xn--bcher-kva.example")
        for key in ("suffix", "localhost", "ipDomain"):
            self.assertEqual(result[key], "no-domain", key)
        self.assertEqual(result["noProfile"], "invalid-profile")
        self.assertEqual(result["badMatch"], "invalid-match")
        self.assertEqual(result["script"], "invalid-site")
        self.assertEqual(result["spaces"], "invalid-site")
        self.assertIsNone(result["stay"]["profileId"])
        self.assertEqual(result["bare"], ["https://a.example/"])
        self.assertEqual(result["flags"], ["https://a.example/", "https://b.example/", "c.example"])
        for key in ("privateWin", "search", "missing", "flagAsValue"):
            self.assertIsNone(result[key], f"{key} must leave the command line alone")

    # -- rules ---------------------------------------------------------------

    def test_03_rules_are_validated_shared_and_replaceable(self):
        bank = self.ids["Bancos"]
        first = self.call("return R.addRule({site: 'localhost', match: 'host', action: 'open-in', profileId: args[0]});", bank)
        again = self.call("return R.addRule({site: 'LOCALHOST.', match: 'host', action: 'open-in', profileId: args[0]});", bank)
        state = self.call("return R.state();")
        self.assertEqual([r["id"] for r in state["rules"]], [again], "a second rule for the same site replaces the first")
        self.assertNotEqual(first, again)
        self.assertEqual(state["rules"][0]["profileName"], "Bancos")
        self.assertEqual(
            self.error_of("return R.addRule({site: 'x.org', match: 'domain', action: 'open-in', profileId: 999});"),
            "invalid-profile",
        )
        shared = json.loads(self.call("return SPS.getDBPref('nulavio.routing.rules');"))
        self.assertEqual([r["id"] for r in shared], [again], "rules are not in the group store")
        rule_for = self.call("return R.ruleFor(args[0]);", self.local("/page/x"))
        self.assertEqual(rule_for["rule"]["id"], again)
        type(self).bank_rule = again

    # -- links from other apps ---------------------------------------------------

    def test_04_link_opens_in_the_rule_profile_and_nowhere_else(self):
        work = self.start("Trabalho")  # the instance that receives links from other apps
        self.deliver("Trabalho", [self.local("/page/routed-1")])
        bank = self.instance("Bancos")
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/routed-1"), timeout=30))
        time.sleep(1)
        self.assert_requested_once("/page/routed-1", "the link")
        self.assertTrue(any(u.endswith("/page/routed-1") for u in self.tabs(bank)), "not open in Bancos")
        self.assertFalse(any("/page/routed-1" in u for u in self.tabs(work)), "it was opened in Trabalho too")

        # The target already runs: the next link reaches it, no second instance.
        before = self.session.processes_for(self.paths["Bancos"])
        self.deliver("Trabalho", [self.local("/page/routed-2")])
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/routed-2"), timeout=30))
        self.assertEqual(self.session.processes_for(self.paths["Bancos"]), before)
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/routed-2") for u in self.tabs(bank)), timeout=10))

    def test_04b_the_band_says_the_rule_opened_it_here(self):
        """D-UX19: "Aberto pela sua regra · Mudar" next to the profile, only while the tab shows that rule's site."""
        bank = self.instance("Bancos")
        self.deliver("Trabalho", [self.local("/page/routed-notice")])
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/routed-notice") for u in self.tabs(bank)), timeout=30))
        for handle in bank.window_handles():
            bank.switch_to(handle)
            if bank.current_url().endswith("/page/routed-notice"):
                break
        notice = (
            "const n = document.querySelector('#nulavio-band-widget .nv-band-route');"
            "return n && !n.hidden ? {text: n.textContent, label: n.getAttribute('aria-label')} : null;"
        )
        shown = harness.wait_until(lambda: bank.chrome(notice), timeout=15)
        self.assertTrue(shown, "no notice for a link the rule sent here")
        self.assertIn("pela sua regra", shown["text"])
        self.assertIn("Bancos", shown["label"])
        self.assertTrue(shown["label"].startswith(shown["text"]), shown)  # WCAG 2.5.3: the visible words lead the name
        # The same tab on a site no rule sends here: the notice goes.
        bank.navigate(f"http://127.0.0.1:{self.server.port}/page/not-routed")
        self.assertTrue(harness.wait_until(lambda: bank.chrome(notice) is None, timeout=15))
        # A site of the rule typed here (not sent by another profile) gets no notice.
        bank.navigate(self.local("/page/typed-here"))
        time.sleep(1)
        self.assertIsNone(bank.chrome(notice))
        # Review F3: the person's own tab on a site of the rule, selected in another window, never takes
        # the notice of a link routed meanwhile; only the tab that link opened shows it.
        before = set(bank.window_handles())
        bank.chrome("OpenBrowserWindow();")
        self.assertTrue(harness.wait_until(lambda: set(bank.window_handles()) - before, timeout=20))
        mine = (set(bank.window_handles()) - before).pop()
        bank.switch_to(mine)
        # The new window's own first page can replace one navigated to while it still loads: the page is
        # taken as shown only once the window has started and nothing loads in its tab.
        settled = (
            "return window.gBrowserInit?.delayedStartupFinished === true"
            " && !gBrowser.selectedBrowser.webProgress?.isLoadingDocument;"
        )

        def on_mine() -> bool:
            if not bank.chrome(settled):
                return False
            if not bank.current_url().endswith("/page/mine"):
                bank.navigate(self.local("/page/mine"))
            return bank.chrome(settled) and bank.current_url().endswith("/page/mine")

        self.assertTrue(harness.wait_until(on_mine, timeout=20), bank.current_url())
        self.deliver("Trabalho", [self.local("/page/routed-again")])
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/routed-again") for u in self.tabs(bank)), timeout=30))
        select = (
            "const t = gBrowser.tabs.find(t => t.linkedBrowser.currentURI.spec.endsWith(arguments[0]));"
            "if (t) { gBrowser.selectedTab = t; } return Boolean(t);"
        )

        # Select the person's own tab wherever the browser put the windows, then read that window's band.
        def select_anywhere(path: str) -> bool:
            for handle in bank.window_handles():
                bank.switch_to(handle)
                if bank.chrome(select, [path]):
                    return True
            return False

        self.assertTrue(harness.wait_until(lambda: select_anywhere("/page/mine"), timeout=10), "the person's own tab is gone")
        time.sleep(2)  # more than one band refresh
        self.assertIsNone(bank.chrome(notice), "the person's own tab took the notice")
        for handle in bank.window_handles():
            bank.switch_to(handle)
            if bank.chrome(select, ["/page/routed-again"]):
                self.assertTrue(harness.wait_until(lambda: bank.chrome(notice), timeout=10), "the routed tab has no notice")
                break
        else:
            self.fail("the routed tab was not found")
        bank.switch_to(mine)
        bank.send("WebDriver:CloseWindow")

    def test_05_ask_first_loads_nothing_until_the_user_chooses(self):
        self.call("await R.setRuleAction(args[0], 'ask');", self.bank_rule)
        time.sleep(1.5)
        work = self.others["Trabalho"]
        self.deliver("Trabalho", [self.local("/page/asked")])
        ask = harness.wait_until(lambda: [u for u in self.tabs(work) if "/routing/ask.html" in u], timeout=20)
        self.assertTrue(ask, "no question was shown")
        time.sleep(1)
        self.assertEqual(self.hits("/page/asked"), 0, "the site was loaded before the user chose")
        # The user chooses Bancos on the question page.
        for handle in work.window_handles():
            work.switch_to(handle)
            if "/routing/ask.html" in work.current_url():
                break
        harness.wait_until(lambda: work.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=10)
        self.assertIn("/page/asked", work.execute("return document.getElementById('url').textContent;"))
        # UX4 (SPA-07/24): here → there, both named; "remember" above the buttons it changes; why.
        page = work.execute(
            "const $ = id => document.getElementById(id);"
            "return {from: document.querySelector('#route-from .route__name')?.textContent,"
            " to: document.querySelector('#route-to .route__name')?.textContent, route: !$('route').hidden,"
            " buttons: [...document.querySelectorAll('#actions button')].map(b => [b.className.split(' ')[1], b.textContent]),"
            " remember: !$('remember-field').hidden,"
            " rememberFirst: Boolean($('remember-field').compareDocumentPosition($('actions')) & 4),"
            " why: !$('why').hidden,"
            " described: document.querySelector('#actions .button--primary').getAttribute('aria-describedby')};"
        )
        dont = work.execute("return browser.i18n.getMessage('routingDontOpen');")
        self.assertEqual(
            page,
            {
                "from": "Trabalho",
                "to": "Bancos",
                "route": True,
                "buttons": [
                    ["button--primary", "Abrir em Bancos"],
                    ["button--secondary", "Abrir em Trabalho"],
                    ["button--quiet", dont],
                ],
                "remember": True,
                "rememberFirst": True,
                "why": True,
                "described": "explain",
            },
        )
        work.send("WebDriver:ElementClick", {"id": work.find_element("#actions .button--primary")})
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/asked"), timeout=30))
        self.assertTrue(
            harness.wait_until(lambda: any(u.endswith("/page/asked") for u in self.tabs(self.others["Bancos"])), timeout=10)
        )
        self.assertFalse(any("/page/asked" in u and "routing" not in u for u in self.tabs(work)))
        self.call("await R.setRuleAction(args[0], 'open-in');", self.bank_rule)

    def test_06_explicit_and_unsupported_command_lines_are_not_routed(self):
        time.sleep(1.5)
        work = self.others["Trabalho"]
        # Sent by routing or by an explicit choice: never routed again (no loops).
        self.deliver("Trabalho", ["--nulavio-routed", "-new-tab", self.local("/page/explicit")])
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/explicit") for u in self.tabs(work)), timeout=20))
        # Private windows are never moved to another profile.
        self.deliver("Trabalho", ["-private-window", self.local("/page/private")])
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/private"), timeout=20))
        self.assertFalse(any(u.endswith("/page/private") for u in self.tabs(self.others["Bancos"])))

    def test_06b_a_tab_moved_with_the_engines_menu_stays_in_the_chosen_profile(self):
        """#715: the engine's own "Move tab to profile" is the person's explicit choice, first in ADR 0003's
        precedence (R21). Its launch goes through the Shell's check in front of SelectableProfileService.launchInstance,
        which sends the address with the routed flag: a site whose rule names Bancos stays in Trabalho, where the
        person moved it, whether Trabalho runs or starts for it."""
        move = (
            "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
            " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);"
        )
        bank = self.others["Bancos"]
        work = self.others["Trabalho"]
        # Running: localhost has the bank rule (open in Bancos).
        self.assertEqual(self.call("return R.ruleFor(args[0]);", self.local("/page/moved-running"))["rule"]["id"], self.bank_rule)
        # #1559: which way the line went (the trace above, tests/lib/routing_trace.py), read once the tab is there.
        traced = work if TRACE_RECEIVER else None
        notes = self.trace_move(traced)
        t0 = (time.time(), time.monotonic())
        with self.reported_if_raised("running", "/page/moved-running", t0, notes, traced, RECEIVER_OFF):
            self.m.chrome(move, [self.ids["Trabalho"], self.local("/page/moved-running")])
            self.assertTrue(
                harness.wait_until(lambda: any(u.endswith("/page/moved-running") for u in self.tabs(work)), timeout=20),
                self.tabs(work),
            )
        time.sleep(1)
        summary = self.move_report("running", "/page/moved-running", t0, notes, traced, RECEIVER_OFF)
        self.assert_requested_once_traced("/page/moved-running", "the moved tab", summary)
        self.assertFalse(any("/page/moved-running" in u for u in self.tabs(bank)), "the rule moved it back to Bancos")
        # Cold: Trabalho is not running, so the engine starts it with the address.
        self.stop("Trabalho")
        t0 = (time.time(), time.monotonic())
        started = "not traced: the move started it (a trace is put in a running instance, before the move)"
        with self.reported_if_raised("cold", "/page/moved-cold", t0, notes, None, started):
            self.m.chrome(move, [self.ids["Trabalho"], self.local("/page/moved-cold")])
            work = self.instance("Trabalho")
            self.assertTrue(
                harness.wait_until(lambda: any(u.endswith("/page/moved-cold") for u in self.tabs(work)), timeout=30),
                self.tabs(work),
            )
        time.sleep(1)
        summary = self.move_report("cold", "/page/moved-cold", t0, notes, None, started)  # Pessoal's records: the control
        self.assert_requested_once_traced("/page/moved-cold", "the moved tab", summary)
        self.assertFalse(any("/page/moved-cold" in u for u in self.tabs(bank)), "the rule moved it back to Bancos")

    def test_06c_a_tab_moved_to_its_rules_profile_is_not_credited_to_the_rule(self):
        """#785 review: a tab the person moved with the engine's menu to the very profile its site's rule names opens
        there, and the band does not say "Aberto pela sua regra" (D-UX19 counts only the group's rules; the move was
        the person's explicit choice). test_04b shows the notice for a link the rule did send there."""
        move = (
            "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
            " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);"
        )
        self.m.chrome(move, [self.ids["Bancos"], self.local("/page/moved-to-rule")])
        bank = self.instance("Bancos")
        self.assertTrue(
            harness.wait_until(lambda: any(u.endswith("/page/moved-to-rule") for u in self.tabs(bank)), timeout=30),
            self.tabs(bank),
        )
        for handle in bank.window_handles():
            bank.switch_to(handle)
            if bank.current_url().endswith("/page/moved-to-rule"):
                break
        self.assertTrue(
            harness.wait_until(
                lambda: bank.chrome("return gBrowser.selectedBrowser.currentURI.spec;").endswith("/page/moved-to-rule"),
                timeout=15,
            )
        )
        notice = (
            "const n = document.querySelector('#nulavio-band-widget .nv-band-route');"
            "return n && !n.hidden ? {text: n.textContent, label: n.getAttribute('aria-label')} : null;"
        )
        shown = harness.wait_until(lambda: bank.chrome(notice), timeout=10)
        self.assertFalse(shown, "a tab the person moved was credited to the rule")
        self.assert_requested_once("/page/moved-to-rule", "the moved tab")

    def test_06d_a_routed_link_before_the_windows_start_up_is_not_replaced_by_its_first_page(self):
        """#1377: a routed link that the remote service delivers while the window that gets it has not finished its
        delayed start-up (a profile's engine that another launch started, test_profiles.py test_07b). The engine opened
        it at once as a new selected tab, and that start-up then loaded the window's first page into that tab: the
        window was left with ['about:blank', <first page>] and the link was lost. Delivered here at a fixed point: the
        new window's "browser-window-before-show", when the engine already tracks it as its top window and its delayed
        start-up has not begun. The command line goes through Nulavio's handler and then the browser's, in the order
        the engine's command-line runner calls them."""
        url = self.local("/page/before-start-up")
        deliver = (
            "const tracker = ChromeUtils.importESModule('resource:///modules/BrowserWindowTracker.sys.mjs')"
            ".BrowserWindowTracker;"
            "let win = null;"
            "const seen = {};"
            "const delivered = new Promise((resolve, reject) => {"
            "  const onShow = subject => {"
            "    if (subject !== win) { return; }"
            "    Services.obs.removeObserver(onShow, 'browser-window-before-show');"
            "    try {"
            "      seen.top = tracker.getTopWindow({private: false}) === subject;"
            "      seen.started = subject.gBrowserInit.delayedStartupFinished;"
            "      const cmdLine = Cu.createCommandLine(args[0], null, Ci.nsICommandLine.STATE_REMOTE_AUTO);"
            "      for (const contract of ['@nulavio.net/routing-command-line-handler;1', '@mozilla.org/browser/clh;1',"
            "                              '@mozilla.org/browser/final-clh;1']) {"
            "        Cc[contract].getService(Ci.nsICommandLineHandler).handle(cmdLine);"
            "      }"
            "      resolve();"
            "    } catch (e) { reject(e); }"
            "  };"
            "  Services.obs.addObserver(onShow, 'browser-window-before-show');"
            "});"
            "win = OpenBrowserWindow();"
            "window.nulavioTest1377 = win;"
            "await delivered;"
            "await win.delayedStartupPromise;"
            "return seen;"
        )
        tabs = "return window.nulavioTest1377.gBrowser.browsers.map(b => b.currentURI.spec);"
        try:
            seen = self.call(deliver, ["--nulavio-routed", "--nulavio-route-by", "explicit", "-new-tab", url])
            # The order this test is about: the window is the engine's top window, its delayed start-up not done.
            self.assertEqual(seen, {"top": True, "started": False}, "not delivered before the window's delayed start-up")

            def settled() -> bool:  # the window's first page in its first tab, the link in a tab of its own
                now = self.m.chrome(tabs)
                return len(now) == 2 and now[0] not in ("about:blank", url) and now[1] == url

            self.assertTrue(harness.wait_until(settled, timeout=30), self.m.chrome(tabs))
            self.assert_requested_once("/page/before-start-up", "the link")
        finally:
            self.m.chrome("window.nulavioTest1377?.close(); delete window.nulavioTest1377;")

    def test_07_routing_off_opens_links_where_they_arrive(self):
        self.call("await R.setEnabled(false);")
        try:
            time.sleep(1.5)
            work = self.others["Trabalho"]
            self.deliver("Trabalho", [self.local("/page/disabled")])
            self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/disabled") for u in self.tabs(work)), timeout=20))
            self.assertFalse(any(u.endswith("/page/disabled") for u in self.tabs(self.others["Bancos"])))
        finally:
            self.call("await R.setEnabled(true);")

    def test_07b_a_link_opened_in_its_rules_profile_from_the_menu_is_not_credited_to_the_rule(self):
        """#791: choosing, in the link menu, the very profile the site's rule names is the person's explicit choice.
        NulavioRouting.openIn marks it --nulavio-route-by explicit (as #785 does for the engine's "Move tab to
        profile", test_06c), so the band there does not say "Aberto pela sua regra". test_04b shows the notice for a
        link the rule did send there. It runs before test_08 removes Bancos, as the menu offers only live profiles."""
        # localhost has the bank rule (open in Bancos); the page's link points to a localhost address of its own.
        rule = self.call("return R.ruleFor(args[0]);", self.local("/page/menu-to-rule"))["rule"]
        self.assertEqual((rule["id"], rule["action"], rule["profileId"]), (self.bank_rule, "open-in", self.ids["Bancos"]))
        listed = {r["id"]: r for r in self.call("return R.state();")["rules"]}
        self.assertFalse(listed[self.bank_rule]["missing"], "Bancos is gone, so the menu cannot offer it")
        self.assertTrue(self.call("return R.enabled();"))
        self.m.navigate(self.local("/links"))
        self.m.execute("document.getElementById('go').href = '/page/menu-to-rule';")
        self.open_from_link_menu("Bancos")
        bank = self.instance("Bancos")
        self.assertTrue(
            harness.wait_until(lambda: any(u.endswith("/page/menu-to-rule") for u in self.tabs(bank)), timeout=30),
            self.tabs(bank),
        )
        for handle in bank.window_handles():
            bank.switch_to(handle)
            if bank.current_url().endswith("/page/menu-to-rule"):
                break
        self.assertTrue(
            harness.wait_until(
                lambda: bank.chrome("return gBrowser.selectedBrowser.currentURI.spec;").endswith("/page/menu-to-rule"),
                timeout=15,
            )
        )
        notice = (
            "const n = document.querySelector('#nulavio-band-widget .nv-band-route');"
            "return n && !n.hidden ? {text: n.textContent, label: n.getAttribute('aria-label')} : null;"
        )
        shown = harness.wait_until(lambda: bank.chrome(notice), timeout=10)
        self.assertFalse(shown, "a link the person opened from the menu was credited to the rule")
        self.assert_requested_once("/page/menu-to-rule", "the link")
        self.assertFalse(any("/page/menu-to-rule" in u for u in self.own_tabs()), "it was opened here too")

    def test_08_a_missing_profile_never_falls_back_silently(self):
        self.stop("Bancos")
        # The engine's profile lock can outlive the process by a moment on a busy machine.
        removed = harness.wait_until(lambda: self.error_of("await P.remove(args[0]);", self.ids["Bancos"]) is None, 15)
        self.assertTrue(removed, "the closed profile could not be removed")
        state = self.call("return R.state();")
        self.assertTrue(state["rules"][0]["missing"])
        time.sleep(1.5)
        work = self.others["Trabalho"]
        self.deliver("Trabalho", [self.local("/page/orphan")])
        blocked = harness.wait_until(lambda: [u for u in self.tabs(work) if "/routing/blocked.html" in u], timeout=20)
        self.assertTrue(blocked, "no explanation was shown")
        time.sleep(1)
        self.assertEqual(self.hits("/page/orphan"), 0, "the link opened in the wrong profile")
        for handle in work.window_handles():
            work.switch_to(handle)
            if "/routing/blocked.html" in work.current_url():
                break
        harness.wait_until(lambda: work.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=10)
        # Opening it here is the user's explicit choice.
        work.send("WebDriver:ElementClick", {"id": work.find_element("#actions .button--secondary")})
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/orphan"), timeout=20))
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/orphan") for u in self.tabs(work)), timeout=10))

    def test_09_a_link_that_starts_the_browser_waits_for_the_rules(self):
        """Cold start: the receiving profile is not running; the link arrives with it."""
        self.stop("Trabalho")
        self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});",
            self.ids["Pessoal"],
        )
        url = self.server.url("/page/cold-start")
        self.call("SPS.execProcess(['--profile', args[0], args[1]]);", str(self.paths["Trabalho"]), url)
        work = self.instance("Trabalho")
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/cold-start"), timeout=40))
        time.sleep(1)
        self.assertEqual(self.hits("/page/cold-start"), 1)
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/cold-start") for u in self.own_tabs()), timeout=10))
        self.assertFalse(any("/page/cold-start" in u for u in self.tabs(work)), "the cold-started profile loaded it")

    def test_10_rules_editor(self):
        # ADR 0011: the rules are a list of the settings page ("Perfis e proteção"), each row one rule.
        settings_page.open_pane(self.m, "nulavioProfiles")
        each = "moz-box-item[data-rule]"
        listed = lambda want: lambda rows: want(rows)  # noqa: E731
        rows = settings_page.wait_rows(self.m, "nulavio-routing-rules", listed(lambda found: len(found) == 2), each)
        # A rule whose profile is gone says so in words, where the others say where they open.
        self.assertEqual(
            [row["description"] for row in rows if "não existe mais" in row["description"]],
            ["O perfil desta regra não existe mais"],
        )
        settings_page.change(self.m, "nulavio-routing-site", "https://Wiki.Example.org/x")
        settings_page.change(self.m, "nulavio-routing-match", "domain")
        settings_page.change(self.m, "nulavio-routing-action", "ask")
        settings_page.click(self.m, "#nulavio-routing-add")
        added = lambda: [r for r in self.call("return (await R.state()).rules;") if r["value"] == "example.org"]  # noqa: E731
        self.assertTrue(harness.wait_until(added, 15), "the rule was not added")
        rule = added()[0]
        has = lambda found: any(row["data"].get("rule") == str(rule["id"]) for row in found)  # noqa: E731
        settings_page.wait_rows(self.m, "nulavio-routing-rules", has, each)
        self.assertEqual((rule["match"], rule["action"]), ("domain", "ask"))
        settings_page.click_row(self.m, "nulavio-routing-rules", str(rule["id"]), "remove", each)
        settings_page.wait_rows(self.m, "nulavio-routing-rules", lambda found: not has(found), each)
        self.assertNotIn("example.org", [r["value"] for r in self.call("return (await R.state()).rules;")])

    # -- M4b: addresses typed in the address bar, and the link menu -----------

    def type_address(self, url: str) -> None:
        self.m.chrome("if (window.gDialogBox?.isOpen) { window.gDialogBox.dialog?.close(); }")
        self.m.chrome(TYPE_JS, [url])
        time.sleep(0.3)
        self.m.chrome(TYPE_JS.replace("gURLBar.select();", ""), ["\n"])

    def selected_url(self) -> str:
        return self.m.chrome("return gBrowser.selectedBrowser.currentURI.spec;")

    def test_11_typed_address_opens_in_the_rule_profile(self):
        rule = self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});",
            self.ids["Trabalho"],
        )
        type(self).typed_rule = rule
        work = self.others["Trabalho"]
        self.m.navigate("about:blank")
        before = self.selected_url()
        url = self.server.url("/page/typed")
        self.type_address(url)
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/typed"), timeout=30), "nothing was opened")
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/typed") for u in self.tabs(work)), timeout=10))
        time.sleep(1)
        self.assertEqual(self.hits("/page/typed"), 1)
        self.assertEqual(self.selected_url(), before, "this tab navigated away")
        self.assertFalse(any("/page/typed" in u for u in self.own_tabs()), "it was loaded here too")
        self.assertNotIn("/page/typed", self.m.chrome("return gURLBar.value;"), "the address bar kept the routed address")

    def test_12_typed_address_can_ask_first(self):
        self.call("await R.setRuleAction(args[0], 'ask');", self.typed_rule)
        try:
            self.m.navigate("about:blank")
            self.type_address(self.server.url("/page/typed-ask"))
            ask = harness.wait_until(lambda: [u for u in self.own_tabs() if "/routing/ask.html" in u], timeout=20)
            self.assertTrue(ask, "no question was shown")
            time.sleep(1)
            self.assertEqual(self.hits("/page/typed-ask"), 0, "the site was loaded before the user chose")
            for handle in self.m.window_handles():
                self.m.switch_to(handle)
                if "/routing/ask.html" in self.m.current_url():
                    break
            harness.wait_until(lambda: self.m.execute("return document.documentElement?.dataset.ready === 'true';"), timeout=10)
            self.assertIn("127.0.0.1", self.m.execute("return document.getElementById('explain').textContent;"))
            # "Open in this profile" is the user's explicit choice: it loads here.
            self.m.send("WebDriver:ElementClick", {"id": self.m.find_element("#actions .button--secondary")})
            self.assertTrue(harness.wait_until(lambda: self.hits("/page/typed-ask"), timeout=20))
            self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/typed-ask") for u in self.own_tabs()), timeout=10))
        finally:
            self.call("await R.setRuleAction(args[0], 'open-in');", self.typed_rule)

    def test_13_never_routed_typed_navigations(self):
        url = self.server.url("/page/never")
        cases = self.call(
            """
            const url = args[0];
            return {
              privateWindow: R.routeNavigation({url, isPrivate: true}),
              post: R.routeNavigation({url, postData: "q=1"}),
              download: R.routeNavigation({url, where: "save"}),
              internal: R.routeNavigation({url: "about:preferences"}),
              script: R.routeNavigation({url: "javascript:void(0)"}),
            };
            """,
            url,
        )
        self.assertEqual(cases, dict.fromkeys(cases, False))
        time.sleep(1)
        self.assertEqual(self.hits("/page/never"), 0)

    def test_14_link_menu_opens_the_link_in_the_chosen_profile(self):
        work = self.others["Trabalho"]
        self.m.navigate(self.server.url("/links"))
        self.open_from_link_menu("Trabalho")
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/from-menu"), timeout=30), "nothing was opened")
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/from-menu") for u in self.tabs(work)), timeout=10))
        time.sleep(1)
        self.assertEqual(self.hits("/page/from-menu"), 1)
        self.assertFalse(any("/page/from-menu" in u for u in self.own_tabs()))

    def test_14b_link_menu_comes_back_after_a_private_window(self):
        # Like the assistant's selection item (#138), this must be hidden from the first frame in
        # this window. The Shell then builds that menu without it, and shows it again as the menu closes:
        # another window's menu has it from its first frame (#1488).
        visibility = """
          const popup = document.getElementById("contentAreaContextMenu");
          const item = popup.querySelector("[id$='-menuitem-_nulavio-open-link-in']");
          return [PrivateBrowsingUtils.isWindowPrivate(window), popup.state,
                  !!item && !item.hidden && getComputedStyle(item).display !== "none"];
        """
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        harness.open_private_window(self.m)
        try:
            self.m.navigate(self.server.url("/links"))
            self.m.context_click("#go")
            try:
                self.assertTrue(harness.wait_until(self.m.menu_open))
                self.assertEqual(self.m.chrome(visibility), [True, "open", False])
                time.sleep(1)
                self.assertEqual(self.m.chrome(visibility), [True, "open", False])
            finally:
                self.m.close_menu()
        finally:
            self.m.send("WebDriver:CloseWindow")
            self.m.switch_to(main)
        self.m.navigate(self.server.url("/links"))
        self.m.context_click("#go")
        try:
            self.assertTrue(harness.wait_until(self.m.menu_open))
            self.assertEqual(self.m.chrome(visibility), [False, "open", True])
            self.assertIn("Trabalho", self.m.menu_entries("nulavio-open-link-in") or [])
        finally:
            self.m.close_menu()

    # The open page menu of this window, as a person sees it: the Shell's elements on screen, whether the link item is
    # still built in it (the engine's separators count an element by its hidden attribute, so one that only the sheet
    # hides keeps a separator for it), and a separator left last or doubled.
    PAGE_MENU = """
      const popup = document.getElementById("contentAreaContextMenu");
      const shown = e => !e.hidden && getComputedStyle(e).display !== "none";
      const rows = [...popup.children].filter(shown);
      const shell = [...popup.children].filter(e => e.id.startsWith("shell_nulavio_net-menuitem-"));
      const link = "[id$='-menuitem-_nulavio-open-link-in']";
      return {
        private: PrivateBrowsingUtils.isWindowPrivate(window), state: popup.state,
        selected: gContextMenu ? gContextMenu.isTextSelected : null,
        shellShown: shell.filter(shown).map(e => [e.id, e.getAttribute("ext-type") || ""]),
        linkBuilt: shell.some(e => e.matches(link) || !!e.querySelector(link)),
        trailing: rows.length > 0 && rows.at(-1).localName === "menuseparator",
        doubled: rows.some((e, i) => i > 0 && e.localName === "menuseparator" && rows[i - 1].localName === "menuseparator"),
      };
    """

    def open_link_menu(self, selected: bool) -> None:
        """The page menu of the fixture's link, with some text before it; with `selected`, that text and the link are
        selected (the right click lands inside the selection)."""
        self.m.navigate(self.server.url("/links"))
        self.m.execute(
            "const p = document.createElement('p'); p.id = 'around'; p.append('Leia antes: ', document.getElementById('go'));"
            "document.body.prepend(p);"
            "if (arguments[0]) { const r = document.createRange(); r.selectNodeContents(p);"
            " getSelection().removeAllRanges(); getSelection().addRange(r); }",
            [selected],
        )
        self.m.context_click("#go")
        self.assertTrue(harness.wait_until(self.m.menu_open), "the link menu did not open")

    def test_14e_a_private_windows_link_menu_leaves_no_shell_submenu_or_separator(self):
        """#1487 review: the sheet alone hid the link item in a private window, but the engine still built it. On a link
        inside a selection it put the Shell's two items (the assistant's and this one) in a "Nulavio" submenu that stayed
        on screen, empty; on any link it kept a separator for the hidden item. The menu must show no Shell element from
        its first frame, and the Shell builds it again without the item. A normal window still offers it."""

        def rebuilt() -> bool:  # the item exists (Trabalho is another profile) before a private window is checked
            self.open_link_menu(False)
            try:
                return "Trabalho" in (self.m.menu_entries("nulavio-open-link-in") or [])
            finally:
                self.m.close_menu()

        self.assertTrue(harness.wait_until(rebuilt, 15), "the link menu does not offer Trabalho")
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        harness.open_private_window(self.m)
        try:
            for selected in (False, True):
                with self.subTest(selection=selected):
                    self.open_link_menu(selected)
                    try:
                        first = self.m.chrome(self.PAGE_MENU)
                        self.assertEqual(
                            [first["private"], first["state"], first["selected"], first["shellShown"]],
                            [True, "open", selected, []],
                            first,
                        )

                        def settled():
                            menu = self.m.chrome(self.PAGE_MENU)
                            return None if menu["linkBuilt"] else menu

                        menu = harness.wait_until(settled, 10)
                        self.assertTrue(menu, "the private window's menu still holds the link item")
                        self.assertEqual((menu["shellShown"], menu["trailing"], menu["doubled"]), ([], False, False), menu)
                        time.sleep(1)  # and still once the Shell's other listeners have run
                        menu = self.m.chrome(self.PAGE_MENU)
                        self.assertEqual(
                            (menu["shellShown"], menu["linkBuilt"], menu["trailing"], menu["doubled"]),
                            ([], False, False, False),
                            menu,
                        )
                    finally:
                        self.m.close_menu()
        finally:
            self.m.send("WebDriver:CloseWindow")
            self.m.switch_to(main)
        self.open_link_menu(True)
        try:
            menu = self.m.chrome(self.PAGE_MENU)
            self.assertEqual([menu["private"], menu["selected"], menu["linkBuilt"]], [False, True, True], menu)
            self.assertEqual([kind for _, kind in menu["shellShown"]], ["top-level-menu"], menu)
            self.assertIn("Trabalho", self.m.menu_entries("nulavio-open-link-in") or [])
        finally:
            self.m.close_menu()

    def test_14c_link_menu_says_why_it_opened_nothing(self):
        """#1067: a refusal of "Open link in profile" other than `locked` was only logged, and the click did nothing.
        A file at a closed profile's staging path (`P.plaintext-migrating`, #1032) makes openIn refuse it, without the
        Vault helper ("staging-refused" since #1186, "migrating" before): the window says so, in a bar with the pages'
        own message, and nothing is started or requested. The profile is made here (Bancos is gone since test_08) and
        removed afterwards."""
        stopped = self.call("return P.create({templateId: 'work', name: 'Parado'});")

        def remove_profile() -> None:
            removed = harness.wait_until(lambda: self.error_of("await P.remove(args[0]);", stopped) is None, 15)
            self.assertTrue(removed, "the profile made for this test could not be removed")

        # Cleanups run last first, each on its own (OCR review of #1133, round 1): the bar, the staging entry, the profile.
        self.addCleanup(remove_profile)
        path = Path(self.call("return (await SPS.getProfile(args[0])).path;", stopped))
        staging = path.with_name(path.name + ".plaintext-migrating")
        self.addCleanup(staging.unlink, missing_ok=True)
        staging.write_text("not a protection's files\n", encoding="utf-8")
        bar = "gNotificationBox.getNotificationWithValue('nulavio-open-in-refused')"
        self.addCleanup(self.m.chrome, f"{bar}?.close();")
        before = self.hits("/page/from-menu")
        self.m.navigate(self.server.url("/links"))

        def listed() -> bool:  # the menu is rebuilt when the group changes
            self.m.context_click("#go")
            try:
                return bool(harness.wait_until(lambda: "Parado" in (self.m.menu_entries("nulavio-open-link-in") or []), 3))
            finally:
                self.m.close_menu()

        self.assertTrue(harness.wait_until(listed, timeout=20), "the new profile is not in the link menu")
        self.assertIsNone(self.m.chrome(f"return {bar};"))
        self.open_from_link_menu("Parado")
        expected = self.m.chrome(
            "return WebExtensionPolicy.getByID('shell@nulavio.net').extension.localizeMessage('err_staging_refused');"
        )
        self.assertTrue(expected)
        label = harness.wait_until(
            lambda: self.m.chrome(f"const n = {bar}; return n ? n.messageText.textContent.trim() : null;"), timeout=20
        )
        self.assertEqual(label, expected, "the window does not say why nothing opened")
        self.assertEqual(self.m.chrome(f"return {bar}.getAttribute('type');"), "warning")
        time.sleep(1)
        self.assertEqual(self.hits("/page/from-menu"), before, "the link was requested")
        self.assertFalse(self.session.processes_for(path), "the refused profile was started")
        self.assertTrue(staging.is_file(), "the entry at the staging path was moved")

    def test_14d_link_menu_sends_after_the_shell_page_was_suspended(self):
        """#1130 check: the Shell's background is an event page (MV3), which the engine suspends when idle, built-in
        add-on or not, keeping its menu meanwhile. A click on the menu then wakes a fresh page that never built it:
        the item itself must say which profile it names, or the link goes nowhere."""
        work = self.others["Trabalho"]
        # Earlier link-menu tests can still be rebuilding the menu after a profile changes. Establish that the
        # persistent parent-side menu exists before stopping the event page, or this would test an incomplete build.
        self.m.navigate(self.server.url("/links"))

        def rebuilt() -> bool:
            self.m.context_click("#go")
            try:
                self.assertTrue(harness.wait_until(self.m.menu_open))
                entries = self.m.menu_entries("nulavio-open-link-in") or []
                return "Trabalho" in entries and "Parado" not in entries
            finally:
                self.m.close_menu()

        self.assertTrue(harness.wait_until(rebuilt, 10), "link menu not rebuilt before suspending the Shell")
        stopped = (
            "const ext = WebExtensionPolicy.getByID('shell@nulavio.net').extension;"
            " if (ext.backgroundState !== 'stopped') { await ext.terminateBackground(); }"
            " return ext.backgroundState;"
        )
        # The engine's own idle suspension, called now: it declines while a listener's answer is pending, once.
        self.assertTrue(harness.wait_until(lambda: self.call(stopped) == "stopped", timeout=20), self.call(stopped))
        sent = self.hits("/page/from-menu")
        there = sum(u.endswith("/page/from-menu") for u in self.tabs(work))
        self.m.navigate(self.server.url("/links"))
        self.open_from_link_menu("Trabalho")
        self.assertTrue(harness.wait_until(lambda: self.hits("/page/from-menu") > sent, timeout=30), "nothing was opened")

        def arrived() -> bool:
            return sum(u.endswith("/page/from-menu") for u in self.tabs(work)) > there

        self.assertTrue(harness.wait_until(arrived, timeout=10), "not opened in Trabalho")
        self.assertFalse(any("/page/from-menu" in u for u in self.own_tabs()))

    # -- M5: links clicked in pages (docs/security/routing-m5-review.md) -------

    def m5_setup(self) -> None:
        """Rule: 127.0.0.1 opens in Trabalho. The fixture page is served from localhost, another site."""
        if "Trabalho" not in self.others:
            self.start("Trabalho")
        type(self).m5_rule = self.call(
            "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});",
            self.ids["Trabalho"],
        )

    def open_m5(self, origin: str = "localhost") -> None:
        self.m.navigate(f"http://{origin}:{self.server.port}/m5")

    def click(self, selector: str, frame: str | None = None) -> None:
        """A real click (trusted input, so the page gets a user gesture)."""
        if frame:
            self.m.send("WebDriver:SwitchToFrame", {"element": self.m.find_element(frame)})
        try:
            self.m.send("WebDriver:ElementClick", {"id": self.m.find_element(selector)})
        finally:
            if frame:
                self.m.send("WebDriver:SwitchToParentFrame")

    def routed_only(self, name: str) -> None:
        """Requested once, by Trabalho; never loaded here."""
        path, work = f"/page/{name}", self.others["Trabalho"]
        self.assertTrue(harness.wait_until(lambda: self.hits(path), timeout=30), f"{name}: nothing was opened")
        self.assertTrue(
            harness.wait_until(lambda: any(u.endswith(path) for u in self.tabs(work)), timeout=10), f"{name}: not in Trabalho"
        )
        time.sleep(1)
        self.assert_requested_once(path, name)
        self.assertFalse(any(path in u for u in self.own_tabs()), f"{name}: also loaded here")

    def stayed_here(self, name: str) -> None:
        """Requested here, as in any browser; Trabalho never got it."""
        path = f"/page/{name}"
        self.assertTrue(harness.wait_until(lambda: self.hits(path), timeout=20), f"{name}: never loaded")
        time.sleep(1)
        self.assertFalse(any(path in u for u in self.tabs(self.others["Trabalho"])), f"{name}: routed")

    def test_15_in_page_routing_is_off_by_default(self):
        self.m5_setup()
        self.assertFalse(self.call("return (await R.state()).inPage;"))
        self.open_m5()
        self.m.execute("document.getElementById('link').href += '-default';")
        self.click("#link")
        self.stayed_here("m5-link-default")

    def test_16_a_clicked_link_opens_in_the_rule_profile_and_the_page_stays(self):
        self.m5_setup()
        self.call("await R.setInPage(true);")
        self.open_m5()
        self.click("#link")
        self.routed_only("m5-link")
        self.assertTrue(self.selected_url().endswith("/m5"), "the page the user was on did not stay")

    def test_16b_a_link_clicked_in_a_split_view_side_is_routed_and_the_split_stays(self):
        # #315: the engine's split view shows two tabs of this window side by side. A link in one side that a rule sends
        # to another profile opens there, as from any tab; the split keeps both of its tabs, in this profile.
        self.open_m5()
        self.assertTrue(self.selected_url().endswith("/m5"), self.selected_url())
        side = self.local("/page/split-side")
        made = self.m.chrome(
            "const here = gBrowser.selectedTab; window.__splitSide = gBrowser.addTrustedTab(arguments[0]);"
            "const view = gBrowser.addTabSplitView([here, window.__splitSide]); gBrowser.selectedTab = here;"
            "return Boolean(view);",
            [side],
        )
        self.addCleanup(
            self.m.chrome,
            "const s = window.__splitSide; delete window.__splitSide;"
            "s?.splitview?.unsplitTabs?.('test'); if (s && !s.closing) gBrowser.removeTab(s, { animate: false });",
        )
        self.assertTrue(made)
        split = "const v = window.__splitSide?.splitview;return v ? v.tabs.map(t => t.linkedBrowser.currentURI.spec) : [];"
        self.assertTrue(harness.wait_until(lambda: len(self.m.chrome(split)) == 2, timeout=10), self.m.chrome(split))
        self.m.execute("document.getElementById('link').href += '-split';")
        self.click("#link")
        self.routed_only("m5-link-split")
        sides = self.m.chrome(split)
        self.assertEqual(len(sides), 2, sides)
        self.assertTrue(sides[0].endswith("/m5"), sides)
        self.assertEqual(sides[1], side)
        # A link the rules leave alone loads in the side it was clicked in, still split.
        self.m.execute("document.getElementById('same').href += '-split';")
        self.click("#same")
        self.stayed_here("m5-same-split")
        self.assertTrue(harness.wait_until(lambda: self.m.chrome(split)[0].endswith("/page/m5-same-split"), timeout=10))
        self.assertEqual(self.m.chrome(split)[1], side)

    def test_17_a_new_tab_link_is_routed_and_its_empty_tab_closes(self):
        self.open_m5()
        tabs_before = len(self.own_tabs())
        self.click("#blank")
        self.routed_only("m5-blank")
        self.assertTrue(harness.wait_until(lambda: len(self.own_tabs()) == tabs_before, timeout=10), self.own_tabs())

    def test_18_navigations_that_are_never_routed_load_here(self):
        port = self.server.port
        hop = f"http://nulavio-hop.test:{port}"
        chrome_async(
            self.m,
            "Services.prefs.setStringPref('network.dns.localDomains', 'nulavio-hop.test');"
            "const p = Services.scriptSecurityManager.createContentPrincipalFromOrigin(args[0]);"
            "Services.perms.addFromPrincipal(p, 'https-only-load-insecure', Ci.nsIPermissionManager.ALLOW_ACTION);",
            [hop],
        )
        cases = [
            ("no gesture", None, None, "m5-script"),
            ("GET form", "#fgetb", None, "m5-form-get"),
            ("POST form", "#fpostb", None, "m5-form-post"),
            ("pop-up with an opener", "#popup", None, "m5-popup"),
            ("redirect onto a routed site", "#redirect", None, "m5-redirect"),
            ("link inside a frame", "#in", "#frame", "m5-frame-in"),
            ("frame navigating the page", "#top", "#frame", "m5-frame-top"),
        ]
        for label, selector, frame, name in cases:
            with self.subTest(label):
                self.open_m5()
                if selector is None:
                    self.m.execute("location.href = arguments[0];", [self.server.url(f"/page/{name}")])
                else:
                    self.click(selector, frame)
                self.stayed_here(name)
        with self.subTest("same site"):
            self.open_m5("127.0.0.1")
            self.click("#same")
            self.stayed_here("m5-same")

    def test_19_one_click_moves_one_navigation(self):
        self.open_m5()
        self.click("#twice")  # navigates, then navigates again 0.3 s later within the same gesture
        self.routed_only("m5-twice-1")
        self.stayed_here("m5-twice-2")

    def test_20_private_windows_never_route(self):
        main = self.m.send("WebDriver:GetWindowHandle")["value"]
        # The new window has finished its own first page once this returns, before the navigation below (#1418).
        private = harness.open_private_window(self.m)
        try:
            self.open_m5()
            self.m.execute("document.getElementById('link').href += '-private';")
            self.click("#link")
            self.stayed_here("m5-link-private")
        finally:
            self.m.switch_to(private)
            self.m.send("WebDriver:CloseWindow")
            self.m.switch_to(main)

    def test_21_an_ask_rule_asks_and_loads_nothing(self):
        self.call("await R.setRuleAction(args[0], 'ask');", self.m5_rule)
        try:
            self.open_m5()
            before = self.hits("/page/m5-link")
            self.click("#link")
            ask = harness.wait_until(lambda: [u for u in self.own_tabs() if "/routing/ask.html" in u], timeout=20)
            self.assertTrue(ask, "no question was shown")
            held = ask[0].split("h=", 1)[1]  # the page's address names only the held link; the module says the rest
            self.assertEqual(self.call("return R.held(args[0], 'routing/ask.html').src;", held), "page")
            time.sleep(1)
            self.assertEqual(self.hits("/page/m5-link"), before, "the site was loaded before the user chose")
            self.assertTrue(self.selected_url().endswith("/m5") or "/routing/ask.html" in self.selected_url())
        finally:
            self.call("await R.setRuleAction(args[0], 'open-in');", self.m5_rule)

    def test_22_settings_switch(self):
        settings_page.open_pane(self.m, "nulavioProfiles")
        switch = settings_page.wait_control(self.m, "nulavio-routing-in-page", lambda now: now["shown"] and now["pressed"])
        self.assertIn("pop-up", switch["description"].lower())
        settings_page.click(self.m, "#nulavio-routing-in-page")
        self.assertTrue(harness.wait_until(lambda: not self.call("return (await R.state()).inPage;"), timeout=10))
        # With it off, the request observer is gone: a clicked link loads here again.
        self.open_m5()
        self.m.execute("document.getElementById('link').href += '-off';")
        self.click("#link")
        self.stayed_here("m5-link-off")

    # -- UX6: the default destination for links from other apps (ADR 0003 step 4, M4a only) --------

    def ip(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.port}{path}"

    def receiver(self) -> harness.Marionette:
        """Trabalho as the instance that receives links from other apps: the group's default profile
        (what focusing its window does; the desktop starts `nulavio URL` in that profile)."""
        work = self.others.get("Trabalho") or self.start("Trabalho")
        self.assertEqual(chrome_async(work, "await SPS.setDefaultProfileForGroup(); return true;"), {"ok": True})
        return work

    def wait_shared(self, client, value: int) -> None:
        read = "return Services.prefs.getIntPref('nulavio.routing.fallbackProfile', 0);"
        self.assertTrue(harness.wait_until(lambda: client.chrome(read) == value, timeout=15), client.chrome(read))

    def test_23_default_destination_decisions(self):
        cases = self.call(
            """
            const rules = D.parseRules(JSON.stringify([
              {id: "h1", match: "host", value: "mail.example.com", action: "open-in", profileId: 2},
            ]));
            const d = (url, extra = {}) => {
              const r = D.decide({url, rules, fallbackProfileId: 7, currentProfileId: 1, ...extra});
              return [r.action, r.profileId, r.reason];
            };
            return {
              noRule: d("https://news.example.org/"),
              ruleWins: d("https://mail.example.com/"),
              alreadyThere: d("https://news.example.org/", {currentProfileId: 7}),
              privateWin: d("https://news.example.org/", {isPrivate: true}),
              disabled: d("https://news.example.org/", {enabled: false}),
              scheme: d("file:///etc/passwd"),
              explicit: d("https://news.example.org/", {explicitProfileId: 1}),
              unset: d("https://news.example.org/", {fallbackProfileId: null}),
            };
            """
        )
        self.assertEqual(
            cases,
            {
                "noRule": ["open-in", 7, "fallback"],
                "ruleWins": ["open-in", 2, "host"],
                "alreadyThere": ["stay", None, "fallback"],
                "privateWin": ["stay", None, "private"],
                "disabled": ["stay", None, "disabled"],
                "scheme": ["stay", None, "scheme"],
                "explicit": ["stay", None, "explicit"],
                "unset": ["stay", None, "no-rule"],
            },
        )

    def test_24_a_link_from_an_app_with_no_rule_opens_once_in_the_default_destination(self):
        # Earlier tests left rules for these hosts; the default destination is for links no rule names.
        self.call("for (const rule of R.rules()) await R.removeRule(rule.id); return true;")
        destination = self.call("return P.create({name: 'Destino'});")
        type(self).ids["Destino"] = destination
        type(self).paths["Destino"] = Path(self.call("return (await SPS.getProfile(args[0])).path;", destination))
        harness.GeckoProfileSession.enable_marionette(self.paths["Destino"])
        self.call("await R.setFallback(args[0]);", destination)
        self.assertEqual(
            self.call("return (await R.state()).fallback;"),
            {"profileId": destination, "profileName": "Destino", "missing": False, "protected": False},
        )
        work = self.receiver()
        self.wait_shared(work, destination)
        self.assertTrue(
            harness.wait_until(
                lambda: work.chrome("return Services.prefs.getStringPref('nulavio.routing.rules', '[]');") == "[]", 15
            )
        )
        self.deliver("Trabalho", [self.ip("/page/fallback-1")])
        there = self.instance("Destino")
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/fallback-1") for u in self.tabs(there)), timeout=30))
        time.sleep(1)
        self.assert_requested_once("/page/fallback-1", "the link")
        self.assertFalse(any("/page/fallback-1" in u for u in self.tabs(work)), "it was opened in Trabalho too")
        # The band of the tab it opened says why it is here (D-UX19).
        notice = (
            "const n = document.querySelector('#nulavio-band-widget .nv-band-route');"
            "return n && !n.hidden ? {text: n.textContent, label: n.getAttribute('aria-label')} : null;"
        )
        for handle in there.window_handles():
            there.switch_to(handle)
            if there.current_url().endswith("/page/fallback-1"):
                break
        shown = harness.wait_until(lambda: there.chrome(notice), timeout=15)
        self.assertTrue(shown, "no notice for a link the default destination sent here")
        self.assertIn("destino padrão", shown["text"])
        self.assertIn("Destino", shown["label"])

    def test_25_rules_typed_addresses_and_routing_off_ignore_the_default_destination(self):
        work = self.receiver()
        self.wait_shared(work, self.ids["Destino"])
        # A rule wins: with "stay here" for 127.0.0.1, the link opens where it arrived, not in Destino.
        rule = self.call("return R.addRule({site: '127.0.0.1', match: 'host', action: 'stay'});")
        try:
            rules = "return Services.prefs.getStringPref('nulavio.routing.rules', '[]');"
            self.assertTrue(harness.wait_until(lambda: rule in work.chrome(rules), timeout=15))
            self.deliver("Trabalho", [self.ip("/page/rule-not-default")])
            self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/rule-not-default") for u in self.tabs(work)), 20))
            self.assertFalse(any("/page/rule-not-default" in u for u in self.tabs(self.instance("Destino"))))
        finally:
            self.call("await R.removeRule(args[0]);", rule)
        # A typed address loads where it was typed (M4b never uses the default).
        self.m.chrome(TYPE_JS, [self.ip("/page/typed-not-default") + "\n"])
        self.assertTrue(
            harness.wait_until(lambda: any(u.endswith("/page/typed-not-default") for u in self.own_tabs()), timeout=20)
        )
        # Routing off: a link from another app opens where it arrives.
        self.call("await R.setEnabled(false);")
        try:
            off = "return Services.prefs.getBoolPref('nulavio.routing.enabled', true);"
            self.assertTrue(harness.wait_until(lambda: work.chrome(off) is False, timeout=15))
            self.deliver("Trabalho", [self.ip("/page/off-not-default")])
            self.assertTrue(
                harness.wait_until(lambda: any(u.endswith("/page/off-not-default") for u in self.tabs(work)), timeout=20)
            )
        finally:
            self.call("await R.setEnabled(true);")

    def test_26_a_missing_default_destination_stops_and_loads_nothing(self):
        work = self.receiver()
        on = "return Services.prefs.getBoolPref('nulavio.routing.enabled', true);"
        self.assertTrue(harness.wait_until(lambda: work.chrome(on) is True, timeout=15))  # test_25 turned it back on
        work.chrome("Services.prefs.setIntPref('nulavio.routing.fallbackProfile', 99999);")
        self.wait_shared(work, 99999)
        try:
            self.deliver("Trabalho", [self.ip("/page/fallback-gone")])
            blocked = harness.wait_until(lambda: self.held_page(work, "blocked", "/page/fallback-gone"), 20)
            self.assertTrue(blocked, self.tabs(work))
            time.sleep(1)
            self.assertEqual(self.hits("/page/fallback-gone"), 0, "the link opened in the wrong profile")
            self.assertTrue(self.held_page(work, "blocked", "/page/fallback-gone"))  # self.tabs() moved to another tab
            self.assertIn(
                "perfil escolhido para esses links", work.execute("return document.getElementById('explain').textContent;")
            )
        finally:
            work.chrome("Services.prefs.clearUserPref('nulavio.routing.fallbackProfile');")

    def test_27_settings_choose_the_default_destination(self):
        settings_page.open_pane(self.m, "nulavioProfiles")
        settings_page.wait_control(self.m, "nulavio-routing-fallback")
        choices = [choice[:2] for choice in settings_page.options(self.m, "nulavio-routing-fallback")]
        self.assertEqual(choices[0], ["0", "Último perfil usado (padrão)"])
        self.assertIn([str(self.ids["Destino"]), "Sempre em Destino"], choices)
        chosen = lambda: self.call("return (await R.state()).fallback.profileId;")  # noqa: E731
        for value in (str(self.ids["Destino"]), "0"):  # each a change from what is saved
            before = chosen()
            settings_page.change(self.m, "nulavio-routing-fallback", value)
            self.assertTrue(harness.wait_until(lambda want=int(value): chosen() == want, timeout=10), (before, value))
        self.assertFalse(settings_page.wait_control(self.m, "nulavio-routing-fallback")["disabled"])

    def test_28_a_link_sent_on_purpose_to_another_profile_is_not_moved(self):
        """Review: the engine makes every instance the default in memory; only profiles.ini says which
        one the desktop sends links to. A command line sent to another profile (the engine's "Move tab
        to", a --profile path) keeps its link, running or starting cold."""
        self.call("await R.setFallback(args[0]);", self.ids["Destino"])
        work = self.receiver()  # Trabalho is the default on disk
        self.wait_shared(work, self.ids["Destino"])
        own = self.m.chrome("return Services.dirsvc.get('ProfD', Ci.nsIFile).path;")
        # Running: from Trabalho to this instance (Pessoal), which is not the default.
        work.chrome(
            "Cc['@mozilla.org/remote;1'].getService(Ci.nsIRemoteService).sendCommandLine(arguments[0], arguments[1], false);",
            [own, ["-new-tab", self.ip("/page/sent-to-pessoal")]],
        )
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/sent-to-pessoal") for u in self.own_tabs()), timeout=20))
        self.assertFalse(any("/page/sent-to-pessoal" in u for u in self.tabs(self.instance("Destino"))))
        # Cold: a new profile starts with --profile and the link (the default is Trabalho). Since #715 "Move tab to"
        # also sends the routed flag (test_06b); this is the plain command line, which only the default ignores.
        self.call("await R.setFallback(args[0]);", self.ids["Trabalho"])
        self.wait_shared(work, self.ids["Trabalho"])
        cold = self.call("return P.create({name: 'Frio'});")
        type(self).ids["Frio"] = cold
        type(self).paths["Frio"] = Path(self.call("return (await SPS.getProfile(args[0])).path;", cold))
        harness.GeckoProfileSession.enable_marionette(self.paths["Frio"])
        # Started once before (a brand-new profile's first start loses a command-line link today,
        # with or without routing: recorded in the plan as its own question).
        self.start("Frio")
        self.stop("Frio")
        work = self.receiver()
        self.call(
            "SPS.execProcess(['--profile', args[0], '-new-tab', args[1]]); return true;",
            str(self.paths["Frio"]),
            self.ip("/page/cold-to-frio"),
        )
        frio = self.instance("Frio")
        self.assertTrue(harness.wait_until(lambda: any(u.endswith("/page/cold-to-frio") for u in self.tabs(frio)), timeout=30))
        time.sleep(1)
        self.assertFalse(any("/page/cold-to-frio" in u for u in self.tabs(work)), "the link was moved to the default destination")
        self.call("await R.setFallback(0);")

    def test_29_a_new_profile_that_reuses_the_deleted_destinations_id_gets_no_links(self):
        gone = self.call("return P.create({name: 'Passageiro'});")
        self.call("await R.setFallback(args[0]);", gone)
        self.assertTrue(harness.wait_until(lambda: self.error_of("await P.remove(args[0]);", gone) is None, 15))
        reused = self.call("return P.create({name: 'Herdeiro'});")
        if reused != gone:
            self.skipTest(f"the engine gave the new profile id {reused}, not the deleted {gone}")
        self.assertTrue(self.call("return (await R.state()).fallback.missing;"))
        work = self.receiver()
        self.wait_shared(work, gone)
        self.deliver("Trabalho", [self.ip("/page/to-the-heir")])
        blocked = harness.wait_until(lambda: self.held_page(work, "blocked", "/page/to-the-heir"), 20)
        self.assertTrue(blocked, self.tabs(work))
        time.sleep(1)
        self.assertEqual(self.hits("/page/to-the-heir"), 0)
        # Settings (review UX7-3): the deleted destination keeps its own entry, the heir is not shown as
        # chosen, and the entry for the deleted profile cannot make the heir the destination.
        settings_page.open_pane(self.m, "nulavioProfiles")
        gone_shown = lambda now: now["shown"] and now["value"] == "missing"  # noqa: E731
        select = settings_page.wait_control(self.m, "nulavio-routing-fallback", gone_shown)
        choices = {choice[1]: choice for choice in settings_page.options(self.m, "nulavio-routing-fallback")}
        self.assertEqual(select["value"], "missing", select)
        self.assertEqual(choices["Um perfil que não existe mais"][0], "missing", choices)
        self.assertNotEqual(choices["Sempre em Herdeiro"][0], select["value"], choices)
        self.assertIs(choices["Um perfil que não existe mais"][2], True, choices)  # it cannot be chosen
        settings_page.change(self.m, "nulavio-routing-fallback", "missing")
        time.sleep(1)
        self.assertTrue(self.call("return (await R.state()).fallback.missing;"), "the deleted entry chose the heir")
        settings_page.change(self.m, "nulavio-routing-fallback", str(reused))
        state = lambda: self.call("return (await R.state()).fallback;")  # noqa: E731
        self.assertTrue(harness.wait_until(lambda: state()["missing"] is False and state()["profileId"] == reused, timeout=10))
        self.call("await R.setFallback(0);")

    def test_29b_a_rule_whose_id_now_names_another_profile_sends_nothing_there(self):
        """#1105: a rule names its destination by id and directory, as the default destination does. A rule whose id
        names a profile at another directory (a new profile that got a deleted one's id) holds the link on the blocked
        page as missing, and the page offers no profile for it. A rule stored before, with no directory, still goes
        to the profile with the id. The engine does not reuse an id on demand (test_29 skips when it does not), so
        the rule is stored as one made for a profile that was at another directory."""
        work = self.receiver()
        destination = self.ids["Destino"]
        add = "return R.addRule({site: '127.0.0.1', match: 'host', action: 'open-in', profileId: args[0]});"
        read = "return Services.prefs.getStringPref('nulavio.routing.rules', '[]');"
        # A rule's action can change ("Remember" on the ask page): the directory stays; "stay" has no destination and
        # drops it with the profile, so the rule cannot go back to a profile (as on main). A rule stored without a
        # directory keeps none when its action changes: it is not guessed from the id afterwards.
        first = self.call(add, destination)
        here = lambda: [(r["action"], r.get("profilePath")) for r in json.loads(self.call(read))]  # noqa: E731
        change = "await R.setRuleAction(args[0], args[1]);"
        try:
            self.call(change, first, "ask")
            self.assertEqual(here(), [("ask", str(self.paths["Destino"]))])
            self.call(change, first, "open-in")
            self.assertEqual(here(), [("open-in", str(self.paths["Destino"]))])
            self.call(change, first, "stay")
            self.assertEqual(here(), [("stay", None)])
            self.assertEqual(self.error_of(change, first, "open-in"), "invalid-profile")
            self.assertEqual(here(), [("stay", None)])
        finally:
            self.call("await R.removeRule(args[0]);", first)
        legacy = {"id": "legacy-ask", "match": "host", "value": "127.0.0.1", "action": "ask", "profileId": destination}
        self.m.chrome("Services.prefs.setStringPref('nulavio.routing.rules', arguments[0]);", [json.dumps([legacy])])
        try:
            self.call(change, "legacy-ask", "open-in")
            self.assertEqual(here(), [("open-in", None)])
        finally:
            self.call("await R.removeRule(args[0]);", "legacy-ask")
        rule = self.call(add, destination)
        write = "Services.prefs.setStringPref('nulavio.routing.rules', arguments[0]);"
        try:
            self.assertTrue(harness.wait_until(lambda: rule in work.chrome(read), timeout=15))
            stored = json.loads(work.chrome(read))
            self.assertEqual([(r["id"], r.get("profilePath")) for r in stored], [(rule, str(self.paths["Destino"]))])
            stored[0]["profilePath"] = str(self.paths["Destino"].parent / "deleted-profile")
            work.chrome(write, [json.dumps(stored)])
            state = chrome_async(work, "return R.state();")["ok"]
            self.assertEqual([(r["id"], r["missing"], r["profileName"]) for r in state["rules"]], [(rule, True, None)])
            self.deliver("Trabalho", [self.ip("/page/to-a-replaced-profile")])
            blocked = harness.wait_until(lambda: self.held_page(work, "blocked", "/page/to-a-replaced-profile"), 20)
            self.assertTrue(blocked, self.tabs(work))
            time.sleep(1)
            self.assertEqual(self.hits("/page/to-a-replaced-profile"), 0, "the link opened in the profile with the id")
            self.assertFalse(any("/page/to-a-replaced-profile" in u for u in self.tabs(self.instance("Destino"))))
            self.assertTrue(self.held_page(work, "blocked", "/page/to-a-replaced-profile"))  # self.tabs() moved
            page = work.execute(
                "return {route: document.getElementById('route').hidden,"
                " explain: document.getElementById('explain').textContent,"
                " buttons: [...document.querySelectorAll('#actions button')].map(b => b.className)};"
            )
            self.assertTrue(page["route"], page)  # no profile named as where the link goes
            self.assertIn("não existe mais", page["explain"])
            self.assertEqual(page["buttons"], ["button button--secondary", "button button--quiet"], page)  # no "Try again"
            # The same rule stored before #1105, with no directory: it goes to the profile with the id, as before.
            del stored[0]["profilePath"]
            work.chrome(write, [json.dumps(stored)])
            self.deliver("Trabalho", [self.ip("/page/to-a-rule-without-path")])
            there = self.instance("Destino")
            self.assertTrue(
                harness.wait_until(lambda: any(u.endswith("/page/to-a-rule-without-path") for u in self.tabs(there)), 30)
            )
            self.assertFalse(any("/page/to-a-rule-without-path" in u for u in self.tabs(work)), "it opened in Trabalho too")
        finally:
            self.assertEqual(chrome_async(work, "await R.removeRule(args[0]); return true;", [rule]), {"ok": True})

    # -- an engine the AI Bridge started (its environment names the agent) ------------------------------

    def test_30_an_engine_an_agent_drives_routes_no_page_and_starts_no_other_profile(self):
        """In an engine an agent drives, a page's navigation loads in that engine, under the Bridge's checks, and the Shell
        starts no other profile's engine: that one would inherit the agent's environment. The variables are set in this
        running engine, as the Bridge sets them at start, and the in-page switch is turned on again so its check runs.
        The Bridge's file lets the agent reach the fixture's two places, so the engine's own checks of an agent's local
        pages (patch 0015, the Shell's) leave this test's pages alone."""
        self.m5_setup()
        if "Bancos" in self.others:
            self.stop("Bancos")
        self.call("await R.setInPage(true);")
        allowed = self.session.tmp / "agent-local.json"
        port = self.server.port
        allowed.write_text(json.dumps({"v": 1, "all": False, "places": [["localhost", port], ["127.0.0.1", port]]}))
        self.m.chrome("Services.env.set('NULAVIO_AI_LOCAL', arguments[0]);", [str(allowed)])
        self.m.chrome("Services.env.set('NULAVIO_AI_WORKSPACE', 'ag-routing-test');")
        try:
            self.call("await R.setInPage(false); await R.setInPage(true);")
            self.open_m5()
            self.m.execute("document.getElementById('link').href += '-agent';")
            self.click("#link")
            self.stayed_here("m5-link-agent")
            self.assertTrue(any(u.endswith("/page/m5-link-agent") for u in self.own_tabs()), "not loaded in this engine")
            # A typed address: the rule's profile is not started from here; a local page says why, and nothing loads.
            self.m.navigate("about:blank")
            self.type_address(self.ip("/page/typed-agent"))
            blocked = harness.wait_until(lambda: [u for u in self.own_tabs() if "/routing/blocked.html" in u], timeout=20)
            self.assertTrue(blocked, self.own_tabs())
            held = blocked[0].split("h=", 1)[1]  # the page's address names only the held link; the module says the rest
            self.assertEqual(self.call("return R.held(args[0], 'routing/blocked.html').why;", held), "agent")
            time.sleep(1)
            self.assertEqual(self.hits("/page/typed-agent"), 0)
            # The explicit ways to open another profile from this window are refused the same way.
            opened = self.error_of("await R.openIn(args[0], args[1]);", self.ids["Bancos"], self.ip("/page/x"))
            self.assertEqual(opened, "agent-route")
            self.assertEqual(self.error_of("await P.switchTo(args[0]);", self.ids["Bancos"]), "agent-window")
            self.assertEqual(self.error_of("await P.openTemporary();"), "agent-window")
            # So are the engine's own profile menus (app menu, menu bar) and "Move tab to profile": their launches go
            # through the Shell's check in front of SelectableProfileService.launchInstance.
            self.m.chrome("gProfiles.launchProfile({target: {getAttribute: () => String(arguments[0])}});", [self.ids["Bancos"]])
            self.m.chrome(
                "gProfiles.openTabsInProfile({target: {getAttribute: () => String(arguments[0])}},"
                " [{linkedBrowser: {currentURI: {spec: arguments[1]}}}]);",
                [self.ids["Bancos"], self.ip("/page/moved-agent")],
            )
            # Watched for a while: an engine started anyway shows as a process or as the moved tab's request.
            started = harness.wait_until(
                lambda: self.session.processes_for(self.paths["Bancos"]) or self.hits("/page/moved-agent"), timeout=8
            )
            self.assertFalse(started, "another profile was started")
            self.assertFalse(self.session.processes_for(self.paths["Bancos"]), "another profile was started")
        finally:
            self.m.chrome("Services.env.set('NULAVIO_AI_WORKSPACE', ''); Services.env.set('NULAVIO_AI_LOCAL', '');")
            self.call("await R.setInPage(false); await R.setInPage(true);")
        # The same engine, no longer an agent's: the same click is routed again.
        self.open_m5()
        self.m.execute("document.getElementById('link').href += '-after';")
        self.click("#link")
        self.routed_only("m5-link-after")


@unittest.skipUnless(harness.nulavio_engine(), "needs the Nulavio build (NULAVIO_ENGINE)")
class AgentEngineStartTest(unittest.TestCase):
    """An engine started with the agent's variable, as the Bridge starts one: what the Shell sets at its start, before it
    tells the Bridge the engine is ready (GUARD_READY). about:profiles' "Launch profile in new browser" and restoring a
    backup start another profile through Services.startup.createInstanceWithProfile, which no check of the Shell's
    stands in front of; in such an engine the page is blocked and restoring is off. NULAVIO_AI_LOCAL is not set, so
    the engine refuses every local page: this test loads none."""

    @classmethod
    def setUpClass(cls):
        cls.session = harness.GeckoProfileSession(name="Agente")
        cls.session.env["NULAVIO_AI_WORKSPACE"] = "ag-start-test"
        cls.m = cls.session.start()

    @classmethod
    def tearDownClass(cls):
        cls.session.cleanup()

    def document_of_new_tab(self, url: str, typed: bool) -> str:
        """The document a new tab shows once a load of `url` has ended: typed into the address bar, or opened as a
        trusted link (as the engine's own menus open pages)."""
        if typed:
            self.m.chrome("gBrowser.selectedTab = gBrowser.addTrustedTab('about:blank');")
            self.m.chrome(TYPE_JS, [url])
            time.sleep(0.3)
            self.m.chrome(TYPE_JS.replace("gURLBar.select();", ""), ["\n"])
        else:
            self.m.chrome("openTrustedLinkIn(arguments[0], 'tab');", [url])
        spec = "return gBrowser.selectedBrowser.documentURI?.spec ?? '';"
        ended = harness.wait_until(
            lambda: self.m.chrome(spec).lower().startswith(("about:neterror", "about:profiles", "chrome://global")),
            timeout=20,
        )
        self.assertTrue(ended, self.m.chrome(spec))
        return self.m.chrome(spec)

    def test_about_profiles_is_blocked_and_restoring_a_backup_is_off(self):
        ready = self.session.profile_dir / "nulavio-ai-guard"  # workspace.py GUARD_READY
        self.assertTrue(harness.wait_until(ready.exists, timeout=60), "the Shell did not arm the agent's engine")
        for url, typed in (
            ("about:profiles", True),
            ("about:pRofiles", False),
            ("chrome://global/content/aboutProfiles.xhtml", False),
        ):
            with self.subTest(url=url, typed=typed):
                shown = self.document_of_new_tab(url, typed)
                self.assertTrue(shown.startswith("about:neterror?e=blockedByPolicy"), shown)
        status = chrome_async(
            self.m,
            'const { BackupService } = ChromeUtils.importESModule("moz-src:///browser/components/backup/BackupService.sys.mjs");'
            "const status = BackupService.init().restoreEnabledStatus;"
            "let refused = null;"
            "try { await BackupService.get().recoverFromBackupArchive('/nonexistent/backup.html', null, true); }"
            " catch (e) { refused = String(e?.message ?? e); }"
            "return {enabled: status.enabled, reason: status.internalReason ?? null, refused,"
            " locked: Services.prefs.prefIsLocked('browser.backup.restore.enabled')};",
        )
        self.assertEqual(
            status,
            {"ok": {"enabled": False, "reason": "policy", "refused": "Restoring a profile disabled by policy.", "locked": True}},
        )


if __name__ == "__main__":
    unittest.main()
