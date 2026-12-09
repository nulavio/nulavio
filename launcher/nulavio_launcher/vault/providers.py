"""Platform key providers for the Vault (ADR 0006).

OS keyring: a random KEK kept in the Secret Service (KWallet or GNOME Keyring)
through `secret-tool` (libsecret). The KEK goes over stdin, never argv; the
lookup attributes identify the profile and envelope. Same-user processes can
read an unlocked keyring, so this method is shown as `os_user_protected`.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess

from .. import log
from . import sodium
from .core import Envelope, Vault, VaultError, new_id, printable

SERVICE = "secret-service"
TIMEOUT = 20  # the keyring may show its own unlock prompt


class Keyring:
    """`secret-tool` wrapper. `executable` and `env` are injectable for tests."""

    def __init__(self, executable: str | None = None, env: dict | None = None):
        self.executable = executable or shutil.which("secret-tool")
        self.env = env

    def available(self) -> bool:
        return bool(self.executable) and os.access(self.executable, os.X_OK)

    def _run(self, args: list[str], data: bytes | None = None) -> subprocess.CompletedProcess:
        if not self.available():
            raise VaultError("keyring-unavailable")
        try:
            return subprocess.run(
                [self.executable, *args], input=data, capture_output=True, timeout=TIMEOUT, env=self.env, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VaultError("keyring-unavailable", type(exc).__name__) from None

    @staticmethod
    def _attrs(attributes: dict[str, str]) -> list[str]:
        out: list[str] = []
        for key, value in sorted(attributes.items()):
            out += [key, value]
        return out

    def store(self, label: str, attributes: dict[str, str], secret: bytes | bytearray) -> None:
        encoded = base64.b64encode(bytes(secret))
        result = self._run(["store", f"--label={label}", *self._attrs(attributes)], encoded)
        if result.returncode != 0:
            raise self._refused("keyring-store-failed", result)

    def lookup(self, attributes: dict[str, str]) -> bytearray | None:
        result = self._run(["lookup", *self._attrs(attributes)])
        if result.returncode != 0 or not result.stdout.strip():
            return None
        try:
            return bytearray(base64.b64decode(result.stdout.strip(), validate=True))
        except ValueError:
            return None

    def _refused(self, code: str, result: subprocess.CompletedProcess) -> VaultError:
        # What secret-tool wrote, as `nulavio vault` prints it after the code: in one line of printable characters,
        # without the line feed it ends with (#1303).
        return VaultError(code, printable(result.stderr.decode(errors="replace").strip()[:200]))

    def clear(self, attributes: dict[str, str]) -> None:
        """Remove the item with these attributes; one already gone is no error, one left in the keyring raises
        "keyring-clear-failed" (#968).

        What secret-tool clear says does not tell them apart (libsecret 0.20.5 to 0.21.8.2, tool/secret-tool.c and
        libsecret/secret-methods.c): it exits 1 with secret-tool's words on an error from the Secret Service, and 1
        without a word when it removed nothing, which is also what an item in a locked collection gets (only unlocked
        items are removed); a delete prompt that was dismissed exits 0. So unless it wrote an error, the item is
        looked up again: a lookup unlocks a locked collection with the keyring's own prompt, and an item it finds is
        still there. secret-tool lookup also exits 1 both without a word (nothing found) and with its words (an error,
        which is no answer: tool/secret-tool.c), so it is read here, not through lookup(), which reads both as None;
        only that silent exit 1 is "gone", and a look-up killed by a signal is no answer either.
        What it cannot see is an item whose unlock prompt is dismissed: that reads as gone."""
        result = self._run(["clear", *self._attrs(attributes)])
        if result.returncode != 0 and result.stderr.strip():
            raise self._refused("keyring-clear-failed", result)
        result = self._run(["lookup", *self._attrs(attributes)])
        if result.returncode != 0 and result.stderr.strip():
            raise self._refused("keyring-clear-failed", result)
        if result.returncode == 0:
            raise VaultError("keyring-clear-failed", "still in the keyring")
        if result.returncode != 1:  # killed by a signal, or an exit secret-tool lookup never gives: no answer (#968 review)
            raise VaultError("keyring-clear-failed", f"the look-up ended with {result.returncode}")


def keyring_attributes(profile_id: str, envelope_id: str) -> dict[str, str]:
    return {"application": "nulavio", "nulavio-profile": profile_id, "nulavio-envelope": envelope_id}


def add_os_keyring(vault: Vault, keyring: Keyring, label: str = "") -> Envelope:
    """Create a random KEK, store it in the keyring, then write its envelope."""
    envelope_id = new_id()
    attributes = keyring_attributes(vault.profile_id, envelope_id)
    kek = sodium.random_bytes(sodium.KEY_BYTES)
    try:
        try:
            keyring.store("Nulavio profile key", attributes, kek)
        except BaseException as exc:
            # Stopped while secret-tool store ran: a SIGTERM or SIGHUP that signals_as_exceptions() raises (#974),
            # or a Ctrl-C. subprocess.run() killed secret-tool, and the Secret Service may have made the item before
            # that. Its id is new and no envelope holds it, so it goes as below; one never made is no error and is
            # not logged (#974 review). A store that failed on its own (an error, a timeout) is left as it was.
            if not isinstance(exc, Exception):
                take_back(keyring, attributes)
            raise
        try:
            stored = keyring.lookup(attributes)
            try:
                if stored is None or not sodium.equal(stored, kek):
                    raise VaultError("keyring-store-failed", "read-back mismatch")
            finally:
                if stored is not None:
                    sodium.memzero(stored)
            return vault.add_kek("os-keyring", kek, {"service": SERVICE, "attributes": attributes}, label, envelope_id)
        except BaseException:
            # Stored, and in no envelope: a read-back that failed or did not match, or no envelope written. The
            # caller has nothing to clear it by, so it goes here, and the error raised stays the first one (#968).
            take_back(keyring, attributes)
            raise
    finally:
        sodium.memzero(kek)


def take_back(keyring: Keyring, attributes: dict[str, str]) -> str | None:
    """Clear an item that opens nothing, as well as it can. One not confirmed gone (an error from secret-tool, still
    there, no secret-tool or no answer) is logged as vault.keyring-left, with its code and the item's nulavio-envelope,
    and that code is returned for the caller to say; None when it is gone, or was not there.

    The envelope is a random id, no secret, and what finds the item in the keyring: on the paths that say nothing more
    (a failed protection or new profile, a failed add-keyring save) no file the user can read holds it any more, and
    other "Nulavio profile key" items may still open profiles (#1323 review). The attributes are a dict (from
    keyring_attributes(), or from vault.json under its MAC); an envelope in them that is not text is logged as None, as
    this runs while an error is being raised and must not raise one of its own from the log line."""
    try:
        keyring.clear(attributes)
    except (VaultError, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        envelope = attributes.get("nulavio-envelope") if isinstance(attributes, dict) else None
        log.event("vault.keyring-left", code=code, envelope=envelope if isinstance(envelope, str) else None)
        return code
    return None


def unlock_os_keyring(vault: Vault, keyring: Keyring) -> None:
    candidates = vault.envelopes("os-keyring")
    if not candidates:
        raise VaultError("no-such-method")
    if not keyring.available():
        raise VaultError("keyring-unavailable")
    for env in candidates:
        attributes = env.data.get("attributes")
        kek = keyring.lookup(attributes) if isinstance(attributes, dict) else None
        if kek is None:
            continue
        try:
            vault.unlock_kek(env.id, kek)
            return
        except VaultError:
            continue
        finally:
            sodium.memzero(kek)
    raise VaultError("keyring-missing")


def remove_os_keyring(vault: Vault, envelope_id: str) -> dict[str, str]:
    """Remove the method from `vault` (in memory) and return its keyring item's attributes, for take_back() once the
    caller has saved `vault` (#968).

    The item goes after the save, never before, and a keyring that will not let it go does not keep the method: once
    vault.json and its .bak (written first, with the same content: Vault.save) no longer hold the envelope, the item
    opens nothing Nulavio keeps. A new key's staged key file (P.vault/rekey/, settled before any change under the same
    lock: Container.recording) has its own envelopes and items, and the record inside the volume holds a generation,
    no key. What it still opens is what any removed method's secret opens: a copy of the key file from before (R70).
    A save that fails before vault.json is replaced leaves the method and its item as they were; one that fails
    after it takes the item back all the same (vault.cli._taken_back)."""
    env = next((e for e in vault.envelopes("os-keyring") if e.id == envelope_id), None)
    if env is None:
        raise VaultError("not-found")
    vault.remove(envelope_id)
    return env.data["attributes"]
