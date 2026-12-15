"""Nulavio Vault and phone unlock (S3): the brief's mandatory tests, on artificial data.

Each class maps to one mandatory test of docs/product/briefs/2026-10-26-profile-unlock.md
and to the scenarios of docs/security/threat-model-unlock.md. The phone is the
reference implementation in tests/lib/phone_reference.py; the OS keyring is a
stub `secret-tool` in a temporary directory, never the real one.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from child_env import child_env
from nulavio_launcher.vault import sodium

if not sodium.available():  # pragma: no cover - CI installs libsodium and sets NULAVIO_REQUIRE_SODIUM
    if os.environ.get("NULAVIO_REQUIRE_SODIUM"):
        raise RuntimeError("libsodium is required for the Vault tests")
    raise unittest.SkipTest("libsodium is not installed")

from nulavio_launcher.vault import cli as vault_cli
from nulavio_launcher.vault.coordinator import Coordinator, DeviceUnavailable, State, Transport
from nulavio_launcher.vault.core import Vault, VaultError, b64d, b64e, canonical, combined_kek
from nulavio_launcher.vault.phone import (
    DesktopIdentity,
    Pairing,
    PhoneUnlock,
    ProtocolError,
    add_password_and_phone,
    add_phone,
    nkdf,
    pairing_commitment,
    remove_phone,
    request_signing_input,
    response_key,
    seal,
    seal_json,
    unseal,
    unseal_json,
)
from nulavio_launcher import log
from nulavio_launcher.vault import providers
from nulavio_launcher.vault.providers import (
    Keyring,
    add_os_keyring,
    keyring_attributes,
    remove_os_keyring,
    take_back,
    unlock_os_keyring,
)
from phone_reference import PhoneRejected, ReferencePhone, pair

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "vault-v1"
FAST = {"ops": 1, "mem": 8 * 1024 * 1024}  # tests only; real defaults are tested once
PASSWORD = "artificial password 1"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Loopback(Transport):
    def __init__(self, reachable: bool = True):
        self.reachable = reachable
        self.sent: list[dict] = []

    def send(self, request: dict) -> None:
        if not self.reachable:
            raise DeviceUnavailable
        self.sent.append(request)


FAKE_SECRET_TOOL = """\
#!{python} -I
import json, os, sys
store = os.environ["NV_FAKE_KEYRING"]
with open(os.environ["NV_FAKE_KEYRING_ARGV"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
items = json.load(open(store)) if os.path.exists(store) else []
cmd, rest = sys.argv[1], sys.argv[2:]
# NV_FAKE_KEYRING_<COMMAND>: how that command fails. "hang"; "refuse", an error from the Secret Service; for clear,
# "locked" (the item is in a locked collection, which libsecret skips: nothing removed, nothing said) and "keep" (a
# delete prompt dismissed: exit 0, nothing removed); for lookup, "other" (another secret, for an item that is there);
# "crash", killed by a signal before it says anything.
mode = os.environ.get("NV_FAKE_KEYRING_" + cmd.upper())
if mode == "crash":
    import signal
    os.kill(os.getpid(), signal.SIGSEGV)
if mode == "hang":
    import time
    time.sleep(60)
if mode == "refuse":
    sys.stderr.write("secret-tool: Cannot delete the item\\n\\x1b[2J\\n")
    sys.exit(1)
if mode in ("locked", "keep"):
    sys.exit(1 if mode == "locked" else 0)
if cmd == "store":
    rest = rest[1:]
attrs = dict(zip(rest[::2], rest[1::2]))
if mode == "other" and any(i["attrs"] == attrs for i in items):
    sys.stdout.write("b3RoZXI=")
    sys.exit(0)
if cmd == "store":
    items = [i for i in items if i["attrs"] != attrs] + [{{"attrs": attrs, "secret": sys.stdin.read()}}]
elif cmd == "lookup":
    match = [i for i in items if i["attrs"] == attrs]
    if not match:
        sys.exit(1)
    sys.stdout.write(match[0]["secret"])
elif cmd == "clear":
    kept = [i for i in items if i["attrs"] != attrs]
    removed, items = len(kept) < len(items), kept
fd = os.open(store, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, json.dumps(items).encode())
os.close(fd)
if cmd == "clear" and not removed:
    sys.exit(1)  # as libsecret's secret-tool (0.20.5 to 0.21.8.2): nothing removed, nothing said
"""


class VaultTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="nv-vault-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.clock = Clock()
        self.identity = DesktopIdentity.load_or_create(self.dir / "desktop.json")

    # helpers ------------------------------------------------------------------------

    def new_vault(
        self, name: str = "vault.json", password: bool = True, recovery: bool = False
    ) -> tuple[Vault, bytes, str | None]:
        vault = Vault.create(self.dir / name)
        if password:
            vault.add_password(PASSWORD, FAST, label="password")
        code = vault.add_recovery_code(FAST) if recovery else None
        return vault, bytes(vault.dek), code

    def pair_phone(self, name: str = "Phone A") -> ReferencePhone:
        phone = ReferencePhone(name, self.clock)
        self.paired = pair(Pairing(self.identity, "Test desktop", clock=self.clock), phone)
        return phone

    def reopen(self, vault: Vault) -> Vault:
        vault.save()
        vault.lock()
        return Vault.load(vault.path)

    def coordinator(self, vault: Vault, transport: Transport | None = None, **kw) -> Coordinator:
        self.transport = transport or Loopback()
        return Coordinator(
            vault, phone=PhoneUnlock(self.identity, "Test desktop", self.clock), transport=self.transport, clock=self.clock, **kw
        )

    def fake_keyring(self) -> Keyring:
        tool = self.dir / "bin" / "secret-tool"
        tool.parent.mkdir()
        tool.write_text(FAKE_SECRET_TOOL.format(python=sys.executable))
        tool.chmod(0o700)
        self.keyring_store = self.dir / "keyring.json"
        self.keyring_argv = self.dir / "keyring-argv.log"
        # The fake secret-tool is this Python, through its #! line.
        env = child_env({"NV_FAKE_KEYRING": str(self.keyring_store), "NV_FAKE_KEYRING_ARGV": str(self.keyring_argv)})
        return Keyring(str(tool), env)

    def assert_locked(self, vault: Vault) -> None:
        self.assertFalse(vault.unlocked)
        self.assertIsNone(vault.dek)


# 1. Perfil não desbloqueia sem método válido.
class NoUnlockWithoutValidMethodTest(VaultTestCase):
    def test_wrong_secrets_are_refused(self):
        vault, _, _code = self.new_vault(recovery=True)
        vault = self.reopen(vault)
        for attempt in (
            lambda: vault.unlock_password("not the password"),
            lambda: vault.unlock_recovery_code("0000-0000-0000-0000-0000-0000-0000"),
            lambda: vault.unlock_kek(vault.envelopes("password")[0].id, sodium.random_bytes(32)),
        ):
            with self.assertRaises(VaultError) as ctx:
                attempt()
            self.assertEqual(ctx.exception.code, "wrong-secret")
            self.assert_locked(vault)
        with self.assertRaises(VaultError) as ctx:
            vault.unlock_recovery_code("too-short")
        self.assertEqual(ctx.exception.code, "recovery-code-malformed")

    def test_method_that_is_not_configured(self):
        vault = self.reopen(self.new_vault()[0])
        with self.assertRaises(VaultError) as ctx:
            vault.unlock_recovery_code("0000-0000-0000-0000-0000-0000-0000")
        self.assertEqual(ctx.exception.code, "no-such-method")
        c = self.coordinator(vault)
        self.assertEqual(c.unlock_keyring(), State.DEVICE_UNAVAILABLE)
        self.assert_locked(vault)

    def test_keyring_entry_missing(self):
        keyring = self.fake_keyring()
        vault, _, _ = self.new_vault()
        add_os_keyring(vault, keyring)
        vault = self.reopen(vault)
        self.keyring_store.unlink()  # e.g. another machine, or the keyring was reset
        c = Coordinator(vault, keyring=keyring)
        self.assertEqual(c.unlock_keyring(), State.DEVICE_UNAVAILABLE)
        self.assertEqual(c.error, "keyring-missing")
        self.assertEqual([m["method"] for m in c.alternatives], ["password"])
        self.assert_locked(vault)

    def test_cannot_save_without_a_method_or_remove_the_last(self):
        vault = Vault.create(self.dir / "empty.json")
        with self.assertRaises(VaultError):
            vault.save()
        vault.add_password(PASSWORD, FAST)
        with self.assertRaises(VaultError) as ctx:
            vault.remove(vault.envelopes()[0].id)
        self.assertEqual(ctx.exception.code, "last-method")
        with self.assertRaises(VaultError):
            vault.add_password("short", FAST)


# 2. O celular aprovado consegue liberar o material necessário.
class PhoneReleasesKeyTest(VaultTestCase):
    def test_paired_phone_unlocks(self):
        phone = self.pair_phone()
        vault, dek, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        self.assertIn("phone_key_release_verified", vault.protection_states())
        c = self.coordinator(vault)
        request = c.start_phone(env.id, "Work")
        self.assertEqual(c.state, State.WAITING_FOR_PHONE)
        self.assertEqual(self.transport.sent, [request])
        c.phone_acknowledged()
        self.assertEqual(c.state, State.WAITING_FOR_BIOMETRIC)
        self.assertEqual(c.receive(phone.handle(request)), State.UNLOCKED)
        self.assertEqual(bytes(vault.dek), dek)
        self.assertEqual(c.history[-4:], [State.WAITING_FOR_BIOMETRIC, State.AUTHORIZED, State.UNLOCKING, State.UNLOCKED])

    def test_request_shows_profile_and_desktop(self):
        self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        request = self.coordinator(vault).start_phone(env.id, "Banking")["r"]
        self.assertEqual(
            (request["profile_name"], request["desktop_name"], request["op"]), ("Banking", "Test desktop", "unlock-profile")
        )
        self.assertEqual(request["expiry"], int(self.clock.now) + 60)


# 3. A simples ausência de erro de autenticação não equivale a sucesso criptográfico.
class ApprovalIsNotUnlockTest(VaultTestCase):
    def test_signed_approval_without_the_key_does_not_unlock(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        c = self.coordinator(vault)
        request = c.start_phone(env.id, "Work")
        # A phone (or a tampered app) that approves and signs, but sends a random key.
        real = phone.handle(request)
        bogus_kek = bytes(sodium.random_bytes(32))
        with mock.patch("phone_reference.phone_kek", return_value=bytearray(bogus_kek)):
            phone.seen.clear()
            forged = phone.handle(request)
        self.assertNotEqual(real["box"], forged["box"])
        self.assertEqual(c.receive(forged), State.ERROR)
        self.assertEqual(c.error, "wrong-secret")
        self.assert_locked(vault)

    def test_approval_flag_alone_is_ignored(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        request = c.start_phone(env.id, "Work")
        approval_only = {
            "req_id": request["r"]["req_id"],
            "phone_id": phone.phone_id,
            "approved": True,
            "sig": phone.handle(request)["sig"],
        }
        self.assertEqual(c.receive(approval_only), State.WAITING_FOR_PHONE)  # bad signature: still waiting
        self.assert_locked(c.vault)

    def test_unlocked_state_only_with_the_dek(self):
        vault = self.reopen(self.new_vault()[0])
        c = Coordinator(vault)
        self.assertEqual(c.unlock_password("wrong password"), State.ERROR)
        self.assertNotIn(State.UNLOCKED, c.history)
        self.assertEqual(c.unlock_password(PASSWORD), State.UNLOCKED)
        self.assertTrue(vault.unlocked)


# 4. Não é possível recuperar a DEK copiando apenas os arquivos protegidos.
class CopiedFilesTest(VaultTestCase):
    def test_files_never_contain_the_dek(self):
        keyring = self.fake_keyring()
        self.pair_phone()
        vault, dek, _ = self.new_vault(recovery=True)
        add_phone(vault, self.paired)
        add_os_keyring(vault, keyring)
        vault.save()
        vault.save()  # also produces vault.json.bak
        encodings = [dek, dek.hex().encode(), base64.b64encode(dek), b64e(dek).encode(), base64.b32encode(dek)]
        for path in [*self.dir.rglob("*")]:
            if path.is_file():
                data = path.read_bytes()
                for form in encodings:
                    self.assertNotIn(form, data, f"DEK found in {path.name}")

    def test_copy_without_a_factor_stays_locked(self):
        vault, _, _code = self.new_vault(recovery=True)
        vault.save()
        copy = self.dir / "stolen"
        copy.mkdir()
        shutil.copy2(self.dir / "vault.json", copy / "vault.json")
        stolen = Vault.load(copy / "vault.json")
        for guess in ("password", "12345678", PASSWORD.upper(), ""):
            with self.assertRaises(VaultError):
                stolen.unlock_password(guess)
        self.assert_locked(stolen)
        stolen.unlock_password(PASSWORD)  # the copy is only as strong as the factors
        self.assertTrue(stolen.unlocked)

    def test_a_revoked_secret_opens_no_file_left_on_disk(self):
        # Audit V2 (2026-11-10): the .bak kept the previous file, so a replaced recovery
        # code or a removed password still opened the profile through it.
        vault, _, old_code = self.new_vault(recovery=True)
        weak = vault.add_password("weak-old-password", FAST, label="old")
        vault.save()
        vault.save()
        new_code = vault.replace_recovery_code(FAST)
        vault = self.reopen(vault)
        vault.unlock_recovery_code(new_code)  # typed back: the replacement is confirmed (#187)
        vault.confirm_recovery_code()
        vault.remove(weak.id)
        vault.save()
        for name in ("vault.json", "vault.json.bak"):
            copy = self.dir / f"check-{name}"
            copy.mkdir()
            shutil.copy2(self.dir / name, copy / "vault.json")
            left = Vault.load(copy / "vault.json")
            with self.subTest(file=name):
                with self.assertRaises(VaultError):
                    left.unlock_recovery_code(old_code)
                with self.assertRaises(VaultError):
                    left.unlock_password("weak-old-password")
                left.unlock_password(PASSWORD)
                self.assertTrue(left.unlocked)

    def test_a_backup_left_by_an_older_version_is_removed(self):
        # Up to 160.0-0.1 the .bak was the previous file, possibly with a revoked envelope.
        vault, _, _ = self.new_vault()
        vault.save()
        path = self.dir / "vault.json"
        shutil.copy2(path, self.dir / "previous.json")
        vault.save()
        shutil.copy2(self.dir / "previous.json", path.with_suffix(".json.bak"))
        self.assertFalse(Vault.load(path).from_backup)
        self.assertFalse(path.with_suffix(".json.bak").exists())
        vault.save()  # the next save writes the copy again
        self.assertTrue(path.with_suffix(".json.bak").exists())

    def test_envelope_cannot_be_moved_to_another_profile(self):
        a, _, _ = self.new_vault("a.json")
        b, _, _ = self.new_vault("b.json")
        b.meta["envelopes"].append(a.meta["envelopes"][0])  # attacker grafts A's envelope into B
        b.meta["envelopes"].pop(0)
        b.dek = None
        with self.assertRaises(VaultError):
            b.unlock_password(PASSWORD)


# 5. Desafio expirado falha.
class ExpiredChallengeTest(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        self.env = add_phone(vault, self.paired)
        self.vault = self.reopen(vault)

    def test_desktop_refuses_a_late_answer(self):
        c = self.coordinator(self.vault)
        request = c.start_phone(self.env.id, "Work")
        response = self.phone.handle(request)
        self.clock.now += 61
        self.assertEqual(c.receive(response), State.TIMEOUT)
        self.assert_locked(self.vault)

    def test_unanswered_request_times_out(self):
        c = self.coordinator(self.vault)
        c.start_phone(self.env.id, "Work")
        self.clock.now += 30
        self.assertEqual(c.tick(), State.WAITING_FOR_PHONE)
        self.clock.now += 31
        self.assertEqual(c.tick(), State.TIMEOUT)
        self.assertEqual([m["method"] for m in c.alternatives], ["password", "phone"])  # retry or switch

    def test_phone_refuses_an_old_request(self):
        request = self.coordinator(self.vault).start_phone(self.env.id, "Work")
        self.clock.now += 60 + 121
        with self.assertRaises(PhoneRejected) as ctx:
            self.phone.handle(request)
        self.assertEqual(ctx.exception.code, "expired")

    def test_pairing_invite_expires(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        hello = ReferencePhone("Late", self.clock).scan(pairing.invite())
        self.clock.now += 301
        with self.assertRaises(ProtocolError) as ctx:
            pairing.on_hello(hello)
        self.assertEqual(ctx.exception.code, "expired")


# 6. Resposta repetida falha.
class ReplayTest(VaultTestCase):
    def test_response_is_accepted_once(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        unlock = PhoneUnlock(self.identity, "Test desktop", self.clock)
        request = unlock.request(vault, env.id, "Work")
        response = phone.handle(request)
        _, kek = unlock.accept(response)
        vault.unlock_kek(env.id, kek)
        vault.lock()
        with self.assertRaises(ProtocolError) as ctx:
            unlock.accept(response)
        self.assertEqual(ctx.exception.code, "replay")
        self.assert_locked(vault)

    def test_old_response_does_not_answer_a_new_request(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        first = c.start_phone(env.id, "Work")
        old = phone.handle(first)
        second = c.start_phone(env.id, "Work")  # replaces the first request
        self.assertEqual(c.receive(old), State.WAITING_FOR_PHONE)
        forged = dict(old, req_id=second["r"]["req_id"])
        self.assertEqual(c.receive(forged), State.WAITING_FOR_PHONE)  # signature covers the request
        self.assert_locked(c.vault)

    def test_phone_refuses_the_same_request_twice(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        request = self.coordinator(vault).start_phone(env.id, "Work")
        phone.handle(request)
        with self.assertRaises(PhoneRejected) as ctx:
            phone.handle(request)
        self.assertEqual(ctx.exception.code, "replay")


# 7. Aparelho não pareado falha.
class UnpairedDeviceTest(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        self.env = add_phone(vault, self.paired)
        self.vault = self.reopen(vault)

    def test_unpaired_phone_cannot_answer(self):
        stranger = ReferencePhone("Stranger", self.clock)
        stranger.desktops = dict(self.phone.desktops)  # knows the desktop, but is not in the envelope
        c = self.coordinator(self.vault)
        request = c.start_phone(self.env.id, "Work")
        redirected = {"r": dict(request["r"], phone_id=stranger.phone_id), "sig": request["sig"]}
        with self.assertRaises(PhoneRejected) as ctx:
            stranger.handle(redirected)
        self.assertEqual(ctx.exception.code, "bad-signature")  # the desktop signed another phone id
        real = self.phone.handle(c.start_phone(self.env.id, "Work"))
        stranger_answer = dict(real, phone_id=stranger.phone_id)
        self.assertEqual(c.receive(stranger_answer), State.WAITING_FOR_PHONE)  # ignored, cannot cancel
        self.assert_locked(self.vault)
        self.assertEqual(c.receive(real), State.UNLOCKED)  # the paired phone still gets through

    def test_a_box_too_deep_to_encode_is_ignored(self):
        # #755: Python 3.11's JSON encoder gives up one level before its decoder, so a box the link accepted can
        # raise RecursionError while the signature is checked. Ignored like a wrongly signed answer (U-T29).
        c = self.coordinator(self.vault)
        real = self.phone.handle(c.start_phone(self.env.id, "Work"))
        deep = dict(real, box={"c": [[[]]]})
        with mock.patch("nulavio_launcher.vault.phone.canonical", side_effect=RecursionError):
            self.assertEqual(c.receive(deep), State.WAITING_FOR_PHONE)
        self.assert_locked(self.vault)
        self.assertEqual(c.receive(real), State.UNLOCKED)  # the request stayed pending

    def test_phone_ignores_unpaired_desktop(self):
        other = DesktopIdentity.generate()
        vault, _, _ = self.new_vault("other.json")
        env = add_phone(vault, replace(self.paired, dsig_pk=other.sig_pk))  # an envelope that desktop could make
        request = PhoneUnlock(other, "Unknown desktop", self.clock).request(vault, env.id, "Work")
        with self.assertRaises(PhoneRejected) as ctx:
            self.phone.handle(request)
        self.assertEqual(ctx.exception.code, "unpaired-desktop")

    def test_revoked_phone_cannot_unlock(self):
        self.vault.unlock_password(PASSWORD)
        self.assertEqual(remove_phone(self.vault, self.phone.phone_id), 1)
        vault = self.reopen(self.vault)
        c = self.coordinator(vault)
        self.assertIsNone(c.start_phone(self.env.id, "Work"))
        self.assertEqual(c.error, "unpaired")
        self.assertEqual(vault.envelopes("phone"), [])


# Audit V3 (2026-11-10): one phone paired with two desktops. Desktop A has a copy of desktop B's
# vault.json and asks the phone for B's profile under harmless names.
class DesktopBindingTest(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.phone = self.pair_phone()  # paired with self.identity: desktop B, the victim
        self.attacker = DesktopIdentity.generate()
        pair(Pairing(self.attacker, "Desktop A", clock=self.clock), self.phone)
        vault, self.dek, _ = self.new_vault()
        self.env = add_phone(vault, self.paired)
        self.victim = self.reopen(vault)

    def forged_request(self, name: str = "Desktop B", expiry: int | None = None) -> dict:
        """What desktop A can sign: B's envelope fields from the copied vault.json, its own desktop id."""
        part = self.env.data
        request = {
            "v": 1,
            "req_id": b64e(os.urandom(16)),
            "op": "unlock-profile",
            "profile_id": self.victim.profile_id,
            "profile_name": "Banking",
            "desktop_id": self.attacker.desktop_id,
            "desktop_name": name,
            "envelope_id": self.env.id,
            "phone_id": part["phone_id"],
            "eph_pk": part["eph_pk"],
            "s_pk": b64e(self.session_pk),
            "expiry": int(self.clock()) + 60 if expiry is None else expiry,
        }
        return {"r": request, "sig": b64e(sodium.sign(self.attacker.sig_sk, request_signing_input(request)))}

    def test_another_desktops_request_yields_a_key_that_opens_nothing(self):
        session_sk, self.session_pk = sodium.x25519_keypair()
        forged = self.forged_request()
        response = self.phone.handle(forged)  # the phone answers its paired desktop A ...
        shared = sodium.x25519(session_sk, self.phone.kx_pk)
        rk = response_key(shared, sodium.hash32(canonical(forged["r"])))
        kek = unseal(rk, response["box"], forged["r"]["req_id"].encode())
        with self.assertRaises(VaultError):  # ... but with A's key in the derivation: B's envelope stays shut
            self.victim.unlock_kek(self.env.id, kek)
        self.assert_locked(self.victim)

    def test_the_phone_shows_the_name_it_paired_with(self):
        _, self.session_pk = sodium.x25519_keypair()
        shown = self.phone.check(self.forged_request(name="Desktop B"))
        self.assertEqual(shown["desktop_name"], "Desktop A")  # its own record, not the request's words

    def test_a_request_valid_for_too_long_is_refused(self):
        _, self.session_pk = sodium.x25519_keypair()
        with self.assertRaises(PhoneRejected) as ctx:
            self.phone.handle(self.forged_request(expiry=int(self.clock()) + 3600))
        self.assertEqual(ctx.exception.code, "bad-expiry")

    def test_the_desktop_will_not_ask_for_another_desktops_envelope(self):
        with self.assertRaises(ProtocolError) as ctx:
            PhoneUnlock(self.attacker, "Desktop A", self.clock).request(self.victim, self.env.id, "Banking")
        self.assertEqual(ctx.exception.code, "phone-needs-pairing")

    def test_the_rightful_desktop_still_unlocks(self):
        c = self.coordinator(self.victim)
        self.assertEqual(c.receive(self.phone.handle(c.start_phone(self.env.id, "Banking"))), State.UNLOCKED)
        self.assertEqual(bytes(self.victim.dek), self.dek)

    def test_an_envelope_for_a_phone_without_a_desktop_is_refused(self):
        with self.assertRaises(ProtocolError) as ctx:
            add_phone(self.victim, replace(self.paired, dsig_pk=b""))
        self.assertEqual(ctx.exception.code, "phone-needs-pairing")


# 8. Pareamento substituído falha.
class SubstitutedPairingTest(VaultTestCase):
    def test_substituted_desktop_key_in_the_qr(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        qr = pairing.invite()
        _, attacker_pk = sodium.ed25519_keypair()
        phone = ReferencePhone("Phone", self.clock)
        accept = pairing.on_hello(phone.scan(dict(qr, d=b64e(attacker_pk))))
        with self.assertRaises(PhoneRejected) as ctx:
            phone.on_accept(accept)
        self.assertEqual(ctx.exception.code, "bad-message")  # the desktop key is in the transcript
        self.assertEqual(phone.desktops, {})

    def test_substituted_exchange_key_in_the_qr(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        _, attacker_pk = sodium.x25519_keypair()
        hello = ReferencePhone("Phone", self.clock).scan(dict(pairing.invite(), k=b64e(attacker_pk)))
        with self.assertRaises(ProtocolError) as ctx:
            pairing.on_hello(hello)
        self.assertEqual(ctx.exception.code, "bad-message")
        self.assertEqual(pairing.state, "cancelled")

    def test_a_hello_or_confirmation_without_its_box_is_a_protocol_error(self):
        """Found by tests/fuzz/test_nv1.py (#149): a missing field ended the pairing with a KeyError."""
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        hello = ReferencePhone("Phone", self.clock).scan(pairing.invite())
        with self.assertRaises(ProtocolError):
            pairing.on_hello({k: v for k, v in hello.items() if k != "box"})
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        phone = ReferencePhone("Phone", self.clock)
        phone.on_accept(pairing.on_hello(phone.scan(pairing.invite())))
        confirm = phone.confirm()
        with self.assertRaises(ProtocolError):
            pairing.complete({k: v for k, v in confirm.items() if k != "box"}, True)

    def test_a_hello_whose_sealed_body_is_not_the_phones_keys_is_a_protocol_error(self):
        """Found by tests/fuzz/test_nv1.py (#149): only a holder of the QR secret can seal it, and still."""
        for body in ([], {"psig": 7}, {"pkx": "AAAA"}, "text", {"psig": "AAAA", "pkx": "AAAA"}):
            with self.subTest(body=body):
                pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
                invite = pairing.invite()
                pe_sk, pe_pk = sodium.x25519_keypair()
                shared = sodium.x25519(pe_sk, b64d(invite["k"]))
                k1 = nkdf(b64d(invite["s"]), "pair/k1", shared, invite["i"], b64d(invite["k"]), pe_pk)
                box = seal_json(k1, body, invite["i"].encode())
                with self.assertRaises(ProtocolError):
                    pairing.on_hello({"v": 2, "i": invite["i"], "pe": b64e(pe_pk), "box": box})
                self.assertEqual(pairing.state, "cancelled")

    def test_hello_without_the_qr_secret(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        guessed = dict(pairing.invite(), s=b64e(sodium.random_bytes(32)))
        with self.assertRaises(ProtocolError):
            pairing.on_hello(ReferencePhone("Guess", self.clock).scan(guessed))

    def test_copied_qr_raced_by_another_device(self):
        """Someone photographs the QR and answers first: the user's phone never shows the
        desktop's digits, the user says no, and nothing is stored."""
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        qr = pairing.invite()
        victim, attacker = ReferencePhone("Victim", self.clock), ReferencePhone("Attacker", self.clock)
        victim_hello = victim.scan(qr)
        attacker_digits = attacker.on_accept(pairing.on_hello(attacker.scan(qr)))
        self.assertEqual(attacker_digits, pairing.sas)  # only the attacker's screen matches
        with self.assertRaises(ProtocolError) as ctx:
            pairing.complete(attacker.confirm(), user_confirmed_sas=False)
        self.assertEqual(ctx.exception.code, "sas-mismatch")
        self.assertEqual(pairing.state, "cancelled")
        with self.assertRaises(ProtocolError):
            pairing.on_hello(victim_hello)

    def test_second_hello_on_the_same_invite(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        qr = pairing.invite()
        pairing.on_hello(ReferencePhone("One", self.clock).scan(qr))
        with self.assertRaises(ProtocolError) as ctx:
            pairing.on_hello(ReferencePhone("Two", self.clock).scan(qr))
        self.assertEqual(ctx.exception.code, "bad-state")

    def test_the_desktops_digits_are_not_known_before_the_hello(self):
        """U-T7: the desktop's 6 digits depend on a value it keeps until the hello is in. `copy` holds what the
        sender of a hello holds (what the QR shows, and the exchange result, which X25519 gives the same from either
        side), but not the desktop's nonce."""
        for _ in range(3):
            real = Pairing(self.identity, "Test desktop", clock=self.clock)
            copy = Pairing(self.identity, "Test desktop", clock=self.clock)
            for name, value in vars(real).items():
                if name != "nonce":
                    setattr(copy, name, bytearray(value) if isinstance(value, bytearray) else value)
            hello = ReferencePhone("Phone", self.clock).scan(real.invite())
            copy.on_hello(dict(hello))
            real.on_hello(dict(hello))
            self.assertNotEqual(copy.sas, real.sas)

    def test_the_nonce_is_not_in_the_qr(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        shown = canonical(pairing.invite())
        self.assertNotIn(b64e(pairing.nonce).encode(), shown)
        self.assertEqual(pairing.invite()["c"], b64e(pairing_commitment(pairing.invite_id, pairing.nonce)))

    def test_the_phone_refuses_a_nonce_the_qr_did_not_commit_to(self):
        """A desktop (or someone answering for one) that picks its nonce after the hello gets no digits shown."""
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        qr = pairing.invite()
        phone = ReferencePhone("Phone", self.clock)
        hello = phone.scan(qr)
        pairing.nonce = sodium.random_bytes(32)  # chosen after the QR was shown
        with self.assertRaises(PhoneRejected) as ctx:
            phone.on_accept(pairing.on_hello(hello))
        self.assertEqual(ctx.exception.code, "bad-commitment")
        self.assertEqual(phone.desktops, {})

    def test_the_phone_refuses_another_pairing_version(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        qr = pairing.invite()
        without = {k: v for k, v in qr.items() if k != "c"}
        for shown, code in ((dict(without, v=1), "unsupported-version"), (dict(qr, v=1), "unsupported-version"),
                            (dict(qr, v=3), "unsupported-version"), (without, "bad-message")):  # fmt: skip
            with self.subTest(shown=shown), self.assertRaises(PhoneRejected) as ctx:
                ReferencePhone("Phone", self.clock).scan(shown)
            self.assertEqual(ctx.exception.code, code)

    def test_the_desktop_refuses_a_hello_of_another_version(self):
        for version in (None, 1, 3):
            pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
            hello = ReferencePhone("Phone", self.clock).scan(pairing.invite())
            hello = {k: v for k, v in hello.items() if k != "v"} if version is None else dict(hello, v=version)
            with self.subTest(version=version), self.assertRaises(ProtocolError) as ctx:
                pairing.on_hello(hello)
            self.assertEqual(ctx.exception.code, "unsupported-version")
            self.assertEqual(pairing.state, "cancelled")  # no fallback, and the invite is spent
            self.assertIsNone(pairing.sas)

    def test_confirmation_signed_by_another_key(self):
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        phone = ReferencePhone("Phone", self.clock)
        phone.on_accept(pairing.on_hello(phone.scan(pairing.invite())))
        phone.sig_sk, _ = sodium.ed25519_keypair()  # a different key signs the confirmation
        with self.assertRaises(ProtocolError) as ctx:
            pairing.complete(phone.confirm(), True)
        self.assertEqual(ctx.exception.code, "bad-signature")


# #649: the last line of a pairing ("paired") or of an unlock ("ok") was bare, so whoever could write it made the
# phone record a pairing the user refused on the computer, or say "unlocked" after a failed mount. It is now sealed
# under a key of the session, bound to its transcript (or request) and to the outcome, and versioned.
class FinalStatusTest(VaultTestCase):
    def confirmed(self) -> tuple[Pairing, ReferencePhone]:
        pairing = Pairing(self.identity, "Test desktop", clock=self.clock)
        phone = ReferencePhone("Phone", self.clock)
        phone.on_accept(pairing.on_hello(phone.scan(pairing.invite())))
        pairing.complete(phone.confirm(), user_confirmed_sas=True)
        return pairing, phone

    def test_the_phone_records_the_desktop_only_once_the_sealed_paired_is_in(self):
        pairing, phone = self.confirmed()
        self.assertEqual(phone.desktops, {})  # confirming is not being paired
        message = pairing.paired_message()
        self.assertEqual((message["t"], message["v"]), ("paired", 1))
        phone.on_paired(message)
        self.assertEqual(list(phone.desktops), [self.identity.desktop_id])
        with self.assertRaises(ProtocolError) as ctx:  # one message per pairing: its key is wiped once sealed
            pairing.paired_message()
        self.assertEqual(ctx.exception.code, "bad-state")

    def test_a_bare_or_altered_paired_records_nothing(self):
        other, _ = self.confirmed()
        foreign = other.paired_message()  # sealed by this desktop, for another pairing
        for name, change, code in (
            ("bare", lambda m: {"t": "paired"}, "unsupported-version"),
            ("no version", lambda m: {k: v for k, v in m.items() if k != "v"}, "unsupported-version"),
            ("another version", lambda m: dict(m, v=2), "unsupported-version"),
            ("no box", lambda m: {k: v for k, v in m.items() if k != "box"}, "bad-status"),
            ("altered box", lambda m: dict(m, box=dict(m["box"], c=flip(m["box"]["c"]))), "bad-status"),
            ("another pairing's", lambda m: foreign, "bad-status"),
            ("another outcome", lambda m: dict(m, t="ok"), "bad-status"),
        ):
            with self.subTest(name):
                pairing, phone = self.confirmed()
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_paired(change(pairing.paired_message()))
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(phone.desktops, {})

    # The body must read as the status body, as Nv1.openStatus compares it: `true` and `1.0` are not the version 1.
    LOOSE_VERSIONS = (("true", True), ("1.0", 1.0))

    # The status body in an encoding Json.java does not read: only UTF-8, with no byte order mark (#1498).
    @staticmethod
    def foreign_encodings(body: dict) -> tuple[tuple[str, bytes], ...]:
        text = json.dumps(body, separators=(",", ":"), sort_keys=True)
        return (("UTF-8 with a byte order mark", b"\xef\xbb\xbf" + text.encode()), ("UTF-16", text.encode("utf-16")),
                ("UTF-16 with no byte order mark", text.encode("utf-16-le")), ("UTF-32", text.encode("utf-32")))  # fmt: skip

    def test_a_sealed_body_is_read_only_as_utf_8(self):
        key, ad = bytes(sodium.random_bytes(32)), b"nv1-test"
        body = {"t": "paired", "v": 1}
        self.assertEqual(unseal_json(key, seal(key, canonical(body), ad), ad), body)
        for name, plain in self.foreign_encodings(body):
            with self.subTest(name):
                with self.assertRaises(ProtocolError) as ctx:
                    unseal_json(key, seal(key, plain, ad), ad)
                self.assertEqual(ctx.exception.code, "bad-message")

    def test_a_paired_sealed_in_another_encoding_records_nothing(self):
        for name, plain in self.foreign_encodings({"t": "paired", "v": 1}):
            with self.subTest(name):
                pairing, phone = self.confirmed()
                box = seal(bytes(pairing._status_key), plain, pairing.invite_id.encode())
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_paired({"t": "paired", "v": 1, "box": box})
                self.assertEqual(ctx.exception.code, "bad-status")
                self.assertEqual(phone.desktops, {})

    def test_an_ok_sealed_in_another_encoding_is_not_a_success(self):
        for name, plain in self.foreign_encodings({"t": "ok", "v": 1}):
            with self.subTest(name):
                unlock, phone, request, _ = self.unlocked()
                req_id = request["r"]["req_id"]
                box = seal(bytes(unlock.status[req_id]), plain, req_id.encode())
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_unlocked({"t": "ok", "v": 1, "box": box})
                self.assertEqual(ctx.exception.code, "bad-status")

    def test_a_paired_sealed_with_a_loose_version_records_nothing(self):
        for name, version in self.LOOSE_VERSIONS:
            with self.subTest(name):
                pairing, phone = self.confirmed()
                key = bytes(pairing._status_key)
                box = seal_json(key, {"t": "paired", "v": version}, pairing.invite_id.encode())
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_paired({"t": "paired", "v": 1, "box": box})
                self.assertEqual(ctx.exception.code, "bad-status")
                self.assertEqual(phone.desktops, {})

    def test_an_ok_sealed_with_a_loose_version_is_not_a_success(self):
        for name, version in self.LOOSE_VERSIONS:
            with self.subTest(name):
                unlock, phone, request, _ = self.unlocked()
                req_id = request["r"]["req_id"]
                key = bytes(unlock.status[req_id])
                box = seal_json(key, {"t": "ok", "v": version}, req_id.encode())
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_unlocked({"t": "ok", "v": 1, "box": box})
                self.assertEqual(ctx.exception.code, "bad-status")
                with self.assertRaises(PhoneRejected):  # and the real one cannot follow it
                    phone.on_unlocked(unlock.unlocked_message(req_id))

    def test_an_error_after_the_confirmation_records_nothing(self):
        _pairing, phone = self.confirmed()
        with self.assertRaises(PhoneRejected) as ctx:
            phone.on_paired({"t": "error", "code": "sas-mismatch"})
        self.assertEqual(ctx.exception.code, "sas-mismatch")
        self.assertEqual(phone.desktops, {})

    def unlocked(self) -> tuple[PhoneUnlock, ReferencePhone, dict, dict]:
        phone = self.pair_phone()
        vault, _, _ = self.new_vault(f"vault-{len(list(self.dir.glob('vault-*.json')))}.json")
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        unlock = PhoneUnlock(self.identity, "Test desktop", self.clock)
        request = unlock.request(vault, env.id, "Work")
        response = phone.handle(request)
        _, kek = unlock.accept(response)
        vault.unlock_kek(env.id, kek)
        sodium.memzero(kek)
        return unlock, phone, request, response

    def test_the_phone_says_unlocked_only_for_the_sealed_ok(self):
        unlock, phone, request, _ = self.unlocked()
        message = unlock.unlocked_message(request["r"]["req_id"])
        self.assertEqual((message["t"], message["v"]), ("ok", 1))
        self.assertTrue(phone.on_unlocked(message))
        with self.assertRaises(ProtocolError) as ctx:
            unlock.unlocked_message(request["r"]["req_id"])
        self.assertEqual(ctx.exception.code, "bad-state")

    def test_a_bare_or_altered_ok_is_not_a_success(self):
        earlier, _, earlier_request, _ = self.unlocked()
        foreign = earlier.unlocked_message(earlier_request["r"]["req_id"])  # sealed by this desktop, for another request
        for name, change, code in (
            ("bare", lambda m, r: {"t": "ok"}, "unsupported-version"),
            ("no version", lambda m, r: {k: v for k, v in m.items() if k != "v"}, "unsupported-version"),
            ("another version", lambda m, r: dict(m, v=2), "unsupported-version"),
            ("no box", lambda m, r: {k: v for k, v in m.items() if k != "box"}, "bad-status"),
            ("altered box", lambda m, r: dict(m, box=dict(m["box"], c=flip(m["box"]["c"]))), "bad-status"),
            ("the phone's own box", lambda m, r: dict(m, box=r["box"]), "bad-status"),
            ("another request's", lambda m, r: foreign, "bad-status"),
            ("another outcome", lambda m, r: dict(m, t="paired"), "bad-status"),
        ):
            with self.subTest(name):
                unlock, phone, request, response = self.unlocked()
                message = unlock.unlocked_message(request["r"]["req_id"])
                with self.assertRaises(PhoneRejected) as ctx:
                    phone.on_unlocked(change(message, response))
                self.assertEqual(ctx.exception.code, code)
                with self.assertRaises(PhoneRejected):  # and the real one cannot follow it
                    phone.on_unlocked(message)

    def test_no_status_for_a_refused_or_failed_unlock(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        unlock = PhoneUnlock(self.identity, "Test desktop", self.clock)
        request = unlock.request(self.reopen(vault), env.id, "Work")
        with self.assertRaises(ProtocolError):
            unlock.accept(phone.handle(request, approve=False))
        with self.assertRaises(ProtocolError) as ctx:
            unlock.unlocked_message(request["r"]["req_id"])
        self.assertEqual(ctx.exception.code, "bad-state")
        with self.assertRaises(PhoneRejected) as ctx:  # a declined request leaves no line to wait for
            phone.on_unlocked({"t": "ok"})
        self.assertEqual(ctx.exception.code, "bad-state")

    def test_the_status_key_is_wiped_when_the_unlock_is_given_up(self):
        unlock, _, request, _ = self.unlocked()
        key = unlock.status[request["r"]["req_id"]]
        unlock.forget_status()
        self.assertEqual(bytes(key), bytes(len(key)))
        with self.assertRaises(ProtocolError):
            unlock.unlocked_message(request["r"]["req_id"])


def flip(text: str) -> str:
    """The same base64url text with its first character changed."""
    return ("B" if text[0] == "A" else "A") + text[1:]


# 9. Cancelamento falha de modo seguro.
class CancelTest(VaultTestCase):
    def test_answer_after_cancel_is_useless(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        c = self.coordinator(vault)
        request = c.start_phone(env.id, "Work")
        session_key = c.phone.pending[request["r"]["req_id"]].session_sk
        self.assertEqual(c.cancel(), State.CANCELLED)
        self.assertEqual(bytes(session_key), bytes(32))  # wiped
        self.assertEqual(c.receive(phone.handle(request)), State.CANCELLED)
        with self.assertRaises(ProtocolError) as ctx:
            c.phone.accept({"req_id": request["r"]["req_id"]})
        self.assertEqual(ctx.exception.code, "replay")
        self.assert_locked(vault)

    def test_user_declines_on_the_phone(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        request = c.start_phone(env.id, "Work")
        self.assertEqual(c.receive(phone.handle(request, approve=False)), State.CANCELLED)
        self.assertEqual(c.error, "declined")
        self.assert_locked(c.vault)


# 10. Rede indisponível oferece método alternativo.
class NetworkUnavailableTest(VaultTestCase):
    def test_alternatives_are_offered_not_used(self):
        self.pair_phone()
        vault, _, _ = self.new_vault(recovery=True)
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault), Loopback(reachable=False))
        self.assertIsNone(c.start_phone(env.id, "Work"))
        self.assertEqual(c.state, State.DEVICE_UNAVAILABLE)
        self.assertEqual(sorted(m["method"] for m in c.alternatives), ["password", "recovery-code"])
        self.assert_locked(c.vault)  # nothing was tried on the user's behalf
        self.assertEqual(c.unlock_password(PASSWORD), State.UNLOCKED)

    def test_only_recovery_left(self):
        self.pair_phone()
        vault, _, _ = self.new_vault(password=False, recovery=True)
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault), Loopback(reachable=False))
        c.start_phone(env.id, "Work")
        self.assertEqual(c.state, State.RECOVERY_REQUIRED)
        self.assertEqual([m["method"] for m in c.alternatives], ["recovery-code"])


# 11. Segundo aparelho recupera perfil.
class SecondPhoneTest(VaultTestCase):
    def test_second_phone_after_losing_the_first(self):
        first = self.pair_phone("First")
        first_paired = self.paired
        second = self.pair_phone("Second")
        vault, dek, _ = self.new_vault()
        add_phone(vault, first_paired)
        env2 = add_phone(vault, self.paired)
        remove_phone(vault, first.phone_id)  # first phone lost
        vault = self.reopen(vault)
        c = self.coordinator(vault)
        self.assertEqual(c.receive(second.handle(c.start_phone(env2.id, "Work"))), State.UNLOCKED)
        self.assertEqual(bytes(vault.dek), dek)
        self.assertEqual([e.label for e in vault.envelopes("phone")], ["Second"])


# 12. Recovery code funciona.
class RecoveryCodeTest(VaultTestCase):
    def test_code_unlocks_in_any_reasonable_spelling(self):
        vault, dek, code = self.new_vault(recovery=True)
        vault = self.reopen(vault)
        self.assertRegex(code, r"^([0-9A-HJKMNP-TV-Z]{4}-){6}[0-9A-HJKMNP-TV-Z]{4}$")
        vault.unlock_recovery_code(code.lower().replace("-", " ").replace("0", "o"))
        self.assertEqual(bytes(vault.dek), dek)

    def test_replaced_code_no_longer_works(self):
        vault, _, old = self.new_vault(recovery=True)
        new = vault.replace_recovery_code(FAST)
        vault = self.reopen(vault)
        vault.unlock_recovery_code(new)  # the new code, typed back, confirms the replacement
        vault.confirm_recovery_code()
        vault = self.reopen(vault)
        with self.assertRaises(VaultError):
            vault.unlock_recovery_code(old)
        vault.unlock_recovery_code(new)
        self.assertEqual(len(vault.envelopes("recovery-code")), 1)
        self.assertIsNone(vault.pending_recovery_code())

    # #187: the new code exists only on the screen that shows it. Until it is typed back, the old
    # code still opens the profile, so a replacement cut short never leaves only an unseen code.

    def test_the_old_code_works_until_the_new_one_is_confirmed(self):
        vault, dek, old = self.new_vault(recovery=True)
        new = vault.replace_recovery_code(FAST)
        for code in (old, new):
            vault = self.reopen(vault)
            with self.subTest(code="old" if code == old else "new"):
                vault.unlock_recovery_code(code)
                self.assertEqual(bytes(vault.dek), dek)

    def test_only_the_new_code_confirms_a_replacement(self):
        vault, _, old = self.new_vault(recovery=True)
        vault.replace_recovery_code(FAST)
        for unlock in (lambda v: v.unlock_recovery_code(old), lambda v: v.unlock_password(PASSWORD)):
            vault = self.reopen(vault)
            unlock(vault)
            with self.assertRaises(VaultError) as ctx:
                vault.confirm_recovery_code()
            self.assertEqual(ctx.exception.code, "wrong-secret")
            self.assertEqual(len(vault.envelopes("recovery-code")), 2)

    def test_an_unconfirmed_replacement_is_finished_by_an_unlock_with_the_new_code(self):
        vault, _, old = self.new_vault(recovery=True)
        new = vault.replace_recovery_code(FAST)
        vault = self.reopen(vault)
        vault.unlock_recovery_code(new)
        self.assertEqual(vault.settle_recovery_code(), "finished")
        vault = self.reopen(vault)
        with self.assertRaises(VaultError):
            vault.unlock_recovery_code(old)
        vault.unlock_recovery_code(new)

    def test_an_unconfirmed_replacement_is_undone_by_any_other_unlock(self):
        for unlock in ("old", "password"):
            with self.subTest(unlock=unlock):
                vault, _, old = self.new_vault(name=f"{unlock}.json", recovery=True)
                new = vault.replace_recovery_code(FAST)
                vault = self.reopen(vault)
                vault.unlock_recovery_code(old) if unlock == "old" else vault.unlock_password(PASSWORD)
                self.assertEqual(vault.settle_recovery_code(), "undone")
                vault = self.reopen(vault)
                with self.assertRaises(VaultError):
                    vault.unlock_recovery_code(new)
                vault.unlock_recovery_code(old)
                self.assertIsNone(vault.settle_recovery_code())  # nothing left to settle

    def test_a_second_replacement_drops_the_unconfirmed_code_and_keeps_the_confirmed_one(self):
        vault, _, old = self.new_vault(recovery=True)
        first = vault.replace_recovery_code(FAST)
        second = vault.replace_recovery_code(FAST)
        self.assertEqual(len(vault.envelopes("recovery-code")), 2)
        vault = self.reopen(vault)
        with self.assertRaises(VaultError):
            vault.unlock_recovery_code(first)
        vault.unlock_recovery_code(old)
        vault = self.reopen(vault)
        vault.unlock_recovery_code(second)
        vault.confirm_recovery_code()
        vault = self.reopen(vault)
        with self.assertRaises(VaultError):
            vault.unlock_recovery_code(old)

    def test_removing_the_new_code_withdraws_the_replacement(self):
        vault, _, old = self.new_vault(recovery=True)
        old_id = vault.envelopes("recovery-code")[0].id
        new = vault.replace_recovery_code(FAST)
        vault.remove(vault.pending_recovery_code()["new"])
        self.assertIsNone(vault.pending_recovery_code())
        self.assertEqual([e.id for e in vault.envelopes("recovery-code")], [old_id])
        vault = self.reopen(vault)
        with self.assertRaises(VaultError):
            vault.unlock_recovery_code(new)
        vault.unlock_recovery_code(old)

    def test_the_code_being_replaced_cannot_be_removed(self):
        # Review of #187: removing it left the new code, never typed back, as the only way in.
        for others in (True, False):
            with self.subTest(password=others):
                vault, _, old = self.new_vault(name=f"{others}.json", password=others, recovery=True)
                old_id = vault.envelopes("recovery-code")[0].id
                vault.replace_recovery_code(FAST)
                with self.assertRaises(VaultError) as ctx:
                    vault.remove(old_id)
                self.assertEqual(ctx.exception.code, "replacement-pending")
                vault = self.reopen(vault)
                vault.unlock_recovery_code(old)

    def test_a_code_not_typed_back_is_not_counted_as_a_way_in(self):
        vault, _, old = self.new_vault(recovery=True)
        password_id = vault.envelopes("password")[0].id
        vault.replace_recovery_code(FAST)
        new_id = vault.pending_recovery_code()["new"]
        vault.remove(password_id)  # the old code is still there: allowed
        vault.remove(new_id)  # and the new one may be withdrawn, leaving the old one
        self.assertEqual([e.method for e in vault.envelopes()], ["recovery-code"])
        with self.assertRaises(VaultError) as ctx:
            vault.remove(vault.envelopes()[0].id)
        self.assertEqual(ctx.exception.code, "last-method")
        vault = self.reopen(vault)
        vault.unlock_recovery_code(old)

    def test_a_first_recovery_code_is_confirmed_by_typing_it_back(self):
        # Review of #187: a profile with no recovery code left has nothing to replace; its new code is not held
        # back, and typing it back confirms it instead of answering "not-found".
        vault, _, _ = self.new_vault(recovery=False)
        new = vault.replace_recovery_code(FAST)
        self.assertIsNone(vault.pending_recovery_code())
        vault = self.reopen(vault)
        vault.unlock_recovery_code(new)
        vault.confirm_recovery_code()
        vault = self.reopen(vault)
        vault.unlock_password(PASSWORD)
        with self.assertRaises(VaultError) as ctx:
            vault.confirm_recovery_code()  # a password is not a code waiting to be confirmed
        self.assertEqual(ctx.exception.code, "not-found")

    def test_codes_are_unique_and_high_entropy(self):
        from nulavio_launcher.vault.core import RECOVERY_GROUP_LEN, RECOVERY_GROUPS, new_recovery_code

        self.assertGreaterEqual(RECOVERY_GROUPS * RECOVERY_GROUP_LEN * 5, 128)
        self.assertEqual(len({new_recovery_code() for _ in range(200)}), 200)


# 13. PIN/biometria indisponíveis têm tratamento claro.
class BiometricUnavailableTest(VaultTestCase):
    def check(self, biometric: str, expected_state: State, expected_error: str):
        phone = self.pair_phone()
        phone.biometric = biometric
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        self.assertEqual(c.receive(phone.handle(c.start_phone(env.id, "Work"))), expected_state)
        self.assertEqual(c.error, expected_error)
        self.assertEqual([m["method"] for m in c.alternatives], ["password", "phone"])
        self.assert_locked(c.vault)

    def test_biometrics_not_set_up(self):
        self.check("unavailable", State.DEVICE_UNAVAILABLE, "biometric-unavailable")

    def test_biometrics_locked_out(self):
        self.check("locked", State.DEVICE_UNAVAILABLE, "device-locked")

    def test_unknown_phone_error_is_not_trusted(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        request = c.start_phone(env.id, "Work")
        response = phone._signed(request["r"], sodium.hash32(canonical(request["r"])), {"error": "<script>"}, error=True)
        self.assertEqual(c.receive(response), State.ERROR)
        self.assertEqual(c.error, "phone-error")


# 14. Dados permanecem recuperáveis após atualização.
class UpgradeTest(VaultTestCase):
    def setUp(self):
        super().setUp()
        shutil.copytree(FIXTURE, self.dir / "fixture")
        self.secrets = json.loads((FIXTURE / "test-secrets.json").read_text())

    def test_v1_fixture_unlocks_with_every_method(self):
        path = self.dir / "fixture" / "vault.json"
        vault = Vault.load(path)
        vault.unlock_password(self.secrets["password"])
        self.assertEqual(b64e(sodium.hash32(bytes(vault.dek))), self.secrets["dek_hash"])
        self.assertFalse(vault.tampered)
        vault.lock()
        vault.unlock_recovery_code(self.secrets["recovery_code"])
        self.assertEqual(b64e(sodium.hash32(bytes(vault.dek))), self.secrets["dek_hash"])
        vault.lock()
        # Its phone envelope predates desktop binding (audit V3): the phone could no longer open it, so the
        # desktop asks to pair the phone again instead of sending a request.
        identity = DesktopIdentity.load_or_create(self.dir / "fixture" / "desktop.json")
        c = Coordinator(vault, phone=PhoneUnlock(identity, "Fixture desktop", self.clock), transport=Loopback(), clock=self.clock)
        env = vault.envelopes("phone")[0]
        self.assertIsNone(c.start_phone(env.id, "Fixture"))
        self.assertEqual(c.error, "phone-needs-pairing")
        self.assert_locked(vault)

    def test_newer_format_is_refused_not_downgraded(self):
        path = self.dir / "fixture" / "vault.json"
        shutil.copy2(path, path.with_suffix(".json.bak"))
        meta = json.loads(path.read_text())
        meta["version"] = 2
        path.write_text(json.dumps(meta))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(path)
        self.assertEqual(ctx.exception.code, "unsupported-version")

    def test_damaged_file_falls_back_to_backup(self):
        path = self.dir / "fixture" / "vault.json"
        shutil.copy2(path, path.with_suffix(".json.bak"))
        path.write_text('{"format": "nulavio-vault", "version": 1, "suite": "nv1", "profile_id": "x"')  # cut short
        vault = Vault.load(path)
        self.assertTrue(vault.from_backup)
        vault.unlock_password(self.secrets["password"])
        self.assertTrue(vault.unlocked)

    def test_an_envelope_with_fields_of_the_wrong_kind_is_refused_as_unreadable(self):
        # #972: a key file put back by hand or damaged, whose envelope has an unknown method or an id that is not a
        # string, loaded, and `vault status` then ended in a KeyError or TypeError instead of the Vault's message.
        damages = {
            "unknown method": ("method", "fingerprint"),
            "method a list": ("method", ["password"]),
            "id a list": ("id", ["a", "b"]),
            "id a number": ("id", 7),
            "nonce null": ("nonce", None),
            "ct a number": ("ct", 3),
            "created a list": ("created", []),
            "data a list": ("data", []),
            "label a number": ("label", 1),
        }
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        for name, (field, value) in damages.items():
            with self.subTest(name):
                meta = json.loads(json.dumps(good))
                meta["envelopes"][1][field] = value
                vault.path.write_text(json.dumps(meta))
                backup.write_text(json.dumps(meta))
                with self.assertRaises(VaultError) as ctx:
                    Vault.load(vault.path)
                self.assertEqual(ctx.exception.code, "unreadable")
                # A good copy beside it is used, as for any damaged key file.
                backup.write_text(json.dumps(good))
                kept = Vault.load(vault.path)
                self.assertTrue(kept.from_backup)
                self.assertEqual(kept.protection_states(), ["password_protected"])
                self.assertIsNone(kept.pending_recovery_code())

    def test_a_pending_replacement_with_an_id_that_is_not_a_string_is_not_pending(self):
        vault, _, _ = self.new_vault(recovery=True)
        vault.replace_recovery_code(FAST)
        vault.meta["pending_recovery"]["new"] = [vault.meta["pending_recovery"]["new"]]
        self.assertIsNone(vault.pending_recovery_code())

    def test_a_damaged_replacement_record_reads_as_damaged_not_as_no_replacement(self):
        # #972 review: read as "no replacement", the new code (shown to nobody, maybe) would be listed and counted as
        # a way in, and removing the old one allowed. The key file is damaged: a good copy is used, or "unreadable".
        vault, _, _ = self.new_vault(recovery=True)
        vault.replace_recovery_code(FAST)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        damages = {
            "new a list": ("new", [good["pending_recovery"]["new"]]),
            "old a string": ("old", "x"),
            "old ids numbers": ("old", [1]),
            # Round 2: Nulavio never writes null there (it takes the record away), so a null is damage too.
            "the record null": (None, None),
        }
        for name, (field, value) in damages.items():
            with self.subTest(name):
                meta = json.loads(json.dumps(good))
                if field is None:
                    meta["pending_recovery"] = value
                else:
                    meta["pending_recovery"][field] = value
                vault.path.write_text(json.dumps(meta))
                backup.write_text(json.dumps(meta))
                with self.assertRaises(VaultError) as ctx:
                    Vault.load(vault.path)
                self.assertEqual(ctx.exception.code, "unreadable")
                backup.write_text(json.dumps(good))
                kept = Vault.load(vault.path)
                self.assertTrue(kept.from_backup)
                self.assertEqual(kept.pending_recovery_code(), good["pending_recovery"])

    def test_a_damaged_key_file_never_falls_back_to_an_older_backup(self):
        # #972 review: versions up to 160.0-0.1 kept the previous file as the .bak, with methods since removed. A
        # vault.json that now reads as damaged (a label that is a number) must not bring that copy back as current.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        older = vault.path.read_text()
        vault.remove(vault.envelopes("recovery-code")[0].id)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"][0]["label"] = 1
        vault.path.write_text(json.dumps(meta))
        backup = vault.path.with_suffix(".json.bak")
        backup.write_text(older)
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(ctx.exception.code, "unreadable")
        self.assertTrue(backup.exists())  # left for the person, as any damaged key file's copy

    def test_a_damaged_key_file_never_falls_back_to_another_profiles_copy(self):
        # #972 review, round 3: with another profile's key file put back as the .bak, a vault.json that now reads as
        # damaged (a label that is a number) showed that profile's methods under this one's name. On `main` the label
        # alone did not make the loader switch files. A damaged vault.json that still names its profile keeps a copy
        # of that profile only.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        other, _, _ = self.new_vault("other.json", recovery=True)
        for _ in range(3):
            other.save()  # a newer generation than this profile's: no generation check turns it away
        backup = vault.path.with_suffix(".json.bak")
        good = json.loads(vault.path.read_text())
        damages = {
            "a label that is a number": lambda e: e.update(label=1),
            "an envelope without its id": lambda e: e.pop("id"),
        }
        for name, damage in damages.items():
            with self.subTest(name):
                meta = json.loads(json.dumps(good))
                damage(meta["envelopes"][0])
                vault.path.write_text(json.dumps(meta))
                backup.write_text(other.path.read_text())
                with self.assertRaises(VaultError) as ctx:
                    Vault.load(vault.path)
                self.assertEqual(ctx.exception.code, "unreadable")
                # Its own good copy is still used.
                backup.write_text(json.dumps(good))
                kept = Vault.load(vault.path)
                self.assertTrue(kept.from_backup)
                self.assertEqual(kept.profile_id, vault.profile_id)

    def test_a_generation_that_reads_as_infinity_is_an_unknown_generation(self):
        # #972 review, round 2: JSON 1e309 decodes as infinity, and int() of it raised OverflowError, which no caller
        # catches: `nulavio vault status` stopped before the healthy profiles. It is a generation nobody can compare.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")

        def damaged(generation: str) -> str:
            meta = json.loads(json.dumps(good))
            meta["envelopes"][0]["label"] = 1
            meta["generation"] = "GEN"
            return json.dumps(meta).replace('"GEN"', generation)

        with self.subTest("the damaged vault.json's"):
            # Unknown, as when vault.json does not parse: its good copy is used.
            vault.path.write_text(damaged("1e309"))
            backup.write_text(json.dumps(good))
            self.assertTrue(Vault.load(vault.path).from_backup)
        with self.subTest("the copy's"):
            # Not newer than the damaged vault.json, so never shown as the profile's methods.
            vault.path.write_text(damaged(str(good["generation"])))
            backup.write_text(json.dumps(good).replace(f'"generation": {good["generation"]}', '"generation": 1e309'))
            self.assertIn("1e309", backup.read_text())
            with self.assertRaises(VaultError) as ctx:
                Vault.load(vault.path)
            self.assertEqual(ctx.exception.code, "unreadable")

    def test_two_envelopes_with_one_id_are_refused_as_unreadable(self):
        # #1022: a key file put back by hand or damaged, with two envelopes of one id, loaded; removing one then took
        # both away, and an unlock by that id tried only the first. Nulavio never writes it: a good copy, or unreadable.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        meta = json.loads(json.dumps(good))
        meta["envelopes"][1]["id"] = meta["envelopes"][0]["id"]
        vault.path.write_text(json.dumps(meta))
        backup.write_text(json.dumps(meta))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(ctx.exception.code, "unreadable")
        backup.write_text(json.dumps(good))
        kept = Vault.load(vault.path)
        self.assertTrue(kept.from_backup)
        self.assertEqual(len({e.id for e in kept.envelopes()}), 2)

    def test_add_kek_refuses_an_id_that_an_envelope_already_has(self):
        # #1027 review round 3: add_kek takes the caller's id. One already in the key file was appended, and save()
        # wrote both files with two envelopes of one id, which load refuses as unreadable: the profile no longer
        # opened, not even with its password. The id is refused before anything changes.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        before = json.loads(json.dumps(vault.meta))
        existing = vault.envelopes()[0].id
        kek = bytes(range(32))
        for method in ("os-keyring", "phone", "combined"):
            with self.subTest(method):
                with self.assertRaises(VaultError) as ctx:
                    vault.add_kek(method, kek, {}, "copy", existing)
                self.assertEqual(ctx.exception.code, "duplicate-id")
                self.assertEqual(vault.meta, before)
        added = vault.add_kek("os-keyring", kek, {}, "new")
        self.assertNotEqual(added.id, existing)
        vault.save()
        vault.lock()
        loaded = Vault.load(vault.path)
        self.assertFalse(loaded.from_backup)
        loaded.unlock_password(PASSWORD)
        self.assertEqual(len({e.id for e in loaded.envelopes()}), 3)

    def test_a_generation_that_is_not_a_whole_number_is_refused_as_unreadable(self):
        # #1022: save() writes a whole number there. Anything else loaded, and the next save() either ended in a
        # traceback (ValueError for "x", TypeError for null or a list, OverflowError for 1e309) or counted on from a
        # value nobody wrote (2.5, "2", true, -1).
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        for value in ("2.5", "2.0", '"2"', '"x"', "true", "null", "-1", "1e309", "[2]"):
            with self.subTest(value):
                meta = json.loads(json.dumps(good))
                meta["generation"] = "GEN"
                damaged = json.dumps(meta).replace('"GEN"', value)
                vault.path.write_text(damaged)
                backup.write_text(damaged)
                with self.assertRaises(VaultError) as ctx:
                    Vault.load(vault.path)
                self.assertEqual(ctx.exception.code, "unreadable")
                backup.write_text(json.dumps(good))
                kept = Vault.load(vault.path)
                self.assertTrue(kept.from_backup)
                self.assertEqual(kept.meta["generation"], good["generation"])
        # A key file Nulavio wrote, and one from before the counter (no generation yet), still load as themselves.
        vault.path.write_text(json.dumps(good))
        self.assertFalse(Vault.load(vault.path).from_backup)
        first = {k: v for k, v in good.items() if k != "generation"}
        vault.path.write_text(json.dumps(first))
        self.assertFalse(Vault.load(vault.path).from_backup)

    def test_a_damaged_key_file_with_a_fractional_generation_falls_back_to_its_copy(self):
        # #1022, from the #972 review round 3: a generation-1 vault.json damaged (a label that is a number) and with
        # generation 2.5 was read as generation 2, so its intact generation-1 copy was turned away as older, and the
        # profile read as unreadable. 2.5 is no counter Nulavio wrote: unknown, as for a vault.json that does not
        # parse. A whole number stays a generation to compare with: 2 still turns that copy away.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        self.assertEqual(good["generation"], 1)
        backup = vault.path.with_suffix(".json.bak")

        def damaged(generation: str) -> str:
            meta = json.loads(json.dumps(good))
            meta["envelopes"][0]["label"] = 1
            meta["generation"] = "GEN"
            return json.dumps(meta).replace('"GEN"', generation)

        backup.write_text(json.dumps(good))
        vault.path.write_text(damaged("2.5"))
        kept = Vault.load(vault.path)
        self.assertTrue(kept.from_backup)
        self.assertEqual(kept.meta["generation"], 1)
        vault.path.write_text(damaged("2"))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(ctx.exception.code, "unreadable")

    def test_an_infinite_generation_on_both_files_is_refused_as_unreadable(self):
        # #1022, from the #972 review round 3: a damaged vault.json with generation 1e309 has an unknown generation, so
        # the copy's was not compared, and a copy whose generation was also 1e309 (its envelopes well formed) was used:
        # `vault status` listed its methods, and only an unlock refused it as changed outside Nulavio. The copy is
        # damaged too, so the profile reads as unreadable at load, as for the other damaged copies.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        meta = json.loads(json.dumps(good))
        meta["envelopes"][0]["label"] = 1
        meta["generation"] = "GEN"
        vault.path.write_text(json.dumps(meta).replace('"GEN"', "1e309"))
        meta = json.loads(json.dumps(good))
        meta["generation"] = "GEN"
        backup.write_text(json.dumps(meta).replace('"GEN"', "1e309"))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(ctx.exception.code, "unreadable")

    def test_a_damaged_copy_next_to_a_good_key_file_never_stops_the_load(self):
        # #1024: with a good vault.json, load compares its copy's generation to drop a stale .bak. A copy whose
        # generation is JSON 1e309 (infinity) raised OverflowError from int(), and one nested too deep for the JSON
        # decoder raised RecursionError: neither is a VaultError, so `nulavio vault status` stopped with a traceback
        # before the healthy profiles. The good vault.json loads; the copy is no newer one, and is never used.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        infinite = json.dumps(good).replace(f'"generation": {good["generation"]}', '"generation": 1e309')
        for name, copy in (("generation 1e309", infinite), ("nested too deep", "[" * 100000)):
            with self.subTest(name):
                self.assertNotEqual(copy, json.dumps(good))
                vault.path.write_text(json.dumps(good))
                backup.write_text(copy)
                loaded = Vault.load(vault.path)
                self.assertFalse(loaded.from_backup)
                self.assertEqual(loaded.meta["generation"], good["generation"])
                loaded.unlock_password(PASSWORD)
                self.assertTrue(loaded.unlocked)

    def test_a_key_file_nested_too_deep_to_parse_is_unreadable(self):
        # #1024: a vault.json nested too deep for the JSON decoder raised RecursionError out of load, so `nulavio vault
        # status` stopped with a traceback. Neither a crash nor Nulavio writes such a file (save() replaces the whole
        # file; a torn one does not parse as ValueError), and nothing in it can be read to check a copy against: its
        # profile, its generation, its format (round-1 review). So the profile reads as unreadable, and no copy stands
        # in for it, neither its own good copy nor an older one nor another profile's.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        copies = {
            "its good copy": json.dumps(good),
            "an older copy": json.dumps(dict(good, generation=0)),
            "another profile's copy": json.dumps(dict(good, profile_id="0" * 32)),
            "no copy": None,
        }
        for name, text in (("a list", "[" * 100000), ("inside the key file", '{"format": ' + "[" * 100000)):
            for copy_name, copy in copies.items():
                with self.subTest(name, copy=copy_name):
                    vault.path.write_text(text)
                    if copy is None:
                        backup.unlink(missing_ok=True)
                    else:
                        backup.write_text(copy)
                    with self.assertRaises(VaultError) as ctx:
                        Vault.load(vault.path)
                    self.assertEqual(ctx.exception.code, "unreadable")
                    if copy is not None:
                        self.assertEqual(backup.read_text(), copy)

    def _cut_short(self, path: Path) -> dict[str, str]:
        """Ways a vault.json says nothing of the profile, generation or format it was (#1048): it does not parse, or
        it parses as something that is not a key file of this format, or as one without its profile's id."""
        text = path.read_text()
        meta = json.loads(text)
        return {
            "cut short": text[: len(text) // 2],
            "not UTF-8": "\udcff",
            "not JSON": "vault",
            "a list": "[]",
            "another format": json.dumps(dict(meta, format="nulavio-vault-2")),
            "damaged, with no profile id": json.dumps({k: v for k, v in meta.items() if k != "profile_id"}),
            "damaged, with an empty profile id": json.dumps(dict(meta, profile_id="", envelopes="none")),
        }

    def assert_copy_not_shown(self, path: Path) -> Vault | None:
        """The copy that stands in for `path` is not shown: `status` reads the profile as unreadable. A damaged
        vault.json whose generation is known still turns an older copy away at load, as since the #972 review."""
        try:
            loaded = Vault.load(path)
        except VaultError as exc:
            self.assertEqual(exc.code, "unreadable")
            return None
        self.assertTrue(loaded.from_backup)
        with self.assertRaises(VaultError) as ctx:
            loaded.check_shown()
        self.assertEqual(ctx.exception.code, "unreadable")
        return loaded

    def test_a_key_file_cut_short_never_shows_another_profiles_copy(self):
        # #1048: a vault.json that does not parse fell back to any .bak, without the profile check a damaged vault.json
        # that names its profile gets (#972 review), so `vault status` listed another profile's methods under this
        # profile's name. Nothing outside the key file names the profile while it is locked, so such a copy cannot be
        # checked: it is not shown (`unreadable`). An unlock still tries it, and the profile's own key, its MAC and the
        # record inside its volume (S5) turn another profile's copy away there.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        other, _, _ = self.new_vault("other.json", recovery=True)
        for _ in range(3):
            other.save()  # a newer generation than this profile's: no generation check turns it away
        backup = vault.path.with_suffix(".json.bak")
        for name, text in self._cut_short(vault.path).items():
            with self.subTest(name):
                vault.path.write_text(text, errors="surrogateescape")
                backup.write_text(other.path.read_text())
                loaded = self.assert_copy_not_shown(vault.path)
                # An unlock still tries the copy: it opens with that profile's key, under that profile's id, which the
                # volume's own key and record refuse (test_vault_storage).
                self.assertEqual(loaded.profile_id, other.profile_id)
                self.assertEqual(backup.read_text(), other.path.read_text())  # left for the person

    def test_a_key_file_cut_short_never_shows_an_older_copy(self):
        # #1048: with a .bak older than vault.json (versions up to 160.0-0.1 kept the previous file there, audit V2),
        # a vault.json that does not parse showed that copy's methods, a recovery code since removed among them.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        older = vault.path.read_text()
        vault.remove(vault.envelopes("recovery-code")[0].id)
        vault.save()
        backup = vault.path.with_suffix(".json.bak")
        for name, text in self._cut_short(vault.path).items():
            with self.subTest(name):
                vault.path.write_text(text, errors="surrogateescape")
                backup.write_text(older)
                self.assert_copy_not_shown(vault.path)

    def test_a_key_file_cut_short_beside_its_own_copy_still_unlocks_and_a_change_repairs_it(self):
        # #1048: a key file cut short by a disk or a copy outside Nulavio keeps its fallback for an unlock: its own copy
        # still opens the profile. It is not shown in `status` (nothing says it is the profile's own), until a change
        # to the unlock methods writes both files again.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = vault.path.read_text()
        backup = vault.path.with_suffix(".json.bak")
        self.assertEqual(backup.read_text(), good)
        vault.lock()
        vault.path.write_text(good[: len(good) // 2])
        loaded = Vault.load(vault.path)
        self.assertTrue(loaded.from_backup)
        with self.assertRaises(VaultError):
            loaded.check_shown()
        loaded.unlock_password(PASSWORD)
        self.assertTrue(loaded.unlocked)
        self.assertFalse(loaded.tampered)
        loaded.add_password("a second password", FAST, label="second")
        loaded.save()
        repaired = Vault.load(vault.path)
        self.assertFalse(repaired.from_backup)
        repaired.check_shown()
        self.assertEqual(len(repaired.envelopes("password")), 2)

    def test_a_damaged_key_file_that_names_its_profile_shows_its_own_copy(self):
        # #1048: the copy of a damaged vault.json that names its profile is checked against it (profile, generation)
        # and shown, as since the #972 review: only a copy nothing could be checked against is kept from `status`.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"][0]["label"] = 1
        vault.path.write_text(json.dumps(meta))
        loaded = Vault.load(vault.path)
        self.assertTrue(loaded.from_backup)
        loaded.check_shown()
        self.assertEqual(loaded.profile_id, meta["profile_id"])

    def test_a_damaged_key_file_whose_profile_id_is_no_profiles_names_no_profile(self):
        # #1079: a damaged vault.json took any string as the profile it names, so one with an empty profile_id beside a
        # well-formed copy with the same empty id loaded that copy as checked, and `status` listed its methods. No
        # profile has such an id (Vault.create() makes a uuid's 32 hex digits, and a new key keeps it), so a copy
        # checked against it is checked against nothing: it names no profile, its copy is unchecked and not shown, and
        # an unlock still tries it (the profile's key, the MAC and the volume's record decide there).
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        meta = json.loads(vault.path.read_text())
        own = meta["profile_id"]
        self.assertRegex(own, r"\A[0-9a-f]{32}\Z")
        backup = vault.path.with_suffix(".json.bak")
        for value in ("", " ", "x", own.upper(), own + "\n", own[:-1], own + "0"):
            with self.subTest(profile_id=value):
                damaged = dict(meta, profile_id=value)
                del damaged["dek_check"]
                vault.path.write_text(json.dumps(damaged))
                backup.write_text(json.dumps(dict(meta, profile_id=value)))
                loaded = self.assert_copy_not_shown(vault.path)
                self.assertIsNotNone(loaded)
                self.assertTrue(loaded.unchecked_copy)
                self.assertEqual(loaded.profile_id, value)
        # The profile's own id still names it: a damaged key file with it shows its own copy, as before.
        damaged = dict(meta)
        del damaged["dek_check"]
        vault.path.write_text(json.dumps(damaged))
        backup.write_text(json.dumps(meta))
        loaded = Vault.load(vault.path)
        self.assertTrue(loaded.from_backup)
        self.assertFalse(loaded.unchecked_copy)
        loaded.check_shown()

    def test_a_copy_with_no_whole_generation_is_kept_next_to_a_good_key_file(self):
        # #1024 review, round 1: with a good vault.json, load drops a .bak older than it (audit V2), comparing with
        # int(), which rounded a hand-restored copy's generation 0.5 down to 0 and read "0" as 0, so such a copy was
        # deleted. A generation that is no whole number is no copy Nulavio wrote: it is kept, as the copy with 1e309
        # is, and never used. A copy with a lower whole generation, or none (versions up to 160.0-0.1), is still
        # removed, and one as new is kept.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        vault.save()
        good = json.loads(vault.path.read_text())
        self.assertEqual(good["generation"], 2)
        backup = vault.path.with_suffix(".json.bak")
        without = {k: v for k, v in good.items() if k != "generation"}
        cases = (
            ("0.5", dict(good, generation=0.5), True),
            ("1.5", dict(good, generation=1.5), True),
            ('"0"', dict(good, generation="0"), True),
            ("true", dict(good, generation=True), True),
            ("-1", dict(good, generation=-1), True),
            ("as new", good, True),
            ("1", dict(good, generation=1), False),
            ("none", without, False),
        )
        for name, copy, kept in cases:
            with self.subTest(generation=name):
                vault.path.write_text(json.dumps(good))
                backup.write_text(json.dumps(copy))
                loaded = Vault.load(vault.path)
                self.assertFalse(loaded.from_backup)
                self.assertEqual(backup.exists(), kept)

    def test_a_version_nested_deep_is_refused_as_unsupported(self):
        # #1024: a vault.json that parses, with a version or suite nested just shallow enough for the JSON decoder,
        # raised RecursionError when load made the refusal's message. It is refused as a version Nulavio does not
        # know, as before, never downgraded to the copy; a list or an object is named by its kind in the message.
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = json.loads(vault.path.read_text())
        backup = vault.path.with_suffix(".json.bak")
        backup.write_text(json.dumps(good))
        low, high = 1, 200000  # the deepest list this Python parses: it depends on the stack, so it is looked up
        while low < high:
            middle = (low + high + 1) // 2
            try:
                json.loads("[" * middle + "]" * middle)
                low = middle
            except RecursionError:
                high = middle - 1
        for field in ("version", "suite"):
            # A few levels less, for the key file's own object around it.
            deep = "[" * (low - 10) + "]" * (low - 10)
            for name, value in (("deep", deep), ("a list", "[[1]]"), ("an object", '{"v": 2}')):
                with self.subTest(field=field, value=name):
                    meta = json.loads(json.dumps(good))
                    meta[field] = "VALUE"
                    vault.path.write_text(json.dumps(meta).replace('"VALUE"', value))
                    with self.assertRaises(VaultError) as ctx:
                        Vault.load(vault.path)
                    self.assertEqual(ctx.exception.code, "unsupported-version")
                    self.assertLess(len(str(ctx.exception)), 40)
                    self.assertNotIn("[", str(ctx.exception))
        meta = dict(good, version=2)
        vault.path.write_text(json.dumps(meta))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(str(ctx.exception), f"2/{good['suite']}")

    def test_real_password_parameters(self):
        vault = Vault.create(self.dir / "defaults.json")
        env = vault.add_password(PASSWORD)
        self.assertEqual((env.data["ops"], env.data["mem"]), (3, 256 * 1024 * 1024))
        vault = self.reopen(vault)
        vault.unlock_password(PASSWORD)
        self.assertTrue(vault.unlocked)


# 15. Bloqueio encerra corretamente acesso sensível.
class LockTest(VaultTestCase):
    def test_lock_wipes_the_key(self):
        vault = self.reopen(self.new_vault()[0])
        c = Coordinator(vault)
        c.unlock_password(PASSWORD)
        buffer = vault.dek
        self.assertNotEqual(bytes(buffer), bytes(32))
        self.assertEqual(c.lock(), State.IDLE)
        self.assertEqual(bytes(buffer), bytes(32))
        self.assert_locked(vault)
        for change in (vault.save, lambda: vault.add_password(PASSWORD, FAST), lambda: vault.add_recovery_code(FAST)):
            with self.assertRaises(VaultError) as ctx:
                change()
            self.assertEqual(ctx.exception.code, "locked")

    def test_lock_while_waiting_cancels_the_request(self):
        phone = self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        c = self.coordinator(self.reopen(vault))
        request = c.start_phone(env.id, "Work")
        c.lock()
        self.assertEqual(c.receive(phone.handle(request)), State.IDLE)
        self.assert_locked(c.vault)


# 16. Falha de processo não grava segredos em texto claro.
class CrashTest(VaultTestCase):
    def test_crash_during_save_leaves_no_secret(self):
        vault, dek, _ = self.new_vault()
        vault.save()
        self.pair_phone()
        add_phone(vault, self.paired)
        power_loss = mock.patch("nulavio_launcher.vault.core.os.replace", side_effect=OSError("power loss"))
        with power_loss, self.assertRaises(OSError):
            vault.save()
        leftovers = [p for p in self.dir.iterdir() if p.is_file()]
        for path in leftovers:
            self.assertNotIn(dek, path.read_bytes())
            self.assertNotIn(b64e(dek).encode(), path.read_bytes())
        reloaded = Vault.load(self.dir / "vault.json")
        reloaded.unlock_password(PASSWORD)
        self.assertEqual(bytes(reloaded.dek), dek)

    def test_crash_between_writes_keeps_a_valid_file(self):
        # save() writes the .bak copy, then vault.json: a crash at either step leaves
        # a vault.json that opens (the previous one: the change did not happen).
        for crash_at in (1, 2):
            with self.subTest(crash_at=crash_at):
                for name in ("vault.json", "vault.json.bak"):
                    (self.dir / name).unlink(missing_ok=True)
                vault, dek, _ = self.new_vault()
                vault.save()
                real_replace = os.replace
                calls = []

                def replace(src, dst, calls=calls, crash_at=crash_at, real_replace=real_replace):
                    calls.append(dst)
                    if len(calls) == crash_at:
                        raise OSError("killed")
                    real_replace(src, dst)

                with mock.patch("nulavio_launcher.vault.core.os.replace", side_effect=replace), self.assertRaises(OSError):
                    vault.save()
                reloaded = Vault.load(self.dir / "vault.json")
                self.assertFalse(reloaded.from_backup)
                self.assertEqual(reloaded.meta["generation"], 1)
                reloaded.unlock_password(PASSWORD)
                self.assertEqual(bytes(reloaded.dek), dek)
                # And when vault.json is damaged, the copy opens too.
                (self.dir / "vault.json").write_text("{")
                self.assertTrue(Vault.load(self.dir / "vault.json").from_backup)

    def test_killed_process_while_unlocked(self):
        vault, dek, _ = self.new_vault()
        vault.save()
        script = textwrap.dedent(f"""
            import os, signal, sys
            sys.path.insert(0, {str(ROOT / "launcher")!r})
            from nulavio_launcher.vault.core import Vault
            v = Vault.load(__import__("pathlib").Path({str(self.dir / "vault.json")!r}))
            v.unlock_password({PASSWORD!r})
            v.add_recovery_code({{"ops": 1, "mem": 8388608}})
            v.save()
            os.kill(os.getpid(), signal.SIGKILL)
        """)
        result = subprocess.run(
            [sys.executable, "-I", "-c", script],
            capture_output=True,
            timeout=60,
            env=child_env({"PATH": os.environ.get("PATH", ""), "HOME": str(self.dir)}),
        )
        self.assertLess(result.returncode, 0)
        for path in self.dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(dek, path.read_bytes())
                self.assertNotIn(b64e(dek).encode(), path.read_bytes())


# Threat model U-T18: tampering and downgrade.
class TamperTest(VaultTestCase):
    def test_metadata_change_is_detected_and_blocks_unlock(self):
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["policy"] = {"auto_lock_minutes": 0, "note": "weakened"}
        vault.path.write_text(json.dumps(meta))
        vault.lock()
        tampered = Vault.load(vault.path)
        c = Coordinator(tampered)
        self.assertEqual(c.unlock_password(PASSWORD), State.ERROR)
        self.assertEqual(c.error, "metadata-tampered")
        self.assert_locked(tampered)
        repaired = Coordinator(tampered, repair_metadata=True)
        self.assertEqual(repaired.unlock_password(PASSWORD), State.UNLOCKED)
        tampered.lock()
        self.assertEqual(Coordinator(Vault.load(vault.path)).unlock_password(PASSWORD), State.UNLOCKED)

    def test_the_record_flag_is_set_on_save_and_cannot_be_taken_off(self):
        # U-T21 (storage.py): a key file that says its volume holds the record is refused without it.
        vault, _, _ = self.new_vault()
        vault.save()
        meta = json.loads(vault.path.read_text())
        self.assertIs(meta["recorded"], True)
        del meta["recorded"]
        vault.path.write_text(json.dumps(meta))
        vault.lock()
        stripped = Vault.load(vault.path)
        self.assertEqual(Coordinator(stripped).unlock_password(PASSWORD), State.ERROR)
        self.assert_locked(stripped)

    def test_a_method_change_does_not_sign_a_tampered_file_again(self):
        # Audit V4: re-inserting a revoked envelope, then any method change, made it valid again.
        vault, _, _ = self.new_vault(recovery=True)
        weak = vault.add_password("weak-old-password", FAST, label="old")
        vault.save()
        injected = json.loads(vault.path.read_text())["envelopes"]
        vault.remove(weak.id)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"] = injected
        vault.path.write_text(json.dumps(meta))
        vault.lock()
        tampered = Vault.load(vault.path)
        tampered.unlock_password(PASSWORD)  # the CLI and the Settings page unlock like this before a change
        self.assertTrue(tampered.tampered)
        tampered.add_password("another-password", FAST)
        with self.assertRaises(VaultError) as ctx:
            tampered.save()
        self.assertEqual(ctx.exception.code, "metadata-tampered")
        tampered.lock()
        self.assertTrue(Vault.load(vault.path).meta["envelopes"] == injected)  # nothing was written
        again = Vault.load(vault.path)
        again.unlock_password("weak-old-password")
        self.assertTrue(again.tampered)  # still flagged: the injected envelope never became valid

    def test_a_tampered_vault_is_refused_before_the_keyring_is_touched(self):
        # Review of #44: remove-method on an os-keyring envelope cleared the system keyring
        # before save() refused the tampered file, so that method was lost for good.
        from nulavio_launcher.vault import cli as vault_cli

        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["policy"] = {"note": "changed outside Nulavio"}
        vault.path.write_text(json.dumps(meta))
        vault.lock()
        box = mock.Mock(load_vault=lambda: Vault.load(vault.path))
        request = {"op": "remove-method", "path": str(self.dir / "profile"), "current": PASSWORD, "envelope": "any"}
        with (
            mock.patch.object(vault_cli.profiles, "container", return_value=box),
            mock.patch.object(vault_cli, "remove_os_keyring", side_effect=AssertionError("keyring touched")),
            mock.patch.object(vault_cli, "keyring", side_effect=AssertionError("keyring touched")),
            self.assertRaises(VaultError) as ctx,
        ):
            vault_cli.api_request(request)
        self.assertEqual(ctx.exception.code, "metadata-tampered")

    def test_removed_envelope_is_detected(self):
        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"] = [e for e in meta["envelopes"] if e["method"] != "recovery-code"]
        vault.path.write_text(json.dumps(meta))
        c = Coordinator(Vault.load(vault.path))
        self.assertEqual(c.unlock_password(PASSWORD), State.ERROR)
        self.assertEqual(c.error, "metadata-tampered")

    def test_weaker_kdf_parameters_do_not_open(self):
        vault, _, _ = self.new_vault()
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"][0]["data"]["ops"] = 2
        vault.path.write_text(json.dumps(meta))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path).unlock_password(PASSWORD)
        self.assertEqual(ctx.exception.code, "wrong-secret")

    def test_damaged_envelopes_fail_cleanly_and_fast(self):
        self.pair_phone()
        vault, _, _ = self.new_vault()
        env = add_phone(vault, self.paired)
        vault.save()
        meta = json.loads(vault.path.read_text())
        meta["envelopes"][0]["data"]["mem"] = 4 * 1024**4  # 4 TiB: must be refused before any allocation
        meta["envelopes"][1]["data"]["psig_pk"] = "not base64!"
        vault.path.write_text(json.dumps(meta))
        damaged = Vault.load(vault.path)
        c = self.coordinator(damaged)
        self.assertEqual(c.unlock_password(PASSWORD), State.ERROR)
        self.assertEqual(c.error, "damaged-envelope")
        self.assertIsNone(c.start_phone(env.id, "Work"))
        self.assertEqual(c.error, "damaged-envelope")
        del meta["envelopes"][0]["data"]["salt"]
        vault.path.write_text(json.dumps(meta))
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path).unlock_password(PASSWORD)
        self.assertEqual(ctx.exception.code, "damaged-envelope")
        self.assert_locked(damaged)

    def test_generation_counts_saves(self):
        vault, _, _ = self.new_vault()
        vault.save()
        vault.save()
        self.assertEqual(json.loads(vault.path.read_text())["generation"], 2)


# Combined policy (password + phone) is cryptographic, not a UI rule.
class CombinedPolicyTest(VaultTestCase):
    def setUp(self):
        super().setUp()
        self.phone = self.pair_phone()
        vault = Vault.create(self.dir / "vault.json")
        self.dek = bytes(vault.dek)
        self.env = add_password_and_phone(vault, PASSWORD, self.paired, FAST)
        self.vault = self.reopen(vault)

    def test_needs_both(self):
        c = self.coordinator(self.vault)
        request = c.start_phone(self.env.id, "Banking", password=PASSWORD)
        self.assertEqual(c.receive(self.phone.handle(request)), State.UNLOCKED)
        self.assertEqual(bytes(self.vault.dek), self.dek)
        self.assertEqual(self.vault.protection_states(), ["password_protected", "phone_key_release_verified"])

    def test_wrong_password_with_the_phone(self):
        c = self.coordinator(self.vault)
        request = c.start_phone(self.env.id, "Banking", password="wrong password")
        self.assertEqual(c.receive(self.phone.handle(request)), State.ERROR)
        self.assert_locked(self.vault)

    def test_one_factor_alone_fails(self):
        with self.assertRaises(VaultError):
            self.vault.unlock_password(PASSWORD)  # no password-only envelope
        c = self.coordinator(self.vault)
        self.assertIsNone(c.start_phone(self.env.id, "Banking"))
        self.assertEqual(c.error, "password-required")
        unlock = PhoneUnlock(self.identity, "Test desktop", self.clock)
        _, phone_kek = unlock.accept(self.phone.handle(unlock.request(self.vault, self.env.id, "Banking")))
        with self.assertRaises(VaultError):
            self.vault.unlock_kek(self.env.id, phone_kek)  # the phone's key alone
        with self.assertRaises(VaultError):
            self.vault.unlock_kek(self.env.id, combined_kek(sodium.random_bytes(32), phone_kek))
        self.assert_locked(self.vault)


# OS keyring provider (secret-tool), threat model U-T2 and UB3.
class KeyringTest(VaultTestCase):
    def test_store_unlock_remove(self):
        keyring = self.fake_keyring()
        vault, dek, _ = self.new_vault()
        env = add_os_keyring(vault, keyring)
        self.assertIn("os_user_protected", vault.protection_states())
        vault = self.reopen(vault)
        c = Coordinator(vault, keyring=keyring)
        self.assertEqual(c.unlock_keyring(), State.UNLOCKED)
        self.assertEqual(bytes(vault.dek), dek)
        self.assertIsNone(take_back(keyring, remove_os_keyring(vault, env.id)))
        self.assertEqual(json.loads(self.keyring_store.read_text()), [])

    def test_secret_never_on_the_command_line(self):
        keyring = self.fake_keyring()
        vault, _, _ = self.new_vault()
        add_os_keyring(vault, keyring)
        stored = json.loads(self.keyring_store.read_text())[0]["secret"]
        argv = self.keyring_argv.read_text()
        self.assertIn('"store"', argv)
        self.assertNotIn(stored, argv)
        self.assertNotIn(base64.b64decode(stored).hex(), argv)

    def test_missing_secret_tool(self):
        vault, _, _ = self.new_vault()
        with self.assertRaises(VaultError) as ctx:
            add_os_keyring(vault, Keyring(str(self.dir / "absent")))
        self.assertEqual(ctx.exception.code, "keyring-unavailable")

    # #968: an item stored by add_os_keyring() that ends up in no envelope is taken back; a removal secret-tool
    # refuses is an error, an item already gone is not. Removing the method goes through either way: its item is taken
    # back once the key file is saved, and one the keyring keeps is logged and returned to be said.

    def keyring_that(self, **modes: str) -> Keyring:
        """The fake secret-tool, where each command named in `modes` fails that way ("hang", "refuse", "other")."""
        if not hasattr(self, "plain_keyring"):
            self.plain_keyring = self.fake_keyring()
        env = dict(self.plain_keyring.env, **{f"NV_FAKE_KEYRING_{cmd.upper()}": how for cmd, how in modes.items()})
        return Keyring(self.plain_keyring.executable, env)

    def items(self) -> list:
        return json.loads(self.keyring_store.read_text()) if self.keyring_store.exists() else []

    def events(self) -> tuple[list, contextlib.AbstractContextManager]:
        events: list = []
        return events, mock.patch.object(log, "event", lambda name, **fields: events.append((name, fields)))

    def test_clearing_an_item_that_is_not_there_is_not_an_error(self):
        keyring = self.keyring_that()
        # secret-tool clear exits 1 without a word when nothing matches, as for an item in a locked collection: the
        # item is looked up again, and one not found is gone.
        keyring.clear(keyring_attributes("profile", "envelope"))
        self.assertEqual(self.items(), [])
        commands = [json.loads(line)[0] for line in self.keyring_argv.read_text().splitlines()]
        self.assertEqual(commands, ["clear", "lookup"])

    def test_a_removal_secret_tool_refuses_is_raised_in_one_line_of_printable_characters(self):
        attributes = keyring_attributes("profile", "envelope")
        self.keyring_that().store("Nulavio profile key", attributes, b"artificial")
        with self.assertRaises(VaultError) as ctx:
            self.keyring_that(clear="refuse").clear(attributes)
        self.assertEqual(ctx.exception.code, "keyring-clear-failed")
        self.assertEqual(str(ctx.exception), "secret-tool: Cannot delete the item\\n\\x1b[2J")
        self.assertEqual(len(self.items()), 1)

    def test_an_item_the_keyring_kept_without_a_word_is_a_refused_removal(self):
        # secret-tool clear removes unlocked items only and exits 1 without a word when it removed nothing, as for an
        # item that is not there; a dismissed delete prompt exits 0. The item looked up again tells them apart.
        attributes = keyring_attributes("profile", "envelope")
        self.keyring_that().store("Nulavio profile key", attributes, b"artificial")
        for how in ("locked", "keep"):
            with self.subTest(how=how):
                with self.assertRaises(VaultError) as ctx:
                    self.keyring_that(clear=how).clear(attributes)
                self.assertEqual((ctx.exception.code, str(ctx.exception)), ("keyring-clear-failed", "still in the keyring"))
                self.assertEqual(len(self.items()), 1)

    def test_a_removal_whose_look_up_fails_is_a_refused_removal(self):
        # secret-tool lookup exits 1 both when nothing matched (without a word) and on an error from the Secret Service
        # (written out): after a clear that removed nothing without a word, an error there is not "gone" (#968 review).
        attributes = keyring_attributes("profile", "envelope")
        self.keyring_that().store("Nulavio profile key", attributes, b"artificial")
        with self.assertRaises(VaultError) as ctx:
            self.keyring_that(clear="locked", lookup="refuse").clear(attributes)
        self.assertEqual(ctx.exception.code, "keyring-clear-failed")
        self.assertEqual(str(ctx.exception), "secret-tool: Cannot delete the item\\n\\x1b[2J")
        self.assertEqual(len(self.items()), 1)

    def test_a_removal_whose_look_up_is_killed_is_a_refused_removal(self):
        # Only a look-up that exits 1 without a word found nothing: one killed by a signal gave no answer (#968 review).
        attributes = keyring_attributes("profile", "envelope")
        self.keyring_that().store("Nulavio profile key", attributes, b"artificial")
        with self.assertRaises(VaultError) as ctx:
            self.keyring_that(clear="locked", lookup="crash").clear(attributes)
        self.assertEqual(ctx.exception.code, "keyring-clear-failed")
        self.assertEqual(str(ctx.exception), f"the look-up ended with {-signal.SIGSEGV}")
        self.assertEqual(len(self.items()), 1)

    def test_a_read_back_that_fails_takes_back_the_item_it_stored(self):
        vault, _, _ = self.new_vault()
        events, logged = self.events()
        envelope = "0123456789abcdef0123456789abcdef"  # the id add_os_keyring() gives the item it stores
        with (
            mock.patch.object(providers, "TIMEOUT", 1),
            mock.patch.object(providers, "new_id", return_value=envelope),
            logged,
            self.assertRaises(VaultError) as ctx,
        ):
            add_os_keyring(vault, self.keyring_that(lookup="hang"))
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("keyring-unavailable", "TimeoutExpired"))
        self.assertEqual(self.items(), [])
        # The look-up that would confirm the removal hangs too: what could not be confirmed is logged as left, with
        # the envelope that finds the item, which no key file holds (#1323 review).
        self.assertEqual(events, [("vault.keyring-left", {"code": "keyring-unavailable", "envelope": envelope})])
        self.assertNotIn(envelope, [e.id for e in vault.envelopes()])
        self.assertEqual(vault.envelopes("os-keyring"), [])
        events.clear()
        with logged, self.assertRaises(VaultError) as ctx:
            add_os_keyring(vault, self.keyring_that(lookup="other"))
        self.assertEqual((ctx.exception.code, str(ctx.exception)), ("keyring-store-failed", "read-back mismatch"))
        self.assertEqual(self.items(), [])
        self.assertEqual(events, [])  # removed and confirmed: nothing to log

    def test_a_failure_after_the_read_back_takes_back_the_item_too(self):
        vault, _, _ = self.new_vault()
        with mock.patch.object(vault, "add_kek", side_effect=VaultError("locked")), self.assertRaises(VaultError) as ctx:
            add_os_keyring(vault, self.keyring_that())
        self.assertEqual(ctx.exception.code, "locked")
        self.assertEqual(self.items(), [])

    def test_a_store_stopped_by_a_signal_takes_back_what_it_may_have_made(self):
        # #974 review: a SIGTERM that signals_as_exceptions() raises (or a Ctrl-C) while secret-tool store runs stops
        # it, maybe after the Secret Service made the item, which no envelope then holds. It is taken back, and one
        # never made is no error and is not logged. A store that fails on its own is left as it was: no clear is run.
        keyring = self.keyring_that()
        real_store = Keyring.store
        for made in (True, False):
            with self.subTest(made=made):
                self.keyring_store.unlink(missing_ok=True)
                self.keyring_argv.unlink(missing_ok=True)
                vault, _, _ = self.new_vault()
                events, logged = self.events()

                def stopped(ring, *args, made=made):
                    if made:
                        real_store(ring, *args)
                    raise KeyboardInterrupt

                with mock.patch.object(Keyring, "store", stopped), logged, self.assertRaises(KeyboardInterrupt):
                    add_os_keyring(vault, keyring)
                self.assertEqual(self.items(), [])
                self.assertEqual(events, [])
                self.assertEqual(vault.envelopes("os-keyring"), [])
                commands = [json.loads(line)[0] for line in self.keyring_argv.read_text().splitlines()]
                self.assertEqual(commands, ["store", "clear", "lookup"] if made else ["clear", "lookup"])
        self.keyring_argv.unlink()
        vault, _, _ = self.new_vault()
        with self.assertRaises(VaultError) as ctx:
            add_os_keyring(vault, self.keyring_that(store="refuse"))
        self.assertEqual(ctx.exception.code, "keyring-store-failed")
        self.assertEqual([json.loads(line)[0] for line in self.keyring_argv.read_text().splitlines()], ["store"])

    def test_a_take_back_the_keyring_refuses_is_logged_and_the_first_error_is_the_one_raised(self):
        vault, _, _ = self.new_vault()
        for lookup, raised in (("hang", ("keyring-unavailable", "TimeoutExpired")),
                               ("other", ("keyring-store-failed", "read-back mismatch"))):  # fmt: skip
            with self.subTest(lookup=lookup):
                keyring = self.keyring_that(lookup=lookup, clear="refuse")
                self.keyring_store.unlink(missing_ok=True)
                events, logged = self.events()
                with mock.patch.object(providers, "TIMEOUT", 1), logged, self.assertRaises(VaultError) as ctx:
                    add_os_keyring(vault, keyring)
                self.assertEqual((ctx.exception.code, str(ctx.exception)), raised)
                self.assertEqual(len(self.items()), 1)  # left, and said so, with what finds it (#1323 review)
                envelope = self.items()[0]["attrs"]["nulavio-envelope"]
                self.assertEqual(events, [("vault.keyring-left", {"code": "keyring-clear-failed", "envelope": envelope})])
                self.assertEqual(vault.envelopes("os-keyring"), [])

    def test_removing_the_method_goes_through_when_the_keyring_keeps_its_item(self):
        # A keyring that will not let the item go (an error, an item kept without a word, no secret-tool, no answer)
        # does not keep the method: saved without its envelope, in vault.json and its .bak, the item opens nothing.
        cases = (
            ({"clear": "refuse"}, "keyring-clear-failed"),
            ({"clear": "locked"}, "keyring-clear-failed"),
            ({"clear": "keep"}, "keyring-clear-failed"),
            ({"clear": "locked", "lookup": "refuse"}, "keyring-clear-failed"),
            ({"clear": "hang"}, "keyring-unavailable"),
            (None, "keyring-unavailable"),  # secret-tool no longer there
        )
        self.keyring_that()  # the fake secret-tool and its store
        for n, (modes, code) in enumerate(cases):
            with self.subTest(modes=modes):
                self.keyring_store.unlink(missing_ok=True)
                vault, _, _ = self.new_vault(f"vault-{n}.json")
                env = add_os_keyring(vault, self.keyring_that())
                vault.save()
                attributes = remove_os_keyring(vault, env.id)
                self.assertEqual(attributes, env.data["attributes"])
                self.assertEqual(vault.envelopes("os-keyring"), [])
                vault.save()
                keyring = self.keyring_that(**modes) if modes else Keyring(str(self.dir / "absent"))
                events, logged = self.events()
                with mock.patch.object(providers, "TIMEOUT", 1), logged:
                    self.assertEqual(take_back(keyring, attributes), code)
                self.assertEqual(events, [("vault.keyring-left", {"code": code, "envelope": env.id})])
                self.assertEqual(len(self.items()), 1)
                for saved in (vault.path, vault.path.with_suffix(".json.bak")):
                    self.assertNotIn(env.id, saved.read_text())
                with self.assertRaises(VaultError) as ctx:
                    unlock_os_keyring(Vault.load(vault.path), self.keyring_that())
                self.assertEqual(ctx.exception.code, "no-such-method")
                vault.lock()

    def test_a_take_back_whose_attributes_name_no_envelope_logs_none_and_raises_nothing_new(self):
        # #1323 review: the envelope logged comes from the attributes (on the removal path, from vault.json). One that
        # is missing or not text must not make the log line raise while a first error is on its way.
        refusing = mock.Mock(spec=Keyring)
        refusing.clear.side_effect = VaultError("keyring-clear-failed", "refused")
        for attributes in ({"application": "nulavio"}, {"nulavio-envelope": 5}, {"nulavio-envelope": None}):
            with self.subTest(attributes=attributes):
                events, logged = self.events()
                with logged:
                    self.assertEqual(take_back(refusing, attributes), "keyring-clear-failed")
                self.assertEqual(events, [("vault.keyring-left", {"code": "keyring-clear-failed", "envelope": None})])

    def test_removing_the_method_whose_item_is_already_gone_goes_through(self):
        vault, _, _ = self.new_vault()
        env = add_os_keyring(vault, self.keyring_that())
        self.keyring_store.unlink()  # removed from the keyring by hand
        events, logged = self.events()
        with logged:
            self.assertIsNone(take_back(self.keyring_that(), remove_os_keyring(vault, env.id)))
        self.assertEqual(events, [])
        self.assertEqual(vault.envelopes("os-keyring"), [])

    def test_a_new_key_drops_the_computer_login_when_the_keyring_refuses_everything(self):
        # A keyring gone for good (no Secret Service answers) cannot hold the computer login again: a new key typed
        # with the password drops the method, and its old item is left where it is.
        from nulavio_launcher.vault import profiles

        old, _, _ = self.new_vault()
        add_os_keyring(old, self.keyring_that(), label="computer login")
        old = self.reopen(old)
        old.unlock_password(PASSWORD)
        new = Vault.create(self.dir / "new.json", old.profile_id)
        gone = self.keyring_that(store="refuse", lookup="refuse", clear="refuse")
        events, logged = self.events()
        with logged:
            carried, dropped, undo, after = profiles._carry(old, new, "password", PASSWORD, gone)
        self.assertEqual(carried, [{"method": "password", "label": "password"}])
        self.assertEqual(dropped, [{"method": "os-keyring", "label": "computer login"}])
        self.assertEqual((undo, after), ([], []))
        self.assertEqual(new.envelopes("os-keyring"), [])
        self.assertIn(("vault.rekey-not-carried", {"method": "os-keyring", "code": "keyring-store-failed"}), events)
        self.assertEqual(len(self.items()), 1)  # the old item: it opens nothing with the new key file

    def test_a_new_keys_keyring_left_line_names_the_item_it_left(self):
        # #1339: vault.rekey-keyring-left logged the code only, so nothing said which "Nulavio profile key" item a new
        # key left: the old one once the new key is in place (`after`), or the new one when the new key is undone
        # (`undo`). It now names the item's nulavio-envelope, as vault.keyring-left does (#1323).
        from nulavio_launcher.vault import profiles

        old, _, _ = self.new_vault()
        was = add_os_keyring(old, self.keyring_that(), label="computer login")
        old = self.reopen(old)
        old.unlock_password(PASSWORD)
        new = Vault.create(self.dir / "new.json", old.profile_id)
        stuck = self.keyring_that(clear="refuse")
        _carried, _dropped, undo, after = profiles._carry(old, new, "password", PASSWORD, stuck)
        made = new.envelopes("os-keyring")[0]
        for steps, envelope in ((after, was.id), (undo, made.id)):
            with self.subTest(envelope=envelope):
                events, logged = self.events()
                with logged:
                    profiles._each(steps)
                self.assertEqual(events, [("vault.rekey-keyring-left", {"code": "keyring-clear-failed", "envelope": envelope})])
        self.assertEqual(len(self.items()), 2)  # both still there: what the lines name


# #841: vault.json and its copy were read whole, so one put there by hand (a file of spaces around its JSON, say)
# took as much memory as it was large. They are read up to KEY_FILE_READ_LIMIT; a longer one is damaged.
class LargeKeyFileTest(VaultTestCase):
    def padded(self, path: Path, text: str, size: int) -> None:
        path.write_text(text + " " * (size - len(text.encode())))

    def test_a_key_file_larger_than_the_limit_is_damaged_and_its_copy_opens_the_profile(self):
        from nulavio_launcher.vault import core

        vault, _, _ = self.new_vault(recovery=True)
        vault.save()
        good = vault.path.read_text()
        vault.lock()
        self.padded(vault.path, good, core.KEY_FILE_READ_LIMIT)  # up to the limit: read as before
        self.assertFalse(Vault.load(vault.path).from_backup)
        self.padded(vault.path, good, core.KEY_FILE_READ_LIMIT + 1)
        loaded = Vault.load(vault.path)
        self.assertTrue(loaded.from_backup)
        self.assertTrue(loaded.unchecked_copy)  # it says nothing of the profile it was, as one that does not parse
        loaded.unlock_password(PASSWORD)
        self.assertTrue(loaded.unlocked)
        self.padded(vault.path.with_suffix(".json.bak"), good, core.KEY_FILE_READ_LIMIT + 1)
        with self.assertRaises(VaultError) as ctx:
            Vault.load(vault.path)
        self.assertEqual(ctx.exception.code, "unreadable")

    def test_it_is_never_read_whole(self):
        from nulavio_launcher.vault import core

        vault, _, _ = self.new_vault()
        vault.save()
        vault.lock()
        with open(vault.path, "r+b") as handle:  # sparse: no disk space taken
            handle.truncate(16 * core.KEY_FILE_READ_LIMIT)
        real_open = open
        reads = []

        class Counted:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def read(self, size=-1):
                data = self.handle.read(size)
                reads.append(len(data))
                return data

        def counted_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            return Counted(handle) if Path(path) == vault.path else handle

        with mock.patch("builtins.open", counted_open):
            self.assertTrue(Vault.load(vault.path).from_backup)
        self.assertTrue(reads)
        self.assertLessEqual(max(reads), core.KEY_FILE_READ_LIMIT + 1)

    def test_a_copy_larger_than_the_limit_is_left_alone_and_names_no_key(self):
        # _drop_stale_backup removes an older copy it reads; one too large to read is damaged and left, as one that does
        # not parse is. keyring_only_in_backup() finds nothing in it.
        from nulavio_launcher.vault import core

        vault, _, _ = self.new_vault()
        vault.save()
        older = vault.path.read_text()
        vault.save()
        backup = vault.path.with_suffix(".json.bak")
        self.padded(backup, older, core.KEY_FILE_READ_LIMIT + 1)
        self.assertFalse(Vault.load(vault.path).from_backup)
        self.assertTrue(backup.exists())
        self.assertEqual(vault.keyring_only_in_backup(), [])
        backup.write_text(older)
        Vault.load(vault.path)
        self.assertFalse(backup.exists())  # an older copy that reads is still removed


# #1339: a computer-login envelope that only vault.json.bak holds (a save of add-keyring that failed between its two
# writes) is found before the next save, so its key can be taken back once that save has rewritten the copy. Only a
# copy of this profile, newer than the key file, whose MAC checks under the profile's key, is read.
class KeyringOnlyInBackupTest(VaultTestCase):
    def half_saved(self, name: str = "vault.json") -> tuple[Vault, str]:
        """A saved vault and the id of a computer-login envelope only its .bak holds; the vault is unlocked."""
        vault, _, _ = self.new_vault(name)
        vault.save()
        before = vault.path.read_bytes()
        env = vault._add("os-keyring", os.urandom(32), {"attributes": keyring_attributes(vault.profile_id, "x")})
        vault.save()
        vault.path.write_bytes(before)  # the save that failed at vault.json's replace
        vault.lock()
        vault = Vault.load(vault.path)
        vault.unlock_password(PASSWORD)
        return vault, env.id

    def backup(self, vault: Vault) -> Path:
        return vault.path.with_suffix(".json.bak")

    def test_the_envelope_only_the_copy_holds_is_found(self):
        vault, envelope = self.half_saved()
        self.assertEqual(vault.keyring_only_in_backup(), [envelope])
        vault.save()  # the copy rewritten: it holds it no more
        self.assertEqual(vault.keyring_only_in_backup(), [])

    def test_a_copy_that_is_not_this_profiles_own_newer_one_gives_nothing(self):
        # (the change, and whether the copy is signed again under the profile's key, so that only the change counts)
        cases = {
            "changed outside Nulavio": (lambda meta, vault: meta["envelopes"][-1].update(label="forged"), False),
            "no MAC": (lambda meta, vault: meta.pop("mac"), False),
            "another profile": (lambda meta, vault: meta.update(profile_id="other"), True),
            "not newer": (lambda meta, vault: meta.update(generation=vault.meta["generation"]), True),
            "damaged": (lambda meta, vault: meta.update(envelopes="none"), True),
        }
        for n, (name, (change, signed)) in enumerate(cases.items()):
            with self.subTest(name=name):
                vault, _ = self.half_saved(f"case-{n}.json")
                meta = json.loads(self.backup(vault).read_text())
                change(meta, vault)
                if signed:
                    copy = Vault(self.backup(vault), meta)
                    copy.dek = vault.dek
                    meta["mac"] = b64e(copy._mac())
                self.backup(vault).write_text(json.dumps(meta))
                self.assertEqual(vault.keyring_only_in_backup(), [])
        self.backup(vault).write_text("{")
        self.assertEqual(vault.keyring_only_in_backup(), [])
        self.backup(vault).unlink()
        self.assertEqual(vault.keyring_only_in_backup(), [])

    def test_an_envelope_the_key_file_holds_or_of_another_method_is_not_given(self):
        vault, envelope = self.half_saved()
        vault.meta["envelopes"].append(next(e for e in json.loads(self.backup(vault).read_text())["envelopes"]
                                            if e["id"] == envelope))  # fmt: skip
        self.assertEqual(vault.keyring_only_in_backup(), [])
        vault.meta["envelopes"].pop()
        meta = json.loads(self.backup(vault).read_text())
        password = next(e["id"] for e in meta["envelopes"] if e["method"] == "password")
        vault.meta["envelopes"] = [e for e in vault.meta["envelopes"] if e["id"] != password]  # in memory only
        self.assertEqual(vault.keyring_only_in_backup(), [envelope])  # never the password's

    def test_it_needs_the_profiles_key(self):
        vault, _ = self.half_saved()
        vault.lock()
        with self.assertRaises(VaultError) as ctx:
            vault.keyring_only_in_backup()
        self.assertEqual(ctx.exception.code, "locked")


# #1303: `nulavio vault` prints `code: detail` for a code with no MESSAGES entry; a detail read from the key file or
# from secret-tool is said in one line of printable characters, as #1140 says a folder's name.
class FallbackDetailTest(VaultTestCase):
    def refused(self, exc: VaultError) -> str:
        """What `nulavio vault` writes to stderr for a command that raised `exc`."""
        args = mock.Mock(vault_cmd="probe")
        stderr = io.StringIO()
        with (
            mock.patch.dict(vault_cli.HANDLERS, {"probe": mock.Mock(side_effect=exc)}),
            mock.patch.object(vault_cli, "tools_available", return_value=True),
            mock.patch.object(vault_cli, "no_core_dumps"),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(vault_cli.cmd(args), 1)
        said = stderr.getvalue()
        self.assertNotIn("\x1b", said)
        self.assertEqual(said.count("\n"), 1, said)
        self.assertTrue(said.endswith("\n") and said[:-1].isprintable(), said)
        return said[:-1]

    def test_a_key_files_version_and_suite_are_said_in_one_line(self):
        vault, _, _ = self.new_vault()
        vault.save()
        good = json.loads(vault.path.read_text())
        for version, suite, said in (
            (2, "nv1", "2/nv1"),
            (1, "nv2", "1/nv2"),
            ("1\n\x1b[31m", "nv1\x1b]0;x\x07\n", "1\\n\\x1b[31m/nv1\\x1b]0;x\\x07\\n"),
        ):
            with self.subTest(version=version, suite=suite):
                vault.path.write_text(json.dumps(dict(good, version=version, suite=suite)))
                with self.assertRaises(VaultError) as ctx:
                    Vault.load(vault.path)
                self.assertEqual(ctx.exception.code, "unsupported-version")
                self.assertEqual(self.refused(ctx.exception), f"nulavio: unsupported-version: {said}")

    def test_secret_tools_error_is_said_in_one_line(self):
        tool = self.dir / "secret-tool"
        tool.write_text(f"#!{sys.executable} -I\nimport os, sys\nsys.stderr.write(os.environ['NV_STDERR'])\nsys.exit(1)\n")
        tool.chmod(0o700)
        locked = "secret-tool: Cannot create an item in a locked collection"
        for stderr, said in (
            (locked + "\n", locked),
            ("secret-tool: no\n\x1b[2Jcleared\x1b]0;x\x07\n", "secret-tool: no\\n\\x1b[2Jcleared\\x1b]0;x\\x07"),
        ):
            with self.subTest(stderr=stderr):
                keyring = Keyring(str(tool), child_env({"NV_STDERR": stderr}))
                with self.assertRaises(VaultError) as ctx:
                    keyring.store("Nulavio profile key", {"application": "nulavio"}, b"artificial")
                self.assertEqual(ctx.exception.code, "keyring-store-failed")
                self.assertEqual(self.refused(ctx.exception), f"nulavio: keyring-store-failed: {said}")


# Threat model U-T15: logs and errors never carry secrets.
class NoSecretsInLogsTest(VaultTestCase):
    def test_full_flow_logs(self):
        phone = self.pair_phone()
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("nulavio.vault")
        handler = Capture(logging.DEBUG)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        vault, dek, code = self.new_vault(recovery=True)
        env = add_phone(vault, self.paired)
        vault = self.reopen(vault)
        c = self.coordinator(vault)
        errors = []
        c.unlock_password("wrong guess 123")
        c.unlock_recovery_code(code)
        c.lock()
        c.receive(phone.handle(c.start_phone(env.id, "Work")))
        c.lock()
        for attempt in (lambda: vault.unlock_password("wrong guess 123"), lambda: vault.unlock_recovery_code("nope")):
            try:
                attempt()
            except VaultError as exc:
                errors.append(str(exc))
        text = "\n".join(records + errors)
        self.assertIn("state=unlocked", text)
        for secret in (PASSWORD, "wrong guess 123", code, code.replace("-", ""), dek.hex(), b64e(dek)):
            self.assertNotIn(secret, text)


# ADR 0015 (#204): the key file says how old its key is, and a new key carries what it can.
class KeyAgeTest(VaultTestCase):
    def test_the_key_file_says_when_its_key_was_made_and_when_a_method_last_went(self):
        vault, _, _ = self.new_vault(recovery=True)
        made = vault.key_info()
        self.assertEqual((made["tracked"], made["last_removal"]), (True, None))
        self.assertTrue(made["created"])
        extra = vault.add_password("another password 7", FAST)
        self.assertIsNone(vault.key_info()["last_removal"])  # adding a method takes nothing away
        vault.remove(extra.id)
        self.assertTrue(vault.key_info()["last_removal"])
        vault = self.reopen(vault)
        self.assertTrue(vault.key_info()["last_removal"], "not kept in the key file")
        # Every way an envelope goes counts: a replaced recovery code, when the old one goes.
        fresh, _, _ = self.new_vault("other.json", recovery=True)
        code = fresh.replace_recovery_code(FAST)
        self.assertIsNone(fresh.key_info()["last_removal"])  # the old code still opens it
        fresh = self.reopen(fresh)
        fresh.unlock_recovery_code(code)
        fresh.confirm_recovery_code()
        self.assertTrue(fresh.key_info()["last_removal"])

    def test_a_key_file_from_before_says_what_is_not_known(self):
        vault, _, _ = self.new_vault(recovery=True)
        del vault.meta["key"]  # as every key file written before this
        vault = self.reopen(vault)
        vault.unlock_password(PASSWORD)
        self.assertFalse(vault.tampered)
        self.assertEqual(vault.key_info(), {"created": vault.meta["created"], "last_removal": None, "tracked": False})
        vault.remove(vault.envelopes("recovery-code")[0].id)  # what happens from now on is known
        info = vault.key_info()
        self.assertEqual((info["tracked"], info["created"]), (True, vault.meta["created"]))
        self.assertTrue(info["last_removal"])

    def test_a_new_key_carries_a_phone_without_the_phone(self):
        from nulavio_launcher.vault import profiles

        phone = self.pair_phone()
        old, _, _ = self.new_vault(recovery=True)
        add_phone(old, self.paired)
        old.add_password("another password 7", FAST, label="second")
        old = self.reopen(old)
        old.unlock_password(PASSWORD)
        new = Vault.create(self.dir / "new.json", old.profile_id)
        carried, dropped, _undo, _after = profiles._carry(old, new, "password", PASSWORD, None)
        self.assertEqual([m["method"] for m in carried], ["password", "phone"])
        self.assertEqual(sorted((m["method"], m["label"]) for m in dropped), [("password", "second"), ("recovery-code", "")])
        self.assertNotEqual(bytes(new.dek), bytes(old.dek))
        dek = bytes(new.dek)
        env = new.envelopes("phone")[0]
        self.assertNotIn(env.id, [e.id for e in old.envelopes()])
        new = self.reopen(new)
        # The phone answers for the new envelope as it is: no pairing again, nothing asked of it meanwhile.
        c = self.coordinator(new)
        request = c.start_phone(env.id, "Work")
        c.phone_acknowledged()
        self.assertEqual(c.receive(phone.handle(request)), State.UNLOCKED)
        self.assertEqual(bytes(new.dek), dek)
        new.lock()
        new.unlock_password(PASSWORD)  # and the password that was typed
        self.assertEqual(bytes(new.dek), dek)
        with self.assertRaises(VaultError):
            new.unlock_password("another password 7")


if __name__ == "__main__":
    unittest.main()
