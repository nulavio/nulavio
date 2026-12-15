"""Fixed nv1 vectors from the desktop's own code (libsodium), for the Companion's Java implementation.

    python3 tests/lib/nv1_vectors.py > tests/fixtures/nv1-vectors.json

Inputs are fixed byte patterns, never real keys. tests/unit/test_companion_protocol.py checks
that the committed file is what this script writes; android/nv1 checks Java against it.
"""

from __future__ import annotations

import ctypes
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "launcher"))

from nulavio_launcher.vault import link, sodium
from nulavio_launcher.vault.core import b64e, canonical
from nulavio_launcher.vault.phone import (
    nkdf,
    pairing_commitment,
    pairing_status_key,
    pairing_transcript,
    phone_id_for,
    phone_kek,
    response_key,
    sas_digits,
    status_body,
    transcript,
    unlock_status_key,
)


def pattern(start: int, n: int = 32) -> bytes:
    return bytes((start + i) % 256 for i in range(n))


def x25519_public(sk: bytes) -> bytes:
    out = ctypes.create_string_buffer(32)
    sodium.lib().crypto_scalarmult_base(out, sk)
    return out.raw


def ed25519_from_seed(seed: bytes) -> tuple[bytes, bytes]:
    pk, sk = ctypes.create_string_buffer(32), ctypes.create_string_buffer(64)
    sodium.lib().crypto_sign_seed_keypair(pk, sk, seed)
    return sk.raw, pk.raw


def build() -> dict:
    key, other = pattern(0), pattern(32)
    seed = pattern(64)
    sign_sk, sign_pk = ed25519_from_seed(seed)
    message = b"nv1/pair/phone" + pattern(100, 16)
    nonce = pattern(7, 24)
    shared = bytes(sodium.x25519(key, x25519_public(other)))
    t = transcript("invite-1", pattern(1, 32), b"", "Pixel é")
    pair_nonce = pattern(200)
    commitment = pairing_commitment("invite-1", pair_nonce)
    pair_keys = [pattern(10), pattern(20), pattern(30), pattern(40), pattern(50)]  # de, pe, Dsig, Psig, Pkx
    obj = {
        "b": 1,
        "a": "é café",
        "c": {"z": [1, "x", True, None, -5], "y": {}},
        "d": '\x7f\n"\\ \U0001f600 tab\t',
        "expiry": 1793074275,
    }
    return {
        "_note": "Fixed byte patterns, never real keys. Regenerate with tests/lib/nv1_vectors.py.",
        "canonical": {"object": obj, "bytes": canonical(obj).decode("ascii")},
        "hash32": {"message": b64e(b"abc"), "out": b64e(sodium.hash32(b"abc"))},
        "kdf": {
            "key": b64e(key),
            "label": "pair/k1",
            "parts": [b64e(pattern(1, 5)), "invite-1", b64e(other)],
            "out": b64e(nkdf(key, "pair/k1", pattern(1, 5), "invite-1", other)),
        },
        "transcript": {"parts": ["invite-1", b64e(pattern(1, 32)), b64e(b""), "Pixel é"], "out": b64e(t)},
        "sas": {"shared": b64e(shared), "t": b64e(t), "n": b64e(pair_nonce), "digits": sas_digits(shared, t, pair_nonce)},
        "pairing_commitment": {"invite": "invite-1", "n": b64e(pair_nonce), "out": b64e(commitment)},
        "pairing_transcript": {
            "invite": "invite-1",
            "keys": [b64e(k) for k in pair_keys],
            "name": "Pixel é",
            "commitment": b64e(commitment),
            "out": b64e(pairing_transcript("invite-1", *pair_keys, "Pixel é", commitment)),
        },
        "x25519": {
            "sk": b64e(key),
            "pk": b64e(x25519_public(other)),
            "shared": b64e(shared),
            "public_of_sk": b64e(x25519_public(key)),
        },
        "ed25519": {
            "seed": b64e(seed),
            "pk": b64e(sign_pk),
            "message": b64e(message),
            "signature": b64e(sodium.sign(sign_sk, message)),
        },
        "aead": {
            "key": b64e(key),
            "nonce": b64e(nonce),
            "plaintext": b64e(b"plain text"),
            "ad": b64e(b"ad"),
            "ciphertext": b64e(sodium.aead_encrypt(key, nonce, b"plain text", b"ad")),
        },
        "ids": {"pk": b64e(sign_pk), "id": phone_id_for(sign_pk)},
        "instance_names": [
            ["p", "invite-1", link.instance_name("p", "invite-1")],
            ["u", "req-1", link.instance_name("u", "req-1")],
        ],
        "phone_kek": {
            "z": b64e(shared),
            "profile_id": "prof-1",
            "envelope_id": "env-1",
            "phone_id": "phone-1",
            "eph_pk": b64e(other),
            "dsig_pk": b64e(sign_pk),
            "out": b64e(phone_kek(shared, "prof-1", "env-1", "phone-1", other, sign_pk)),
        },
        "response_key": {"shared": b64e(shared), "request_hash": b64e(pattern(9)), "out": b64e(response_key(shared, pattern(9)))},
        # #649: the keys of the last lines, and the sealed "paired" and "ok" under them (a fixed nonce here only). The
        # QR secret is the fixed bytes 00…1f, like the other keys here; each box is under the "out" above it in order.
        "pairing_status_key": {
            "secret": b64e(key),
            "shared": b64e(shared),
            "t": b64e(t),
            "out": b64e(pairing_status_key(key, shared, t)),
        },
        "unlock_status_key": {
            "shared": b64e(shared),
            "request_hash": b64e(pattern(9)),
            "out": b64e(unlock_status_key(shared, pattern(9))),
        },
        "status_boxes": [
            status_box(pairing_status_key(key, shared, t), "paired", "invite-1", nonce),
            status_box(unlock_status_key(shared, pattern(9)), "ok", "req-1", nonce),
        ],
    }


def status_box(key: bytes | bytearray, kind: str, ad: str, nonce: bytes) -> dict:
    """A last line as the desktop sends it (phone.seal_status), with a fixed nonce so that it is the same each run."""
    ciphertext = sodium.aead_encrypt(key, nonce, canonical(status_body(kind)), ad.encode())
    return {"ad": ad, "message": {**status_body(kind), "box": {"n": b64e(nonce), "c": b64e(ciphertext)}}}


if __name__ == "__main__":
    print(json.dumps(build(), indent=1, sort_keys=True, ensure_ascii=True))
