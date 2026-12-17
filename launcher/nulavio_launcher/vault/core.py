"""Nulavio Vault core (ADR 0006): profile DEK, one AEAD envelope per unlock method.

The DEK is random, lives only in memory while a profile is unlocked, and is
stored only inside envelopes. Each envelope is XChaCha20-Poly1305 under a key
(KEK) that a method can recompute: a password (Argon2id), a recovery code, a
key in the OS keyring, or a paired phone (protocol nv1, phone.py). Envelope
headers are the AEAD associated data; every derivation is domain-separated;
`dek_check` proves an unlock recovered the right DEK; a MAC over the metadata
(keyed from the DEK) detects tampering after unlock. Writes are atomic.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import sodium

FORMAT = "nulavio-vault"
VERSION = 1
SUITE = "nv1"
CONTEXT = b"nulavio/vault/v1/"

# Argon2id parameters (libsodium "moderate" for passwords; recovery codes are
# high-entropy, so "interactive" suffices). Stored per envelope.
PASSWORD_KDF = {"ops": 3, "mem": 256 * 1024 * 1024}
RECOVERY_KDF = {"ops": 2, "mem": 64 * 1024 * 1024}

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
RECOVERY_GROUPS, RECOVERY_GROUP_LEN = 7, 4  # 28 symbols x 5 bits = 140 bits

METHOD_STATES = {
    "password": ("password_protected",),
    "recovery-code": ("password_protected",),
    "os-keyring": ("os_user_protected",),
    "phone": ("phone_key_release_verified",),
    "combined": ("password_protected", "phone_key_release_verified"),
}


class VaultError(RuntimeError):
    """A stable error code for the UI (`code`), plus a message for logs (never a secret). `left_open`: an unlock's error
    whose clean-up after a failed generation check refused to unmount the volume, which it left mounted and decrypted
    (storage.Container._clean_up, #1570); the code stays the check's, and the words say the profile was left unlocked."""

    left_open = False

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def printable(name: str) -> str:
    """A profile's name or a folder's, as a `nulavio vault` line says it, in one line and printable characters only
    (#1070, #1140): with --path the name is the folder's, which can hold a line feed or a terminal's escape. Each
    character on its own, as profiles._mount_type() says a mount type: one that is not printable (a line feed, an escape, a C1
    control, a line separator, a bidi control) is written as repr writes it (\\n, \\x1b, \\u2028), a byte of the name
    that is not UTF-8 (a lone surrogate, PEP 383) as \\xNN, as doctor does (#963), and a backslash doubled, so that
    none of those is read into a name that holds it. A launcher profile's name has none of these: it is said as it is.
    Here, below profiles and storage, for the refusals whose words are `code: detail` (no MESSAGES entry in vault.cli:
    "unreadable", "exists", "missing"), where the detail names a folder (#1140 review), and for the other details
    there that are read from outside: a key file's version and suite (_shown) and secret-tool's error (#1303)."""
    out = []
    for char in name:
        if char == "\\":
            out.append("\\\\")
        elif 0xDC80 <= ord(char) <= 0xDCFF:
            out.append(f"\\x{ord(char) - 0xDC00:02x}")
        else:
            out.append(char if char.isprintable() else repr(char)[1:-1])
    return "".join(out)


def b64e(data: bytes | bytearray) -> str:
    return base64.urlsafe_b64encode(bytes(data)).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def kdf(key: bytes | bytearray, label: str, *parts: bytes | str, context: bytes = CONTEXT) -> bytearray:
    """BLAKE2b keyed with `key`, over a labelled, length-prefixed encoding of `parts`."""
    message = bytearray(context + label.encode() + b"\x00")
    for part in parts:
        data = part.encode() if isinstance(part, str) else bytes(part)
        message += len(data).to_bytes(4, "big") + data
    return sodium.blake2b(key, bytes(message))


# -- recovery codes -----------------------------------------------------------------


def new_recovery_code() -> str:
    symbols = "".join(secrets.choice(CROCKFORD) for _ in range(RECOVERY_GROUPS * RECOVERY_GROUP_LEN))
    return "-".join(symbols[i : i + RECOVERY_GROUP_LEN] for i in range(0, len(symbols), RECOVERY_GROUP_LEN))


def normalize_recovery_code(text: str) -> bytes:
    """Accept lower case, spaces and the usual look-alikes (O→0, I/L→1)."""
    cleaned = text.upper().replace("-", "").replace(" ", "").replace("O", "0").replace("I", "1").replace("L", "1")
    if len(cleaned) != RECOVERY_GROUPS * RECOVERY_GROUP_LEN or any(c not in CROCKFORD for c in cleaned):
        raise VaultError("recovery-code-malformed")
    return cleaned.encode()


# -- metadata ---------------------------------------------------------------------------


@dataclass
class Envelope:
    id: str
    method: str
    data: dict  # method-specific fields (kdf params, phone id, keyring ref, ...)
    nonce: str
    ct: str
    created: str
    label: str = ""

    def header(self, profile_id: str) -> bytes:
        """AEAD associated data: binds the envelope to its profile, method and fields."""
        return canonical(
            {
                "format": FORMAT,
                "version": VERSION,
                "suite": SUITE,
                "profile": profile_id,
                "envelope": self.id,
                "method": self.method,
                "data": self.data,
            }
        )

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "method": self.method,
            "data": self.data,
            "nonce": self.nonce,
            "ct": self.ct,
            "created": self.created,
            "label": self.label,
        }

    @classmethod
    def from_json(cls, obj: dict) -> Envelope:
        return cls(obj["id"], obj["method"], obj.get("data", {}), obj["nonce"], obj["ct"], obj["created"], obj.get("label", ""))


def new_id() -> str:
    return uuid.uuid4().hex


def _names_a_profile(value: Any) -> bool:
    """Whether a key file's `profile_id` can be a profile's: the 32 lowercase hex digits of the uuid Vault.create()
    makes, which a new key keeps. Asked only of a damaged vault.json, whose copy is checked against the profile it
    names: an empty id, or any other no profile has, names none, and its copy is unchecked (#1079)."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _envelope_well_formed(e: Any) -> bool:
    """Each field the launcher reads, of the kind `Envelope` holds: a key file put back by hand or damaged whose
    envelope has an unknown method or an id that is not a string reads as damaged, never as a KeyError or
    TypeError later in `vault status` (#972)."""
    return (
        isinstance(e, dict)
        and all(isinstance(e.get(name), str) for name in ("id", "method", "nonce", "ct", "created"))
        and e["method"] in METHOD_STATES
        and isinstance(e.get("data", {}), dict)
        and isinstance(e.get("label", ""), str)
    )


def _well_formed(meta: dict) -> bool:
    try:
        return (
            isinstance(meta["profile_id"], str)
            and isinstance(meta["dek_check"], str)
            and isinstance(meta.get("policy", {}), dict)
            and isinstance(meta["envelopes"], list)
            and all(_envelope_well_formed(e) for e in meta["envelopes"])
            # Two envelopes with one id: removing one takes both away, and an unlock by id tries only the first (#1022).
            and len({e["id"] for e in meta["envelopes"]}) == len(meta["envelopes"])
            and _generation(meta) is not None
            and ("pending_recovery" not in meta or _pending_well_formed(meta["pending_recovery"]))
        )
    except (KeyError, TypeError):
        return False


def _pending_well_formed(pending: Any) -> bool:
    """A replacement record as `replace_recovery_code` writes it: one whose `new` is a list, or a null record (Nulavio
    takes the record away, never writes null), is damaged, never "no replacement", which would count a code nobody
    saw as a way in (#972 review, rounds 1 and 2)."""
    return (
        isinstance(pending, dict)
        and isinstance(pending.get("new"), str)
        and isinstance(pending.get("old"), list)
        and all(isinstance(i, str) for i in pending["old"])
    )


def _generation(meta: dict) -> int | None:
    """The counter `save()` writes: a whole number, 0 when there is none yet. Any other value (a fraction, a string,
    a bool, a negative number, or JSON 1e309, which reads as infinity) is no counter Nulavio wrote, so it is unknown,
    never rounded to one: a key file with it is damaged, and a damaged vault.json with it has no generation to
    compare a copy with (#1022, from the #972 review)."""
    value = meta.get("generation", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _shown(value: Any) -> str:
    """A key file's value for a log message: a list or an object is shown by its kind only, because one nested deep
    enough to parse still raised RecursionError when made into text, out of `load()` (#1024). A string from the file
    is said in printable characters (printable()), since `nulavio vault` prints it as the detail of its
    `unsupported-version` line: a line feed or a terminal's escape in it stays one line, with no escape byte (#1303)."""
    if value is None or isinstance(value, (str, int, float)):
        return printable(str(value))
    return type(value).__name__


# Far more than any key file Nulavio writes, as storage.KEY_FILE_LIMIT: vault.json and its copy are read up to this
# many bytes, never whole (#841). A 200 MiB file of spaces put there by hand grew the reading process by 400 MiB.
KEY_FILE_READ_LIMIT = 4 * 1024 * 1024


def read_key_file(path: Path) -> str:
    """vault.json or its copy as text, read up to KEY_FILE_READ_LIMIT bytes and decoded as UTF-8. A longer one raises
    ValueError, as one that does not parse does: it is damaged, and load() takes the copy in its place (#841). A file
    that cannot be opened raises OSError, as read_text() did."""
    with open(path, "rb") as handle:
        data = handle.read(KEY_FILE_READ_LIMIT + 1)
    if len(data) > KEY_FILE_READ_LIMIT:
        raise ValueError(f"{path.name}: larger than any key file")
    return data.decode("utf-8")


def _drop_stale_backup(path: Path, meta: dict) -> None:
    """Remove a .bak older than vault.json: versions up to 160.0-0.1 kept the previous
    file there, with envelopes that had been removed or replaced (audit V2).

    A copy that is no older one Nulavio wrote is left in place, never an error: one nested too deep for the JSON
    decoder (RecursionError, #1024), or one whose generation is no whole number, such as JSON 1e309 (infinity), 0.5 or
    "0", which int() rounded or read as a lower one, and so deleted (#1024 review). `load()` never uses such a copy: it
    does not parse, or its generation is no whole number."""
    backup = path.with_suffix(path.suffix + ".bak")
    try:
        old = json.loads(read_key_file(backup))
        generation = _generation(old)
        if generation is not None and generation < _generation(meta):
            backup.unlink()
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        pass


class Vault:
    """One profile's key material. Load it locked; unlock with any envelope's method."""

    def __init__(self, path: Path, meta: dict):
        self.path = path
        self.meta = meta
        self.dek: bytearray | None = None
        self.tampered = False
        self.from_backup = False
        # The copy stood in for a vault.json that says nothing of the profile it was (it does not parse, is no key
        # file of this format, or names no profile, #1079): nothing checked that the copy is this profile's, or as new as
        # vault.json was. An unlock still tries it; `status` does not show it (check_shown, #1048).
        self.unchecked_copy = False
        self.opened_with: str | None = None  # the envelope the last unlock opened
        # What the last mount did with a recovery code replacement left unfinished: "finished", "undone", or
        # "unsettled" (it could not save: both codes still open the profile), "unknown" (it cannot tell whether it
        # saved: the profile's unlock methods say which code opens it); and "not-recorded" when it saved
        # but could not record that inside the volume (#187).
        self.settled: str | None = None
        self.settle_warning: str | None = None
        # The last unlock found the volume open, mounted by another request (profiles.unlock(), #793): its caller
        # leaves the profile open when its own auto-lock watcher cannot start, and does not lock it under the
        # unlock that opened it. False (lock again, fail closed) unless the mount said so.
        self.found_open = False
        # A protection that saved this key file and then failed (storage.encrypt_existing(), #974): whether its key
        # file was gone once it was done with it (undone, or refused before it was saved), looked at under the
        # migration lock, before another protection of the profile can save its own there. None: not looked at.
        self.key_file_gone: bool | None = None

    # -- persistence ---------------------------------------------------------------

    @classmethod
    def create(cls, path: Path, profile_id: str | None = None) -> Vault:
        """A new vault, unlocked, with no envelope yet (add one before saving)."""
        if path.exists():
            raise VaultError("exists", printable(str(path)))
        dek = sodium.random_bytes(sodium.KEY_BYTES)
        meta = {
            "format": FORMAT,
            "version": VERSION,
            "suite": SUITE,
            "profile_id": profile_id or uuid.uuid4().hex,
            "created": _now(),
            "dek_check": b64e(kdf(dek, "dek-check")),
            "policy": {},
            "envelopes": [],
            "key": {"created": _now()},
        }
        vault = cls(path, meta)
        vault.dek = dek
        return vault

    @classmethod
    def load(cls, path: Path) -> Vault:
        """Read vault.json, falling back to vault.json.bak if the main file is damaged (`as_on_disk`), and remove a
        .bak older than the vault.json read (_drop_stale_backup)."""
        vault = cls.as_on_disk(path)
        if not vault.from_backup:
            _drop_stale_backup(path, vault.meta)
        return vault

    @classmethod
    def as_on_disk(cls, path: Path) -> Vault:
        """What load() reads now, and from which file (`from_backup`), changing nothing on disk: a request checks under
        the profile's state lock that this is still the file and the content it authenticated against (#806).

        Read vault.json, falling back to vault.json.bak if the main file is damaged.

        A newer version or suite is refused, never "downgraded" to the backup. A damaged vault.json that names its
        profile takes only a copy of that profile, and one whose generation is known only a copy as new (#972 review).
        A vault.json nested too deep to parse takes no copy (#1024). One that says nothing of the profile it was (cut
        short, not JSON, larger than any key file and not read whole (read_key_file, #841), not a key file of this
        format, no profile id or one no profile has, such as an empty one, #1079) still takes its copy, for an unlock,
        which checks it under the profile's key and against the volume's record; `unchecked_copy` says so, and `status`
        shows it only while the profile is open and its volume's record vouches for it (#1048, #1061 review).
        """
        damaged = None  # the generation of a vault.json that reads but is damaged
        owner = None  # and the profile it names, when it names one
        for candidate in (path, path.with_suffix(path.suffix + ".bak")):
            try:
                meta = json.loads(read_key_file(candidate))
            except RecursionError:
                # Nested too deep for the decoder (#1024): neither a crash nor save() writes such a vault.json, and
                # nothing in it says which profile, generation or format it was, so no copy is checked against it to
                # stand in for it (#1024 review): it is unreadable. A copy like that is only one that does not parse.
                if candidate == path:
                    raise VaultError("unreadable", printable(str(path))) from None
                continue
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("format") != FORMAT:
                continue
            if meta.get("version") != VERSION or meta.get("suite") != SUITE:
                raise VaultError("unsupported-version", f"{_shown(meta.get('version'))}/{_shown(meta.get('suite'))}")
            if not _well_formed(meta):
                if candidate == path:
                    damaged = _generation(meta)
                    owner = meta.get("profile_id") if _names_a_profile(meta.get("profile_id")) else None
                continue
            # Another profile's key file put back as the copy is never shown as this profile's methods (#972 review).
            if candidate != path and owner is not None and meta["profile_id"] != owner:
                continue
            # A .bak older than that vault.json is the previous file kept by versions up to 160.0-0.1, with methods
            # since removed or replaced (audit V2): never shown as the profile's methods (#972 review).
            if candidate != path and damaged is not None and (_generation(meta) or 0) < damaged:
                continue
            vault = cls(path, meta)
            vault.from_backup = candidate != path
            vault.unchecked_copy = vault.from_backup and owner is None
            return vault
        raise VaultError("unreadable", printable(str(path)))

    def save(self, *, accept_changes: bool = False) -> None:
        """Atomic replace of vault.json and of its .bak copy. Requires the DEK (refreshes the MAC).

        A vault whose MAC did not match at unlock is refused unless the person reviewed
        its methods and accepted them (accept_changes): signing it again as a side effect
        of another change would make an injected envelope legitimate (audit V4).

        The .bak holds the same new content, never the previous file: a removed or
        replaced envelope must not stay on disk where its old secret still opens it.
        The copy is written first, so a crash in between leaves the previous
        vault.json (the change did not happen) next to a valid new copy.
        """
        self._require_unlocked()
        if self.tampered and not accept_changes:
            raise VaultError("metadata-tampered", "the profile's key file was changed outside Nulavio")
        if not self.meta["envelopes"]:
            raise VaultError("no-method")
        # A counter the encrypted storage will mirror (S5), so a rolled-back
        # vault.json (e.g. a revoked phone restored) can be detected.
        self.meta["generation"] = int(self.meta.get("generation", 0)) + 1
        # The volume keeps that record from its first mount: a key file that says so is refused when the
        # record is missing (storage.py, U-T21). Under the MAC, so it cannot be taken off without the DEK.
        self.meta["recorded"] = True
        self.meta["mac"] = b64e(self._mac())
        data = json.dumps(self.meta, indent=1, sort_keys=True).encode()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for target in (self.path.with_suffix(self.path.suffix + ".bak"), self.path):
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, target)
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def keyring_only_in_backup(self) -> list[str]:
        """The computer-login envelopes that vault.json.bak holds and this vault does not: what a save that failed
        between its two writes left in the copy alone (add-keyring's, #1339). Asked before the next change and its save,
        which writes the copy again without them; their keyring items open nothing after it, and the caller takes them
        back. Asked after a removal in memory, the removed method (which vault.json holds too) would be one of them.

        Only a copy of this profile, newer than this vault and whose MAC checks under its key, is read: one put there
        by hand, another profile's, an older one or one that does not parse gives nothing. Read once, under the
        profile's state lock, with the vault unlocked."""
        self._require_unlocked()
        backup = self.path.with_suffix(self.path.suffix + ".bak")
        try:
            meta = json.loads(read_key_file(backup))
            if not (isinstance(meta, dict) and meta.get("format") == FORMAT and _well_formed(meta)):
                return []
            if meta["profile_id"] != self.profile_id or (_generation(meta) or 0) <= (_generation(self.meta) or 0):
                return []
            mac = meta.get("mac")
            copy = Vault(backup, meta)
            copy.dek = self.dek  # this vault's key, never wiped through the copy (it is not locked)
            if not isinstance(mac, str) or not sodium.equal(copy._mac(), b64d(mac)):
                return []
        except (OSError, ValueError, TypeError, RecursionError):
            return []
        held = {e["id"] for e in self.meta["envelopes"]}
        return [e.id for e in copy.envelopes("os-keyring") if e.id not in held]

    def _mac(self) -> bytearray:
        body = {k: v for k, v in self.meta.items() if k != "mac"}
        key = kdf(self.dek, "metadata-mac", self.meta["profile_id"])
        try:
            return sodium.blake2b(key, canonical(body))
        finally:
            sodium.memzero(key)

    def check_shown(self) -> None:
        """Before the profile's methods are shown (`nulavio vault status`, the helper's `status`): a copy that stood
        in for a vault.json saying nothing of the profile it was is unreadable there (#1048). Nothing outside the key
        file names the profile while it is locked (its id and generation are recorded inside its volume), so such a
        copy may be another profile's key file, or an older one with methods since removed or replaced. An unlock
        still tries it: the profile's key, the MAC and the volume's record (S5) refuse those there. While the profile
        is open, `status` asks the volume's record first, and does not call this when the profile's own volume has a
        record that vouches for the copy and still reads as open (Container.records, #1061 review)."""
        if self.unchecked_copy:
            raise VaultError(
                "unreadable",
                f"{printable(str(self.path))} does not say which profile it belongs to, so its copy is not shown; an unlock "
                "still tries the copy",
            )

    # -- state ---------------------------------------------------------------------

    @property
    def profile_id(self) -> str:
        return self.meta["profile_id"]

    @property
    def unlocked(self) -> bool:
        return self.dek is not None

    def envelopes(self, method: str | None = None) -> list[Envelope]:
        items = [Envelope.from_json(e) for e in self.meta["envelopes"]]
        return [e for e in items if method is None or e.method == method]

    def protection_states(self) -> list[str]:
        return sorted({state for e in self.envelopes() for state in METHOD_STATES[e.method]})

    def key_info(self) -> dict:
        """When this profile's key (the DEK, and the volume made for it) was made, and when an unlock method
        was last removed or replaced since ("last_removal", or None). Until the volume gets a new key (ADR
        0015), a copy of the key file from before that removal still opens it with the secret removed.
        "tracked" is False for a key file from before this was kept: its key is as old as the profile, and
        whether anything was removed since is not known."""
        key = self.meta.get("key")
        if isinstance(key, dict) and isinstance(key.get("created"), str):
            last = key.get("last_removal")
            return {"created": key["created"], "last_removal": last if isinstance(last, str) else None, "tracked": True}
        return {"created": self.meta.get("created"), "last_removal": None, "tracked": False}

    def _envelope_dropped(self) -> None:
        """An envelope goes: its secret keeps opening copies of the key file made before now (R70)."""
        key = self.meta.get("key")
        if not (isinstance(key, dict) and isinstance(key.get("created"), str)):
            # A key file from before this was kept: the key is as old as the profile. Earlier removals are
            # not known; this one is.
            key = self.meta["key"] = {"created": self.meta.get("created") or _now()}
        key["last_removal"] = _now()

    def lock(self) -> None:
        """Drop the DEK (wiped). The storage layer unmounts separately (S5)."""
        sodium.memzero(self.dek)
        self.dek = None
        self.opened_with = None

    def _require_unlocked(self) -> None:
        if self.dek is None:
            raise VaultError("locked")

    # -- envelopes -----------------------------------------------------------------

    def _add(self, method: str, kek: bytes | bytearray, data: dict, label: str = "", envelope_id: str | None = None) -> Envelope:
        self._require_unlocked()
        # An id the key file already has would be saved as two envelopes of one id, which load() refuses (#1022):
        # the profile would no longer open with any method. Refused before anything changes (#1027 review).
        if envelope_id is not None and any(e["id"] == envelope_id for e in self.meta["envelopes"]):
            raise VaultError("duplicate-id", "an envelope already has this id")
        env = Envelope(envelope_id or new_id(), method, data, "", "", _now(), label)
        nonce = bytes(sodium.random_bytes(sodium.NONCE_BYTES))
        env.nonce = b64e(nonce)
        env.ct = b64e(sodium.aead_encrypt(self._wrap_key(kek, env), nonce, self.dek, env.header(self.profile_id)))
        self.meta["envelopes"].append(env.to_json())
        return env

    def _wrap_key(self, kek: bytes | bytearray, env: Envelope) -> bytearray:
        return kdf(kek, "envelope-key", self.profile_id, env.id, env.method)

    def _open(self, env: Envelope, kek: bytes | bytearray) -> bytearray:
        try:
            nonce, ct, check = b64d(env.nonce), b64d(env.ct), b64d(self.meta["dek_check"])
        except (TypeError, ValueError):
            raise VaultError("damaged-envelope") from None
        wrap = self._wrap_key(kek, env)
        try:
            dek = sodium.aead_decrypt(wrap, nonce, ct, env.header(self.profile_id))
        except sodium.CryptoError:
            raise VaultError("wrong-secret") from None
        finally:
            sodium.memzero(wrap)
        # Key commitment: the right DEK, not just a decryptable blob.
        if not sodium.equal(kdf(dek, "dek-check"), check):
            sodium.memzero(dek)
            raise VaultError("wrong-secret")
        return dek

    def _accept(self, dek: bytearray, env: Envelope) -> None:
        self.dek = dek
        self.opened_with = env.id
        mac = self.meta.get("mac")
        self.tampered = mac is None or not sodium.equal(self._mac(), b64d(mac))

    def remove(self, envelope_id: str) -> None:
        self._require_unlocked()
        pending = self.pending_recovery_code()
        if pending and envelope_id in pending["old"]:
            # #187 review: removing the code being replaced would leave the new one, which nobody has typed
            # back and maybe nobody saw, in its place. Replace it again, or let an unlock settle it, first.
            raise VaultError("replacement-pending")
        remaining = [e for e in self.meta["envelopes"] if e["id"] != envelope_id]
        if len(remaining) == len(self.meta["envelopes"]):
            raise VaultError("not-found")
        if not [e for e in remaining if not pending or e["id"] != pending["new"]]:
            raise VaultError("last-method")  # a code not typed back is not a way in anyone is known to have
        self.meta["envelopes"] = remaining
        self._envelope_dropped()
        if pending and envelope_id == pending["new"]:
            del self.meta["pending_recovery"]  # the new code withdrawn: the old one stays as it was

    # Password -----------------------------------------------------------------------

    def add_password(self, password: str, params: dict | None = None, label: str = "") -> Envelope:
        if len(password) < 8:
            raise VaultError("password-too-short")
        data = stretch_params(params or PASSWORD_KDF)
        kek = stretch(password.encode(), data)
        try:
            return self._add("password", kek, data, label)
        finally:
            sodium.memzero(kek)

    def unlock_password(self, password: str) -> None:
        self._unlock_with_secret("password", password.encode())

    # Recovery code ------------------------------------------------------------------

    def add_recovery_code(self, params: dict | None = None) -> str:
        """Create a recovery code (returned once, never stored) and its envelope."""
        return self._new_recovery_code(params)[0]

    def _new_recovery_code(self, params: dict | None) -> tuple[str, Envelope]:
        code = new_recovery_code()
        return code, self.add_known_recovery_code(code, params)

    def add_known_recovery_code(self, code: str, params: dict | None = None) -> Envelope:
        """An envelope for a recovery code the person already has (a new key for the volume carries the code
        that was typed to authorize it, ADR 0015). Everywhere else a recovery code is made here, never chosen."""
        data = stretch_params(params or RECOVERY_KDF)
        kek = stretch(normalize_recovery_code(code), data)
        try:
            return self._add("recovery-code", kek, data)
        finally:
            sodium.memzero(kek)

    # A replacement in two phases (#187). The new code exists only in the answer that shows it, so
    # the old code's envelope stays until the person has typed the new code back
    # (`confirm_recovery_code`); until then both open the profile. A replacement that was never
    # confirmed (the program killed, the page left) is settled at the next unlock from locked:
    # finished if that unlock used the new code, undone otherwise (`settle_recovery_code`).

    def pending_recovery_code(self) -> dict | None:
        """{"new": id, "old": [ids]} while a replacement waits for its new code to be confirmed."""
        pending = self.meta.get("pending_recovery")
        ids = {e["id"] for e in self.meta["envelopes"]}
        new = pending.get("new") if isinstance(pending, dict) else None
        if isinstance(new, str) and new in ids and isinstance(pending.get("old"), list):  # a list is no id (#972)
            return pending
        return None

    def replace_recovery_code(self, params: dict | None = None) -> str:
        """A new recovery code; the old one keeps opening the profile until the new one is confirmed."""
        pending = self.pending_recovery_code()
        if pending:  # an earlier replacement nobody confirmed: its code goes, the confirmed one stays
            self.meta["envelopes"] = [e for e in self.meta["envelopes"] if e["id"] != pending["new"]]
            self._envelope_dropped()  # it was shown to someone
        self.meta.pop("pending_recovery", None)
        old = [e.id for e in self.envelopes("recovery-code")]
        code, env = self._new_recovery_code(params)
        if old:
            self.meta["pending_recovery"] = {"new": env.id, "old": old}
        return code

    def confirm_recovery_code(self) -> None:
        """Finish a replacement: this vault was opened with the new code, so the old one goes."""
        self._require_unlocked()
        pending = self.pending_recovery_code()
        if pending is None:
            # A first recovery code (the profile had none left to replace) is not held back: typed back, it
            # is confirmed by opening the profile. Anything else is not a code waiting to be confirmed.
            if any(e.id == self.opened_with for e in self.envelopes("recovery-code")):
                return
            raise VaultError("not-found", "no recovery code waits to be confirmed")
        if self.opened_with != pending["new"]:
            raise VaultError("wrong-secret", "confirmed with something other than the new recovery code")
        self.meta["envelopes"] = [e for e in self.meta["envelopes"] if e["id"] not in pending["old"]]
        self._envelope_dropped()
        del self.meta["pending_recovery"]

    def settle_recovery_code(self) -> str | None:
        """At an unlock: "finished" when it used the new code, "undone" (the new code goes) otherwise."""
        self._require_unlocked()
        pending = self.pending_recovery_code()
        if pending is None:
            self.meta.pop("pending_recovery", None)  # one whose new envelope is gone: nothing to settle
            return None
        if self.opened_with == pending["new"]:
            self.confirm_recovery_code()
            return "finished"
        self.meta["envelopes"] = [e for e in self.meta["envelopes"] if e["id"] != pending["new"]]
        self._envelope_dropped()  # the new code was shown to someone
        del self.meta["pending_recovery"]
        return "undone"

    def unlock_recovery_code(self, code: str) -> None:
        self._unlock_with_secret("recovery-code", normalize_recovery_code(code))

    def _unlock_with_secret(self, method: str, secret: bytes) -> None:
        candidates = self.envelopes(method)
        if not candidates:
            raise VaultError("no-such-method")
        for env in candidates:
            kek = stretch(secret, env.data)
            try:
                self._accept(self._open(env, kek), env)
                return
            except VaultError:
                continue
            finally:
                sodium.memzero(kek)
        raise VaultError("wrong-secret")

    # Raw KEK methods (OS keyring, phone, combined) -------------------------------------

    def add_kek(
        self, method: str, kek: bytes | bytearray, data: dict, label: str = "", envelope_id: str | None = None
    ) -> Envelope:
        if method not in ("os-keyring", "phone", "combined"):
            raise VaultError("bad-method")
        return self._add(method, kek, data, label, envelope_id)

    def unlock_kek(self, envelope_id: str, kek: bytes | bytearray) -> None:
        env = next((e for e in self.envelopes() if e.id == envelope_id), None)
        if env is None:
            raise VaultError("not-found")
        self._accept(self._open(env, kek), env)


def stretch_params(params: dict) -> dict:
    """Envelope fields for an Argon2id-derived KEK: parameters plus a fresh salt."""
    return {"kdf": "argon2id13", "ops": params["ops"], "mem": params["mem"], "salt": b64e(sodium.random_bytes(sodium.SALT_BYTES))}


# Bounds for parameters read from disk: an edited file must not make an unlock
# allocate gigabytes or run for hours. (libsodium minimum memory is 8 KiB.)
KDF_LIMITS = {"ops": (1, 10), "mem": (8 * 1024, 1024 * 1024 * 1024)}


def stretch(secret: bytes, fields: dict) -> bytearray:
    try:
        if fields.get("kdf") != "argon2id13":
            raise VaultError("unsupported-kdf")
        ops, mem, salt = fields["ops"], fields["mem"], b64d(fields["salt"])
        for name, value in (("ops", ops), ("mem", mem)):
            low, high = KDF_LIMITS[name]
            if type(value) is not int or not low <= value <= high:
                raise VaultError("damaged-envelope", f"{name} out of range")
        return sodium.argon2id(secret, salt, ops, mem)
    except (AttributeError, KeyError, TypeError, ValueError, sodium.CryptoError):
        raise VaultError("damaged-envelope") from None


def combined_kek(*keks: bytes | bytearray) -> bytearray:
    """One KEK that needs every input (e.g. password + phone): a policy enforced by cryptography."""
    return kdf(sodium.hash32(CONTEXT + b"combined"), "combined-kek", *keks)
