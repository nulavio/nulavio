"""The record of tests/integration/test_first_start_filter.py: its startup sample and its file (#913).

Like trace_clock, this module imports nothing of the harness and finds or starts no engine, so the unit suite checks it
(tests/unit/test_filter_status.py) without a browser.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import stat
import tempfile
from pathlib import Path


def startup_error(sample: object) -> str | None:
    """What went wrong with the sample of uBlock Origin's install taken at Marionette's first answer (FIRST_ANSWER), or
    None when it is a reading: a rejected promise gives `{error: ...}`, and anything but an object is no reading."""
    if not isinstance(sample, dict):
        return f"no reading: {sample!r}"
    if "error" in sample:
        return str(sample["error"])
    return None


def active_at_first_answer(sample: object, answered: float) -> float | None:
    """When uBlock Origin was surely active, from the startup sample: `answered`, the time its answer came, when the
    sample says active; None when it does not, or is not a reading (the test then polls the add-on manager)."""
    if startup_error(sample) is None and sample.get("active") is True:
        return answered
    return None


def asked_while_held(record: dict) -> list[dict]:
    """The early page and the new tabs asked for while uBlock Origin surely held requests (#898), in each of its starts:
    from the latest moment its toolbar button can have turned to its loading icon, which it sets as it begins to hold
    them, to the earliest moment its next start can have begun. What left only after that is not counted: the start that
    held it was gone. Empty when no start showed that icon or nothing was asked for then: the run says nothing about
    them. Raises when the toolbar trace could not be read: the run could not measure it."""
    trace = record.get("ublock_trace")
    if not isinstance(trace, list) or not any(e["icon"] not in ("unreadable", "none") for e in trace):
        raise AssertionError(f"could not measure: uBlock Origin's toolbar button could not be read: {trace!r}")
    readings = [record["first_page"]] if "first_page" in record else []
    readings += record.get("probes", [])
    held = []
    for start in sorted({e["start"] for e in trace if e["icon"] == "loading"}):
        since = min(e["at"][1] for e in trace if e["start"] == start and e["icon"] == "loading")
        # The first entry of a later start always has an earliest moment: the sample just before it saw the start before
        # (TRACE_START). The ones after it may have none.
        until = next((e["at"][0] for e in trace if e["start"] > start), math.inf)
        held += [r for r in readings if since <= r["asked"] < until and not (r["leaked"] and r["leaked_at"] >= until)]
    return held


def save(directory: Path, case: str, stamp: str, record: dict) -> str:
    """Write the record into `directory` under a name no other run took, and return that name.

    The name, `first-start-filter-<case>-<stamp>.json`, or with `-2`, `-3`, ... before `.json` when a run of the case
    already saved one in the same second, is reserved with O_EXCL. The record is written to a temporary file beside it,
    given the reservation's mode (what the umask leaves of 0o666, as a plain write gives), and renamed over the
    reservation, so the name never holds a half-written record. When the write fails, the temporary file and the
    reservation are removed and the error goes on: a caller that tries again starts afresh."""
    text = json.dumps(record, indent=2) + "\n"
    for n in itertools.count(1):
        name = f"first-start-filter-{case}-{stamp}{'' if n == 1 else f'-{n}'}.json"
        try:
            os.close(os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
        except FileExistsError:
            continue
        break
    target = directory / name
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(temporary, stat.S_IMODE(target.stat().st_mode))
        os.replace(temporary, target)
    except BaseException:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise
    return name
