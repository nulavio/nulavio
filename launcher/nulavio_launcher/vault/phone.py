"""Phone unlock protocol `nv1`, desktop side (ADR 0005; docs/architecture/vault-and-unlock.md).

The phone keeps its own keys; the desktop stores only their public halves.
An unlock releases a KEK that only the paired phone can recompute, encrypted
to a one-time session key and signed by the phone. An approval that does not
carry that KEK unlocks nothing.

Transport is out of scope here (QR codes and the local network come with the
Companion app, S11); messages are plain dicts of base64url strings.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import sodium
from .core import (
    PASSWORD_KDF,
    Envelope,
    Vault,
    VaultError,
    b64d,
    b64e,
    canonical,
    combined_kek,
    kdf,
    new_id,
    stretch,
    stretch_params,
)

CONTEXT = b"nulavio/nv1/"
# Pairing version 2 (2026-11-24): the QR carries a commitment to a nonce the desktop reveals only in its accept,
# and the 6 digits cover that nonce. Version 1 had neither, and is refused on both sides (ADR 0005, amendment
# of 2026-11-24). The unlock request keeps its own "v": 1.
PAIRING_VERSION = 2
NONCE_BYTES = 32
PAIRING_TTL = 300
REQUEST_TTL = 60
CLOCK_SKEW = 120
# The phone refuses a request that claims to stay valid longer than one request's lifetime (plus clock
# skew): a request cannot be prepared long in advance and kept for later.
MAX_REQUEST_AHEAD = REQUEST_TTL + CLOCK_SKEW
REPLAY_CACHE = 1024
PHONE_REFUSALS = ("declined", "biometric-unavailable", "device-locked")
# The last line of a pairing ("paired") and of an unlock ("ok"), version 1 (#649): sealed under a key of that session,
# over the outcome, so only the desktop of this session can tell the phone it is paired or that the profile opened. A
# bare line (desktops before this version) or one of another version is refused, with no fallback; a line that does not
# open is refused too. Errors stay bare: anything that is not this sealed success is a failure on the phone.
STATUS_VERSION = 1

Clock = Callable[[], float]


class ProtocolError(VaultError):
    """A rejected nv1 message. `code` is stable for the UI and tests."""


def nkdf(key: bytes | bytearray, label: str, *parts: bytes | str) -> bytearray:
    return kdf(key, label, *parts, context=CONTEXT)


def transcript(*parts: bytes | str) -> bytes:
    """BLAKE2b-256 over length-prefixed parts (no ambiguity between fields)."""
    message = bytearray()
    for part in parts:
        data = part.encode() if isinstance(part, str) else bytes(part)
        message += len(data).to_bytes(4, "big") + data
    return sodium.hash32(bytes(message))


def seal(key: bytes | bytearray, plaintext: bytes | bytearray, ad: bytes) -> dict:
    nonce = bytes(sodium.random_bytes(sodium.NONCE_BYTES))
    return {"n": b64e(nonce), "c": b64e(sodium.aead_encrypt(key, nonce, plaintext, ad))}


def unseal(key: bytes | bytearray, box: dict, ad: bytes) -> bytearray:
    try:
        return sodium.aead_decrypt(key, b64d(box["n"]), b64d(box["c"]), ad)
    except (sodium.CryptoError, KeyError, TypeError, ValueError):
        raise ProtocolError("bad-message") from None


def seal_json(key: bytes | bytearray, obj: dict, ad: bytes) -> dict:
    return seal(key, canonical(obj), ad)


def unseal_json(key: bytes | bytearray, box: dict, ad: bytes) -> dict:
    plain = unseal(key, box, ad)
    try:
        # Decoded as UTF-8 first, the only encoding Json.java reads: given bytes, json.loads() would also take UTF-16,
        # UTF-32 and a byte order mark, which the phone refuses; given a str, it refuses a byte order mark (#1498).
        return json.loads(bytes(plain).decode("utf-8"))
    except ValueError:
        raise ProtocolError("bad-message") from None
    finally:
        sodium.memzero(plain)


def phone_id_for(psig_pk: bytes) -> str:
    return b64e(sodium.hash32(psig_pk)[:16])


def desktop_id_for(dsig_pk: bytes) -> str:
    return b64e(sodium.hash32(dsig_pk)[:16])


def pairing_commitment(invite_id: str, nonce: bytes | bytearray) -> bytes:
    """What the QR carries in place of the desktop's pairing nonce, which the accept reveals."""
    return transcript("nv1/pair/commit", invite_id, nonce)


def pairing_transcript(
    invite_id: str, de_pk: bytes, pe_pk: bytes, dsig_pk: bytes, psig_pk: bytes, pkx_pk: bytes, name: str, commitment: bytes
) -> bytes:
    """T of pairing version 2: both signatures and the keys k2/k3 cover it, the commitment included."""
    return transcript("nv1/pair/v2", invite_id, de_pk, pe_pk, dsig_pk, psig_pk, pkx_pk, name, commitment)


def sas_digits(shared: bytes | bytearray, t: bytes, nonce: bytes | bytearray) -> str:
    """The 6 digits. They cover the desktop's nonce, which only the desktop knows until the hello is in, and the
    phone's fresh exchange key, which comes after the desktop committed to that nonce: neither side can pick its
    part once it knows what the other screen will show (ADR 0005, amendment of 2026-11-24)."""
    raw = nkdf(shared, "pair/sas", t, nonce)
    try:
        return f"{int.from_bytes(raw[:4], 'big') % 1_000_000:06d}"
    finally:
        sodium.memzero(raw)


def phone_kek(z: bytes | bytearray, profile_id: str, envelope_id: str, phone_id: str, eph_pk: bytes, dsig_pk: bytes) -> bytearray:
    """The KEK a phone envelope opens with. It is bound to the desktop that made the envelope (its signing
    key): the phone derives it with the key of the desktop whose request it verified, so a request signed by
    any other paired desktop yields a key that opens nothing (audit V3, residual risk R59)."""
    return nkdf(z, "envelope/phone/desktop-bound", profile_id, envelope_id, phone_id, eph_pk, dsig_pk)


def response_key(shared: bytes | bytearray, request_hash: bytes) -> bytearray:
    return nkdf(shared, "unlock/response", request_hash)


def pairing_status_key(secret: bytes | bytearray, shared: bytes | bytearray, t: bytes) -> bytearray:
    """The key of a pairing's last line: from the QR secret, the exchange and the transcript, like k2 and k3."""
    return nkdf(secret, "pair/status", shared, t)


def unlock_status_key(shared: bytes | bytearray, request_hash: bytes) -> bytearray:
    """The key of an unlock's last line: from the same exchange as the response key, under a label of its own, so the
    phone's own sealed answer can never be sent back to it as this line."""
    return nkdf(shared, "unlock/status", request_hash)


def status_body(kind: str) -> dict:
    return {"t": kind, "v": STATUS_VERSION}


def seal_status(key: bytes | bytearray, kind: str, ad: bytes) -> dict:
    """`{"t": kind, "v": 1, "box": AEAD(key, canonical({"t": kind, "v": 1}), ad)}`: the outcome and the version are
    inside the box, and the box is under this session's key with the invite or request id as associated data."""
    return {**status_body(kind), "box": seal_json(key, status_body(kind), ad)}


def open_status(key: bytes | bytearray, message: dict, kind: str, ad: bytes) -> None:
    """Check a last line on the phone's side (tests/lib/phone_reference.py; Phone.java does the same). An error line
    raises its code; a bare line or another version `unsupported-version`; anything else that is not this session's
    sealed `kind` `bad-status`."""
    if not isinstance(message, dict):
        raise ProtocolError("bad-status")
    if message.get("t") == "error":
        code = message.get("code")
        raise ProtocolError(code if isinstance(code, str) and code else "bad-message")
    version = message.get("v")
    if message.get("t") == kind and (type(version) is not int or version != STATUS_VERSION):
        raise ProtocolError("unsupported-version")  # no fallback to the bare line
    if message.get("t") != kind or not isinstance(message.get("box"), dict):
        raise ProtocolError("bad-status")
    try:
        body = unseal_json(key, message["box"], ad)
    except ProtocolError:
        raise ProtocolError("bad-status") from None
    # The values read from the JSON, compared in canonical form, as Nv1.java compares the parsed map: neither side
    # compares the opened bytes, and `true` or `1.0` is not the version.
    if canonical(body) != canonical(status_body(kind)):
        raise ProtocolError("bad-status")


def request_signing_input(request: dict) -> bytes:
    return b"nv1/unlock/request" + canonical(request)


def response_signing_input(request_hash: bytes, box: dict) -> bytes:
    return b"nv1/unlock/response" + request_hash + canonical(box)


# -- identities ------------------------------------------------------------------------


@dataclass
class DesktopIdentity:
    """Per-installation signing (Ed25519) and key-exchange (X25519) keys, stored 0600."""

    sig_sk: bytearray
    sig_pk: bytes
    kx_sk: bytearray
    kx_pk: bytes

    @property
    def desktop_id(self) -> str:
        return desktop_id_for(self.sig_pk)

    @classmethod
    def generate(cls) -> DesktopIdentity:
        sig_sk, sig_pk = sodium.ed25519_keypair()
        kx_sk, kx_pk = sodium.x25519_keypair()
        return cls(sig_sk, sig_pk, kx_sk, kx_pk)

    @classmethod
    def load_or_create(cls, path: Path) -> DesktopIdentity:
        if path.exists():
            obj = json.loads(path.read_text(encoding="utf-8"))
            return cls(bytearray(b64d(obj["sig_sk"])), b64d(obj["sig_pk"]), bytearray(b64d(obj["kx_sk"])), b64d(obj["kx_pk"]))
        identity = cls.generate()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = json.dumps(
            {
                "sig_sk": b64e(identity.sig_sk),
                "sig_pk": b64e(identity.sig_pk),
                "kx_sk": b64e(identity.kx_sk),
                "kx_pk": b64e(identity.kx_pk),
            }
        ).encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        return identity


@dataclass
class PairedPhone:
    phone_id: str
    psig_pk: bytes
    pkx_pk: bytes
    name: str
    dsig_pk: bytes = b""  # the signing key of the desktop this phone was paired with

    def fields(self) -> dict:
        return {
            "phone_id": self.phone_id,
            "psig_pk": b64e(self.psig_pk),
            "pkx_pk": b64e(self.pkx_pk),
            "name": self.name,
            "dsig_pk": b64e(self.dsig_pk),
        }

    @classmethod
    def from_fields(cls, obj: dict) -> PairedPhone:
        dsig = obj.get("dsig_pk")
        return cls(obj["phone_id"], b64d(obj["psig_pk"]), b64d(obj["pkx_pk"]), obj.get("name", ""), b64d(dsig) if dsig else b"")


# -- pairing ------------------------------------------------------------------------------


class Pairing:
    """One pairing attempt: QR invite (with a commitment) → hello → accept (opens it; + 6 digits) → confirm."""

    def __init__(self, identity: DesktopIdentity, desktop_name: str, address: str = "", clock: Clock = time.time):
        self.identity = identity
        self.desktop_name = desktop_name
        self.clock = clock
        self.invite_id = b64e(secrets.token_bytes(16))
        self.secret = sodium.random_bytes(32)
        self.de_sk, self.de_pk = sodium.x25519_keypair()
        # Leaves this process only inside the accept to the one hello this invite takes.
        self.nonce = sodium.random_bytes(NONCE_BYTES)
        self.commitment = pairing_commitment(self.invite_id, self.nonce)
        self.expiry = int(clock()) + PAIRING_TTL
        self.address = address
        self.state = "invited"
        self.sas: str | None = None
        self._shared: bytearray | None = None
        self._t: bytes | None = None
        self._phone: PairedPhone | None = None
        self._status_key: bytearray | None = None

    def invite(self) -> dict:
        """The QR payload. It carries the pairing secret: show it only on this screen."""
        return {
            "v": PAIRING_VERSION,
            "i": self.invite_id,
            "k": b64e(self.de_pk),
            "s": b64e(self.secret),
            "d": b64e(self.identity.sig_pk),
            "c": b64e(self.commitment),
            "a": self.address,
            "e": self.expiry,
        }

    def _check(self, msg: dict, state: str) -> None:
        if self.state != state:
            raise ProtocolError("bad-state")
        if self.clock() > self.expiry:
            self.cancel()
            raise ProtocolError("expired")
        if msg.get("i") != self.invite_id:
            raise ProtocolError("bad-message")

    def on_hello(self, msg: dict) -> dict:
        self._check(msg, "invited")
        if msg.get("v") != PAIRING_VERSION:
            self.cancel()  # a phone that speaks another version: no fallback, and this invite is spent
            raise ProtocolError("unsupported-version")
        try:
            pe_pk = b64d(msg["pe"])
            shared = sodium.x25519(self.de_sk, pe_pk)
        except (KeyError, TypeError, ValueError, sodium.CryptoError):
            raise ProtocolError("bad-message") from None
        k1 = nkdf(self.secret, "pair/k1", shared, self.invite_id, self.de_pk, pe_pk)
        try:
            body = unseal_json(k1, msg.get("box"), self.invite_id.encode())
        except ProtocolError:
            sodium.memzero(shared)
            self.cancel()  # someone without the QR secret: end this attempt
            raise
        finally:
            sodium.memzero(k1)
        try:
            psig_pk, pkx_pk, name = b64d(body["psig"]), b64d(body["pkx"]), str(body.get("name", ""))[:64]
            if len(psig_pk) != sodium.ED25519_PK_BYTES or len(pkx_pk) != sodium.X25519_BYTES:
                raise ValueError("not the phone's keys")
        except (KeyError, TypeError, ValueError, AttributeError):
            sodium.memzero(shared)
            self.cancel()
            raise ProtocolError("bad-message") from None
        t = pairing_transcript(self.invite_id, self.de_pk, pe_pk, self.identity.sig_pk, psig_pk, pkx_pk, name, self.commitment)
        sig_d = sodium.sign(self.identity.sig_sk, b"nv1/pair/desktop" + t)
        k2 = nkdf(self.secret, "pair/k2", shared, t)
        body = {"dkx": b64e(self.identity.kx_pk), "name": self.desktop_name, "sig": b64e(sig_d), "n": b64e(self.nonce)}
        try:
            box = seal_json(k2, body, self.invite_id.encode())
        finally:
            sodium.memzero(k2)
        self._shared, self._t = shared, t
        self._phone = PairedPhone(phone_id_for(psig_pk), psig_pk, pkx_pk, name, self.identity.sig_pk)
        self.sas = sas_digits(shared, t, self.nonce)
        self.state = "compare"
        return {"i": self.invite_id, "box": box}

    def complete(self, msg: dict, user_confirmed_sas: bool) -> PairedPhone:
        """The phone's confirmation plus the user's answer to "do the 6 digits match?"."""
        self._check(msg, "compare")
        if not user_confirmed_sas:
            self.cancel()
            raise ProtocolError("sas-mismatch")
        k3 = nkdf(self.secret, "pair/k3", self._shared, self._t)
        try:
            body = unseal_json(k3, msg.get("box"), self.invite_id.encode())
        finally:
            sodium.memzero(k3)
        try:
            signature = b64d(body.get("sig", ""))
        except (TypeError, ValueError, AttributeError):
            signature = b""
        if not sodium.verify(self._phone.psig_pk, b"nv1/pair/phone" + self._t, signature):
            self.cancel()
            raise ProtocolError("bad-signature")
        phone = self._phone
        status_key = pairing_status_key(self.secret, self._shared, self._t)
        self.cancel()
        self._status_key = status_key  # kept only for paired_message(), once the phone is saved
        self.state = "paired"
        return phone

    def paired_message(self) -> dict:
        """The last line, once the phone is saved: the phone records this desktop only when it opens (#649)."""
        if self.state != "paired" or self._status_key is None:
            raise ProtocolError("bad-state")
        try:
            return seal_status(self._status_key, "paired", self.invite_id.encode())
        finally:
            sodium.memzero(self._status_key)
            self._status_key = None

    def cancel(self) -> None:
        for buf in (self.secret, self.de_sk, self.nonce, self._shared, self._status_key):
            sodium.memzero(buf)
        self._shared = None
        self._status_key = None
        self.state = "cancelled"


# -- phone envelopes ----------------------------------------------------------------------


def _phone_fields(vault: Vault, phone: PairedPhone, envelope_id: str) -> tuple[dict, bytearray]:
    if len(phone.dsig_pk) != sodium.ED25519_PK_BYTES:
        raise ProtocolError("phone-needs-pairing")  # no desktop to bind the envelope to
    eph_sk, eph_pk = sodium.x25519_keypair()
    try:
        z = sodium.x25519(eph_sk, phone.pkx_pk)
    finally:
        sodium.memzero(eph_sk)
    try:
        kek = phone_kek(z, vault.profile_id, envelope_id, phone.phone_id, eph_pk, phone.dsig_pk)
    finally:
        sodium.memzero(z)
    return {**phone.fields(), "eph_pk": b64e(eph_pk)}, kek


def add_phone(vault: Vault, phone: PairedPhone, label: str = "") -> Envelope:
    envelope_id = new_id()
    fields, kek = _phone_fields(vault, phone, envelope_id)
    try:
        return vault.add_kek("phone", kek, fields, label or phone.name, envelope_id)
    finally:
        sodium.memzero(kek)


def add_password_and_phone(
    vault: Vault, password: str, phone: PairedPhone, params: dict | None = None, label: str = ""
) -> Envelope:
    """One envelope that needs both the password and the phone (no single-factor path)."""
    if len(password) < 8:
        raise VaultError("password-too-short")
    envelope_id = new_id()
    pw_fields = stretch_params(params or PASSWORD_KDF)
    kek_pw = stretch(password.encode(), pw_fields)
    phone_fields, kek_phone = _phone_fields(vault, phone, envelope_id)
    kek = combined_kek(kek_pw, kek_phone)
    try:
        return vault.add_kek("combined", kek, {"password": pw_fields, "phone": phone_fields}, label, envelope_id)
    finally:
        for buf in (kek_pw, kek_phone, kek):
            sodium.memzero(buf)


def phone_part(env: Envelope) -> dict | None:
    if env.method == "phone":
        return env.data
    if env.method == "combined":
        return env.data.get("phone")
    return None


def _phone_keys(part: dict) -> tuple[str, bytes, bytes, str, bytes]:
    """phone_id, Psig_pk, Pkx_pk, eph_pk and the binding desktop's Dsig_pk from an envelope; a damaged
    envelope is an error, not a crash. An envelope made before desktop binding has no Dsig_pk: the phone
    can no longer open it, so it needs pairing again."""
    if "dsig_pk" not in part:
        raise ProtocolError("phone-needs-pairing")
    try:
        keys = (part["phone_id"], b64d(part["psig_pk"]), b64d(part["pkx_pk"]), part["eph_pk"], b64d(part["dsig_pk"]))
        b64d(keys[3])
    except (KeyError, TypeError, ValueError):
        raise ProtocolError("damaged-envelope") from None
    if (
        not isinstance(keys[0], str)
        or len(keys[1]) != sodium.ED25519_PK_BYTES
        or len(keys[2]) != sodium.X25519_BYTES
        or len(keys[4]) != sodium.ED25519_PK_BYTES
    ):
        raise ProtocolError("damaged-envelope")
    return keys


def remove_phone(vault: Vault, phone_id: str) -> int:
    """Revoke a phone in this profile: delete every envelope it can open. Returns how many."""
    doomed = [e.id for e in vault.envelopes() if (phone_part(e) or {}).get("phone_id") == phone_id]
    for envelope_id in doomed:
        vault.remove(envelope_id)
    return len(doomed)


# -- unlock -------------------------------------------------------------------------------


@dataclass
class _Pending:
    request: dict
    request_hash: bytes
    session_sk: bytearray
    envelope: Envelope
    expiry: int
    profile_id: str


@dataclass
class PhoneUnlock:
    """Signed, expiring, one-shot unlock requests and their responses."""

    identity: DesktopIdentity
    desktop_name: str
    clock: Clock = time.time
    pending: dict[str, _Pending] = field(default_factory=dict)
    used: list[str] = field(default_factory=list)
    # The key of each accepted request's last line, until unlocked_message() or forget_status() wipes it (#649).
    status: dict[str, bytearray] = field(default_factory=dict)

    def request(self, vault: Vault, envelope_id: str, profile_name: str) -> dict:
        env = next((e for e in vault.envelopes() if e.id == envelope_id), None)
        part = phone_part(env) if env else None
        if part is None:
            raise ProtocolError("unpaired")
        phone_id, _, _, eph_pk, dsig_pk = _phone_keys(part)
        if dsig_pk != self.identity.sig_pk:
            raise ProtocolError("phone-needs-pairing")  # made by another desktop identity: the phone answers for ours
        for req_id in [r for r, p in self.pending.items() if p.profile_id == vault.profile_id]:
            self.cancel(req_id)  # one pending request per profile
        session_sk, session_pk = sodium.x25519_keypair()
        request = {
            "v": 1,
            "req_id": b64e(secrets.token_bytes(16)),
            "op": "unlock-profile",
            "profile_id": vault.profile_id,
            "profile_name": profile_name,
            "desktop_id": self.identity.desktop_id,
            "desktop_name": self.desktop_name,
            "envelope_id": env.id,
            "phone_id": phone_id,
            "eph_pk": eph_pk,
            "s_pk": b64e(session_pk),
            "expiry": int(self.clock()) + REQUEST_TTL,
        }
        signature = sodium.sign(self.identity.sig_sk, request_signing_input(request))
        self.pending[request["req_id"]] = _Pending(
            request, sodium.hash32(canonical(request)), session_sk, env, request["expiry"], vault.profile_id
        )
        return {"r": dict(request), "sig": b64e(signature)}

    def cancel(self, req_id: str | None = None) -> None:
        for key in [req_id] if req_id else list(self.pending):
            pending = self.pending.pop(key, None)
            if pending:
                sodium.memzero(pending.session_sk)
                self._remember(key)
        if req_id is None:
            self.forget_status()

    def unlocked_message(self, req_id: str) -> dict:
        """The last line of an unlock that mounted the profile: the phone says "unlocked" only when it opens (#649)."""
        key = self.status.pop(req_id, None)
        if key is None:
            raise ProtocolError("bad-state")
        try:
            return seal_status(key, "ok", req_id.encode())
        finally:
            sodium.memzero(key)

    def forget_status(self, req_id: str | None = None) -> None:
        """Wipe the key of a last line that will not be sent (the mount failed or was cancelled)."""
        for key in [req_id] if req_id else list(self.status):
            sodium.memzero(self.status.pop(key, None))

    def _remember(self, req_id: str) -> None:
        self.used.append(req_id)
        del self.used[:-REPLAY_CACHE]

    def accept(self, response: dict, profile_id: str | None = None) -> tuple[Envelope, bytearray]:
        """Verify a response; return the envelope and the phone's KEK. One shot per request."""
        req_id = response.get("req_id")
        pending = self.pending.get(req_id) if isinstance(req_id, str) else None
        if pending is None:
            raise ProtocolError("replay" if req_id in self.used else "unknown-request")
        if profile_id is not None and pending.profile_id != profile_id:
            raise ProtocolError("wrong-profile")
        if self.clock() > pending.expiry:
            self.cancel(req_id)
            raise ProtocolError("expired")
        phone_id, psig_pk, pkx_pk, _, _ = _phone_keys(phone_part(pending.envelope))
        if response.get("phone_id") != phone_id:
            raise ProtocolError("unpaired")
        refused = "error" in response
        payload = {"error": str(response["error"])} if refused else response.get("box")
        try:
            signature = b64d(response.get("sig", ""))
        except (TypeError, ValueError):
            raise ProtocolError("bad-signature") from None
        if not isinstance(payload, dict):
            raise ProtocolError("bad-signature")
        try:
            signed = response_signing_input(pending.request_hash, payload)
        except RecursionError:
            # Python 3.11's encoder gives up one level before its decoder: a box the link accepted (#755).
            raise ProtocolError("bad-signature") from None
        if not sodium.verify(psig_pk, signed, signature):
            raise ProtocolError("bad-signature")  # not from the phone: keep waiting for the real answer
        if refused:
            self.cancel(req_id)
            code = payload["error"]
            raise ProtocolError(code if code in PHONE_REFUSALS else "phone-error")
        box = payload
        try:
            shared = sodium.x25519(pending.session_sk, pkx_pk)
        except sodium.CryptoError:
            self.cancel(req_id)
            raise ProtocolError("damaged-envelope") from None
        rk = response_key(shared, pending.request_hash)
        status_key = unlock_status_key(shared, pending.request_hash)
        sodium.memzero(shared)
        try:
            kek = unseal(rk, box, req_id.encode())
        except ProtocolError:
            sodium.memzero(status_key)
            raise
        finally:
            sodium.memzero(rk)
            self.cancel(req_id)
        if len(kek) != sodium.KEY_BYTES:
            sodium.memzero(kek)
            sodium.memzero(status_key)
            raise ProtocolError("bad-message")
        self.status[req_id] = status_key
        return pending.envelope, kek
