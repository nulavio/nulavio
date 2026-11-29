"""A browser trace placed on a test's clock (tests/integration/test_first_start_filter.py, #946).

A script the test runs in the browser takes its clock's zero when it runs, somewhere between the test sending the
Marionette command and its answer: `base`, [earliest, latest] on the test's clock. Each entry of its trace has `t`, its
seconds after that zero on the browser's monotonic clock, and `after`, the time of the reading before it that still saw
the state before (null when none did: the state was already there when the trace began, or the readings before it could
not tell, or the last that could already saw it). `placed` turns them into `at`, [earliest, latest] on the test's
clock, and `order` compares two times.

Arithmetic only: this module imports nothing of the harness and finds or starts no engine, so the unit suite checks it
(tests/unit/test_filter_status.py) without a browser.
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
    """When the tab left open first said "active" against when the toolbar button first showed uBlock Origin's own
    icon in its last start, both placed. A line that already said "active" when its watch began (`line_opened_active`:
    no reading before it) gives the watch's start, not a turn; an own icon with no earliest was already there, or came
    after readings that could not tell."""
    ok = next((e for e in line if e["level"] == "ok"), None) if isinstance(line, list) else None
    last = max((e["start"] for e in toolbar), default=0) if isinstance(toolbar, list) else 0
    own = next((e for e in toolbar if e["start"] == last and e["icon"] == "own"), None) if last else None
    return {
        "line_active_at": ok and ok.get("at"),
        "line_opened_active": ok is not None and ok.get("after") is None,
        "own_icon_at": own and own.get("at"),
        "line_active_is": order(ok["at"], own["at"]) if ok and own and "at" in ok and "at" in own else None,
    }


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
