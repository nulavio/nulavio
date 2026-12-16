"""The trace of test_06b's move (#1559): tests/lib/routing_trace.py, without a browser or a bus.

The monitor's text here has the shape dbus-monitor 1.16 prints in --monitor mode (taken from a run on a private bus),
and the command lines are built as the engine's ConstructCommandLine builds them (toolkit/components/remote/RemoteUtils.cpp).
"""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "lib"))

import routing_trace  # noqa: E402

T0 = 1797429150.0
TRABALHO = "/tmp/nulavio-gps-x/home/.local/share/Nulavio/Profiles/trabalho"
TRABALHO_NAME = f"org.mozilla.nulavio.{routing_trace.bus_suffix(TRABALHO)}"


def command_line(cwd: str, argv: list[str]) -> bytes:
    """[argc][offset of each argument], little-endian int32, then cwd and each argument with a final NUL."""
    head = 4 * (len(argv) + 1)
    body = cwd.encode() + b"\0"
    offsets = []
    for arg in argv:
        offsets.append(head + len(body))
        body += arg.encode() + b"\0"
    return len(argv).to_bytes(4, "little") + b"".join(o.to_bytes(4, "little") for o in offsets) + body


def hex_block(data: bytes) -> str:
    rows = [" ".join(f"{b:02x}" for b in data[i : i + 16]) for i in range(0, len(data), 16)]
    return "   array of bytes [\n" + "\n".join(f"      {row}" for row in rows) + "\n   ]"


def owner_changed(when: float, name: str, old: str, new: str, serial: int) -> str:
    return (
        f"signal time={when:.6f} sender=org.freedesktop.DBus -> destination=(null destination) serial={serial}"
        " path=/org/freedesktop/DBus; interface=org.freedesktop.DBus; member=NameOwnerChanged\n"
        f'   string "{name}"\n   string "{old}"\n   string "{new}"'
    )


def open_url(when: float, sender: str, destination: str, serial: int, argv: list[str]) -> str:
    return (
        f"method call time={when:.6f} sender={sender} -> destination={destination} serial={serial}"
        " path=/org/mozilla/nulavio/Remote; interface=org.mozilla.nulavio; member=OpenURL\n"
        + hex_block(command_line("/home/x", argv))
    )


def reply(when: float, sender: str, destination: str, reply_serial: int) -> str:
    return f"method return time={when:.6f} sender={sender} -> destination={destination} serial=9 reply_serial={reply_serial}"


MOVED = "http://localhost:8000/page/moved-running"
LINE = ["nulavio", "--nulavio-routed", "--nulavio-route-by", "explicit", "-new-tab", MOVED]
# Trabalho's first instance (:1.3) quits and its second (:1.7) takes the name; Pessoal (:1.1) sends the move while
# Trabalho's main thread is stopped, its client gives up (a client's timeout is its own: nothing on the bus), and an
# engine it started (:1.9) asks for the Remote object's properties, which wait too. When Trabalho runs again (+25.3 s) it
# answers the first OpenURL, late, then the properties and a line Pessoal sent after it gave up, and the engine sends
# the same line again.
MONITOR = "\n".join(
    [
        "signal time=1797429140.000000 sender=org.freedesktop.DBus -> destination=:1.0 serial=2 path=/org/freedesktop/DBus;"
        ' interface=org.freedesktop.DBus; member=NameAcquired\n   string ":1.0"',
        owner_changed(1797429141.0, TRABALHO_NAME, "", ":1.3", 3),
        owner_changed(1797429145.0, TRABALHO_NAME, ":1.3", "", 4),
        owner_changed(1797429146.0, TRABALHO_NAME, "", ":1.7", 5),
        open_url(T0 + 0.01, ":1.1", ":1.7", 41, LINE),
        open_url(T0 + 25.05, ":1.1", ":1.7", 42, ["nulavio", "--profiles-updated"]),
        owner_changed(T0 + 25.1, ":1.9", "", ":1.9", 6),
        f"method call time={T0 + 25.2:.6f} sender=:1.9 -> destination=:1.7 serial=1 path=/org/mozilla/nulavio/Remote;"
        ' interface=org.freedesktop.DBus.Properties; member=GetAll\n   string "org.mozilla.nulavio"',
        reply(T0 + 25.3, ":1.7", ":1.1", 41),
        reply(T0 + 25.301, ":1.7", ":1.9", 1),
        reply(T0 + 25.302, ":1.7", ":1.1", 42),
        open_url(T0 + 25.31, ":1.9", ":1.7", 2, LINE),
        reply(T0 + 25.32, ":1.7", ":1.9", 2),
        owner_changed(T0 + 25.4, ":1.9", ":1.9", "", 7),
        "method return time=1797429155.410000 sender=org.freedesktop.DBus -> destination=:1.3 serial=3 reply_serial=2\n"
        '   string "<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"\n<node>\n</node>\n"',
    ]
)


class ParseTest(unittest.TestCase):
    def test_headers_bodies_and_payloads(self):
        messages = routing_trace.parse_monitor(MONITOR)
        self.assertEqual([m["kind"] for m in messages][:5], ["signal", "signal", "signal", "signal", "method call"])
        call = messages[4]
        self.assertEqual((call["sender"], call["destination"], call["serial"], call["member"]), (":1.1", ":1.7", 41, "OpenURL"))
        self.assertEqual(call["time"], T0 + 0.01)
        self.assertEqual(routing_trace.decode_command_line(call["payload"]), {"cwd": "/home/x", "argv": LINE})
        self.assertIsNone(messages[1]["destination"])  # "(null destination)"
        self.assertEqual(messages[1]["strings"], [TRABALHO_NAME, "", ":1.3"])
        late = next(m for m in messages if m["kind"] == "method return" and m["reply_serial"] == 41)
        self.assertEqual((late["sender"], late["time"]), (":1.7", T0 + 25.3))
        # A string argument over several lines is body, not a header, and is not taken for a message.
        self.assertEqual(messages[-1]["reply_serial"], 2)
        self.assertEqual(len(messages), 15)

    def test_an_error_is_paired_with_its_call(self):
        text = "\n".join(
            [
                open_url(T0, ":1.1", ":1.7", 41, LINE),
                f"error time={T0 + 30:.6f} sender=org.freedesktop.DBus -> destination=:1.1"
                " error_name=org.freedesktop.DBus.Error.NoReply reply_serial=41\n"
                '   string "Did not receive a reply."',
            ]
        )
        messages = routing_trace.parse_monitor(text)
        self.assertEqual((messages[1]["kind"], messages[1]["error_name"]), ("error", "org.freedesktop.DBus.Error.NoReply"))
        [call] = routing_trace.open_urls(messages)
        self.assertEqual((call["reply"], call["took"]), ("org.freedesktop.DBus.Error.NoReply", 30.0))

    def test_a_printable_byte_array_and_a_line_that_is_not_one(self):
        printable = routing_trace.parse_monitor(
            "method call time=1.0 sender=:1.1 -> destination=:1.2 serial=1 path=/; interface=i; member=OpenURL\n"
            '   array of bytes "abc" + \\0'
        )
        self.assertEqual(printable[0]["payload"], b"abc\0")
        self.assertIsNone(routing_trace.decode_command_line(b"abc\0"))
        self.assertIsNone(routing_trace.decode_command_line(None))
        self.assertIsNone(routing_trace.decode_command_line((3).to_bytes(4, "little") + b"\x40\0\0\0"))

    def test_open_urls_pair_each_call_with_its_reply(self):
        calls = routing_trace.open_urls(routing_trace.parse_monitor(MONITOR), since=T0)
        self.assertEqual([(c["sender"], c["serial"], c["reply"]) for c in calls], [
            (":1.1", 41, "return"),
            (":1.1", 42, "return"),
            (":1.9", 2, "return"),
        ])  # fmt: skip
        self.assertAlmostEqual(calls[0]["took"], 25.29, places=3)
        self.assertEqual(calls[0]["line"], {"argv": LINE})  # the working directory (the runner's) is not kept
        self.assertEqual(routing_trace.open_urls(routing_trace.parse_monitor(MONITOR), since=T0 + 25.1)[0]["sender"], ":1.9")
        other = routing_trace.open_urls(routing_trace.parse_monitor(MONITOR), since=T0, others=True)
        self.assertEqual([(c["member"], c["reply"], c["line"]) for c in other], [("GetAll", "return", None)])


class OwnersTest(unittest.TestCase):
    def test_owner_changes_are_replayed_in_time_order(self):
        owners = routing_trace.Owners(routing_trace.parse_monitor(MONITOR), {"org.mozilla.nulavio.pessoal": ":1.1"})
        self.assertIsNone(owners.owner(TRABALHO_NAME, 1797429140.5))
        self.assertEqual(owners.owner(TRABALHO_NAME, 1797429142.0), ":1.3")
        self.assertIsNone(owners.owner(TRABALHO_NAME, 1797429145.5))
        self.assertEqual(owners.owner(TRABALHO_NAME, T0), ":1.7")
        self.assertEqual(owners.names(":1.7", T0), [TRABALHO_NAME])
        self.assertEqual(owners.names(":1.3", T0), [])
        self.assertEqual(owners.names(":1.1", T0), ["org.mozilla.nulavio.pessoal"])  # taken before the monitor: snapshot
        self.assertEqual(owners.connected[":1.9"], [T0 + 25.1, T0 + 25.4])

    def test_a_name_first_seen_released_was_its_old_owners_before(self):
        text = owner_changed(10.0, "org.mozilla.nulavio.a", ":1.4", "", 1)
        owners = routing_trace.Owners(routing_trace.parse_monitor(text), {"org.mozilla.nulavio.a": ":1.99"})
        self.assertEqual(owners.owner("org.mozilla.nulavio.a", 5.0), ":1.4")
        self.assertIsNone(owners.owner("org.mozilla.nulavio.a", 11.0))

    def test_a_bus_name_is_labelled_with_its_profile(self):
        self.assertEqual(routing_trace.label_of_name(TRABALHO_NAME, {"Trabalho": TRABALHO, "Bancos": "/b"}), "Trabalho")
        self.assertIsNone(routing_trace.label_of_name("org.mozilla.nulavio.other", {"Trabalho": TRABALHO}))
        self.assertRegex(routing_trace.bus_suffix("/a/b-c"), r"^[A-Za-z0-9_]+$")
        cut = f"org.mozilla.nulavio.{routing_trace.bus_suffix('/x' * 200)}"[:255]
        self.assertEqual(routing_trace.label_of_name(cut, {"Long": "/x" * 200}), "Long")


class SummaryTest(unittest.TestCase):
    def test_the_summary_counts_the_lines_that_carry_the_page(self):
        sender = [
            {"what": "sendCommandLine", "at": (T0 + 0.005) * 1000, "args": [TRABALHO, LINE[1:], True], "took": 25010.0,
             "threw": "NS_ERROR_NOT_AVAILABLE"},
            {"what": "execProcess", "at": (T0 + 25.02) * 1000, "args": [["--profile", TRABALHO]], "took": 3.0},
        ]  # fmt: skip
        handled = {"state": 2, "args": LINE[1:]}
        receiver = {
            "lines": [{"at": (T0 + 25.3) * 1000, **handled}, {"at": (T0 + 25.315) * 1000, **handled}],
            "tabs": [
                {"at": (T0 + 25.305) * 1000, "window": 1, "url": MOVED},
                {"at": (T0 + 25.32) * 1000, "window": 1, "url": MOVED},
            ],
            "windows": [],
            "gaps": [{"at": (T0 + 25.3) * 1000, "gap": 25200.0}],
        }
        text = routing_trace.summarize(
            "/page/moved-running",
            T0,
            bus_note="D-Bus trace in dbus-monitor.txt",
            messages=routing_trace.parse_monitor(MONITOR),
            snapshot=({}, {":1.1": 4242}, None),
            profiles={"Trabalho": TRABALHO},
            pid_labels={4242: "Pessoal"},
            sender=sender,
            receiver=receiver,
            hits=[T0 + 25.31, T0 + 25.33],
            installs={"Pessoal": 0.012, "Trabalho": 0.02},
        )
        self.assertIn("D-Bus: 2 OpenURL with /page/moved-running, 3 OpenURL in all", text)
        self.assertIn(":1.1 [pid 4242 Pessoal] -> :1.7 [Trabalho", text)
        self.assertIn(":1.9 [connected +25.100 s, gone +25.400 s] -> :1.7 [Trabalho]", text)
        self.assertIn("D-Bus: 1 other calls to /org/mozilla/ objects", text)
        # The late return of the first OpenURL is the one Pessoal gave up on; the line after it is not.
        self.assertIn("return after 25.290 s (Pessoal's sendCommandLine had given up at +25.015 s)", text)
        self.assertIn(":1.1 [pid 4242 Pessoal] -> :1.7 [Trabalho]: ['--profiles-updated']; return after 0.252 s\n", text)
        self.assertIn(f"'-new-tab', {MOVED!r}]; return after 0.010 s\n", text)  # the engine's, after the stop: not marked
        self.assertIn("sendCommandLine(", text)
        self.assertIn("took 25.010 s, threw NS_ERROR_NOT_AVAILABLE", text)
        self.assertIn("Trabalho: 2 command lines with /page/moved-running, 2 in all", text)
        self.assertIn("Trabalho: 2 TabOpen: +25.305 s w1", text)
        self.assertIn("main-thread gaps over 1 s: 25.200 s ending +25.300 s", text)
        self.assertIn("requests: +25.310 s, +25.330 s", text)
        self.assertIn("trace put in before the move: Pessoal 0.012 s, Trabalho 0.020 s", text)

    def test_a_reply_whose_time_did_not_parse_is_still_summarized(self):
        text = "\n".join(
            [
                open_url(T0 + 0.01, ":1.1", ":1.7", 41, LINE),
                "method return time=bogus sender=:1.7 -> destination=:1.1 serial=9 reply_serial=41",
                open_url(T0 + 0.02, ":1.1", ":1.7", 43, LINE),
            ]
        )
        sender = [{"what": "sendCommandLine", "at": (T0 + 0.015) * 1000, "args": [], "took": 1000.0, "threw": "E"}]
        summary = routing_trace.summarize(
            "/page/moved-running",
            T0,
            bus_note="b",
            messages=routing_trace.parse_monitor(text),
            snapshot=({}, {":1.1": 4242}, None),
            pid_labels={4242: "Pessoal"},
            sender=sender,
        )
        self.assertIn("D-Bus: 2 OpenURL with /page/moved-running, 2 OpenURL in all", summary)
        self.assertIn("; return after ? s\n", summary)  # when it came is not known: not taken for a late one
        self.assertIn("; no reply (Pessoal's sendCommandLine had given up at +1.015 s)", summary)
        self.assertNotIn("not summarized", summary)

    def test_another_instances_call_during_pessoals_send_is_not_marked(self):
        # Bancos (:1.4) calls the stalled Trabalho while Pessoal's send is waiting: its late return is not one Pessoal
        # gave up on, though it falls inside that send.
        text = "\n".join(
            [
                open_url(T0 + 0.01, ":1.1", ":1.7", 41, LINE),
                open_url(T0 + 0.5, ":1.4", ":1.7", 7, ["/", "--profiles-updated"]),
                f"method return time={T0 + 25.3:.6f} sender=:1.7 -> destination=:1.1 serial=9 reply_serial=41",
                f"method return time={T0 + 25.31:.6f} sender=:1.7 -> destination=:1.4 serial=10 reply_serial=7",
            ]
        )
        sender = [{"what": "sendCommandLine", "at": (T0 + 0.005) * 1000, "args": [], "took": 25010.0, "threw": "E"}]
        summary = routing_trace.summarize(
            "/page/moved-running",
            T0,
            bus_note="b",
            messages=routing_trace.parse_monitor(text),
            snapshot=({}, {":1.1": 4242, ":1.4": 4343}, None),
            pid_labels={4242: "Pessoal", 4343: "Bancos"},
            sender=sender,
        )
        self.assertIn("return after 25.290 s (Pessoal's sendCommandLine had given up at +25.015 s)", summary)
        self.assertIn("['--profiles-updated']; return after 24.810 s\n", summary)
        self.assertEqual(summary.count("given up"), 1)

    def test_a_send_that_threw_on_an_error_reply_is_not_marked(self):
        # The cold half's kind: Trabalho is not there, the bus answers with an error at once, and the send's record ends
        # (in whole milliseconds) a moment before the monitor's time of that reply.
        text = "\n".join(
            [
                open_url(T0 + 0.01, ":1.1", "org.mozilla.nulavio.x", 41, LINE),
                f"error time={T0 + 0.0125:.6f} sender=org.freedesktop.DBus -> destination=:1.1"
                " error_name=org.freedesktop.DBus.Error.ServiceUnknown reply_serial=41",
            ]
        )
        sender = [{"what": "sendCommandLine", "at": (T0 + 0.008) * 1000, "args": [], "took": 4.0, "threw": "E"}]
        summary = routing_trace.summarize(
            "/p",
            T0,
            bus_note="b",
            messages=routing_trace.parse_monitor(text),
            snapshot=({}, {":1.1": 4242}, None),
            pid_labels={4242: "Pessoal"},
            sender=sender,
        )
        self.assertIn("ServiceUnknown after 0.003 s\n", summary)
        self.assertNotIn("given up", summary)

    def test_a_monitor_not_reaped_after_kill_is_kept_for_a_retry(self):
        class Stuck:
            def __init__(self):
                self.waits = 0

            def terminate(self):
                pass

            def kill(self):
                pass

            def poll(self):
                return None

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits <= 2:
                    raise subprocess.TimeoutExpired("dbus-monitor", timeout)
                return -9

        monitor = routing_trace.BusMonitor("unix:path=/x", Path("/nonexistent"))
        stuck = monitor.process = Stuck()
        monitor.stop()  # does not raise
        self.assertIs(monitor.process, stuck)
        self.assertIn("not reaped", monitor.note)
        monitor.stop()  # the retry reaps it
        self.assertIsNone(monitor.process)

    def test_what_was_not_traced_is_said(self):
        text = routing_trace.summarize(
            "/p",
            T0,
            bus_note="no D-Bus trace: dbus-monitor is not installed here",
            messages=None,
            sender="not read (ConnectionError())",
            receiver="not traced: the move started it",
            hits=None,
        )
        self.assertIn("D-Bus: no D-Bus trace: dbus-monitor is not installed here", text)
        self.assertIn("Pessoal: not read (ConnectionError())", text)
        self.assertIn("Trabalho: not traced: the move started it", text)
        self.assertIn("requests: not read", text)


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nu-trace-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_no_dbus_monitor_is_a_note_and_no_error(self):
        monitor = routing_trace.BusMonitor("unix:path=/x", self.tmp / "out.txt", which=lambda _name: None)
        self.assertIsNone(monitor.start())
        self.assertFalse(monitor.started)
        self.assertIn("dbus-monitor is not installed", monitor.status())
        self.assertIsNone(monitor.messages())
        monitor.stop()

    def test_no_bus_is_a_note_and_no_error(self):
        monitor = routing_trace.BusMonitor(None, self.tmp / "out.txt", which=lambda _name: "/usr/bin/dbus-monitor")
        self.assertIsNone(monitor.start())
        self.assertIn("no private bus", monitor.status())
        self.assertEqual(routing_trace.bus_snapshot(None)[2], "no bus snapshot: no private bus")
        self.assertIn("dbus-send is not installed", routing_trace.bus_snapshot("unix:path=/x", which=lambda _n: None)[2])

    def test_a_monitor_that_cannot_start_is_a_note_and_no_error(self):
        monitor = routing_trace.BusMonitor("unix:path=/x", self.tmp / "out.txt", which=lambda _name: str(self.tmp / "absent"))
        self.assertIsNone(monitor.start())
        self.assertIn("dbus-monitor did not start", monitor.status())
        self.assertIsNone(monitor.messages())

    def test_a_running_monitor_is_read_while_it_runs_and_stopped(self):
        fake = self.tmp / "dbus-monitor"
        fake.write_text(
            "#!/bin/sh\n"
            'echo "signal time=1.000000 sender=org.freedesktop.DBus -> destination=:1.0 serial=2'
            ' path=/org/freedesktop/DBus; interface=org.freedesktop.DBus; member=NameAcquired"\n'
            "exec sleep 30\n"
        )
        fake.chmod(stat.S_IRWXU)
        monitor = routing_trace.BusMonitor("unix:path=/x", self.tmp / "out.txt", which=lambda _name: str(fake))
        process = monitor.start()
        self.assertIsNotNone(process)
        self.addCleanup(monitor.stop)
        self.assertTrue(monitor.active)
        self.assertEqual(monitor.status(), "D-Bus trace in out.txt")
        self.assertEqual([m["member"] for m in monitor.messages()], ["NameAcquired"])
        self.assertEqual(process.args[1:4], ["--address", "unix:path=/x", "--monitor"])
        monitor.stop()
        self.assertIsNotNone(process.poll())
        self.assertFalse(monitor.active)
        self.assertEqual(len(monitor.messages()), 1)  # its file is still the trace

    def test_a_monitor_that_exits_says_so(self):
        fake = self.tmp / "dbus-monitor"
        fake.write_text("#!/bin/sh\necho 'Failed to open connection'\nexit 1\n")
        fake.chmod(stat.S_IRWXU)
        monitor = routing_trace.BusMonitor("unix:path=/x", self.tmp / "out.txt", which=lambda _name: str(fake))
        monitor.start()
        self.assertIn("exited with 1", monitor.status())
        self.assertEqual(monitor.messages(), [])
        monitor.stop()


if __name__ == "__main__":
    unittest.main()
