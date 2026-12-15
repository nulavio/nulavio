#!/usr/bin/env python3
"""Spike: KeePassXC-Browser <-> KeePassXC over native messaging, end to end.

Runs INSIDE the disposable container defined by
ci/containers/fedora-itest.Containerfile (KeePassXC, Xvfb and xdotool are
installed there, never on the host):

    podman build -t localhost/nulavio-itest:f44 -f ci/containers/fedora-itest.Containerfile ci/containers
    podman run --rm -v "$PWD":/src:ro,Z localhost/nulavio-itest:f44 \
        sh -c 'cp -r /src ~/nulavio && cd ~/nulavio && python3 -I scripts/research/keepassxc_native_messaging_spike.py'

Steps:
 1. throwaway KeePassXC database with one fixture login for a local page;
 2. native-messaging manifest identical to what KeePassXC writes for Firefox;
 3. KeePassXC on a virtual X server (Xvfb), database unlocked via --pw-stdin;
 4. a Nulavio profile created by the launcher with provider "keepassxc" and
    the pinned official KeePassXC-Browser extension;
 5. popup state before association, association dialog answered by xdotool
    (simulating the user clicking "Save and allow access"), the key the extension
    stores for it, popup state after;
 6. autofill of the fixture login page.

Only throwaway data is used. The report is printed as JSON, and saved with the
popup captures and, at a failure, a picture of the X screen in --artifacts.
A new report.json is saved through a temporary file in that folder, published
with a hard link, so an interruption leaves none or a whole one. A report.json
already there, or a new one where that file or the link cannot be made, is
written in place, as before, and a write that an interruption ends is made
again (#1065). That write is not atomic: it can still leave a report.json that
does not parse when an interruption ends every attempt, when the write made
after one fails, when the disk fills up partway, or when the process is killed
(SIGKILL, a SIGTERM left to its default) or the machine stops during it. The
printed report is whole either way. Both in-place cases are known limits
(#1161): an atomic publication without hard links that never replaces a late
entry needs a no-clobber rename, which Python does not expose, and an atomic
rewrite of a report already there would lose what the in-place write keeps (its
owner, mode, ACL, label, links); write_atomically says more.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import harness  # noqa: E402

DB_PASSWORD = "nulavio-spike-db-only"  # throwaway database, never a real secret  # noqa: S105
ENTRY_USER = "alice.fixture"
ENTRY_PASSWORD = "Fixture-Only-9b1d"  # noqa: S105
EXT_ID = "keepassxc-browser@keepassxc.org"
KEY_NAME = "nulavio-spike"  # the name typed into KeePassXC's association dialog
BROWSER_KEY_PREFIX = "KPXC_BROWSER_"  # KeePassXC keeps each browser key in the database's custom data under this

EXT_INFO = """
const {ExtensionParent} = ChromeUtils.importESModule("resource://gre/modules/ExtensionParent.sys.mjs");
const ext = ExtensionParent.GlobalManager.getExtension(arguments[0]);
if (!ext) return null;
const m = ext.manifest;
const action = m.action || m.browser_action || {};
const options = (m.options_ui && m.options_ui.page) || m.options_page || null;
return {popup: action.default_popup ? ext.baseURI.resolve(action.default_popup) : null,
        options: options ? ext.baseURI.resolve(options) : null, version: ext.version};
"""


def run(cmd: list[str], stdin: str = "", env: dict | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env, timeout=timeout, check=False)


CONFIRM_WAIT = 15.0  # how long the watcher waits for a dialog it confirmed to close
LAST_LOOK = 1.0  # the end of that wait: a look before it ends by then, and only a look in it says "stayed open" (#1034)
SHORTEST_LOOK = 0.1  # no look of that wait is started with less time than this (rounds 1 and 2 of #1044)


class DialogWatcher(threading.Thread):
    """Records every KeePassXC window and answers browser-integration dialogs."""

    def __init__(self, env: dict):
        super().__init__(daemon=True)
        self.env = env
        self.seen: dict[str, str] = {}
        self.answered: set[str] = set()
        self.titles: set[str] = set()  # every title a window had, for the report: a window can be renamed after it opens
        self.actions: list[str] = []
        self.stop = threading.Event()
        self.gone: set[str] = set()
        self.started = time.monotonic()
        self.timeline: list[str] = []  # when each window opened, was renamed or closed, and what was done (#815)
        self.screenshot = None  # callable(label): a picture of the X screen at a failure, set by main()
        # Held while the watcher takes a dialog, and by the Connect loop while it looks at the count and presses
        # Connect or Reload or opens the popup: a dialog is then taken either before that look or after the press,
        # never in between (#1015, points 1 and 2).
        self.claims = threading.Lock()
        # Why the last query() could not ask the X display, so a failure that repeats is noted once (round 2 of #1030).
        self.query_failure: str | None = None
        # The xdotool command of each dialog that could not run (it timed out or could not start): the commands after
        # it were not sent, so the dialog's action does not say it was named and confirmed (round 2 of #1030).
        self.keys_failed: dict[str, str] = {}

    def note(self, text: str) -> None:
        self.timeline.append(f"{time.monotonic() - self.started:6.1f}s {text}")

    def dialogs_taken(self) -> int:
        """How many dialogs the watcher has started to answer. It counts a dialog as soon as the watcher takes it, not
        once it has closed: the Connect loop must not open another popup while a dialog is being confirmed (#815)."""
        return len(self.answered)

    def confirm(self, wid: str, keys: list[str]) -> str:
        """Presses `keys` in the dialog and waits for it to close: a dialog still open did not take them. Returns
        "closed", "stayed open", or "outcome unknown" when the X display could not be asked.

        Nothing else runs between the name and Return: the main thread waits for the stored key from the moment the
        dialog is taken, so a picture of the screen here would spend that wait's time (round 3 of #1012).

        An xdotool command that times out, or that exits with an error status, is noted and the dialog is still looked
        at (#1015, point 7; round 1 of #1030). One that times out or cannot start also ends the key presses: it is kept
        in `keys_failed[wid]`, and the dialog's action then says so instead of "confirmed" (round 2 of #1030).

        The wait has one deadline, `CONFIRM_WAIT` after the keys, and the watcher records the dialog's outcome by then
        and goes on (#1034, point 3). It looks until that deadline (round 1 of #1044): a pause is never asked to run
        past it, and leaves twice `SHORTEST_LOOK` for the next look. No look is started with less than `SHORTEST_LOOK`
        left, also after a pause that slept longer than it asked (round 2 of #1044). With less time left than a pause
        and a look, the looks follow each other without a pause while `SHORTEST_LOOK` is left, and stop after a look
        that took no time (round 3 of #1044). A look started before the wait's last `LAST_LOOK` ends when that last part
        starts, so a display that hangs early still leaves a look for it; one that would start less than
        `SHORTEST_LOOK` before that part waits for it instead (round 3 of #1044).
        "stayed open" needs a look started in that last part that saw the dialog, and says when that look ended; a display
        that last answered to a look started before it is "outcome unknown" (round 4 of #1044). A dialog that closes after
        the start of the last look that fits before the deadline is "stayed open": no look by the deadline sees it close.

        A look here asks only which windows are shown, not their titles: a title lookup that runs out of the look's time
        does not throw away a search that saw the dialog gone (round 4 of #1044)."""
        commands = [["xdotool", "windowfocus", "--sync", wid]]
        commands += [["xdotool", "type", "--window", wid, "--delay", "40", key] for key in keys[:-1]]
        commands += [["xdotool", "key", "--window", wid, keys[-1]]]
        try:
            for cmd in commands:
                done = run(cmd, env=self.env)
                if done.returncode != 0:  # the first line of stderr names the X error, the last its serial (#1034)
                    said = " ".join(dict.fromkeys(done.stderr.strip().splitlines()[:1] + done.stderr.strip().splitlines()[-1:]))
                    self.note(f"window {wid}: xdotool {cmd[1]} exited with status {done.returncode} {said}"[:200])
        except (OSError, subprocess.SubprocessError) as exc:
            self.keys_failed[wid] = cmd[1]
            self.note(f"window {wid}: a key press failed: {exc!r}"[:200])
        keys_done = time.monotonic()
        deadline = keys_done + CONFIRM_WAIT
        last_part = deadline - LAST_LOOK
        seen_open = None  # when the last look that answered still saw the dialog, in seconds after the keys
        seen_late = False  # whether that look started in the last part (round 4 of #1044)
        outcome = None
        while True:
            now = time.monotonic()
            if 0 < last_part - now < SHORTEST_LOOK:  # too little time for a look before the last part (round 3 of #1044)
                time.sleep(last_part - now)
                now = time.monotonic()
            if deadline - now < SHORTEST_LOOK:  # also after a pause that slept longer than it asked (round 2 of #1044)
                break
            in_last_part = last_part - now < SHORTEST_LOOK  # the pause above leaves a look SHORTEST_LOOK before it, or in it
            current = self.query(timeout=deadline - now if in_last_part else last_part - now, titles=False)
            if current is not None and wid not in current:
                outcome = "closed"
                break
            looked = time.monotonic()
            if current is not None:
                seen_open, seen_late = looked - keys_done, in_last_part
            pause = min(0.3, deadline - looked - 2 * SHORTEST_LOOK)
            if pause > 0:
                time.sleep(pause)
            elif looked == now:  # no time for a pause: the next look starts at once, unless this one took no time
                break
        if outcome is None:
            outcome = "stayed open" if seen_late else "outcome unknown"
        said = {
            "stayed open": f"still open {seen_open or 0.0:.1f} s after it was confirmed",
            "outcome unknown": "outcome unknown: the X display could not be asked",
        }
        self.note(f"window {wid} {said.get(outcome, outcome)}")
        return outcome

    def action(self, wid: str, dialog: str, done: str, outcome: str) -> str:
        """What was done in a dialog, for the report: `done` only when every key press ran (round 2 of #1030)."""
        if wid in self.keys_failed:
            done = f"xdotool {self.keys_failed[wid]} timed out or could not start, and no key after it was sent"
        return f"{dialog}: {done}" + ("" if outcome == "closed" else f", {outcome}")

    def query(self, timeout: float = 60, titles: bool = True) -> dict[str, str] | None:
        """The visible windows and their titles, or None when xdotool could not ask the X display (it says why on
        stderr; a search that only finds nothing says nothing): that is not a window that closed. A look that takes
        longer than `timeout` seconds in all, or an xdotool that cannot start, is a display that could not be asked
        too (#1015, point 7), also when its last command ends past that time.

        A search that a signal ended is a display that could not be asked as well: it says nothing on stderr, and its
        empty output is not an empty display (#1034, point 4).

        Why the display could not be asked is noted the first time and whenever it changes, and so is the display
        answering again: a watcher that polls a display it cannot ask says so in its timeline (round 2 of #1030). The
        time a look had is not part of the cause: in confirm() each look has less of it (#1034).

        With `titles` false only the search runs, and each window's title is "" (confirm(), round 4 of #1044)."""
        deadline = time.monotonic() + timeout
        command = "search"
        try:
            search = run(["xdotool", "search", "--onlyvisible", "--name", "."], env=self.env, timeout=timeout)
            if search.returncode < 0 or (search.returncode != 0 and search.stderr.strip()):
                return self.unasked(f"xdotool search exited with status {search.returncode}")
            names = dict.fromkeys(search.stdout.split(), "")
            command = "getwindowname"
            for wid in names if titles else ():
                left = deadline - time.monotonic()
                if left <= 0:
                    return self.unasked("the look took longer than its time", f" of {timeout:.1f} s")
                names[wid] = run(["xdotool", "getwindowname", wid], env=self.env, timeout=left).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            return self.unasked(f"xdotool {command}: {type(exc).__name__}")
        if time.monotonic() > deadline:
            return self.unasked("the look took longer than its time", f" of {timeout:.1f} s")
        if self.query_failure is not None:
            self.query_failure = None
            self.note("the X display answers again")
        return names

    def unasked(self, cause: str, detail: str = "") -> None:
        """query()'s None, with its cause noted when it is not the one noted last (round 2 of #1030). `detail` is said
        with the cause and is not part of it (#1034)."""
        if cause != self.query_failure:
            self.query_failure = cause
            self.note(f"the X display could not be asked: {cause}{detail}"[:200])
        return None

    def windows(self) -> dict[str, str]:
        return self.query() or {}

    def run(self) -> None:
        try:
            self.watch()
        except Exception as exc:  # the timeline says why the watcher ended (#1015, point 7)
            self.note(f"watcher ended: {exc!r}"[:200])

    def watch(self) -> None:
        while not self.stop.is_set():
            current = self.query()
            if current is None:
                time.sleep(0.4)
                continue
            for wid in [w for w in self.seen if w not in current and w not in self.gone]:
                self.gone.add(wid)
                self.note(f"window {wid} gone")
            for wid in [w for w in current if w in self.gone]:
                self.gone.discard(wid)  # the same window shown again: its next disappearance is noted too
                self.note(f"window {wid} back as '{current[wid]}'")
            for wid, name in current.items():
                # A dialog can open under a generic title and get its own a moment later (slow runners), so a window
                # is looked at again whenever its title changes, and answered once.
                if self.seen.get(wid) == name:
                    continue
                self.note(f"window {wid} '{name}'")
                self.seen[wid] = name
                self.titles.add(name)
                lowered = name.lower()
                if wid in self.answered:
                    continue
                association = "association" in lowered or "associate" in lowered
                if not association and not ("access" in lowered or "request" in lowered):
                    continue
                with self.claims:  # stop_watcher sets `stop` under it too
                    if self.stop.is_set():
                        # Told to stop while this list was read: the dialog is noted, not taken (#1015, point 6).
                        self.note(f"window {wid} not answered: the watcher was told to stop")
                        continue
                    self.answered.add(wid)
                if association:
                    time.sleep(0.8)
                    outcome = self.confirm(wid, [KEY_NAME, "Return"])
                    self.actions.append(self.action(wid, f"association dialog '{name}'", "named key and confirmed", outcome))
                else:
                    time.sleep(0.8)
                    outcome = self.confirm(wid, ["Return"])
                    self.actions.append(self.action(wid, f"access dialog '{name}'", "pressed default button", outcome))
            time.sleep(0.4)


def connect_until_dialog(open_popup, click_connect, dialogs_answered, attempts: int = 4, wait: float = 25.0, claims=None) -> dict:
    """Presses the popup's Connect button until KeePassXC shows (and the watcher answers) the association dialog.

    One press can be lost on a slow machine: the popup may not have its Connect button yet, or the extension's
    key exchange with KeePassXC may not have finished, and then no dialog ever opens (#498). The dialog is
    waited for, not slept for, and when it does not come the popup is opened again and the button pressed again,
    as a person would. `open_popup(guard)` returns the popup's state, `click_connect(state)` presses Connect (False
    when the popup has no such button) and `dialogs_answered()` is how many dialogs the watcher has answered so
    far. It is a count: a dialog answered before the first attempt does not satisfy any press. A dialog that an
    earlier press brought only after its wait ends the loop before another popup is opened and before Connect is
    pressed again, so neither a status request nor a second association runs while it is confirmed (#815).

    `claims` is the lock the watcher takes a dialog under (`DialogWatcher.claims`). The count is read and Connect
    pressed while it is held, and `open_popup(guard)` is given a `guard(action, *args)` that runs a Reload or the
    popup's opening the same way, only while no dialog has been taken since the loop started (False when one has):
    once the watcher has taken a dialog, nothing presses Connect or Reload or opens the popup again (#1015), and a
    dialog taken after the count was first read stops the first press as well (round 1 of #1030).
    """
    log: list[str] = []
    claims = claims or threading.Lock()
    first_count = dialogs_answered()

    def guard(action, *args) -> bool:
        with claims:
            if dialogs_answered() > first_count:
                return False
            action(*args)
            return True

    def late(attempt: int, when: str):
        if dialogs_answered() > first_count:
            since = "after the last wait" if attempt > 1 else "before any press"
            log.append(f"attempt {attempt}: a dialog came {since}, {when}")
            return {"answered": True, "attempts": attempt - 1, "log": log}  # an earlier press brought it
        return None

    for attempt in range(1, attempts + 1):
        if attempt > 1 and (done := late(attempt, "before the popup")):
            return done
        state = open_popup(guard)
        if "is connected" in state["text"]:
            log.append(f"attempt {attempt}: already connected")
            return {"answered": dialogs_answered() > first_count, "attempts": attempt, "log": log}
        with claims:  # the watcher cannot take a dialog between this look and the press (#1015, point 1)
            if done := late(attempt, "before Connect"):
                return done
            before_press = dialogs_answered()
            pressed = click_connect(state)
        if not pressed:
            log.append(f"attempt {attempt}: no Connect button, popup says {state['text'][:80]!r}")
            continue
        if harness.wait_until(lambda start=before_press: dialogs_answered() > start, timeout=wait, interval=0.5):
            log.append(f"attempt {attempt}: dialog answered")
            return {"answered": True, "attempts": attempt, "log": log}
        log.append(f"attempt {attempt}: Connect pressed, no dialog within {wait:.0f} s")
    return {"answered": False, "attempts": attempts, "log": log}


def settle_popup(
    open_popup,
    press_reload,
    close_popup,
    max_reloads: int = 4,
    pause: float = 4.0,
    deadline: float | None = None,
    guard=None,
) -> dict:
    """Opens the popup and, while it says "Cannot connect" with a Reload button, presses Reload and opens it again.

    A press of Connect that got lost leaves the popup in that state too (#498), so the retry in
    `connect_until_dialog` needs it as much as the first opening. No Reload is pressed once `deadline` (a
    time.monotonic() value) has passed: the popup is returned as it is. Returns the popup's state plus `reloads`.
    Reload is pressed through `guard(press_reload, id)` (see `connect_until_dialog`), and so is the popup's close after
    the pause; a guard that refuses ends the settling there, with the popup as it is, its tab kept (#1015, point 2;
    #1034, point 1).
    """
    reloads = 0
    while True:
        state = open_popup()
        has_connect = any("connect" in b["text"].lower() for b in state["buttons"])
        reload_button = next((b for b in state["buttons"] if b["id"] == "reload-status-button"), None)
        late = deadline is not None and time.monotonic() >= deadline
        if has_connect or "is connected" in state["text"] or not reload_button or reloads >= max_reloads or late:
            return {**state, "reloads": reloads}
        if guard is None:
            press_reload(reload_button["id"])
        elif not guard(press_reload, reload_button["id"]):
            return {**state, "reloads": reloads}
        reloads += 1
        time.sleep(pause)
        if guard is None:
            close_popup()
        elif not guard(close_popup):
            return {**state, "reloads": reloads, "kept": "a dialog was taken"}


def reopen_popup(close_popup, open_popup, guard) -> dict:
    """Closes the popup that is open and opens a fresh one, for a retry of Connect: its state is what Connect depends on.

    The close runs through `guard` (see `connect_until_dialog`): once a dialog has been taken, the tab that pressed
    Connect is kept and no popup is opened, and the returned state has neither a Connect button nor "is connected", so
    the loop ends on its next look (#1034, point 1). A dialog taken after the close and before the popup's load still
    finds the tab closed: the load is then refused (`popup_state`), and the association runs in the background anyway.
    """
    if not guard(close_popup):
        return {"text": "", "buttons": [], "kept": "a dialog was taken"}
    return open_popup(guard)


# The keys KeePassXC-Browser keeps, read from its storage in the parent process: reading them sends nothing to
# KeePassXC, unlike opening the popup (#815).
STORED_KEYS = """
const resolve = arguments[arguments.length - 1];
(async () => {
  const {ExtensionParent} = ChromeUtils.importESModule("resource://gre/modules/ExtensionParent.sys.mjs");
  const {ExtensionStorageIDB} = ChromeUtils.importESModule("resource://gre/modules/ExtensionStorageIDB.sys.mjs");
  const ext = ExtensionParent.GlobalManager.getExtension(arguments[0]);
  let db = null;
  try {
    db = await ExtensionStorageIDB.open(ExtensionStorageIDB.getStoragePrincipal(ext));
    const ring = (await db.get("keyRing")).keyRing || {};
    // A key kept under no database hash is not this database's: the extension lost the hash while it associated.
    return Object.entries(ring).map(([hash, k]) => hash ? k.id : `${k.id} (under no database hash)`);
  } finally {
    db?.close?.();  // one connection per read, closed as NulavioPrivacy's reader closes its own
  }
})().then(resolve, e => resolve(["error: " + e]));
"""


def stored_keys(m) -> list[str]:
    """The names of the keys KeePassXC-Browser has stored, one per database hash it is associated with."""
    m.set_context("chrome")
    try:
        return m.execute_async(STORED_KEYS, [EXT_ID]) or []
    except Exception as exc:  # the report says why the keys could not be read; the later steps still decide
        return [f"error: {exc}"[:200]]
    finally:
        m.set_context("content")


def wait_until_stored(read_keys, timeout: float = 30.0) -> dict:
    """Waits for the extension to store the key named in KeePassXC's dialog: that is when the association is done.

    The popup is opened again only then, so it does not ask KeePassXC for its status while KeePassXC is still
    storing the key and saving the database. The keys found go in the report: a run that fails after this tells an
    association that was never stored (KeePassXC refused it, or the extension did not keep it) from a connection
    lost afterwards (#815). `read_keys()` returns the stored key names.
    """
    keys: list[str] = []

    def stored():
        keys[:] = read_keys()
        return KEY_NAME in keys

    return {"stored": bool(harness.wait_until(stored, timeout=timeout, interval=0.5)), "keys": keys}


# What KeePassXC-Browser's background holds, asked from its own popup page with messages that send nothing to
# KeePassXC and change nothing: "get_status" as the content scripts' internal poll (no test-associate, no badge),
# the database hash it uses and the size of its in-memory key ring. Only the first 12 characters of a database
# hash are kept (#815).
EXTENSION_STATE = """
const resolve = arguments[arguments.length - 1];
(async () => {
  const w = window.wrappedJSObject || window;
  const ask = (msg) => w.browser.runtime.sendMessage(w.JSON.parse(JSON.stringify(msg)));
  const s = JSON.parse(w.JSON.stringify(await ask({action: "get_status", args: [true]}) || {}));
  const hash = String(await ask({action: "check_database_hash"}) || "");
  const db = JSON.parse(w.JSON.stringify(await ask({action: "get_connected_database"}) || {}));
  const stored = JSON.parse(w.JSON.stringify(await w.browser.storage.local.get("keyRing") || {}));
  return {
    keepassxc_available: !!s.keePassXCAvailable, database_closed: !!s.databaseClosed, configured: !!s.configured,
    associated: !!s.associated, key_unrecognized: !!s.encryptionKeyUnrecognized, error: s.error || null,
    identifier: s.identifier || null, database_hash: hash.slice(0, 12), keys_in_memory: db.count ?? null,
    stored_hashes: Object.keys(stored.keyRing || {}).map(h => h.slice(0, 12)),
  };
})().then(resolve, e => resolve({error_reading: String(e)}));
"""


def extension_state(m) -> dict:
    """KeePassXC-Browser's own view of the connection, read from the popup tab that is open; for the report."""
    try:
        return m.execute_async(EXTENSION_STATE) or {}
    except Exception as exc:  # evidence only: a read that fails is noted, the step goes on
        return {"error_reading": f"{exc}"[:200]}


# The message KeePassXC-Browser 1.10.4.1 gives a request it sends nothing for because its port is marked lost
# (`kpErrors.TIMEOUT_OR_NOT_CONNECTED`, `_locales/en/messages.json` errorMessageTimeout).
NOT_CONNECTED = "Cannot connect to KeePassXC"

# What the extension's own Reload button sends (popups/popup.js, #reload-status-button): `keepass.reconnect()` opens
# the native port again, exchanges keys and tests the association.
RECONNECT = """
const resolve = arguments[arguments.length - 1];
const w = window.wrappedJSObject || window;
w.browser.runtime.sendMessage(w.JSON.parse('{"action": "reconnect"}')).then(() => resolve(true), e => resolve(String(e)));
"""


def lost_connection(state: dict) -> bool:
    """True when KeePassXC-Browser has marked its native port lost while it still shows KeePassXC available.

    In 1.10.4.1 a status request that misses its 500 ms sets `isConnected = false` together with
    `isKeePassXCAvailable = false` and `isDatabaseClosed = true` (background/keepass.js, getDatabaseHash). A second
    request sent just before that, and answered just after, sets the last two back (KeePassXC available, database
    open) but not `isConnected`. From then on getDatabaseHash returns "" without asking KeePassXC, with the
    not-connected error, so every status test fails and the popup, seeing KeePassXC available and the database open,
    says "not configured" with a Connect button and no Reload. Only `keepass.reconnect()` sets `isConnected` again.
    That state reads: available, database open, a key for this database in memory (`configured`, the internal poll
    does not test the association) and the not-connected error (#815, CI run 46302163779).
    """
    return bool(
        state.get("keepassxc_available")
        and not state.get("database_closed")
        and state.get("configured")
        and str(state.get("error") or "").startswith(NOT_CONNECTED)
    )


def says_not_configured(text: str) -> bool:
    """True when the popup says the extension is not configured ("KeePassXC-Browser has not been configured." in
    1.10.4.1), the only popup `not_configured_cause` explains (#1015, point 12)."""
    return bool(re.search(r"\bnot (been )?configured\b", text, re.IGNORECASE))


def not_configured_cause(state: dict) -> str:
    """Why KeePassXC-Browser's popup says "not configured" with the key stored, in the terms of its own code (#815).

    The popup holds no state of its own: each opening asks the background for its status ("get_status"), and the
    background tests the association with KeePassXC every time (`kpxcEvent.onGetStatus` -> `keepass.testAssociation`),
    so opening it again is already the extension's own refresh. "Not configured" comes from that test returning false
    while KeePassXC answers and its database is open; `state` (from `extension_state`) tells which part failed:
    - the key ring in memory has no key for the database hash it uses ("No saved databases found."), either because
      it lacks a key that storage holds, or because the hash differs from the one the key was stored under;
    - or the key is there and the test itself failed: `error` is the extension's message for it, "KeePassXC
      association failed, try again." when KeePassXC no longer accepts the stored key.
    """
    if "error_reading" in state:
        return f"extension state unreadable: {state['error_reading']}"
    stored, current = state.get("stored_hashes") or [], state.get("database_hash", "")
    if not state.get("configured"):
        if not stored:
            return "no key stored"
        if current in stored:
            return "the key ring in memory lacks the key storage holds for this database"
        return "the database hash differs from the one the key was stored under"
    if lost_connection(state):
        return "the extension marked its connection lost while it shows KeePassXC available"
    return f"the stored key failed the association test: {state.get('error') or 'no error given'}"


POPUP_STATE = (
    "return {text: (document.body.innerText || '').trim().slice(0, 400),"
    " buttons: [...document.querySelectorAll('button')].filter(b => b.offsetParent !== null)"
    ".map(b => ({id: b.id, text: b.innerText.trim()}))};"
)


def popup_state(m, url: str, label: str, artifacts: Path, settle: float = 30.0, guard=None) -> dict:
    """The extension's popup once it has an answer from KeePassXC.

    The popup opens on "Checking status..." with neither a Connect nor a Reload button, and says what it found
    a moment later. How long that takes depends on the machine, so the answer is waited for, not slept for;
    a popup still checking after `settle` seconds is returned as it is, and the report shows it.

    The popup is loaded through `guard(m.navigate, url)` when one is given (see `connect_until_dialog`); a guard
    that refuses leaves the new tab blank, and the state says so (#1015, point 2).
    """
    handle = m.new_tab()
    m.switch_to(handle)
    if guard is None:
        m.navigate(url)
    elif not guard(m.navigate, url):
        return {"handle": handle, "text": "", "buttons": [], "not_opened": "a dialog was taken"}

    def answered():
        state = m.execute(POPUP_STATE)
        return state if state["text"] and "Checking status" not in state["text"] else None

    state = harness.wait_until(answered, timeout=settle, interval=0.5) or m.execute(POPUP_STATE)
    (artifacts / f"keepassxc-popup-{label}.png").write_bytes(m.screenshot_png())
    return {"handle": handle, **state}


def x_screenshot(display: str) -> bytes | None:
    """A PNG of the X screen, read with libX11 (xdotool's own library), or None when it cannot be read."""
    import ctypes
    import struct
    import zlib

    class XImage(ctypes.Structure):
        _fields_ = [(n, ctypes.c_int) for n in ("width", "height", "xoffset", "format")] + [("data", ctypes.c_void_p)]
        _fields_ += [(n, ctypes.c_int) for n in ("byte_order", "unit", "bit_order", "pad", "depth", "bytes_per_line", "bpp")]

    try:
        x11 = ctypes.CDLL("libX11.so.6")
    except OSError:
        return None
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XGetImage.restype = ctypes.POINTER(XImage)
    x11.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int]
    x11.XGetImage.argtypes += [ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int]
    x11.XDestroyImage.argtypes = [ctypes.POINTER(XImage)]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    dpy = x11.XOpenDisplay(display.encode())
    if not dpy:
        return None
    image = None
    try:
        image = x11.XGetImage(dpy, x11.XDefaultRootWindow(dpy), 0, 0, 1280, 800, 0xFFFFFFFF, 2)  # 2: ZPixmap
        if not image or image.contents.bpp != 32:
            return None
        img = image.contents
        width, height, stride = img.width, img.height, img.bytes_per_line
        raw = ctypes.string_at(img.data, stride * height)
    finally:
        if image:
            x11.XDestroyImage(image)  # the image and its pixels belong to Xlib (about 4 MiB a picture)
        x11.XCloseDisplay(dpy)
    rows = bytearray()
    for y in range(height):
        line = raw[y * stride : y * stride + width * 4]
        rgb = bytearray(width * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = line[2::4], line[1::4], line[0::4]  # BGRX to RGB
        rows += b"\x00" + rgb

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


def find_sockets(roots: list[Path]) -> list[Path]:
    found = []
    for root in roots:
        if root.is_dir():
            found += [p for p in root.rglob("*BrowserServer*") if p.is_socket()]
    return sorted(set(found))


def can_connect(path: Path) -> bool:
    import socket

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        try:
            sock.connect(str(path))
            return True
        except OSError:
            return False


def diagnostics(runtime: Path, work: Path) -> dict:
    """What the proxy needs: KeePassXC's socket, a running proxy, and their messages (no secrets)."""
    sockets = find_sockets([runtime, Path(tempfile.gettempdir())])
    proxies = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if b"keepassxc-proxy" in (entry / "cmdline").read_bytes():
                    proxies.append(int(entry.name))
            except OSError:
                continue

    def tail(path: Path, pattern: str = "") -> list[str]:
        if not path.exists():
            return []
        lines = path.read_text(errors="replace").splitlines()
        if pattern:
            lines = [line for line in lines if any(k in line.lower() for k in pattern.split("|"))]
        return [line[:200] for line in lines[-15:]]

    return {
        "xdg_runtime_dir": os.environ.get("XDG_RUNTIME_DIR"),
        "sockets": {str(s): can_connect(s) for s in sockets},
        "proxy_pids": proxies,
        "keepassxc_log": tail(work / "keepassxc.log"),
        "engine_log": tail(work / "engine.log", "keepassxc|proxy|native|qlocalsocket|qstandardpaths"),
        "saved_browser_keys": saved_browser_keys(work / "spike.kdbx"),
    }


def saved_browser_keys(db: Path) -> list[str] | str:
    """KeePassXC's side of the association: the names of the browser keys in the database file it saved (#815).

    Read with keepassxc-cli from the file on disk, not from the running KeePassXC; only the names are returned,
    never the keys. A string says why they could not be read. It is evidence only: an export that hangs or cannot
    start is said, never raised, so it cannot fail a step that has proved what it proves (round 5 of #1012).
    """
    if not db.exists():
        return "no database file"
    try:
        out = run(["keepassxc-cli", "export", "-q", "-f", "xml", str(db)], stdin=f"{DB_PASSWORD}\n")
    except (OSError, subprocess.SubprocessError) as exc:
        return f"export failed: {exc!r}"[:200]
    if out.returncode != 0:
        return f"export failed with status {out.returncode}"
    return re.findall(rf"<Key>{BROWSER_KEY_PREFIX}([^<]*)</Key>", out.stdout)


NO_PICTURE = 3  # the exit status of the capture process when the X display could not be read


def capture_x_screen(display: str, path: Path) -> int:
    """The capture process: writes a picture of the X screen at `path`. Returns 0, or NO_PICTURE."""
    png = x_screenshot(display)
    if not png:
        return NO_PICTURE
    path.write_bytes(png)
    return 0


def screenshot_command(display: str, path: Path) -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).resolve()), "--x-screenshot", display, str(path)]


def save_x_screenshot(display: str, path: Path, note) -> None:
    """Saves a picture of the X screen at `path` for the report. It is evidence only: neither reading the screen nor
    writing the file may stop the step (a full or read-only artifacts folder), so a failure is noted instead.

    The picture is taken in a process of its own: libX11 ends the process whose connection to the X server breaks,
    and an X server that stops during a capture must not end the step before its report is written (#815)."""
    try:
        done = subprocess.run(screenshot_command(display, path), capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        note(f"screenshot {path.name} failed: {exc!r}"[:200])
        return
    if done.returncode == 0:
        note(f"screenshot {path.name}")
    elif done.returncode == NO_PICTURE:
        note(f"screenshot {path.name} unavailable: the X display could not be read")
    else:
        said = (done.stderr.strip().splitlines() or [""])[-1]
        note(f"screenshot {path.name} failed: exit status {done.returncode} {said}"[:200])


def stop_watcher(watcher: DialogWatcher, timeout: float = 20) -> dict:
    """Stops the watcher and waits for a dialog it is confirming (its 15 s wait, the last look included), before the X server is
    stopped: the report then has that dialog's outcome, not a window that vanished with the display. A watcher
    still busy after `timeout` (an xdotool command that hangs) is reported as such: its timeline is not final."""
    with watcher.claims:  # a dialog the watcher has not taken by now is left alone (#1015, point 6)
        watcher.stop.set()
    if watcher.is_alive():
        watcher.join(timeout=timeout)
    running = watcher.is_alive()
    if running:
        watcher.note(f"watcher still running {timeout:.0f} s after it was told to stop: the timeline ends unfinished")
    return watcher_report(watcher, running)


def watcher_report(watcher: DialogWatcher, running: bool | None = None) -> dict:
    """What the watcher saw and did, for the report, as far as it has got: also after a stop that an interruption
    ended, when the watcher may still run (round 1 of #1044).

    Whether it still runs is read once, before its lists are copied, and `running` is that reading when the caller
    noted from it already: a watcher that ends in between is then not reported as stopped with its last entries
    missing (round 3 of #1044)."""
    running = watcher.is_alive() if running is None else running
    return {
        "keepassxc_windows_seen": sorted(watcher.titles),
        "dialog_actions": list(watcher.actions),
        "timeline": list(watcher.timeline),
        "watcher_running_at_teardown": running,
    }


def stop_process(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def passed(steps: dict) -> bool:
    """What the step proves, all of it: the extension stored the key named in KeePassXC's dialog, a popup opened
    afterwards says it is connected under that key, and the fixture login page was filled from KeePassXC."""
    after = steps.get("popup_after_association", {}).get("text", "")
    autofill = steps.get("autofill", {})
    return bool(
        steps.get("association_stored", {}).get("stored")
        and "is connected" in after
        and KEY_NAME in after
        and autofill.get("username_filled")
        and autofill.get("password_filled")
    )


def write_atomically(path: Path, text: str) -> BaseException | None:
    """Writes `text` to `path` (#1065), atomically only when there is no report there yet (round 6 of #1118, the
    coordinator's decision, open to the maintainer's veto).

    No report yet: the data goes into a temporary file in the same folder, synced, then linked to `path` (os.link, which
    never replaces an entry) and unlinked. A write that an interruption ends removes that file and leaves no `path`. The
    new report is 0666 less the umask, or what the folder's default ACL gives, as the in-place write made it; CI uploads
    it as another user than the step's. A report that appears meanwhile (EEXIST) is written in place, as below. So is
    the report after any other error of os.link (a file system without hard links, or a policy that denies the link):
    nothing is renamed over an entry that appeared just before, which main's in-place write followed or left as it
    was (#1161, point 2). Any error before the report is published (the temporary file, its data, its sync) removes
    that file and writes in place, as main did. The folder is synced once the report is published, also when an
    interruption comes as it is (#1161, point 1).
    The temporary name is new for each write (a random part, O_EXCL, O_NOFOLLOW): an entry already there is never
    opened.

    A report already there: written in place, exactly as main's Path.write_text did, so everything about that file
    stays (owner, group, mode, ACL, other extended attributes, SELinux label, hard links, a bind mount). That write is
    not atomic, so one that an interruption ends is made again (write_existing, #1065), and the interruption is returned
    once a write is whole; write_existing lists what can still leave the report partial. A report that is not writable
    is refused by the kernel, as on main. Left as it is (round 1): an entry that is not a regular file (a link, a
    folder, a FIFO): neither followed nor replaced.

    Every step goes through one descriptor of the folder, so a folder renamed meanwhile still gets the report and no
    stray temporary file (round 3).

    The link publishes the report. An interruption once it is done (found by `path` now being the temporary file's
    inode), or once the report is written in place, is returned, not raised: the caller raises it after printing the
    report, which is not a failed write. So is one that comes as the folder's descriptor is closed (#1065).

    Known limits (#1161, points 2 and 3), kept on purpose for a CI research artefact whose printed report is whole in
    every case:
    - Where os.link fails with anything but EEXIST (no hard links, or a policy that denies the link), a new report is
      not published atomically: it is written in place, so a kill, a full disk or a crash during that write can leave
      it partial. An atomic publication there that never replaces an entry appearing just before needs a no-clobber
      rename (renameat2 with RENAME_NOREPLACE), which Python's standard library does not expose; os.replace, #1118's
      earlier fallback, replaced such an entry.
    - A report already there is written in place, not atomically, as main did (write_existing says when it can still
      be left partial). Replacing it atomically means a new inode, which loses or changes what the in-place write keeps
      (owner, group, mode, ACL, SELinux label, extended attributes, hard links, a bind mount); the rounds of #1118 that
      tried to carry all of it over did not converge."""
    data = text.encode("utf-8")  # before any file exists: an encoding error leaves nothing behind
    # O_PATH needs no read permission on the folder, as the in-place write did not.
    folder = os.open(path.parent, getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        late = write_in_folder(folder, path, data)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(folder)
        raise
    try:
        os.close(folder)
    except OSError:
        pass
    except BaseException as exc:  # the report is written: not a failed write
        return late or exc
    return late


def write_in_folder(folder: int, path: Path, data: bytes) -> BaseException | None:
    """write_atomically, for the folder open at `folder`; `path` names the report in what it raises."""
    name = path.name
    if entry_at(folder, name) is not None:
        return write_existing(folder, path, data)
    temporary = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.part"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(temporary, flags, 0o666, dir_fd=folder)
    except OSError:
        return write_existing(folder, path, data)  # a folder that cannot take it: as main, whatever that gives
    except BaseException:  # an interruption as the open returns: the name is this write's own (O_EXCL, random part)
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=folder)
        raise
    staged = handle = None
    try:
        staged = os.fstat(fd)
        handle = os.fdopen(fd, "wb")
        handle.write(data)
        handle.flush()
        os.fsync(fd)
        handle.close()
        try:
            os.link(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)  # never replaces an entry
            link_error = None
        except OSError as exc:
            link_error = exc
        if link_error is None:
            os.unlink(temporary, dir_fd=folder)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            if handle is None:
                os.close(fd)  # fdopen never took it
            else:
                handle.close()
        now_published = staged is not None and published(entry_at(folder, name, quiet=True), staged)
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=folder)  # after a link, the report keeps its own name
        if now_published:  # synced as below (#1161, point 1); only an interruption is raised later
            late = best_effort(sync_folder, folder)
            return late if isinstance(exc, Exception) else exc
        if isinstance(exc, OSError):
            return write_existing(folder, path, data)  # any error before the report is published: in place, as main
        raise
    if link_error is not None:
        # EEXIST (a report appeared meanwhile), or no hard links here: the staged file goes and the report is written
        # in place, as main. Nothing is renamed over an entry that appeared just before (#1161, point 2).
        late = best_effort(os.unlink, temporary, dir_fd=folder)
        try:
            written = write_existing(folder, path, data)
        except Exception as exc:
            if late is not None:
                raise late from exc  # the interruption is not lost
            raise
        return late or written
    return best_effort(sync_folder, folder)


def sync_folder(folder: int) -> None:
    """Syncs the folder open at `folder` once the report is linked there, so that a crash of the machine does not undo
    the new name (#1161, point 1)."""
    synced = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=folder)
    try:
        os.fsync(synced)
    finally:
        os.close(synced)


def best_effort(step, *args, **kwargs) -> BaseException | None:
    """Runs step(*args, **kwargs), leaving an OSError be: a folder that cannot be synced is left so, as a staged file
    that cannot be removed is, and the report is written either way. An interruption does not end it: the step is made
    again, once (a Ctrl-C is one signal), and the interruption is returned, for the caller to raise once the report is
    printed (#1161)."""
    interrupted: BaseException | None = None
    for _ in range(2):
        try:
            step(*args, **kwargs)
        except OSError:
            pass
        except BaseException as exc:
            interrupted = interrupted or exc
            continue
        break
    return interrupted


WRITE_ATTEMPTS = 3  # in-place writes of one report, in all, when interruptions end them (#1065)


def write_existing(folder: int, path: Path, data: bytes) -> BaseException | None:
    """Writes `data` into the report at `path` in place, as main's Path.write_text did (it makes the report when there is
    none), so that one interruption does not leave it partial (#1065). It is not atomic, so the report can still be
    left partial: see below.

    That write truncates the report before its data is in: an interruption (a Ctrl-C) in between left a report that
    does not parse. Here it does not end the write: the write is made again from the start, and the interruption is
    returned, for the caller to raise once the report is printed. A Ctrl-C is one signal, so the write made again
    is not interrupted by it. Only when each of WRITE_ATTEMPTS writes is interrupted is the first interruption raised,
    and the report can be left partial then. An error of a write made after an interruption raises that interruption
    (the error is its cause), so the interruption is not lost, and the report can be left partial then too. A first
    write that fails raises its error, as main. Nothing here helps against a full disk partway through a write, a
    process that is killed (SIGKILL, a SIGTERM left to its default) or a machine that stops: each can leave a partial
    report, as on main."""
    interrupted: BaseException | None = None
    for _ in range(WRITE_ATTEMPTS):
        try:
            write_in_place(folder, path, data)
        except Exception as exc:
            if interrupted is not None:
                raise interrupted from exc
            raise
        except BaseException as exc:
            interrupted = interrupted or exc
            continue
        return interrupted
    raise interrupted


def write_in_place(folder: int, path: Path, data: bytes) -> None:
    """One write of write_existing: `data` into the report at `path`, truncated first, as main's Path.write_text. An
    entry that is not a regular file is left as it is (round 1): neither followed nor opened."""
    name = path.name
    now = entry_at(folder, name)
    if now is not None and not stat.S_ISREG(now.st_mode):
        raise FileExistsError(errno.EEXIST, "report.json is not a regular file: it is left as it is", str(path))
    # O_NOFOLLOW: a link that appears after that check is not followed. No O_NONBLOCK: like main's write, the open
    # waits for another process's lease on the report to be broken (a FIFO that appears after the check blocks, as on
    # main).
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(name, flags, 0o666, dir_fd=folder)
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        # An interruption as fdopen returns drops the file it made, which closes the descriptor: EBADF here then.
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with handle:
        handle.write(data)


def entry_at(folder: int, name: str, quiet: bool = False) -> os.stat_result | None:
    """The entry `name` in the folder open at `folder`, not followed; None when there is none (or, `quiet`, any error)."""
    try:
        return os.lstat(name, dir_fd=folder)
    except FileNotFoundError:
        return None
    except OSError:
        if quiet:
            return None
        raise


def published(now: os.stat_result | None, staged: os.stat_result) -> bool:
    """Whether `now` is the staged file: the report is published (by os.link)."""
    return now is not None and (now.st_dev, now.st_ino) == (staged.st_dev, staged.st_ino)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # The default is resolved in the guarded setup below: a temporary folder that cannot be found still leaves the
    # printed report, also when --artifacts is given (#1034, point 7).
    parser.add_argument("--artifacts", type=Path, default=None, help="default: kpx-artifacts in the temporary folder")
    parser.add_argument("--x-screenshot", nargs=2, metavar=("DISPLAY", "PATH"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.x_screenshot:  # the capture process of save_x_screenshot
        return capture_x_screen(args.x_screenshot[0], Path(args.x_screenshot[1]))
    report: dict = {"steps": {}}
    # An empty XDG_RUNTIME_DIR is none: the step makes its own folder then, and removes it (#1034, point 8).
    report["xdg_runtime_dir_preset"] = bool(os.environ.get("XDG_RUNTIME_DIR"))
    work: Path | None = None
    runtime: Path | None = None
    procs: list[subprocess.Popen] = []
    session = None
    watcher = None
    keepassxc_started = False  # the failure diagnostics probe sockets only then (#1034, point 5)
    completed = False  # the last step was reached; an exception on the way is a failure too
    teardown_errors: list[BaseException] = []
    with contextlib.ExitStack() as stack:
        try:
            # Set up inside the `try`, so a folder that cannot be made (`--artifacts` naming a file, a preset
            # XDG_RUNTIME_DIR that cannot be changed) still leaves a report with the reason (#1015, point 3).
            if args.artifacts is None:
                args.artifacts = Path(tempfile.gettempdir()) / "kpx-artifacts"
            args.artifacts.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix="nulavio-kpx-"))
            # A desktop session always has XDG_RUNTIME_DIR (KeePassXC puts its browser
            # socket there). Containers usually do not; give KeePassXC and the browser
            # (hence keepassxc-proxy) the same private one so both resolve one path.
            runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.mkdtemp(prefix="nulavio-xdg-runtime-"))
            runtime.chmod(0o700)
            os.environ["XDG_RUNTIME_DIR"] = str(runtime)
            os.environ["NULAVIO_TEST_ENGINE_LOG"] = str(work / "engine.log")
            server = stack.enter_context(harness.FixtureServer())  # a server that cannot start is reported too
            login_url = server.url("/login")
            # 1. throwaway database
            db = work / "spike.kdbx"
            created = run(["keepassxc-cli", "db-create", "-p", str(db)], stdin=f"{DB_PASSWORD}\n{DB_PASSWORD}\n")
            added = run(
                ["keepassxc-cli", "add", "-u", ENTRY_USER, "--url", f"http://127.0.0.1:{server.port}", "-p", str(db), "Fixture"],
                stdin=f"{DB_PASSWORD}\n{ENTRY_PASSWORD}\n",
            )
            report["steps"]["database"] = {"created": created.returncode == 0, "entry_added": added.returncode == 0}

            # 2. native messaging manifest (same content KeePassXC writes for Firefox)
            manifest_dir = Path.home() / ".mozilla" / "native-messaging-hosts"
            manifest_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "name": "org.keepassxc.keepassxc_browser",
                "description": "KeePassXC integration with native messaging support",
                "path": shutil.which("keepassxc-proxy"),
                "type": "stdio",
                "allowed_extensions": [EXT_ID],
            }
            (manifest_dir / "org.keepassxc.keepassxc_browser.json").write_text(json.dumps(manifest, indent=2))
            report["steps"]["manifest"] = manifest

            # 3. KeePassXC on Xvfb
            env = {**os.environ, "DISPLAY": ":99", "QT_QPA_PLATFORM": "xcb"}
            procs.append(
                subprocess.Popen(
                    ["Xvfb", ":99", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            time.sleep(1.5)
            config = work / "keepassxc.ini"
            config.write_text(
                "[General]\nConfigVersion=2\n[Browser]\nEnabled=true\n[GUI]\nCheckForUpdates=false\nCheckForUpdatesNextCheck=0\n"
            )
            with open(work / "keepassxc.log", "w") as kpx_log:  # the child keeps its own descriptor
                kpx = subprocess.Popen(
                    ["keepassxc", "--config", str(config), "--pw-stdin", str(db)],
                    stdin=subprocess.PIPE,
                    stdout=kpx_log,
                    stderr=kpx_log,
                    env=env,
                    text=True,
                )
            procs.append(kpx)  # stopped at the teardown even when the password cannot be written to it
            keepassxc_started = True
            kpx.stdin.write(DB_PASSWORD + "\n")
            kpx.stdin.close()
            watcher = DialogWatcher(env)

            watcher.screenshot = lambda label: save_x_screenshot(env["DISPLAY"], args.artifacts / f"x-{label}.png", watcher.note)
            main_window = harness.wait_until(lambda: any("KeePassXC" in n for n in watcher.windows().values()), timeout=30)
            report["steps"]["keepassxc_running"] = bool(main_window)
            # The browser server is up once its socket accepts connections. Starting the
            # browser earlier lets the extension's first key exchange fail on slow runners.
            ready = harness.wait_until(lambda: any(can_connect(s) for s in find_sockets([runtime])), timeout=30)
            report["steps"]["browser_socket_ready"] = bool(ready)
            watcher.start()

            # 4. Nulavio profile with provider keepassxc + official extension (pinned)
            session = harness.Session(profile="kpx", setup_args=("--provider", "keepassxc", "--install-provider-extension"))
            m = session.start()
            info = harness.wait_until(lambda: m.chrome(EXT_INFO, [EXT_ID]), timeout=20)
            report["steps"]["extension"] = info

            # 5. popup before, connect + associate, popup after
            # If the extension's first attempt raced KeePassXC's startup, the popup shows
            # "Cannot connect" with a Reload button: press it, as a user would.
            def close_popup():
                m.send("WebDriver:CloseWindow")
                m.switch_to(m.window_handles()[0])

            reload_count = ["popup_reloads"]  # the report's count for this phase's popups
            report["steps"]["popup_reloads"] = 0

            def reload_status(button_id):
                # Counted as it is sent, before Marionette is asked: an exception later in the same opening keeps it in
                # the report (#1015, 5), and so does a click whose reply Marionette loses (round 2 of #1030).
                report["steps"][reload_count[0]] += 1
                m.execute("document.getElementById(arguments[0]).click();", [button_id])

            def open_ready_popup(guard=None):
                state = settle_popup(
                    lambda: popup_state(m, info["popup"], "before", args.artifacts, guard=guard),
                    reload_status,
                    close_popup,
                    guard=guard,
                )
                state.pop("reloads")  # counted as each one is sent, in reload_status
                return state

            before = open_ready_popup()
            connect = next((b for b in before["buttons"] if "connect" in b["text"].lower()), None)
            report["steps"]["popup_before_association"] = {k: before[k] for k in ("text", "buttons")}
            report["extension_state_before"] = extension_state(m)
            report["diagnostics_before_association"] = diagnostics(runtime, work)

            def press_connect(state):
                button = next((b for b in state["buttons"] if "connect" in b["text"].lower()), None)
                if not button:
                    return False
                m.execute("document.getElementById(arguments[0]).click();", [button["id"]])
                return True

            first = [before]

            def open_popup(guard):
                # The popup opened above is used for the first attempt; later attempts open a new one.
                return first.pop() if first else reopen_popup(close_popup, open_ready_popup, guard)

            if connect or "is connected" not in before["text"]:
                # KeePassXC asks for the key's name in a dialog of its own (the watcher answers it).
                # The popup stays open until then, as it would in front of a person.
                report["steps"]["association"] = connect_until_dialog(
                    open_popup, press_connect, watcher.dialogs_taken, claims=watcher.claims
                )
            # The association is done when the extension has stored the key named in the dialog. The popup that
            # pressed Connect stays open until then, as it would in front of a person (#815).
            watcher.note("waiting for the extension to store the key")
            report["steps"]["association_stored"] = wait_until_stored(lambda: stored_keys(m))
            watcher.note(f"stored keys: {report['steps']['association_stored']['keys']}")
            if not report["steps"]["association_stored"]["stored"]:
                # The verdict cannot pass now, and the popups and the autofill would ask KeePassXC for its status:
                # they are skipped, and the failure's diagnostics read the state the failed store left (#1015, 13).
                report["steps"]["skipped_after_association"] = "the key named in the dialog was not stored"
                watcher.note("key not stored: the popups after the association and the autofill are skipped")
            else:
                # The popup tab is closed, as a person would: with it open, the tab opened next is a background one
                # (the harness switches without focus) and its login page is not filled (#498).
                close_popup()
                # A newly opened popup asks KeePassXC for its status, and the extension gives each answer 500 ms. On a
                # slow runner one can miss it even with the key stored; the extension then says "Cannot connect" with a
                # Reload button, and stays so until Reload is pressed (#815, seen in 3 of 10 runs at half a CPU). It is
                # pressed, as before the association, and counted in the report; the popup must still say "connected"
                # and the login page must still be filled. A login page loaded before the popup says "connected" is not
                # filled.
                reload_count[0] = "popup_reloads_after_association"
                report["steps"]["popup_reloads_after_association"] = 0
                report["steps"]["reconnects_after_association"] = 0
                # What each reconnect got back: "delivered", or the extension's rejection (#1015, point 11).
                reconnects = report["steps"]["reconnect_results"] = []
                deadline = time.monotonic() + 60
                while True:
                    after = settle_popup(
                        lambda: popup_state(m, info["popup"], "after", args.artifacts),
                        reload_status,
                        close_popup,
                        deadline=deadline,
                    )
                    after.pop("reloads")  # counted as each one is sent, in reload_status
                    watcher.note(f"popup after: {after['text'][:60]!r}")
                    states = report.setdefault("extension_state_after", [])
                    if (state := extension_state(m)) not in states[-1:]:
                        states.append(state)  # each change of the extension's own view, in order
                    # "Not configured" while the extension has marked its connection lost (see `lost_connection`): its
                    # popup shows no Reload button then, so the step sends what that button sends, as for "Cannot
                    # connect", bounded and counted. Any other "not configured" is left as it is and fails the step.
                    lost = "is connected" not in after["text"] and lost_connection(state)
                    sent = False
                    if lost and len(reconnects) < 4 and time.monotonic() <= deadline:
                        # Recorded before it is sent: a Marionette call that raises may still have reached the
                        # extension, and the report keeps that attempt (round 1 of #1030).
                        reconnects.append("sent, outcome unknown")
                        report["steps"]["reconnects_after_association"] = len(reconnects)
                        sent = True
                        result = m.execute_async(RECONNECT)
                        reconnects[-1] = "delivered" if result is True else f"rejected: {result}"[:200]
                        watcher.note(f"reconnect {reconnects[-1]}: the extension had marked its connection lost")
                    close_popup()
                    # A reconnect sent within the budget gets one more look at the popup, even past the deadline; nothing
                    # is pressed or sent after the deadline (#1015, point 10).
                    if "is connected" in after["text"] or (time.monotonic() > deadline and not sent):
                        break
                    time.sleep(2)
                report["steps"]["popup_after_association"] = {k: after[k] for k in ("text", "buttons")}
                # The cause is named only for a popup that says "not configured": one still checking, or one that says
                # the database is closed, is reported as it is (#1015, point 12).
                if says_not_configured(after["text"]) and report["extension_state_after"]:
                    report["not_configured_cause"] = not_configured_cause(report["extension_state_after"][-1])

                # 6. autofill on the fixture page (enable "auto-fill single entry" in the extension's own options)
                if info.get("options"):
                    option = (
                        "const el = [...document.querySelectorAll('input[type=checkbox]')]"
                        ".find(i => /autoFillSingleEntry|autoFillSingle/i.test(i.id + ' ' + (i.name || '')));"
                    )

                    def ticked():
                        """True once the options page, opened again, shows the option ticked: it reads it from storage.

                        A click made before the page has set itself up ticks the box and saves nothing, so the box
                        is clicked only after the page had five seconds to show the stored value, and the next
                        opening of the page is what tells whether that click was saved.
                        """
                        m.navigate(info["options"])
                        if harness.wait_until(lambda: m.execute(option + "return el ? el.checked : null;"), timeout=5):
                            return True
                        report["steps"]["autofill_single_entry_option"] = m.execute(
                            option + "if (!el) return null; if (!el.checked) el.click(); return el.id;"
                        )
                        return False

                    # A login page loaded before the option is saved is not filled.
                    report["steps"]["autofill_option_saved"] = bool(harness.wait_until(ticked, timeout=60, interval=1.0))
                m.navigate(login_url)
                filled = harness.wait_until(
                    lambda: (lambda v: v if v and v.get("user") else None)(
                        m.execute(
                            "return {user: document.getElementById('username').value,"
                            " pass: document.getElementById('password').value};"
                        )
                    ),
                    timeout=30,
                    interval=1.0,
                )
                report["steps"]["autofill"] = {
                    "username_filled": bool(filled) and filled["user"] == ENTRY_USER,
                    "password_filled": bool(filled) and filled["pass"] == ENTRY_PASSWORD,
                }
                (args.artifacts / "keepassxc-autofill.png").write_bytes(m.screenshot_png())
                # KeePassXC's side of the association, from the file it saved: compared with the extension's (#815).
                report["keepassxc_saved_keys_at_end"] = saved_browser_keys(db)
                completed = True
        except BaseException as exc:  # recorded in the report, then raised as it was
            report["error"] = repr(exc)[:300]
            raise
        finally:
            # A teardown step that fails, or that an interruption (Ctrl-C) ends, is noted and the others still run. An
            # interruption is raised once the report is written: it does not take the report or the removal of the work
            # folders with it (#1034, point 6; the fixture server's shutdown since round 3 of #1030).
            interruptions: list[BaseException] = []

            def attempt(step, *args) -> None:
                """One teardown step: one that fails or is interrupted is noted and the others still run (#815)."""
                try:
                    step(*args)
                except BaseException as exc:
                    (teardown_errors if isinstance(exc, Exception) else interruptions).append(exc)
                    report.setdefault("teardown_errors", []).append(repr(exc)[:200])

            def diagnostics_at_failure() -> None:
                # Read while KeePassXC, the proxy and the browser still run: after they are stopped below, the
                # sockets are gone whatever happened (#815). A probe that fails is noted and the teardown goes on.
                try:
                    report["diagnostics_at_failure"] = diagnostics(runtime, work)
                except Exception as exc:
                    report["diagnostics_at_failure"] = {"error": repr(exc)[:200]}

            def stop_watcher_and_report() -> None:
                try:
                    report.update(stop_watcher(watcher))
                except BaseException:
                    # What the watcher has got so far still goes in the report (round 1 of #1044), with one reading of
                    # whether it still runs for the note and the report (round 3 of #1044).
                    running = watcher.is_alive()
                    if running:
                        watcher.note("the watcher's stop was interrupted: the timeline ends unfinished")
                    report.update(watcher_report(watcher, running))
                    raise

            try:
                if not completed or not passed(report["steps"]):
                    if keepassxc_started:
                        # Two steps: an interruption of the diagnostics still leaves the picture (round 1 of #1044).
                        attempt(diagnostics_at_failure)
                        if watcher is not None and watcher.screenshot:
                            attempt(watcher.screenshot, "at-failure")
                    else:
                        # The sockets under XDG_RUNTIME_DIR and the temporary folder are not this run's then: on a
                        # desktop they are the user's own KeePassXC (#1034, point 5).
                        report["diagnostics_at_failure"] = {"skipped": "this run did not start KeePassXC"}
                if watcher is not None:
                    attempt(stop_watcher_and_report)
                if session is not None:
                    attempt(session.cleanup)
                for proc in reversed(procs):
                    attempt(stop_process, proc)
                # The fixture server is shut down here, before the report is written, so a failure to is in it (#1015, 4).
                attempt(stack.close)
            finally:
                # The removals are teardown steps too: one that an interruption ends leaves the other and the report
                # (round 3 of #1044).
                if work is not None:
                    attempt(shutil.rmtree, work, True)
                if runtime is not None and not report["xdg_runtime_dir_preset"]:
                    attempt(shutil.rmtree, runtime, True)
                # Written on every way out, an exception included, so the uploaded artifacts always hold it; a file
                # that cannot be written, or a write that an interruption ends, is said in the log, which shows the
                # report either way (round 3 of #1044). A new report is written atomically where the folder takes a
                # hard link, and one already there in place, as before, with an interrupted write made again: a Ctrl-C
                # leaves no report.json that does not parse (#1065) unless it ends every attempt or the write made
                # after it fails. A killed process, a full disk or a crash can still leave one (write_existing).
                if args.artifacts is None:
                    report["report_write_error"] = "no artifacts folder: the temporary folder could not be found"
                else:
                    try:
                        late = write_atomically(args.artifacts / "report.json", json.dumps(report, indent=2, ensure_ascii=False))
                        if late is not None:  # after the report was published: raised below, not a failed write
                            interruptions.append(late)
                    except BaseException as exc:
                        if not isinstance(exc, Exception):
                            interruptions.append(exc)
                        report["report_write_error"] = repr(exc)[:200]
                print(json.dumps(report, indent=2, ensure_ascii=False))
            if interruptions:
                raise interruptions[0]
    if teardown_errors:  # after a failure of the step itself, that failure is the one raised above
        raise teardown_errors[0]
    return 0 if passed(report["steps"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
