"""A browser trace placed on a test's clock (tests/integration/test_first_start_filter.py, #946).

A script the test runs in the browser takes its clock's zero when it runs, somewhere between the test sending the
Marionette command and its answer: `base`, [earliest, latest] on the test's clock. Each entry of its trace has `t`, its
seconds after that zero on the browser's monotonic clock, and `after`, the time of the reading before it that still saw
the state before (null when none did: the state was already there when the trace began, or the readings before it could
not tell, or the last that could already saw it). `placed` turns them into `at`, [earliest, latest] on the test's
clock, and `order` compares two times.

Arithmetic, and the words the test prints for it (`said_active`), only: this module imports nothing of the harness
and finds or starts no engine, so the unit suite checks it (tests/unit/test_filter_status.py) without a browser.
"""

from __future__ import annotations

import math

# How far a browser time can be off: a page's performance.now() is coarsened to 1 ms by default
# (privacy.reduceTimerPrecision, with jitter), and each `t` is the difference of two such readings. Each placed span is
# widened by this on both sides, then rounded outward to the hundredth.
SLACK = 0.002


def placed(trace: object, base: list[float] | None) -> object:
    """Each entry of a browser trace with `at`, [earliest, latest] on the test's clock: from the reading before it
    (`after`) at the earliest moment its script could have run, to its own reading at the latest. `earliest` is None
    where no reading saw the state before. Entries of one trace are in order among themselves. A trace that could not
    be read (null, or the error), or whose script's run is not known (`base` None: its answer never came), is returned
    as it is."""
    if not isinstance(trace, list) or base is None:
        return trace
    return [
        {
            "at": [
                None if e.get("after") is None else floor2(base[0] + e["after"] - SLACK),
                ceil2(base[1] + e["t"] + SLACK),
            ],
            **e,
        }
        for e in trace
    ]


def order(a: float | list, b: float | list) -> str:
    """Whether `a` is surely "before" or "after" `b` on the test's clock, else "unordered". Each is a point (a time the
    test took) or a span, [earliest, latest], from `placed`, whose earliest may be unknown (None): times closer than
    their spans have no order."""
    (a0, a1), (b0, b1) = (x if isinstance(x, list) else [x, x] for x in (a, b))
    a0, b0 = (-math.inf if x is None else x for x in (a0, b0))
    return "before" if a1 < b0 else "after" if b1 < a0 else "unordered"


def line_vs_toolbar(line: object, toolbar: object) -> dict:
    """When the tab left open said "active" against when the toolbar button showed uBlock Origin's own icon, both
    placed (#946), each "active" against the start of the add-on that was running then (#1007): the line's first
    "active" at the top level, its last one in `last`, and `starts`, how many starts the toolbar trace saw. A line that
    already said "active" when its watch began (`line_opened_active`: no reading before it) gives the watch's start, not
    a turn; an own icon with no earliest was already there, or came after readings that could not tell."""
    oks = [e for e in line if e["level"] == "ok"] if isinstance(line, list) else []
    entries = [e for e in toolbar if e["start"]] if isinstance(toolbar, list) else []
    first = oks[0] if oks else None
    return {
        "line_active_at": first and first.get("at"),
        "line_opened_active": first is not None and first.get("after") is None,
        **against_its_start(first, entries),
        "last": {"line_active_at": oks[-1].get("at") if oks else None, **against_its_start(oks[-1] if oks else None, entries)},
        "starts": max((e["start"] for e in entries), default=0),
    }


def against_its_start(ok: dict | None, entries: list) -> dict:
    """One "active" of the line against the first own icon of the start running then. `running` is [earliest, latest]
    of the starts that could have been: a start runs from its first entry until the next one's, 0 is before the first,
    and two starts when one began closer to the line's time than their spans. It is compared with the earliest of them,
    or the first start when the line said it before any surely began: `same_start` is then True when that is surely
    the start running then, False when surely not (the line said it before uBlock Origin's first start), None when it
    may not be. A trace that could not be read or placed, or a start without an own icon, compares nothing. With no
    placed "active" to compare (the line never said it, or could not be read or placed), `start` is the last one and
    `own_icon_at` its own icon, as before #1007, so the record keeps the toolbar's time (#1008)."""
    none = {"own_icon_at": None, "line_active_is": None, "start": None, "running": None, "same_start": None}
    if not entries or any("at" not in e for e in entries):
        return none
    if ok is None or "at" not in ok:
        last = max(e["start"] for e in entries)
        own = next((e for e in entries if e["start"] == last and e["icon"] == "own"), None)
        return {**none, "own_icon_at": own and own["at"], "start": last}
    began: dict[int, list] = {}
    for e in entries:
        began.setdefault(e["start"], e["at"])
    before = [s for s, at in began.items() if order(at, ok["at"]) == "before"]
    could = [s for s, at in began.items() if order(at, ok["at"]) != "after"]
    running = [max(before, default=0), max(could, default=0)]
    start = max(running[0], min(began))
    own = next((e for e in entries if e["start"] == start and e["icon"] == "own"), None)
    return {
        "own_icon_at": own and own["at"],
        "line_active_is": order(ok["at"], own["at"]) if own else None,
        "start": start,
        "running": running,
        "same_start": running == [start, start] or (False if running == [0, 0] else None),
    }


def said_active(c: dict, line: object) -> str:
    """The words of the stderr line of test_first_start_filter.py for one "active" of `line_vs_toolbar` (`c`, the
    top level or `last`), `line` being the tab's placed line trace: a line that never said "active", or could not be
    read or placed, says so rather than "said 'active'", with the own icon of the last start, which main printed as
    "toolbar" (OpenCodeReview round 3 on #1008); one whose start never showed the own icon says that, not "None the
    own icon" (#913)."""
    toolbar = (
        ""
        if c["start"] is None
        else f" (start {c['start']} showed no own icon)"
        if c["own_icon_at"] is None
        else f" (own icon of start {c['start']} at {c['own_icon_at']})"
    )
    if not isinstance(line, list):
        return "its line could not be read" + toolbar
    if not any(e.get("level") == "ok" for e in line):
        return "never said 'active'" + toolbar
    if c["line_active_at"] is None:
        return "said 'active' at a time its trace could not place" + toolbar
    if c["start"] is None:
        return f"said 'active' with no start to set it against (line {c['line_active_at']})"
    same = {True: "same start", False: "different starts", None: "maybe different starts"}[c["same_start"]]
    if c["own_icon_at"] is None:
        # The Shell said "active" on the add-on manager's word (the button could not be read), and that start's trace
        # never showed the own icon: nothing to set the line against (OpenCodeReview round 3 on #1008, #913).
        return (f"said 'active' with no own icon seen in start {c['start']} (line {c['line_active_at']};"
                f" running then {c['running']}, {same})")  # fmt: skip
    return (f"said 'active' {c['line_active_is']} the own icon of start {c['start']} (line {c['line_active_at']},"
            f" toolbar {c['own_icon_at']}; running then {c['running']}, {same})")  # fmt: skip


# Both round to the hundredth, never past x: the inner round() keeps float noise (1.1 * 100 is 110.00000000000001,
# 0.29 * 100 is 28.999999999999996) from widening a span by a whole hundredth (ceil 1.11, floor 0.28), and the check
# steps back out when it moved a bound that was itself within 5e-9 of a hundredth across it (OpenCodeReview round 2
# on #1000).
def floor2(x: float) -> float:
    n = math.floor(round(x * 100, 6))
    return n / 100 if n / 100 <= x else (n - 1) / 100


def ceil2(x: float) -> float:
    n = math.ceil(round(x * 100, 6))
    return n / 100 if n / 100 >= x else (n + 1) / 100
