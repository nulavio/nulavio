"""Phone link and sessions (S11): nv1 over a real TCP connection, the phone listening, the desktop connecting out.

The reference phone (tests/lib/phone_reference.py) runs behind a socket
(tests/lib/phone_link_ref.py). Pairing and unlock run against real encrypted
profiles (gocryptfs) in a temporary NULAVIO_HOME, with artificial secrets.
With NULAVIO_LAN_TESTS=1 the last test announces the phone through the
machine's real Avahi and drives everything through `nulavio vault api`.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fake_avahi import FAKE_BUSCTL
from fuse_cleanup import unmount_under
from nulavio_launcher.vault import link, phone, phone_session, profiles, sodium, storage
from nulavio_launcher.vault.core import b64e
from phone_link_ref import LinkedPhone
from phone_reference import ReferencePhone

ROOT = Path(__file__).resolve().parents[2]
FAST = {"ops": 1, "mem": 8 * 1024 * 1024}
PASSWORD = "artificial password 7"


class LinkTest(unittest.TestCase):
    def test_instance_names_are_per_operation_and_reveal_nothing_else(self):
        name = link.instance_name("u", "request-1")
        self.assertRegex(name, r"^nv1-u-[a-z2-7]{16}$")
        self.assertEqual(name, link.instance_name("u", "request-1"))
        self.assertNotEqual(name, link.instance_name("u", "request-2"))
        with self.assertRaises(ValueError):
            link.instance_name("x", "a")

    def channel_pair(self) -> tuple[link.Channel, socket.socket]:
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        return link.Channel(left), right

    def test_messages_are_canonical_json_lines(self):
        channel, peer = self.channel_pair()
        channel.send({"t": "hello", "b": 1, "a": "é"})
        self.assertEqual(peer.recv(100), b'{"a":"\\u00e9","b":1,"t":"hello"}\n')
        peer.sendall(b'{"t":"ok"}\n{"t":"second"}\n')
        deadline = time.monotonic() + 2
        self.assertEqual(channel.recv(deadline), {"t": "ok"})
        self.assertEqual(channel.recv(deadline), {"t": "second"})

    def test_bad_input_is_refused(self):
        for data, code in ((b"not json\n", "bad-message"), (b'{"no": "type"}\n', "bad-message"), (b"[1]\n", "bad-message"),
                           (b'\xef\xbb\xbf{"t":"ok"}\n', "bad-message"),  # a byte order mark, which Link.java refuses
                           ('{"t":"ok"}'.encode("utf-16") + b"\n", "bad-message"),
                           (b"x" * (link.MAX_LINE + 10), "too-large")):  # fmt: skip
            with self.subTest(code=code, data=data[:12]):
                channel, peer = self.channel_pair()
                peer.sendall(data)
                with self.assertRaises(link.LinkError) as caught:
                    channel.recv(time.monotonic() + 2)
                self.assertEqual(caught.exception.code, code)
        channel, _peer = self.channel_pair()
        with self.assertRaises(link.LinkError) as caught:
            channel.recv(time.monotonic() + 0.3)
        self.assertEqual(caught.exception.code, "timeout")

    def received(self, data: bytes, count: int = 1) -> list:
        """What recv makes of `data`, sent at once: each message or the LinkError's code, `count` times."""
        channel, peer = self.channel_pair()
        peer.sendall(data)
        results = []
        for _ in range(count):
            try:
                results.append(channel.recv(time.monotonic() + 2))
            except link.LinkError as exc:
                results.append(exc.code)
        return results

    def test_every_line_is_held_to_the_cap(self):
        # #687: the cap was checked only while no newline had arrived, so the chunk that ends a line could carry it
        # up to 4 KiB past MAX_LINE (a 19 400-byte line was accepted).
        def line(size: int) -> bytes:
            prefix = b'{"p":"'
            suffix = b'","t":"x"}'
            return prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix + b"\n"

        self.assertEqual(len(line(link.MAX_LINE)), link.MAX_LINE + 1)
        self.assertEqual(self.received(line(link.MAX_LINE))[0]["t"], "x")
        self.assertEqual(self.received(line(link.MAX_LINE + 1)), ["too-large"])
        self.assertEqual(self.received(line(19_400)), ["too-large"])
        # A good message, then an oversized one behind it in the same stream.
        self.assertEqual(self.received(b'{"t":"ok"}\n' + line(19_400), 2), [{"t": "ok"}, "too-large"])

    def test_a_line_the_parser_chokes_on_is_a_bad_message(self):
        # #687: an error of the JSON decoder other than ValueError left recv and ended the unlock helper (U-T29).
        # Python 3.12 gives up at a depth of about 10 000 (a 20 000-byte line, which only the cap refuses now);
        # 3.14 parses it. A deep line under the cap is refused as a bad message on both.
        self.assertEqual(self.received(b"[" * 9_998 + b"]" * 9_998 + b"\n"), ["too-large"])
        self.assertEqual(self.received(b"[" * 8_000 + b"]" * 8_000 + b"\n"), ["bad-message"])
        with mock.patch.object(link.json, "loads", side_effect=RecursionError):
            self.assertEqual(self.received(b'{"t":"ok"}\n'), ["bad-message"])

    def test_connect_waits_for_the_announcement_and_gives_up_at_the_deadline(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        calls = []

        def resolver(name):
            calls.append(name)
            return ("127.0.0.1", server.getsockname()[1]) if len(calls) >= 3 else None

        channel = link.connect("nv1-u-x", time.monotonic() + 10, resolver, interval=0.05)
        channel.close()
        self.assertEqual(len(calls), 3)
        with self.assertRaises(link.LinkError) as caught:
            link.connect("nv1-u-x", time.monotonic() + 0.3, lambda _n: None, interval=0.05)
        self.assertEqual(caught.exception.code, "unreachable")
        with self.assertRaises(link.LinkError) as caught:
            link.connect("nv1-u-x", time.monotonic() + 5, lambda _n: None, cancelled=lambda: True)
        self.assertEqual(caught.exception.code, "cancelled")

    def test_avahi_resolution_call_and_answer(self):
        tmp = Path(tempfile.mkdtemp(prefix="nv-busctl-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        log = tmp / "argv.json"
        fake = tmp / "busctl"
        fake.write_text(
            "#!/bin/sh\n"
            f'python3 -I -c \'import json,sys; json.dump(sys.argv[2:], open(sys.argv[1], "w"))\' {shlex.quote(str(log))} "$@"\n'
            'echo \'{"type":"iissssisqaayu","data":[2,0,"n","_nulavio-nv1._tcp","local","phone.local",0,'
            '"192.168.1.23",40123,[],13]}\'\n'
        )
        fake.chmod(0o700)
        # A json module on PYTHONPATH must not reach the stand-in's Python helper (I4: helpers run with -I).
        shadow = tmp / "shadow"
        shadow.mkdir()
        (shadow / "json.py").write_text("")
        env = {"NULAVIO_BUSCTL": str(fake), "PYTHONPATH": str(shadow)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(link.avahi_resolve("nv1-u-abc"), ("192.168.1.23", 40123))
        argv = json.loads(log.read_text())
        # "--" before the call: the interface index -1 must not be read as an option.
        self.assertLess(argv.index("--"), argv.index("call"))
        self.assertEqual(argv[argv.index("iisssiu") + 1 :], ["-1", "0", "nv1-u-abc", link.SERVICE_TYPE, "local", "0", "0"])
        fake.write_text('#!/bin/sh\necho \'{"data": [0,0,0,0,0,0,0,"not-an-ip",1]}\'\n')
        with mock.patch.dict(os.environ, {"NULAVIO_BUSCTL": str(fake)}):
            self.assertIsNone(link.avahi_resolve("nv1-u-abc"))


class CancelBetweenReads(threading.Event):
    """A session's `cancelled` whose first look from _answer() lets the control thread's cancel (or "replaced") run
    right after it: _answer() then finds `decided` set with no decision (#832, third case)."""

    def __init__(self, session: phone_session.Session, action: str, when=lambda: True):
        super().__init__()
        self.session, self.action, self.when, self.fired = session, action, when, False

    def is_set(self) -> bool:
        answer = super().is_set()
        if not answer and not self.fired and self.when():
            self.fired = True
            self.session.handle({"action": self.action})
        return answer


def read_line(conn: socket.socket, timeout: float = 5.0) -> bytes:
    """What the desktop sent on a connection before it closed it: one line, or b"" when it sent nothing."""
    conn.settimeout(timeout)
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


class AnswerTest(unittest.TestCase):
    """_answer(), the unlock and pairing helpers' wait for the phone's next message."""

    def test_a_cancel_between_its_two_reads_is_a_cancel_not_digits_that_differ(self):
        # #832, third case: handle() sets `cancelled`, then `decided`. A cancel that lands after _answer() looked at
        # `cancelled` and before it looked at `decided` ended the unlock as failed/sas-mismatch, not cancelled.
        for action in ("cancel", "replaced"):
            with self.subTest(action=action):
                session = phone_session.Session("unlock")
                session.superseded = lambda: True  # "replaced" is believed: the record names another session
                session.cancelled = CancelBetweenReads(session, action)
                with self.assertRaises(link.LinkError) as caught:
                    phone_session._answer(mock.Mock(spec=link.Channel), session, time.monotonic() + 5)
                self.assertEqual(caught.exception.code, "cancelled")
                self.assertTrue(session.cancelled.fired)

    def test_digits_said_to_differ_on_the_desktop_still_end_the_pairing(self):
        session = phone_session.Session("pair")
        session.state = "compare"
        session.handle({"action": "confirm", "match": False})
        with self.assertRaises(phone.ProtocolError) as caught:
            phone_session._answer(mock.Mock(spec=link.Channel), session, time.monotonic() + 5)
        self.assertEqual(caught.exception.code, "sas-mismatch")


def request_lock(box: storage.Container) -> Path:
    """The lock file beside the profile's record of its pending phone request (phone_session._request_lock)."""
    record = phone_session.request_record(box)
    return record.with_name(record.name + ".lock")


class MountCleanupTest(unittest.TestCase):
    """#844: a test detaches only the mounts inside its own temporary folder (tests/lib/fuse_cleanup.py)."""

    def test_a_mount_beside_the_tests_folder_is_left_alone(self):
        root = Path("/tmp/nv-phone-api-xyz")
        mounted = [str(root / "cofre"), str(root), "/tmp/nv-phone-api-xyz-other/cofre", "/tmp/nv-phone-api-xyzcofre", "/tmp/nv"]
        with mock.patch("fuse_cleanup.subprocess.run") as run:
            unmount_under(root, mounted, "fusermount")
        detached = [call.args[0] for call in run.call_args_list]
        self.assertEqual(detached, [["fusermount", "-u", "-z", str(root)], ["fusermount", "-u", "-z", str(root / "cofre")]])


class RequestRecordTest(unittest.TestCase):
    """#841: the record of a profile's pending phone request, as a file put there by hand leaves it. No volume is
    needed: the record is looked for beside an empty P.vault."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-phone-record-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {"NULAVIO_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = self.tmp / "profiles" / "cofre"
        folder.mkdir(parents=True)
        folder.with_name("cofre.vault").mkdir(mode=0o700)
        self.box = storage.Container(folder)
        self.record = phone_session.request_record(self.box)
        self.session = phone_session.Session("unlock")
        self.session.superseded = lambda: phone_session.is_replaced(self.box, self.session.id)  # as unlock() sets it

    def test_a_record_larger_than_any_nulavio_writes_names_no_session(self):
        # Read whole before, so a large one took that much memory; its text, stripped, named this session. Past
        # RECORD_LIMIT it is not read whole and names no session: this request is no longer the pending one, and a
        # later start replaces it with no notice to send.
        later = phone_session.Session("unlock")
        for name, text in ((self.session.id, self.session.id), ("a later session", later.id)):
            with self.subTest(names=name):
                phone_session.paths.write_private_file(self.record, text + " " * phone_session.RECORD_LIMIT)
                self.assertFalse(phone_session.is_current_request(self.box, text))
                self.assertFalse(phone_session.is_replaced(self.box, self.session.id))
                self.assertEqual(self.session.handle({"action": "replaced"}), {"error": "bad-state"})
        self.assertFalse(self.session.cancelled.is_set())
        self.assertEqual(phone_session.claim_request(self.box, self.session.id), "")
        self.assertTrue(phone_session.is_current_request(self.box, self.session.id))
        # Up to the limit it is read as before.
        phone_session.paths.write_private_file(self.record, later.id.ljust(phone_session.RECORD_LIMIT))
        self.assertTrue(phone_session.is_current_request(self.box, later.id))

    def test_a_replaced_notice_is_not_believed_when_the_record_holds_no_session_id(self):
        # A record edited by hand names no request, so no request replaced this one: a notice sent by a start on a copy
        # of the folder (which still names this session) is not believed. This helper still opens nothing while the
        # record does not name it.
        for text in ("edited by hand", "a-later-session", "A" * 21, "A" * 23, self.session.id[:-1] + "=", "A" * 21 + "+"):
            with self.subTest(record=text):
                phone_session.paths.write_private_file(self.record, text)
                self.assertFalse(phone_session.is_replaced(self.box, self.session.id))
                self.assertEqual(self.session.handle({"action": "replaced"}), {"error": "bad-state"})
                self.assertFalse(phone_session.is_current_request(self.box, self.session.id))
        self.assertFalse(self.session.cancelled.is_set())
        # A record that names a later request is still believed.
        later = phone_session.Session("unlock")
        self.assertTrue(phone_session.is_session_id(later.id))
        phone_session.claim_request(self.box, later.id)
        self.assertEqual(self.session.handle({"action": "replaced"}), {"cancelled": True})
        self.assertTrue(self.session.cancelled.is_set())


class ControlSocketTest(unittest.TestCase):
    """#1507: the session's control socket reads a request, and control() a reply, only as UTF-8, as unseal_json and
    link.Channel.recv do since #1498. Given bytes, json.loads guesses the encoding: a byte order mark, UTF-16 or
    UTF-32 was read as if it were plain UTF-8. No volume is needed."""

    STATUS = '{"action": "status"}'  # a request that succeeds when sent as plain UTF-8

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-ctl-"))  # short: the socket's path has a length limit
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {"NULAVIO_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def foreign(self, text: str) -> dict[str, bytes]:
        """`text` as a peer that does not write plain UTF-8 would send it."""
        return {
            "utf-8 with a byte order mark": b"\xef\xbb\xbf" + text.encode(),
            "utf-16": text.encode("utf-16"),
            "utf-16-le": text.encode("utf-16-le"),
            "utf-32": text.encode("utf-32"),
        }

    def ask(self, path: Path, data: bytes) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(path))
            conn.sendall(data)
            return json.loads(read_line(conn))

    def test_a_request_is_read_only_as_utf_8(self):
        session = phone_session.Session("pair")
        path = phone_session.socket_path(session.id)
        server = phone_session._serve(session, path)
        self.addCleanup(path.unlink, missing_ok=True)
        self.addCleanup(server.close)
        self.assertEqual(self.ask(path, self.STATUS.encode()), session.status())
        for name, data in self.foreign(self.STATUS).items():
            with self.subTest(encoding=name):
                self.assertEqual(self.ask(path, data), {"error": "bad-request"})

    def test_a_reply_is_read_only_as_utf_8(self):
        session_id = phone_session.Session("pair").id
        path = phone_session.socket_path(session_id)
        reply = json.dumps({"session": session_id, "state": "compare"}) + "\n"
        for name, data in {"utf-8": reply.encode(), **self.foreign(reply)}.items():
            with self.subTest(encoding=name):
                server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                server.bind(str(path))
                server.listen(1)

                def answer(server=server, data=data):
                    conn, _ = server.accept()
                    with conn:
                        conn.recv(phone_session.CONTROL_LIMIT)
                        conn.sendall(data)  # then closes: a reply not in UTF-8 may not end with b"\n"

                thread = threading.Thread(target=answer, daemon=True)
                thread.start()
                try:
                    got = phone_session.control(session_id, {"action": "status"})
                finally:
                    thread.join(5)
                    server.close()
                    path.unlink()
                expected = json.loads(reply) if name == "utf-8" else {"error": "failed"}
                self.assertEqual(got, expected)


@unittest.skipUnless(sodium.available() and storage.tools_available(), "needs gocryptfs, FUSE and libsodium")
class PhoneSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-phone-"))
        patcher = mock.patch.dict(os.environ, {"NULAVIO_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)
        self.prof, self.code = profiles.create("cofre", password=PASSWORD, kdf=FAST, recovery_kdf=FAST)
        self.phone = LinkedPhone(ReferencePhone("Pixel de teste"))
        self.addCleanup(self.phone.close)

    def _cleanup(self):
        unmount_under(self.tmp, storage.mounted_paths())
        for dirpath, _dirs, _files in os.walk(self.tmp):
            os.chmod(dirpath, 0o700)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(
        self, kind: str, request: dict, resolver=None, session=None
    ) -> tuple[phone_session.Session, dict, threading.Thread]:
        session = session or phone_session.Session(kind)
        first: dict = {}
        ready = threading.Event()

        def emit(message):
            if not ready.is_set():
                first.update(message)
                ready.set()

        operation = phone_session.pair if kind == "pair" else phone_session.unlock
        args = (session, {"path": str(self.prof.path), **request}, emit, resolver or self.phone.resolver)
        thread = threading.Thread(target=operation, args=args, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(20), "no first answer")
        return session, first, thread

    def wait_state(self, session, *states, timeout=20):
        deadline = time.monotonic() + timeout
        while session.state not in states and time.monotonic() < deadline:
            time.sleep(0.05)
        return session.state

    def pair(self) -> None:
        session, first, thread = self.start("pair", {"current": PASSWORD})
        phone = self.phone.pair(first["qr"])
        self.assertEqual(self.wait_state(session, "waiting-for-you", "failed"), "waiting-for-you")
        self.assertEqual(session.status()["sas"], self.phone.sas)
        self.assertRegex(self.phone.sas, r"^\d{6}$")
        session.handle({"action": "confirm", "match": True})
        thread.join(20)
        # The phone records the desktop's last message on its own thread, which can still be reading it
        # when the desktop's thread has ended (failed in CI, runs 42867466404 and 42871213425).
        phone.join(20)
        self.assertEqual(session.status(), {"session": session.id, "kind": "pair", "state": "paired", "phone": "Pixel de teste"})
        self.assertEqual(self.phone.outcome, "paired")  # the sealed last line opened on the phone (#649)
        self.assertEqual((self.phone.result["t"], self.phone.result["v"]), ("paired", 1))

    def phone_methods(self) -> list[str]:
        return [m["method"] for m in profiles.status(self.prof)["methods"] if m["method"] == "phone"]

    def test_01_pairing_then_unlock_mounts_the_profile(self):
        self.pair()
        self.assertEqual(self.phone_methods(), ["phone"])
        self.assertEqual(len(self.phone.phone.desktops), 1)  # the phone remembers this desktop

        session, first, thread = self.start("unlock", {"autolock": False})
        signed = json.loads(first["qr"])
        self.assertEqual(signed["r"]["profile_name"], "cofre")
        phone = self.phone.unlock(first["qr"])
        thread.join(20)
        phone.join(20)
        self.assertEqual(session.state, "unlocked")
        self.assertEqual(self.phone.outcome, "unlocked")  # the sealed last line opened on the phone (#649)
        self.assertEqual((self.phone.result["t"], self.phone.result["v"]), ("ok", 1))
        self.assertTrue(profiles.container(self.prof).mounted())
        profiles.lock(self.prof)

    def test_01c_a_bare_last_line_leaves_the_phone_unpaired_and_without_a_success(self):
        """#649: a desktop (or whoever writes on the connection) that ends with the bare line of before."""
        with mock.patch.object(phone_session.Pairing, "paired_message", lambda _self: {"t": "paired"}):
            session, first, thread = self.start("pair", {"current": PASSWORD})
            phone = self.phone.pair(first["qr"])
            self.assertEqual(self.wait_state(session, "waiting-for-you", "failed"), "waiting-for-you")
            session.handle({"action": "confirm", "match": True})
            thread.join(20)
            phone.join(20)
        self.assertEqual(session.state, "paired")  # the computer saved the phone; the phone did not take it
        self.assertEqual((self.phone.result, self.phone.outcome, self.phone.error),
                         ({"t": "paired"}, None, "unsupported-version"))  # fmt: skip
        self.assertEqual(self.phone.phone.desktops, {})

        self.pair()  # a pairing the phone took, then an unlock that ends with a bare "ok"
        with mock.patch.object(phone_session.PhoneUnlock, "unlocked_message", lambda _self, _req: {"t": "ok"}):
            session, first, thread = self.start("unlock", {"autolock": False})
            phone = self.phone.unlock(first["qr"])
            thread.join(20)
            phone.join(20)
        self.assertEqual(session.state, "unlocked")
        self.assertEqual((self.phone.result, self.phone.outcome, self.phone.error), ({"t": "ok"}, None, "unsupported-version"))
        profiles.lock(self.prof)

    def test_01a_an_unlock_whose_lock_watcher_cannot_start_is_locked_again(self):
        # #325: the watcher that locks the profile when its browser closes could not be started (EMFILE, an
        # interpreter gone during an upgrade). The profile does not stay open while the session says it failed.
        self.pair()
        errors = []
        spawn = mock.patch("nulavio_launcher.vault.cli.spawn_autolock", side_effect=OSError(24, "Too many open files"))
        hook = mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type))
        with spawn, hook:
            session, first, thread = self.start("unlock", {})
            phone = self.phone.unlock(first["qr"])
            thread.join(20)
            phone.join(20)
        self.assertEqual(errors, [OSError])  # out of unlock(), to main(), which reports a session that failed
        self.assertNotEqual(session.state, "unlocked")
        self.assertFalse(profiles.container(self.prof).mounted())
        # #1497: the phone is told the unlock failed, not "unlocked" for a profile that was locked again.
        self.assertEqual((self.phone.result, self.phone.outcome), ({"t": "error", "code": "failed"}, None))

    def test_01aa_an_unlock_that_found_the_profile_open_leaves_it_open_when_its_watcher_cannot_start(self):
        # #793, #802: another unlock opened the profile, and its watcher runs. This one's watcher cannot start: the
        # session fails, and the profile is not locked under the unlock that opened it.
        self.pair()
        profiles.unlock(self.prof, password=PASSWORD).lock()  # the other unlock
        errors = []
        spawn = mock.patch("nulavio_launcher.vault.cli.spawn_autolock", side_effect=OSError(24, "Too many open files"))
        hook = mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type))
        with spawn, hook:
            session, first, thread = self.start("unlock", {})
            phone = self.phone.unlock(first["qr"])
            thread.join(20)
            phone.join(20)
        self.assertEqual(errors, [OSError])
        self.assertNotEqual(session.state, "unlocked")
        self.assertTrue(profiles.container(self.prof).mounted())
        self.assertEqual((self.phone.result, self.phone.outcome), ({"t": "error", "code": "failed"}, None))  # #1497
        profiles.lock(self.prof)

    def test_01ab_an_unlock_that_waited_while_another_opened_the_profile_leaves_it_open_when_its_watcher_fails(self):
        # #793 (since #783): the phone approved while the profile was locked, and the helper's mount waited at the
        # state lock while another unlock opened it. It found the profile open: its watcher's failure locks nothing.
        self.pair()
        box = profiles.container(self.prof)
        here = threading.current_thread()
        armed, waiting, go = threading.Event(), threading.Event(), threading.Event()
        real_lock = storage.Container._state_lock

        def lock(container, *args, **kwargs):
            if armed.is_set() and threading.current_thread() is not here:  # the helper's mount
                waiting.set()
                go.wait(20)
            return real_lock(container, *args, **kwargs)

        errors = []
        spawn = mock.patch("nulavio_launcher.vault.cli.spawn_autolock", side_effect=OSError(24, "Too many open files"))
        hook = mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_type))
        with mock.patch.object(storage.Container, "_state_lock", lock), spawn, hook:
            session, first, thread = self.start("unlock", {})
            armed.set()
            phone = self.phone.unlock(first["qr"])
            self.assertTrue(waiting.wait(20))
            self.assertFalse(box.mounted())
            profiles.unlock(self.prof, password=PASSWORD).lock()  # the other unlock, in this thread
            go.set()
            thread.join(30)
            phone.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [OSError])
        self.assertNotEqual(session.state, "unlocked")
        self.assertTrue(box.mounted())
        self.assertEqual((self.phone.result, self.phone.outcome), ({"t": "error", "code": "failed"}, None))  # #1497
        profiles.lock(self.prof)

    def test_01ac_the_phone_is_told_unlocked_only_once_the_lock_watcher_runs(self):
        # #1497: the sealed "ok" went out right after the mount, before the watcher was started; a watcher that then
        # could not start locked the profile again under a phone that already said "unlocked".
        self.pair()
        steps = []
        real_message = phone_session.PhoneUnlock.unlocked_message

        def message(unlock, req_id):
            steps.append("ok")
            return real_message(unlock, req_id)

        spawn = mock.patch("nulavio_launcher.vault.cli.spawn_autolock", side_effect=lambda _prof: steps.append("watcher"))
        with spawn, mock.patch.object(phone_session.PhoneUnlock, "unlocked_message", message):
            session, first, thread = self.start("unlock", {})
            phone = self.phone.unlock(first["qr"])
            thread.join(20)
            phone.join(20)
        self.assertEqual(steps, ["watcher", "ok"])
        self.assertEqual(session.state, "unlocked")
        self.assertEqual(self.phone.outcome, "unlocked")
        self.assertTrue(profiles.container(self.prof).mounted())
        profiles.lock(self.prof)

    def test_01b_a_pairing_saved_but_not_recorded_says_so(self):
        # #177: the phone is paired (the key file is saved); the record inside the profile failed.
        with mock.patch("nulavio_launcher.vault.cli._record", return_value=True):
            session, first, thread = self.start("pair", {"current": PASSWORD})
            phone = self.phone.pair(first["qr"])
            self.assertEqual(self.wait_state(session, "waiting-for-you", "failed"), "waiting-for-you")
            session.handle({"action": "confirm", "match": True})
            thread.join(20)
            phone.join(20)
        self.assertEqual(session.status()["state"], "paired")
        self.assertEqual(session.status()["warning"], "not-recorded")
        self.assertEqual(self.phone_methods(), ["phone"])

    def test_02_digits_that_do_not_match_end_pairing_on_either_side(self):
        session, first, thread = self.start("pair", {"current": PASSWORD})
        phone = self.phone.pair(first["qr"])
        self.wait_state(session, "waiting-for-you")
        session.handle({"action": "confirm", "match": False})
        thread.join(20)
        phone.join(20)
        self.assertEqual((session.state, session.error), ("failed", "sas-mismatch"))
        self.assertEqual(self.phone.result, {"t": "error", "code": "sas-mismatch"})

        other = LinkedPhone(ReferencePhone("Outro"))
        self.addCleanup(other.close)
        session, first, thread = self.start("pair", {"current": PASSWORD}, other.resolver)
        other.pair(first["qr"], digits_match=False)
        thread.join(20)
        self.assertEqual((session.state, session.error), ("failed", "sas-mismatch"))
        self.assertEqual(self.phone_methods(), [])

    def test_02a_a_phone_of_another_pairing_version_is_told_so(self):
        class OtherVersion(ReferencePhone):
            def scan(self, qr):
                return dict(super().scan(qr), v=1)

        other = LinkedPhone(OtherVersion("Antigo"))
        self.addCleanup(other.close)
        session, first, thread = self.start("pair", {"current": PASSWORD}, other.resolver)
        phone = other.pair(first["qr"])
        thread.join(20)
        phone.join(20)
        self.assertEqual((session.state, session.error), ("failed", "unsupported-version"))
        self.assertNotIn("sas", session.status())
        self.assertEqual(other.result, {"t": "error", "code": "unsupported-version"})
        self.assertIsNone(other.sas)
        self.assertEqual(self.phone_methods(), [])

    def test_03_pairing_needs_the_current_secret(self):
        _session, first, thread = self.start("pair", {"current": "wrong"})
        thread.join(20)
        self.assertEqual(first, {"error": "wrong-secret"})
        self.assertEqual(self.phone_methods(), [])

    def test_04_declined_and_strangers(self):
        self.pair()
        session, first, thread = self.start("unlock", {"autolock": False})
        self.phone.unlock(first["qr"], approve=False)
        thread.join(20)
        self.assertEqual(session.state, "declined")
        self.assertFalse(profiles.container(self.prof).mounted())

        # Someone on the network answers first with a response the phone did not sign: ignored, then the phone unlocks.
        stranger = socket.socket()
        stranger.bind(("127.0.0.1", 0))
        stranger.listen(1)
        self.addCleanup(stranger.close)
        answers = iter([("127.0.0.1", stranger.getsockname()[1])])
        session, first, thread = self.start("unlock", {"autolock": False},
                                            lambda name: next(answers, None) or self.phone.resolver(name))  # fmt: skip
        req = json.loads(first["qr"])["r"]
        conn, _ = stranger.accept()
        fake = {"t": "response", "req_id": req["req_id"], "phone_id": req["phone_id"], "sig": b64e(b"\0" * 64),
                "box": {"n": b64e(b"\0" * 24), "c": b64e(b"\0" * 48)}}  # fmt: skip
        conn.sendall(json.dumps(fake).encode() + b"\n")
        self.assertIn(b"bad-signature", conn.recv(200))
        conn.close()
        self.phone.unlock(first["qr"])
        thread.join(20)
        self.assertEqual(session.state, "unlocked")
        profiles.lock(self.prof)

    def test_04a_lines_past_the_cap_or_the_parser_are_skipped(self):
        # #687 (U-T29): a stranger's oversized answer, and a line the JSON decoder raises on, end that connection
        # only. The desktop answers neither and keeps resolving; the phone then unlocks in the same helper.
        self.pair()
        stranger = socket.socket()
        stranger.bind(("127.0.0.1", 0))
        stranger.listen(3)
        stranger.settimeout(10)  # a helper that died does not connect again
        self.addCleanup(stranger.close)
        answers = iter([("127.0.0.1", stranger.getsockname()[1])] * 3)
        real_loads = json.loads

        def loads(data, *args, **kwargs):
            if isinstance(data, bytes) and data.startswith(b"[[["):
                raise RecursionError("maximum recursion depth exceeded")  # what Python 3.12 does with a deep line
            return real_loads(data, *args, **kwargs)

        with mock.patch.object(link.json, "loads", side_effect=loads):
            session, first, thread = self.start("unlock", {"autolock": False},
                                                lambda name: next(answers, None) or self.phone.resolver(name))  # fmt: skip
            req = json.loads(first["qr"])["r"]
            oversized = {"t": "response", "req_id": req["req_id"], "phone_id": req["phone_id"], "sig": b64e(b"\0" * 64),
                         "box": {"n": b64e(b"\0" * 24), "c": b64e(b"\0" * 48)}, "pad": "x" * 19_400}  # fmt: skip
            for line in (json.dumps(oversized).encode(), b"[" * 9_998 + b"]" * 9_998, b"[" * 100 + b"]" * 100):
                conn, _ = stranger.accept()
                with conn:
                    conn.settimeout(10)
                    try:
                        conn.sendall(line + b"\n")
                        reply = conn.recv(200)
                    except ConnectionError:
                        # The desktop may close past the cap while the tail is still being written: a reset or
                        # a broken pipe on either call. A timeout still fails the test.
                        reply = b""
                with self.subTest(line=line[:12]):
                    self.assertEqual(reply, b"")  # no answer, not even "bad-signature": the line was never read
            self.phone.unlock(first["qr"])
            thread.join(20)
        self.assertEqual(session.state, "unlocked")
        profiles.lock(self.prof)

    def test_05_a_phone_that_never_answers(self):
        self.pair()
        with mock.patch.object(phone, "REQUEST_TTL", 2):
            session, _first, thread = self.start("unlock", {"autolock": False})
            thread.join(20)
        self.assertEqual(session.state, "unreachable")
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_06_cancel_on_the_desktop_while_the_phone_holds_the_request(self):
        # Found on the real phone (2026-11-10): the phone connects as soon as it shows the request; a cancel
        # on the desktop must end the session at once, so a later approval on the phone opens nothing.
        self.pair()
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        address = ("127.0.0.1", holder.getsockname()[1])
        session, _first, thread = self.start("unlock", {"autolock": False}, lambda name: address)
        conn, _ = holder.accept()  # connected, never answers
        self.addCleanup(conn.close)
        self.assertEqual(self.wait_state(session, "approve-on-phone"), "approve-on-phone")
        started = time.monotonic()
        session.handle({"action": "cancel"})
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(session.state, "cancelled")
        self.assertFalse(profiles.container(self.prof).mounted())
        # #832: the phone is told before the desktop closes, so after the person approves it reads "cancelled",
        # not a closed connection ("unreachable").
        self.assertEqual(json.loads(read_line(conn) or b"null"), {"t": "error", "code": "cancelled"})

    def test_06b_a_cancel_landing_between_the_two_reads_of_the_answer_wait_is_a_cancel(self):
        # #832, third case, through unlock(): the helper ends "cancelled" and tells the phone, never failed with
        # sas-mismatch.
        self.pair()
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        self.addCleanup(holder.close)
        address = ("127.0.0.1", holder.getsockname()[1])
        session = phone_session.Session("unlock")
        # set just before _answer(): its first look at `cancelled` is the next one
        session.cancelled = CancelBetweenReads(session, "cancel", lambda: session.state == "approve-on-phone")
        errors = []
        with mock.patch.object(threading, "excepthook", lambda args: errors.append(args.exc_value)):
            session, _first, thread = self.start("unlock", {"autolock": False}, lambda name: address, session)
            conn, _ = holder.accept()  # connected, never answers
            self.addCleanup(conn.close)
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(session.cancelled.fired)
        self.assertEqual(errors, [])
        self.assertEqual(session.state, "cancelled")
        self.assertEqual(json.loads(read_line(conn) or b"null"), {"t": "error", "code": "cancelled"})
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_06a_a_cancel_while_the_approved_unlock_waits_for_the_state_lock_opens_nothing(self):
        # #783 review, round 3: the phone approves while the profile is open and its auto-lock watcher is closing
        # it under the state lock. The person cancels on the desktop while the helper waits for that lock: once the
        # watcher has unmounted, the helper opens nothing, says "cancelled", and tells the phone.
        self.pair()
        profiles.unlock(self.prof, password=PASSWORD).lock()
        box = profiles.container(self.prof)
        held, release, waiting = threading.Event(), threading.Event(), threading.Event()

        def watcher() -> None:
            with box._state_lock():
                held.set()
                release.wait(20)
                box.unmount()

        closing = threading.Thread(target=watcher, daemon=True)
        closing.start()
        self.assertTrue(held.wait(20))
        real_lock = storage.Container._state_lock

        def lock(container, *args, **kwargs):
            if threading.current_thread() is not closing:
                waiting.set()  # the helper's mount, at the state lock the watcher holds
            return real_lock(container, *args, **kwargs)

        with mock.patch.object(storage.Container, "_state_lock", lock):
            session, first, thread = self.start("unlock", {"autolock": False})
            phone = self.phone.unlock(first["qr"])
            self.assertTrue(waiting.wait(20))
            session.handle({"action": "cancel"})
            release.set()
            closing.join(30)
            thread.join(30)
            phone.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(session.state, "cancelled")
        self.assertEqual(self.phone.result, {"t": "error", "code": "cancelled"})
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_06c_a_cancel_while_the_approved_unlock_waits_for_the_state_lock_ends_it_at_once(self):
        # #832, first case: the phone approves while a rekey or the auto-lock watcher holds the state lock. A cancel
        # on the desktop ends the wait at once ("cancelled", the phone told), not when the lock is let go or after
        # the mount's 120 s wait (failed/busy).
        self.pair()
        box = profiles.container(self.prof)
        held, release, waiting = threading.Event(), threading.Event(), threading.Event()

        def holder() -> None:
            with box._state_lock():
                held.set()
                release.wait(60)

        holding = threading.Thread(target=holder, daemon=True)
        holding.start()
        self.addCleanup(holding.join, 10)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(20))
        real_lock = storage.Container._state_lock

        def lock(container, *args, **kwargs):
            if sys._getframe(1).f_code.co_name == "mount":
                waiting.set()  # the helper's mount, the phone's approval had, at the state lock the other thread holds
            return real_lock(container, *args, **kwargs)

        with mock.patch.object(storage.Container, "_state_lock", lock):
            session, first, thread = self.start("unlock", {"autolock": False})
            phone = self.phone.unlock(first["qr"])
            self.assertTrue(waiting.wait(20))
            started = time.monotonic()
            session.handle({"action": "cancel"})
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 5)
            phone.join(20)
        self.assertTrue(holding.is_alive())  # the lock is still held: the wait ended on the cancel
        self.assertEqual(session.state, "cancelled")
        self.assertEqual(self.phone.result, {"t": "error", "code": "cancelled"})
        self.assertFalse(box.mounted())

    def test_07_a_second_unlock_request_leaves_the_first_unable_to_open_the_profile(self):
        # #669 (U-T19): one pending phone request per profile. These sessions serve no control socket, so the new
        # request cannot tell the first one to stop: only the profile's record of its pending request does. The
        # phone approves the first QR after the second was shown: the first helper opens nothing, says
        # "cancelled" and tells the phone; the second still unlocks.
        self.pair()
        first_session, first, first_thread = self.start("unlock", {"autolock": False})
        second_session, second, second_thread = self.start("unlock", {"autolock": False})
        self.assertNotEqual(json.loads(first["qr"])["r"]["req_id"], json.loads(second["qr"])["r"]["req_id"])
        phone = self.phone.unlock(first["qr"])
        first_thread.join(20)
        phone.join(20)
        self.assertFalse(first_thread.is_alive())
        self.assertEqual(first_session.state, "cancelled")
        self.assertEqual(self.phone.result, {"t": "error", "code": "cancelled"})
        self.assertFalse(profiles.container(self.prof).mounted())

        phone = self.phone.unlock(second["qr"])
        second_thread.join(20)
        phone.join(20)
        self.assertEqual(second_session.state, "unlocked")
        self.assertEqual(self.phone.outcome, "unlocked")
        self.assertTrue(profiles.container(self.prof).mounted())
        profiles.lock(self.prof)

    def test_07a_only_the_helper_whose_own_record_was_replaced_stops(self):
        # #823 review: a copy of the profile's folder, taken while this request waits, carries the record naming
        # this session. A request started on that copy must not end this one: the helper stops only when its own
        # profile's record names another session.
        self.pair()
        session, _first, thread = self.start("unlock", {"autolock": False})
        server = phone_session._serve(session, phone_session.socket_path(session.id))
        self.addCleanup(phone_session.socket_path(session.id).unlink, missing_ok=True)
        self.addCleanup(server.close)
        phone_session._end_replaced(session.id, "the-copys-session")  # what the copy's helper does
        time.sleep(0.5)
        self.assertFalse(session.cancelled.is_set())
        self.assertEqual(session.state, "waiting-for-phone")

        later = phone_session.Session("unlock").id  # a session id: a record that holds none is no replacement (#841)
        phone_session.claim_request(profiles.container(self.prof), later)  # now it was replaced
        phone_session._end_replaced(session.id, later)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(session.state, "cancelled")
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_07b_a_cancel_during_the_last_record_check_opens_nothing(self):
        # #823 review: the cancel is asked after the record, so one that comes while the record is read still counts.
        self.pair()
        cancelled = []
        real = phone_session.is_current_request

        def current(box, session_id):
            answer = real(box, session_id)
            cancelled[0].set()  # the person presses Cancel while the record is being read
            return answer

        with mock.patch.object(phone_session, "is_current_request", current):
            session, first, thread = self.start("unlock", {"autolock": False})
            cancelled.append(session.cancelled)
            phone = self.phone.unlock(first["qr"])
            thread.join(20)
            phone.join(20)
        self.assertEqual(session.state, "cancelled")
        self.assertEqual(self.phone.result, {"t": "error", "code": "cancelled"})
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_07c_a_record_that_cannot_be_written_wipes_the_pending_request(self):
        # #823 review: no QR, and the request's session key (and a combined unlock's password key) wiped (I8).
        self.pair()
        made = []
        real_init = phone_session.Coordinator.__init__

        def init(coordinator, *args, **kwargs):
            real_init(coordinator, *args, **kwargs)
            made.append(coordinator)

        answers = []
        failing = mock.patch.object(phone_session, "claim_request", side_effect=OSError(28, "No space left on device"))
        with mock.patch.object(phone_session.Coordinator, "__init__", init), failing:
            phone_session.unlock(phone_session.Session("unlock"), {"path": str(self.prof.path)}, answers.append,
                                 self.phone.resolver)  # fmt: skip
        self.assertEqual(answers, [{"error": "storage-failed"}])
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0].phone.pending, {})
        self.assertIsNone(made[0]._password_kek)
        self.assertFalse(profiles.container(self.prof).mounted())

    def test_07d_a_request_lock_that_is_not_a_private_file_is_refused(self):
        # #823 review (I9): something other than this user's regular file at the lock's place is not used.
        box = profiles.container(self.prof)
        os.mkfifo(request_lock(box), 0o600)
        with self.assertRaises(phone_session.paths.UnsafePathError):
            phone_session.claim_request(box, "a-session")
        self.assertFalse(phone_session.is_current_request(box, "a-session"))
        self.assertFalse((phone_session.request_record(box)).exists())

    def test_07e_a_request_lock_with_a_broader_mode_is_made_private(self):
        # #823 review, round 2 (I9): a lock file left with 0644, say by hand, is 0600 once it is used.
        box = profiles.container(self.prof)
        lock = request_lock(box)
        lock.touch()
        os.chmod(lock, 0o644)  # not through the open's mode: the umask would narrow that one
        phone_session.claim_request(box, "a-session")
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_07f_a_held_request_lock_is_waited_for_a_bounded_time(self):
        # #823 review, round 2: a helper stopped while it holds the record's lock does not hold up the others for
        # ever. The last check gives up and opens nothing; the claim fails, so the start answers storage-failed.
        box = profiles.container(self.prof)
        phone_session.claim_request(box, "a-session")
        held = os.open(request_lock(box), os.O_RDWR)
        self.addCleanup(os.close, held)
        phone_session.fcntl.flock(held, phone_session.fcntl.LOCK_EX)
        answers = []

        def ask():
            answers.append(phone_session.is_current_request(box, "a-session"))
            try:
                phone_session.claim_request(box, "a-later-session")
            except OSError as exc:
                answers.append(type(exc))

        with mock.patch.object(phone_session, "REQUEST_LOCK_WAIT", 0.5):
            thread = threading.Thread(target=ask, daemon=True)
            thread.start()
            thread.join(5)
        self.addCleanup(phone_session.fcntl.flock, held, phone_session.fcntl.LOCK_UN)
        self.assertFalse(thread.is_alive(), "still waiting for the record's lock")
        self.assertEqual(answers, [False, BlockingIOError])

    def test_07g_a_replaced_notice_is_believed_only_when_the_record_names_another_session(self):
        # #823 review, round 2: a record that cannot be read for a moment (or is missing) is no proof that another
        # request took this one's place. The helper keeps waiting, and still unlocks once the record is back.
        self.pair()
        session, first, thread = self.start("unlock", {"autolock": False})
        box = profiles.container(self.prof)
        record = phone_session.request_record(box)
        aside = record.with_name("aside")
        os.rename(record, aside)
        os.symlink(aside, record)  # not read: a link is refused
        self.assertEqual(session.handle({"action": "replaced"}), {"error": "bad-state"})
        os.unlink(record)  # missing
        self.assertEqual(session.handle({"action": "replaced"}), {"error": "bad-state"})
        self.assertFalse(session.cancelled.is_set())
        os.rename(aside, record)

        phone = self.phone.unlock(first["qr"])
        thread.join(20)
        phone.join(20)
        self.assertEqual(session.state, "unlocked")
        self.assertTrue(profiles.container(self.prof).mounted())
        profiles.lock(self.prof)

    def test_07h_a_replaced_helper_that_cannot_be_reached_is_left_alone(self):
        # #823 review, round 2: telling the replaced helper is a courtesy. When the runtime folder cannot be used
        # any more, the new request still goes on to wait for the phone.
        unsafe = phone_session.paths.UnsafePathError("refusing to use symlink")
        for error in (unsafe, PermissionError(13, "Permission denied")):
            with self.subTest(error=type(error).__name__), mock.patch.object(phone_session, "sessions_dir", side_effect=error):
                phone_session._end_replaced("an-earlier-session", "this-session")

    def test_07i_a_later_start_cannot_replace_a_request_before_its_qr_is_out(self):
        # #823 review, round 3: two starts that overlap (two clicks on one page, say). The later one claims the record
        # at the worst moment, after this one's claim and before its QR. The QR goes out under the record's lock, so
        # the later claim waits for it: the QR shown was the profile's pending request when it was shown. Before,
        # the earlier start could answer with a QR already replaced, which nothing on main does.
        self.pair()
        box = profiles.container(self.prof)
        record = phone_session.request_record(box)
        session = phone_session.Session("unlock")
        later = threading.Thread(target=phone_session.claim_request, args=(box, "a-later-session"), daemon=True)
        seen = []
        shown = threading.Event()

        def emit(message):
            if not shown.is_set():
                later.start()
                later.join(1.0)  # well under REQUEST_LOCK_WAIT: the later claim is still waiting, or done
                seen.append((message.get("session"), phone_session._recorded(record)))  # no lock: it is held here
                shown.set()

        args = (session, {"path": str(self.prof.path), "autolock": False}, emit, self.phone.resolver)
        thread = threading.Thread(target=phone_session.unlock, args=args, daemon=True)
        thread.start()
        self.assertTrue(shown.wait(20), "no first answer")
        later.join(10)
        session.handle({"action": "cancel"})
        thread.join(10)
        self.assertEqual(seen, [(session.id, session.id)])
        self.assertFalse(later.is_alive())
        self.assertEqual(phone_session._recorded(record), "a-later-session")  # the later start still took its place
        self.assertFalse(box.mounted())

    def test_07j_a_request_lock_with_another_name_is_refused_and_left_as_it_is(self):
        # #823 review, round 3 (I9): a lock file that is also another file (a hard link, from a folder put back by
        # hand, say) is refused before its mode is changed: making it 0600 would change that other file too. main
        # leaves its own lock file's mode alone.
        box = profiles.container(self.prof)
        outside = self.tmp / "outside.sh"
        outside.write_text("#!/bin/sh\n")
        os.chmod(outside, 0o755)
        os.link(outside, request_lock(box))
        with self.assertRaises(phone_session.paths.UnsafePathError):
            phone_session.claim_request(box, "a-session")
        self.assertFalse(phone_session.is_current_request(box, "a-session"))
        self.assertEqual(outside.stat().st_mode & 0o777, 0o755)
        self.assertFalse((phone_session.request_record(box)).exists())

    def test_07l_one_profile_has_one_record_whichever_way_its_path_is_spelled(self):
        # #844: the record is named after P.vault's resolved path, so a request made through a link to a folder above
        # the profile (/home -> /var/home, say) replaces one made through the plain path, and the reverse.
        box = profiles.container(self.prof)
        linked = self.tmp / "linked-profiles"
        os.symlink(box.root.parent, linked)
        other = storage.Container(linked / self.prof.path.name)
        self.assertEqual(phone_session.request_record(other), phone_session.request_record(box))
        self.assertEqual(phone_session.claim_request(box, "a-session"), "")
        self.assertEqual(phone_session.claim_request(other, "a-later-session"), "a-session")
        self.assertFalse(phone_session.is_current_request(box, "a-session"))
        self.assertTrue(phone_session.is_current_request(box, "a-later-session"))
        self.assertNotIn(phone_session.request_record(box).parent, box.root.parents)  # not inside the profile's folders

    def test_07m_a_qr_that_cannot_be_shown_puts_the_earlier_request_back(self):
        # #844, item 5: a later start whose QR cannot be shown (the browser stopped reading the helper's answer) ends
        # with storage-failed and no QR. The earlier request, still on the person's screen, is the pending one again:
        # before, the record went on naming the start that failed, and approving the earlier QR opened nothing.
        self.pair()
        box = profiles.container(self.prof)
        first_session, first, first_thread = self.start("unlock", {"autolock": False})
        answers = []

        def emit(message):
            answers.append(message)
            if "qr" in message:
                raise BrokenPipeError(32, "Broken pipe")

        phone_session.unlock(phone_session.Session("unlock"), {"path": str(self.prof.path), "autolock": False}, emit,
                             self.phone.resolver)  # fmt: skip
        self.assertEqual([sorted(message) for message in answers], [["expiry", "qr", "session"], ["error"]])
        self.assertEqual(answers[-1], {"error": "storage-failed"})
        self.assertTrue(phone_session.is_current_request(box, first_session.id))

        phone = self.phone.unlock(first["qr"])
        first_thread.join(20)
        phone.join(20)
        self.assertEqual(first_session.state, "unlocked")
        self.assertTrue(box.mounted())
        profiles.lock(self.prof)

    def test_07n_a_first_request_whose_qr_cannot_be_shown_leaves_no_record(self):
        # #844, item 5: with no earlier request, the failed one's record is removed, not left naming it.
        box = profiles.container(self.prof)

        def publish():
            raise BrokenPipeError(32, "Broken pipe")

        with self.assertRaises(BrokenPipeError):
            phone_session.claim_request(box, "a-session", publish)
        self.assertFalse(phone_session.request_record(box).exists())
        self.assertFalse(phone_session.is_current_request(box, "a-session"))

    def test_07k_a_backup_put_back_does_not_revive_a_replaced_request(self):
        # #844, item 1: a backup of the profile's folder taken while request A waits, then request B, whose notice
        # to A's helper does not arrive (these sessions serve no control socket), then the backup put back over the
        # same locked profile within A's time. Approving A's QR opens nothing: the record of the pending request is
        # not in the folder a backup copies. B still unlocks.
        self.pair()
        box = profiles.container(self.prof)
        first_session, first, first_thread = self.start("unlock", {"autolock": False})
        backup = self.tmp / "backup.vault"
        shutil.copytree(box.root, backup)
        second_session, second, second_thread = self.start("unlock", {"autolock": False})
        os.rename(box.root, self.tmp / "replaced.vault")
        shutil.copytree(backup, box.root)  # the whole folder put back, as the docs ask
        phone = self.phone.unlock(first["qr"])
        first_thread.join(20)
        phone.join(20)
        self.assertFalse(first_thread.is_alive())
        self.assertEqual(first_session.state, "cancelled")
        self.assertEqual(self.phone.result, {"t": "error", "code": "cancelled"})
        self.assertFalse(box.mounted())

        phone = self.phone.unlock(second["qr"])
        second_thread.join(20)
        phone.join(20)
        self.assertEqual(second_session.state, "unlocked")
        self.assertTrue(box.mounted())
        profiles.lock(self.prof)


@unittest.skipUnless(sodium.available() and storage.tools_available(), "needs gocryptfs, FUSE and libsodium")
class PhoneApiTest(unittest.TestCase):
    """What the browser calls: `nulavio vault api` (the helper is a separate process)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-phone-api-"))
        self.env = {**os.environ, "NULAVIO_HOME": str(self.tmp / "home")}
        patcher = mock.patch.dict(os.environ, {"NULAVIO_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        tool = shutil.which("fusermount3") or "fusermount"  # what storage.tools_available() accepts
        unmount_under(self.tmp, storage.mounted_paths(), tool)
        for dirpath, _dirs, _files in os.walk(self.tmp):
            os.chmod(dirpath, 0o700)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def api(self, request: dict) -> dict:
        result = subprocess.run([str(ROOT / "bin" / "nulavio"), "vault", "api"], input=json.dumps(request), env=self.env,
                                capture_output=True, text=True, timeout=60, check=True)  # fmt: skip
        return json.loads(result.stdout)

    def test_requests_are_checked(self):
        self.assertIn("phone", self.api({"op": "capabilities"}))
        self.assertEqual(self.api({"op": "phone-session", "session": "nope", "action": "status"}),
                         {"session": "nope", "state": "gone"})  # fmt: skip
        self.assertEqual(self.api({"op": "phone-session", "session": "a/b", "action": "status"}), {"error": "bad-request"})
        self.assertEqual(self.api({"op": "phone-session", "session": "x", "action": "steal"}), {"error": "bad-request"})
        prof, _code = profiles.create("cofre", password=PASSWORD, kdf=FAST, recovery_kdf=FAST)
        self.assertEqual(self.api({"op": "phone-pair-start", "path": str(prof.path), "current": "wrong"}),
                         {"error": "wrong-secret"})  # fmt: skip

    def status(self, session: str) -> dict:
        return self.api({"op": "phone-session", "session": session, "action": "status"})

    def wait_status(self, session: str, *states: str, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        status = self.status(session)
        while status.get("state") not in states and time.monotonic() < deadline:
            time.sleep(0.2)
            status = self.status(session)
        return status

    def test_a_second_unlock_start_ends_the_first_helpers_request(self):
        # #669 (U-T19): each `phone-unlock-start` starts a helper process of its own. The second one ends the
        # first one's request for the same profile, and only the second QR can open the profile. The phone is found
        # through a stand-in for Avahi (tests/lib/fake_avahi.py), as in test_vault_ui, so nothing is announced.
        prof, _code = profiles.create("cofre", password=PASSWORD, kdf=FAST, recovery_kdf=FAST)
        busctl, registry = self.tmp / "busctl", self.tmp / "avahi.json"
        # Through /bin/sh, not a #! line naming Python: that line cannot hold a path with a space in it.
        (self.tmp / "busctl.py").write_text(FAKE_BUSCTL.format(python=sys.executable))
        busctl.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(self.tmp / "busctl.py"))} "$@"\n')
        busctl.chmod(0o700)
        registry.write_text("{}")
        self.env.update({"NULAVIO_BUSCTL": str(busctl), "NV_FAKE_AVAHI": str(registry)})
        linked = LinkedPhone(ReferencePhone("Pixel de teste"), registry=registry)
        self.addCleanup(linked.close)
        started = self.api({"op": "phone-pair-start", "path": str(prof.path), "current": PASSWORD})
        linked.pair(started["qr"])
        self.assertEqual(self.wait_status(started["session"], "waiting-for-you", "failed")["sas"], linked.sas)
        self.api({"op": "phone-session", "session": started["session"], "action": "confirm", "match": True})
        self.assertEqual(self.wait_status(started["session"], "paired", "failed")["state"], "paired")

        first = self.api({"op": "phone-unlock-start", "path": str(prof.path), "autolock": False})
        self.assertEqual(self.status(first["session"])["state"], "waiting-for-phone")
        second = self.api({"op": "phone-unlock-start", "path": str(prof.path), "autolock": False})
        self.assertNotEqual(first["session"], second["session"])
        # The first helper is told at once: its page shows "cancelled" without anyone pressing Cancel there.
        self.assertEqual(self.wait_status(first["session"], "cancelled", "unlocked", "failed")["state"], "cancelled")
        self.assertEqual(self.status(second["session"])["state"], "waiting-for-phone")
        self.assertFalse(profiles.container(prof).mounted())

        phone = linked.unlock(second["qr"])
        self.assertEqual(self.wait_status(second["session"], "unlocked", "failed", "unreachable")["state"], "unlocked")
        phone.join(20)
        self.assertEqual(linked.outcome, "unlocked")
        self.assertTrue(profiles.container(prof).mounted())
        profiles.lock(prof)

    @unittest.skipUnless(
        os.environ.get("NULAVIO_LAN_TESTS") == "1" and shutil.which("avahi-publish") and link.avahi_available(),
        "NULAVIO_LAN_TESTS=1 with Avahi running and avahi-publish (announces on the local network)",
    )
    def test_through_the_real_avahi(self):
        prof, _code = profiles.create("cofre", password=PASSWORD, kdf=FAST, recovery_kdf=FAST)
        linked = LinkedPhone(ReferencePhone("Pixel de teste"), announce="avahi")
        self.addCleanup(linked.close)
        started = self.api({"op": "phone-pair-start", "path": str(prof.path), "current": PASSWORD})
        linked.pair(started["qr"])
        status = lambda: self.api({"op": "phone-session", "session": started["session"], "action": "status"})  # noqa: E731
        deadline = time.monotonic() + 40
        while status()["state"] != "waiting-for-you" and time.monotonic() < deadline:
            time.sleep(0.3)
        self.assertEqual(status()["sas"], linked.sas)
        self.api({"op": "phone-session", "session": started["session"], "action": "confirm", "match": True})
        while status()["state"] not in ("paired", "failed") and time.monotonic() < deadline:
            time.sleep(0.3)
        self.assertEqual(status()["state"], "paired")

        started = self.api({"op": "phone-unlock-start", "path": str(prof.path), "autolock": False})
        linked.unlock(started["qr"])
        while status()["state"] not in ("unlocked", "failed", "unreachable") and time.monotonic() < deadline:
            time.sleep(0.3)
        self.assertEqual(status()["state"], "unlocked")
        self.assertTrue(profiles.container(prof).mounted())
        profiles.lock(prof)
        for dirpath, _dirs, _files in os.walk(self.tmp):
            os.chmod(dirpath, 0o700)


if __name__ == "__main__":
    unittest.main()
