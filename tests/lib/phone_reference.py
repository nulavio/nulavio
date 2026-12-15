"""Reference phone for protocol nv1: the Companion app's side, in Python, for tests.

It follows docs/architecture/vault-and-unlock.md and is the executable spec the
Android app (S11) must match. Keys stay in memory here; on a phone they sit
encrypted under a Keystore key with per-use authentication, which `biometric` simulates.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from nulavio_launcher.vault import sodium
from nulavio_launcher.vault.core import b64d, b64e, canonical
from nulavio_launcher.vault.phone import (
    CLOCK_SKEW,
    MAX_REQUEST_AHEAD,
    NONCE_BYTES,
    PAIRING_VERSION,
    PairedPhone,
    ProtocolError,
    desktop_id_for,
    nkdf,
    open_status,
    pairing_commitment,
    pairing_status_key,
    pairing_transcript,
    phone_id_for,
    phone_kek,
    request_signing_input,
    response_key,
    response_signing_input,
    sas_digits,
    seal,
    seal_json,
    unlock_status_key,
    unseal_json,
)


class PhoneRejected(Exception):
    """The phone refused a message and sends nothing back."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ReferencePhone:
    def __init__(self, name: str = "Test phone", clock: Callable[[], float] = time.time):
        self.name = name
        self.clock = clock
        self.sig_sk, self.sig_pk = sodium.ed25519_keypair()
        self.kx_sk, self.kx_pk = sodium.x25519_keypair()
        self.phone_id = phone_id_for(self.sig_pk)
        self.desktops: dict[str, dict] = {}
        self.seen: set[str] = set()
        self.biometric = "ok"  # "ok", "unavailable", "locked"
        self._pairing: dict | None = None
        self._confirmed: dict | None = None  # a pairing confirmed here, until the desktop's sealed "paired"
        self._unlock_status: tuple[str, bytearray] | None = None  # the request answered, until the sealed "ok"

    def export_state(self) -> dict:
        """Artificial test keys only (fixtures); a real phone never exports them."""
        return {
            "name": self.name,
            "sig_sk": b64e(self.sig_sk),
            "sig_pk": b64e(self.sig_pk),
            "kx_sk": b64e(self.kx_sk),
            "kx_pk": b64e(self.kx_pk),
            "desktops": {k: {"dsig_pk": b64e(v["dsig_pk"]), "name": v["name"]} for k, v in self.desktops.items()},
        }

    @classmethod
    def from_state(cls, state: dict, clock: Callable[[], float] = time.time) -> ReferencePhone:
        phone = cls(state["name"], clock)
        phone.sig_sk, phone.sig_pk = bytearray(b64d(state["sig_sk"])), b64d(state["sig_pk"])
        phone.kx_sk, phone.kx_pk = bytearray(b64d(state["kx_sk"])), b64d(state["kx_pk"])
        phone.phone_id = phone_id_for(phone.sig_pk)
        phone.desktops = {k: {"dsig_pk": b64d(v["dsig_pk"]), "name": v["name"]} for k, v in state["desktops"].items()}
        return phone

    def as_paired(self, dsig_pk: bytes = b"") -> PairedPhone:
        return PairedPhone(self.phone_id, self.sig_pk, self.kx_pk, self.name, dsig_pk)

    # -- pairing -------------------------------------------------------------------

    def scan(self, qr: dict) -> dict:
        if qr.get("v") != PAIRING_VERSION:
            raise PhoneRejected("unsupported-version")  # no fallback to an older pairing
        if self.clock() > qr["e"]:
            raise PhoneRejected("expired")
        try:
            commitment = b64d(qr["c"])
        except (KeyError, TypeError, ValueError):
            raise PhoneRejected("bad-message") from None
        if len(commitment) != 32:
            raise PhoneRejected("bad-message")
        pe_sk, pe_pk = sodium.x25519_keypair()
        de_pk, secret, invite = b64d(qr["k"]), b64d(qr["s"]), qr["i"]
        shared = sodium.x25519(pe_sk, de_pk)
        sodium.memzero(pe_sk)
        k1 = nkdf(secret, "pair/k1", shared, invite, de_pk, pe_pk)
        box = seal_json(k1, {"psig": b64e(self.sig_pk), "pkx": b64e(self.kx_pk), "name": self.name}, invite.encode())
        self._pairing = {"qr": qr, "pe_pk": pe_pk, "shared": shared, "secret": secret, "commitment": commitment}
        return {"v": PAIRING_VERSION, "i": invite, "pe": b64e(pe_pk), "box": box}

    def on_accept(self, msg: dict) -> str:
        """Check the desktop's signature against the key in the QR, and its nonce against the commitment in the QR;
        return the 6 digits to show."""
        p = self._pairing
        qr = p["qr"]
        dsig_pk = b64d(qr["d"])
        t = pairing_transcript(qr["i"], b64d(qr["k"]), p["pe_pk"], dsig_pk, self.sig_pk, self.kx_pk, self.name, p["commitment"])
        try:
            body = unseal_json(nkdf(p["secret"], "pair/k2", p["shared"], t), msg["box"], qr["i"].encode())
        except ProtocolError:
            self._pairing = None
            raise PhoneRejected("bad-message") from None  # the transcript differs: keys were swapped
        if not sodium.verify(dsig_pk, b"nv1/pair/desktop" + t, b64d(body["sig"])):
            self._pairing = None
            raise PhoneRejected("bad-signature")
        try:
            nonce = b64d(body["n"])
        except (KeyError, TypeError, ValueError):
            nonce = b""
        if len(nonce) != NONCE_BYTES or not sodium.equal(pairing_commitment(qr["i"], nonce), p["commitment"]):
            self._pairing = None
            raise PhoneRejected("bad-commitment")  # not the nonce the QR committed to: the digits would mean nothing
        p.update(t=t, dkx=b64d(body["dkx"]), desktop_name=body["name"], dsig_pk=dsig_pk)
        return sas_digits(p["shared"], t, nonce)

    def confirm(self) -> dict:
        """The user said the digits match: send the confirmation. The desktop is remembered only once its sealed
        "paired" is in (`on_paired`): the user may still say no on the computer (#649)."""
        p, self._pairing = self._pairing, None
        sig = sodium.sign(self.sig_sk, b"nv1/pair/phone" + p["t"])
        k3 = nkdf(p["secret"], "pair/k3", p["shared"], p["t"])
        self._confirmed = {
            "invite": p["qr"]["i"],
            "key": pairing_status_key(p["secret"], p["shared"], p["t"]),
            "dsig_pk": p["dsig_pk"],
            "name": p["desktop_name"],
        }
        return {"i": p["qr"]["i"], "box": seal_json(k3, {"sig": b64e(sig)}, p["qr"]["i"].encode())}

    def on_paired(self, msg: dict) -> None:
        """The desktop's last line: record the desktop only if it is this pairing's sealed "paired" (#649)."""
        c, self._confirmed = self._confirmed, None
        if c is None:
            raise PhoneRejected("bad-state")
        try:
            open_status(c["key"], msg, "paired", c["invite"].encode())
        except ProtocolError as exc:
            raise PhoneRejected(exc.code) from None
        finally:
            sodium.memzero(c["key"])
        self.desktops[desktop_id_for(c["dsig_pk"])] = {"dsig_pk": c["dsig_pk"], "name": c["name"]}

    # -- unlock --------------------------------------------------------------------

    def check(self, signed: dict) -> dict:
        """What the phone shows before asking the user: the request, with the desktop's name taken
        from the phone's own pairing record, never from the request (audit V3)."""
        r = signed["r"]
        desktop = self.desktops.get(r.get("desktop_id"))
        if desktop is None:
            raise PhoneRejected("unpaired-desktop")
        if not sodium.verify(desktop["dsig_pk"], request_signing_input(r), b64d(signed["sig"])):
            raise PhoneRejected("bad-signature")
        if self.clock() > r["expiry"] + CLOCK_SKEW:
            raise PhoneRejected("expired")
        if r["expiry"] > self.clock() + MAX_REQUEST_AHEAD:
            raise PhoneRejected("bad-expiry")  # made to stay valid longer than one request may
        if r["req_id"] in self.seen:
            raise PhoneRejected("replay")
        if r.get("phone_id") != self.phone_id or r.get("op") != "unlock-profile":
            raise PhoneRejected("not-for-this-phone")
        return {**r, "desktop_name": desktop["name"]}

    def handle(self, signed: dict, approve: bool = True) -> dict:
        self.check(signed)
        r = signed["r"]
        desktop = self.desktops[r["desktop_id"]]
        self.seen.add(r["req_id"])
        self._forget_unlock()  # one answered request at a time
        request_hash = sodium.hash32(canonical(r))
        if self.biometric != "ok" or not approve:
            code = (
                "declined"
                if self.biometric == "ok"
                else {"unavailable": "biometric-unavailable"}.get(self.biometric, "device-locked")
            )
            return self._signed(r, request_hash, {"error": code}, error=True)
        z = sodium.x25519(self.kx_sk, b64d(r["eph_pk"]))
        kek = phone_kek(z, r["profile_id"], r["envelope_id"], self.phone_id, b64d(r["eph_pk"]), desktop["dsig_pk"])
        shared = sodium.x25519(self.kx_sk, b64d(r["s_pk"]))
        rk = response_key(shared, request_hash)
        box = seal(rk, kek, r["req_id"].encode())
        self._unlock_status = (r["req_id"], unlock_status_key(shared, request_hash))
        for buf in (z, kek, shared, rk):
            sodium.memzero(buf)
        return self._signed(r, request_hash, box)

    def on_unlocked(self, msg: dict) -> bool:
        """The desktop's last line after an approval: True only for this request's sealed "ok" (#649)."""
        pending, self._unlock_status = self._unlock_status, None
        if pending is None:
            raise PhoneRejected("bad-state")
        req_id, key = pending
        try:
            open_status(key, msg, "ok", req_id.encode())
        except ProtocolError as exc:
            raise PhoneRejected(exc.code) from None
        finally:
            sodium.memzero(key)
        return True

    def _forget_unlock(self) -> None:
        if self._unlock_status is not None:
            sodium.memzero(self._unlock_status[1])
            self._unlock_status = None

    def _signed(self, r: dict, request_hash: bytes, payload: dict, error: bool = False) -> dict:
        sig = b64e(sodium.sign(self.sig_sk, response_signing_input(request_hash, payload)))
        body = {"error": payload["error"]} if error else {"box": payload}
        return {"req_id": r["req_id"], "phone_id": self.phone_id, "sig": sig, **body}


def pair(desktop_pairing, phone: ReferencePhone, desktop_confirms: bool = True) -> PairedPhone:
    """Run the whole pairing; both sides compare the 6 digits, and the phone records the desktop on its last line."""
    accept = desktop_pairing.on_hello(phone.scan(desktop_pairing.invite()))
    phone_sas = phone.on_accept(accept)
    assert phone_sas == desktop_pairing.sas, "the 6 digits must match on both screens"
    paired = desktop_pairing.complete(phone.confirm(), user_confirmed_sas=desktop_confirms)
    phone.on_paired(desktop_pairing.paired_message())
    return paired
