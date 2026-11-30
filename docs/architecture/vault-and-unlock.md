# Secure Profiles: Vault and unlock

Decisions: [ADR 0005](../adr/0005-phone-profile-unlock.md) (phone), [ADR 0006](../adr/0006-nulavio-vault.md) (keys). Threats: [threat model for unlock](../security/threat-model-unlock.md).

## Components

| Component | Responsibility | Where |
|---|---|---|
| Nulavio Vault | Profile DEK, envelopes, metadata, lock/unlock, recovery, rotation | `launcher/nulavio_launcher/vault/` (`core.py`; storage in `storage.py`, profiles in `profiles.py`, CLI `nulavio vault` in `cli.py`) |
| Unlock Coordinator | Which methods exist and are required, capability checks, state machine, timeouts, cancellation, no silent downgrade | same package (`coordinator.py`); UI in the Shell (S6) |
| Encrypted storage | One gocryptfs volume per profile, keyed from the DEK; read-only mount point while locked, and underneath the open volume; generation mirror | `vault/storage.py`; the Shell reads the lock state (`browser/shell/modules/NulavioVaultState.sys.mjs`) |
| Platform Key Provider | Password (Argon2id), recovery code, OS keyring (Secret Service), TPM (optional), later Windows DPAPI/Hello | `vault/providers.py` |
| Phone Unlock | Pairing, devices, protocol `nv1`, revocation | `vault/phone.py`; Android app (S11) |
| Hardware Key Provider | FIDO2 `hmac-secret` | S10 |

## Trust boundaries and key flow

```mermaid
flowchart LR
  subgraph Desktop["Desktop (user account)"]
    UC[Unlock Coordinator] --> V[Vault]
    V -- "envelopes + metadata (vault.json, 0600)" --> Disk[(Profile directory)]
    V -- "volume key while unlocked" --> FS[Encrypted storage driver]
    FS --> Gecko[Profile instance]
    KR[(Secret Service / KWallet)] -. "KEK, os_user_protected" .-> V
  end
  subgraph Phone["Phone (Companion)"]
    HW[[Keystore / StrongBox / Secure Enclave]] -- "unwraps phone key after biometrics" --> App[Companion app]
  end
  UC -- "unlock request: signed, expiring, QR or local network" --> App
  App -- "KEK, encrypted to a one-time desktop key, signed" --> UC
```

| Boundary | Crosses | Protection |
|---|---|---|
| UB1 Desktop ↔ phone | Pairing and unlock messages | End-to-end encryption and signatures (`nv1`); QR secret plus a 6-digit comparison at pairing; 60-second requests, one-shot |
| UB2 Vault ↔ disk | Envelopes, metadata | AEAD with headers as associated data; atomic writes; metadata MAC after unlock; no DEK or KEK on disk |
| UB3 Vault ↔ OS keyring | A random KEK | Secret Service access control (none against same-user processes; shown as such) |
| UB4 Unlocked storage ↔ same-user processes | Profile files | **None** while unlocked (TB6); only locking protects |
| UB5 Phone app ↔ phone hardware | Phone private keys | Non-exportable hardware key, per-use biometrics or PIN |

## Phone protocol `nv1`

Primitives (libsodium): X25519 `scalarmult`, Ed25519 `sign_detached`, XChaCha20-Poly1305-IETF, BLAKE2b (`generichash`, 32 bytes). `KDF(k, label, parts…) = BLAKE2b(key=k, "nulavio/nv1/" ‖ label ‖ 0x00 ‖ len‖part ‖ …)` with 4-byte big-endian lengths. Messages are canonical JSON (sorted keys, no spaces) with base64url values.

Implemented in `launcher/nulavio_launcher/vault/phone.py` (desktop) and `tests/lib/phone_reference.py` (phone, the executable spec the Android app must match); the version-1 fixture in `tests/fixtures/vault-v1/` includes artificial phone keys so the app can be checked against the same vault.

### Identities

- Desktop: Ed25519 `Dsig` and X25519 `Dkx`, per installation, stored 0600 in the Vault directory.
- Phone: Ed25519 `Psig` and X25519 `Pkx`, generated on the phone, stored encrypted under the hardware key. `phone_id = BLAKE2b(Psig_pk)[0:16]`.

### Pairing (requires the profile unlocked: adding a method needs the DEK)

Pairing version 2 (2026-11-24, [ADR 0005, pairing amendment](../adr/0005-phone-profile-unlock.md#pairing-amendment-2026-11-24)). Version 1 is refused on both sides: a desktop that receives a `hello` of another version answers `{"t":"error","code":"unsupported-version"}` and ends the attempt, and the Companion refuses a QR of another version before it sends anything (`unsupported-version`, "update Nulavio and Nulavio Companion"). Neither side falls back to version 1. Companion 0.1.0 speaks only version 1 and reads a version-2 QR as "not a Nulavio code".

1. Desktop picks a fresh 32-byte nonce `N` and shows a QR: `{v:2, i: invite_id(16), k: de_pk, s: pair_secret(32), d: Dsig_pk, c: C, a: "host:port", e: expiry(+300 s)}`, where `C = BLAKE2b("nv1/pair/commit" ‖ i ‖ N)` (each part length-prefixed, as for `T` below) commits to `N` without revealing it. `N` leaves the desktop only inside the `accept` to the one `hello` the invite takes.
2. Phone → desktop `hello`: `{v:2, i, pe_pk, box: AEAD(k1, {Psig_pk, Pkx_pk, name})}`, with `shared = X25519(pe, de_pk)`, `k1 = KDF(pair_secret, "pair/k1", shared, i, de_pk, pe_pk)`. Only a device that read the QR can produce it.
3. Desktop → phone `accept`: `AEAD(k2, {Dkx_pk, desktop_name, sig_D, n: N})`, `T = BLAKE2b("nv1/pair/v2" ‖ i ‖ de_pk ‖ pe_pk ‖ Dsig_pk ‖ Psig_pk ‖ Pkx_pk ‖ name ‖ C)` (each part length-prefixed), `k2 = KDF(pair_secret, "pair/k2", shared, T)`, `sig_D = Ed25519(Dsig, "nv1/pair/desktop" ‖ T)`. Because `T` includes the desktop key the phone read in the QR, a substituted key already makes `accept` fail to decrypt. All boxes use the invite id as associated data. The phone checks `sig_D` against `Dsig_pk` from its QR, then that `N` opens `C` from its QR (32 bytes, constant-time comparison); otherwise it shows no digits (`bad-commitment`).
4. Both show `SAS = first 4 bytes of KDF(shared, "pair/sas", T, N) mod 10^6`, as 6 digits; the user confirms they match. The desktop is bound to `N` by `C` before it sees the phone's fresh `pe_pk`, and whoever sends the `hello` fixes all of its own inputs before it learns `N`: neither side can choose its part once it can compute what the other screen will show, so an attempt to make two different exchanges show the same digits succeeds with a chance of about one in a million ([R85](../security/residual-risks.md)).
5. Phone → desktop `confirm`: `AEAD(k3, {sig_P = Ed25519(Psig, "nv1/pair/phone" ‖ T)})` with `k3 = KDF(pair_secret, "pair/k3", shared, T)`. The desktop accepts it only if the user also confirmed the digits on the desktop; it then creates the phone envelope, which holds `{phone_id, Psig_pk, Pkx_pk, name}`.

An invite takes one `hello`: a second one, one of another version, or one that fails to decrypt (no QR secret), ends the attempt. Pairing needs a new QR after a failure.

### Phone envelope

`eph` fresh X25519; `Z = X25519(eph, Pkx_pk)`; `KEK = KDF(Z, "envelope/phone/desktop-bound", profile_id, envelope_id, phone_id, eph_pk, Dsig_pk)`, where `Dsig_pk` is the signing key of the desktop that paired the phone and makes the envelope; store `{eph_pk, phone_id, dsig_pk, nonce, AEAD(KEK, DEK)}`; wipe `eph`.

The binding to `Dsig_pk` (audit V3, 2026-11-10): the phone derives `KEK` with the key of the desktop whose request it verified, so a request signed by any other desktop the phone is paired with, even one holding a copy of this `vault.json`, yields a key that opens nothing. The desktop asks only for envelopes bound to its own key. Envelopes made before the binding have no `dsig_pk`: the desktop reports `phone-needs-pairing`, and the phone is removed and connected again.

### Unlock

1. Desktop creates `R = {v:1, req_id(16), op:"unlock-profile", profile_id, profile_name, desktop_name, envelope_id, eph_pk, s_pk, expiry(+60 s)}` with a fresh session key `s`, signs it (`Ed25519(Dsig, "nv1/unlock/request" ‖ canonical(R))`) and shows it as a QR (and over the local network when the app is reachable).
2. Phone checks: paired desktop, signature, expiry (±120 s skew), an expiry no later than now + 180 s (one request's 60 s plus the skew; otherwise `bad-expiry`), `req_id` never seen, `envelope` is for this phone. It shows the profile name and the desktop's name **from its own pairing record** (the `desktop_name` in the request is not shown), then asks for biometrics/PIN.
3. Phone computes `KEK` as above (with `Pkx`, and the `Dsig_pk` of the desktop that signed `R`), then `rk = KDF(X25519(Pkx, s_pk), "unlock/response", BLAKE2b(R))` and sends `{req_id, phone_id, box: AEAD(rk, KEK, ad=req_id), sig_P = Ed25519(Psig, "nv1/unlock/response" ‖ BLAKE2b(R) ‖ canonical(box))}`. A refusal is `{req_id, phone_id, error, sig_P}` with the signature over `{"error": code}` instead of the box; codes: `declined`, `biometric-unavailable`, `device-locked` (anything else is shown as a generic phone error).
4. Desktop accepts once, before expiry: verifies `sig_P`, derives `rk` with `s`, opens `KEK`, unwraps the DEK, checks `dek_check`, wipes `s` and `KEK`. A response that is not signed by the phone named in the envelope is ignored without cancelling the request, so a stranger on the network cannot cancel the user's unlock.

Replay: `s` and `req_id` are one-shot; the desktop keeps the last 1024 request ids and the phone every id it answered. Substitution: `sig_P` covers the request hash, and `rk` needs both the phone's and the session's private keys. Cancellation: dropping `s` makes any later answer useless. One pending request per profile: a new request cancels the previous one. Each request runs in a helper process of its own, so the profile's folder of encrypted files records the session of its latest request (`P.vault/phone-request`, 0600, written under a lock of its own, waited for a few seconds at most). A new request replaces that record and, still under that lock, shows its QR, so no later request takes its place before its QR is out; then it tells the earlier helper it was replaced; that helper stops only when its own profile's record, read, names another session (a record missing or unreadable for a moment proves nothing), so a request on a copy of the profile's folder, which carries the record, ends nothing. A helper mounts the profile only while the record still names its own session, checked under the profile's state lock right before the mount: an approval of the earlier QR then opens nothing. The phone is told the request was cancelled when the earlier helper is still there to answer; once it has stopped, the phone finds the computer unreachable. A request that starts after that check comes after an unlock that already happened (#669).

Password + phone (`combined` envelope): the desktop stretches the password first, sends the request for that envelope, and opens it with `KDF(constant, "combined-kek", KEK_password, KEK_phone)`. Neither factor alone opens it, and a wrong password is only detected after the phone answered.

### Transport (S11)

The phone listens for one operation and announces it over mDNS; the desktop resolves that exact name through Avahi and connects out ([ADR 0005, transport amendment](../adr/0005-phone-profile-unlock.md#transport-amendment-2026-10-27)). Desktop side: `launcher/nulavio_launcher/vault/link.py` (canonical JSON lines of at most 16 KiB, instance names `nv1-p-…`/`nv1-u-…` from BLAKE2b of the invite or request id, `ResolveService` through `busctl` on the system bus) and `vault/phone_session.py`: each pairing or unlock runs in a short-lived helper (`nulavio vault phone-session`, request on stdin) that keeps the operation's secrets in memory only and is driven by the browser through a private UNIX socket in the runtime folder.

Browser API (`nulavio vault api`): `phone-pair-start {path, current}` (re-authenticates; needs a recovery code and one other method, ADR 0005 §6) and `phone-unlock-start {path, envelope?, password?}` return `{session, qr, expiry}`; `phone-session {session, action: status|confirm|cancel, match?}`. Session states: `waiting-for-phone`, `compare` (6 digits shown), `waiting-for-you`, `paired`, `unlocked`, `declined`, `expired`, `unreachable`, `cancelled`, `failed` (with a code). `capabilities` reports `phone` (Avahi reachable).

Tests: `tests/unit/test_phone_link.py` runs pairing and unlock over real TCP with the reference phone listening (`tests/lib/phone_link_ref.py`) against real encrypted profiles: success, digits that do not match on either side, wrong current secret, declined, a stranger answering first (ignored, then the phone unlocks), a phone that never answers; with `NULAVIO_LAN_TESTS=1`, the same through the machine's Avahi and `nulavio vault api`.

### Companion protocol library (S11)

`android/nv1` is the phone's side of `nv1` in plain Java, so it runs on Android and on the desktop JVM: X25519, Ed25519 and XChaCha20-Poly1305 from Tink (`tink-android`), keyed BLAKE2b from Bouncy Castle, no cryptography of Nulavio's own. Canonical JSON is written byte for byte as the desktop's `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True)`, since signatures and hashes cover it. The phone object holds public state only (its public keys, paired desktops, answered request ids); its private keys come in as `Secrets` for the two steps that need them (confirming a pairing, answering a request) and are wiped after.

Checks: fixed vectors from the desktop's libsodium (`tests/fixtures/nv1-vectors.json`, written by `tests/lib/nv1_vectors.py`) for every primitive, the KDF, transcripts, the pairing commitment and transcript, the 6 digits, ids, mDNS names and canonical JSON; `tests/unit/test_companion_protocol.py` runs the Java phone (`PhoneCli`, test sources) against the Python desktop's own session code over a socket: pairing, an unlock that mounts a real encrypted profile, and the phone's refusals (replay, tampered request, unknown desktop, expired). Gradle and every dependency are pinned by checksum (`gradle/wrapper/gradle-wrapper.properties`, `gradle/verification-metadata.xml`); CI builds and tests it on every push.

## Unlock Coordinator states

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> pairing: add phone
  pairing --> idle: paired / cancelled / timeout
  idle --> waiting_for_phone: unlock with phone
  waiting_for_phone --> waiting_for_biometric: phone acknowledged
  waiting_for_phone --> device_unavailable: no answer, no network
  waiting_for_biometric --> authorized: valid response
  authorized --> unlocking
  unlocking --> unlocked
  waiting_for_phone --> timeout
  waiting_for_biometric --> timeout
  waiting_for_phone --> cancelled
  waiting_for_biometric --> cancelled
  device_unavailable --> idle: use another method
  idle --> recovery_required: no usable method
  unlocking --> error
  timeout --> idle
  cancelled --> idle
  unlocked --> idle: lock
```

A required method is never replaced by a weaker one silently: when the phone is unavailable, the user chooses another configured method; a policy "password + phone" has no single-method fallback except the recovery code.

A lock (`nulavio vault lock`, the helper's `lock`, the end of a supervised run, the watcher) of a protected profile unmounts what is mounted at its folder `P` and leaves the folder read-only (0500). It unmounts only the top mount there: with another file system mounted over the gocryptfs volume at `P`, that file system goes and the decrypted volume stays mounted under it, as on `main` (#1001; only the user or an administrator can mount over it, since the volume is mounted without `allow_other`). A plain profile, one with no `P.vault` and no gocryptfs volume mounted at `P`, has nothing to lock: the request answers `not-encrypted` and the watcher stops, unmounting nothing and changing no mode, so a file system of the user's mounted at `P` (SSHFS, say) stays mounted (#970). A gocryptfs volume at `P` (visible there or covered by another mount), known by the mount table's type alone, keeps the profile protected also when `P.vault` was renamed or deleted while the profile was open, and the lock runs as for any protected profile. A lock request reads the mount table strictly (#1050), at each of its looks: whether anything is mounted at `P`, whether a gocryptfs volume is there when `P.vault` is gone, and whether the volume is still mounted while it unmounts, after a lazy detach too. When it cannot be read, the lock does not take that for nothing mounted, which did nothing (or stopped trying to unmount) and said the profile was locked, or for no volume, which said a profile whose `P.vault` is gone was not protected; it fails with `storage-failed` ("could not check whether profile '…' is mounted"), and the end of a supervised run says so in its "could not lock" line. A plain profile whose mount table cannot be read gets that error too, not `not-encrypted`. Before it fails during the unmount, it still makes the folder read-only (0500) through a handle on it, as a lock does, so a lazy detach that did happen does not leave a bare folder that was writable writable (when another request holds the profile's state lock, that request does it as it lets the lock go); with a volume still mounted there, nothing changes. It still resolves `P` leniently, so it still tries to unmount a volume whose folder it cannot reach. The watcher still reads the table leniently and stops when it reads as empty (#1059).

The watcher and "lock on exit" (the end of a supervised run) unmount only once no engine has the profile open, and detach the volume when files are still held open after that: they ask before every unmount attempt and before the detach, from the engine's lock `P/lock` (`Profile.running_pid()`). They read that lock strictly (#1054). A lock that is there and cannot be read (`readlink` failing with an I/O error, as in a damaged volume) was taken for no engine, and a running engine's volume was detached under it: files it had open stayed usable, every new open in `P` failed and the session broke. Such a lock now counts as an engine for one more grace period (the watcher's `grace`, 120 seconds by default and never more, which "lock on exit" uses too: a longer `grace` lengthens only the wait for an engine to start), counted from the first look that could not read it; then the unmount goes on with what was left of its time for files still held open (not a new 60 seconds, and a wait for the profile's state lock takes nothing from it, #1076 review), and the volume is detached as before, and `vault.autolock-unreadable-lock` is written to the launcher's log (with the profile's name and the error, once). This is the maintainer's choice on #1054 (option 3): the volume does not stay decrypted for good on a lock that cannot be read, and a session on a passing read error has that time to go on. A look that reads no engine in that time does not start the period again, so a lock that reads only now and then does not hold the volume open past it; a look that reads a live engine ends it, and the engine is followed as any other. Before an engine has taken the profile, only a lock read as a live engine ends the watcher's wait for one: a lock that cannot be read then keeps that wait and its deadline, but one seen made in the folder ends it, as any lock seen made does (#277), and is then followed as an engine for the grace period (#1076 review). When the volume is unmounted by hand during "lock on exit"'s grace period, that lock still makes the bare folder read-only (the watcher then stops as already locked, as on `main`, and the next launcher call makes it read-only). The profile's own volume alone at `P` (one row of the mount table there, not a second volume over the first) with its gocryptfs daemon gone reads `ENOTCONN`: nothing in it can be used any more, so it is detached at once, as the undo of an interrupted protection takes it. An explicit lock request (`nulavio vault lock`, the helper's `lock`) never detaches: with files held open it ends with `busy`.

A launcher call that finds the volume unmounted makes the bare folder `P` read-only again (audit V6), except while an engine's lock in that folder names a live engine (#1054): an engine started on `P` while it was writable (a protection stopped after the folder was made writable for `fusermount` and before the volume was mounted, #1033) could then no longer create or replace a file in its profile, and its session broke. The folder is made read-only at the first launcher call after that engine has gone; meanwhile any access for others, and any setuid, setgid or sticky bit, is still taken away (its owner's access is kept), and a lock read through a `P` that is no longer the folder being repaired (something mounted over it in between) is not taken for that folder's engine (#1076 review). A lock in the bare folder that cannot be read is no engine there: a single look cannot wait a grace period, so the folder is made read-only as before. A lock request in that state still answers as for a locked profile (#1073).

Whether a protected profile is open goes by the same type field (#984). `status` says unlocked only with a gocryptfs volume at `P` (visible there or covered: covered, it is still decrypted); another file system there alone (SSHFS, say) reads as locked, and `status` adds `other_mount` whenever a file system other than gocryptfs is at `P`; both come from one read of the mount table. `nulavio run` starts no engine with another file system at `P`, alone or over the volume, and says so in one line. It asks the mount table before anything else and again as its last step before it starts the engine, after preparing the profile, the Guard's audit and its last check that the profile is not in use, and after a supervised unlock too (#1013): a file system mounted over the volume in between is refused in the same line, and a volume that is gone by then (a `nulavio vault lock` meanwhile) is refused in one line too, so the engine is never started on the bare, read-only folder. Both looks read the mount table strictly and resolve `P` strictly (#1050): a table that cannot be read then, or a folder `P` that cannot be resolved (a link loop, a folder whose parent lost its search permission, one that is gone), is refused in one line that says the folder could not be checked, not taken for a locked profile and not looked up as the path given; the first look refuses before any unlock is tried. The last look narrows the gap, it does not close it. (One case still ends in a traceback before the first look: on Python 3.11 and 3.12, a link loop at `P` met while an interrupted new key is being finished; the same holds for a lock, #1071.) The engine is handed `P` as a path, so a file system mounted there after that last look, while the engine starts and opens its profile, is still what it opens; closing that would mean handing the engine the volume itself or carrying a mount's identity to the start, which per-process mount ids (#979) did not do without too many edge cases. When a supervised run is refused that way, its lock follows as for any run: the cover is unmounted (the top mount, #1001) and the decrypted volume under it stays mounted, open without an engine, until `nulavio vault lock`. Only the user's own processes can mount at `P` (TB6): a correctness limit, not a boundary. An unlock that finds the profile already open goes on only with gocryptfs alone at `P`, and only after the same generation check a fresh unlock makes (U-T21), through a handle on `P` taken before the mount table is read, so a file system mounted over the volume meanwhile is either seen and refused or not what the check reaches: another file system there is refused (`storage-failed`) and left mounted, and one already there when the request starts is refused without `P` being opened; a volume that fails the check, or whose folder cannot be opened for it, is refused and unmounted, but never detached, so a volume with a file held open (an engine using it) stays mounted. The check writes the record only when it is not in step already, so a full disk does not refuse a volume whose record matches; it still syncs the record's folder, so an unlock after a change reported as not recorded makes that change's record durable.

A protection that was cut short (a kill, a power cut) before its copy was complete is undone the next time the launcher's Vault code uses the profile (the engine's chooser too: it asks the helper's `status` for a profile it reads as locked, and for any profile with `P.plaintext-migrating` beside it, which reads as plain when the stop came before the key file was written and as unlocked when a killed launcher left the volume mounted at `P` during the copy, #1023; `P.plaintext-migrating` is looked for before the lock state is read, so a profile whose key file was not written yet and one whose protection finishes while the chooser looks are settled or refused too, and anything there but a folder is refused without asking the helper; with the staged files still there after `status`, because a protection is running or the undo refused, it says so and starts nothing; once settled, the profile is read again and a locked one is asked for its secret; a profile that is open already, its lock naming a process that is still there, skips that step and is read as on `main` (reused when plain or unlocked, without asking `status`, since the undo would run under its engine); the Shell's own profile menus and "Move tab to profile" (`NulavioProfiles`' guard on the engine's `launchInstance`) do the same since #1033, except that they show no notice: a profile they cannot settle is not started, and the refusal is only logged; a profile that is open already is only reached through the engine's remote service there, and settled again before anything starts if its engine does not answer; one whose lock names a live process while it reads as locked or cannot be read is no open profile, and gets no unlock page there either; the Shell's profile panel and Settings (`switchTo()`) settle it before they read the lock state and say so ("migrating") when they cannot; the link menu's "Open link in profile" and routing rules start a profile without that step: #1040): the profile's files go back from `P.plaintext-migrating` to `P`. That undo unmounts only a gocryptfs volume alone at `P`, known by the mount table's type alone (#1003), and takes it for the one the protection mounted: its source is not read, so a lone gocryptfs volume of another encrypted folder that the user mounted at a new folder `P` after the stop is unmounted too, as on `main` (#801 covers telling the profile's own volume apart by its source). With another file system at `P` (the user's SSHFS mounted at a new folder `P` after the stop, alone or over a volume), or a second gocryptfs volume over the first, the profile cannot be put back: the call refuses (`storage-failed`) and leaves that file system mounted, with `P`, `P.vault` and the staged files as they are, until it is unmounted. The undo never runs while an engine has the profile open (#1033): with an engine's lock in `P` that names a live process (`Profile.running_pid()`, which takes a PID that another process got after the engine exited for no engine, except a browser: a Firefox or Nulavio of another profile that got the engine's PID is taken for the engine, so the undo waits until it exits, #1052), the call refuses (`in-use`, "close the profile's windows") under the protection's lock and leaves `P`, `P.vault`, any volume and the staged files as they are; so does a lock there that cannot be read (`storage-failed`), except through the protection's own volume left mounted with its gocryptfs daemon gone (`ENOTCONN`: the engine's PID cannot be read through it, so the undo goes on and detaches it, as on `main`; an engine still alive on that dead volume is not seen, and once the volume is detached it opens paths in the restored `P`), and the mount table is read before that lock, so another file system at `P` is refused as above, whatever lock it holds; a lock request, the watcher and "lock on exit" go on past the `in-use` refusal and an unreadable lock and close the profile, and stop at another file system at `P` (`storage-failed`), as before #1033. The next use after the engine has gone undoes it then, and what that session wrote to `P` or the volume is still not kept. An engine started after that look is not seen (#1037).

## Defaults

| Default | Recommended | Optional |
|---|---|---|
| Profile isolation; encryption at rest for protected profiles; no DEK in clear; OS mechanisms used; Gecko protections untouched; no Nulavio telemetry; no remote service; no silent unlock or downgrade; real lock; recovery shown clearly | Unlock with phone (once S11 ships), recovery code, a second recovery method, auto-lock for sensitive profiles, re-authentication for protection changes and exports | Security key; password + phone; password + security key; stricter Banking policy; ephemeral profile; lock when the phone or key disconnects; relay services; hardware settings |

Without a working phone method: password or OS keyring with a recovery code; the browser never refuses to work for lack of a phone, and the UI never shows protection that is not in place.

## Onboarding (three decisions)

1. **Profile:** create or choose.
2. **Protection:** "Unlock with phone" (only once available), "Use a password", "Use a security key" (only when one is connected), "Protect with my computer login" (OS keyring). Each option says in one line what it protects against.
3. **Recovery and finish:** the recovery code is shown once; the user types back two groups to prove it was saved; optional second method.

Screens: choose method, set up recovery, profile locked, use another method, change protection (Settings) — **done in S6** (`browser/shell/vault/`); connect phone, QR, confirm pairing (6 digits), phone connected, request sent to phone, approve with biometrics (phone), phone unavailable, authorized devices, remove lost phone — with the Companion (S11). Plain words only ("Unlock with phone", "Recover access", "Lock profile"); no protocol names.

## Replacing the recovery code

A new recovery code exists only on the screen that shows it, so it replaces the old one in two phases (#187). `new-recovery-code` adds the new code's envelope and marks it as waiting (`pending_recovery` in `vault.json`, covered by the metadata MAC); both codes open the profile. Typing the new code back confirms it (`confirm-recovery-code`, with the new code as the current secret; in the browser, the two groups the page asks for, then the page sends the code it showed; on the command line, the whole code), and only then is the old envelope removed. Each phase is saved and recorded inside the volume like any other change. A replacement that was never confirmed is settled when the profile is next unlocked from locked: finished if that unlock used the new code, undone (the new envelope removed) otherwise. The unlock's answer says which (`recovery_code: finished | undone`), and the unlock page and `nulavio vault unlock` show it. `status` marks the waiting envelope `unconfirmed`; the browser's methods page does not list it. A second replacement before the first is confirmed drops the first new code and keeps the confirmed one. While one waits, the code being replaced cannot be removed (`replacement-pending`), and the waiting code does not count as a way in when the last method is protected; removing the waiting code withdraws the replacement. A profile with no recovery code left gets its new code at once (nothing is replaced), and typing it back confirms it. The settlement at unlock writes its record through a handle on the volume, as a change does; an unlock that cannot save it answers `recovery_code: unsettled` (both codes still work, it is tried again next time), one that cannot tell whether it saved answers `unknown`, and one whose record fails adds `warning: not-recorded`. The command line takes only the code it showed as the confirmation.

## A new key for the profile

Removing a method deletes its envelope; the DEK, the volume's password and gocryptfs's own master key stay as they were, so a copy of `vault.json` from before still opens the files with the secret removed ([R70](../security/residual-risks.md)). A new key ends that ([ADR 0015](../adr/0015-a-new-key-for-a-profile.md)): `nulavio vault rekey`, or "Criar nova chave" on the unlock methods page (helper operations `rekey-check` and `rekey`).

- **What it makes:** a new DEK and a new gocryptfs volume with its own master key, built under `P.vault/rekey/`. The old volume is mounted read-only, its files are copied and read back (names, kinds, sizes, SHA-256) through open handles on the two volumes, and then the new volume and key file take the old ones' place.
- **What carries over:** the secret typed to authorize it, this computer's login (a new keyring key) and connected phones (from their public keys). Other passwords and a recovery code that was not typed are dropped; the page makes a new recovery code right after.
- **Interrupted:** before the marker `rekey/complete` exists, the next use of the profile removes `rekey/` and nothing has changed. After it, the next use finishes the switch (`storage.recover_rekey`; `mount` and `recording` do the same first, under the state lock), never under a mounted volume. An error after the marker is `rekey-unfinished`.
- **How the pages know:** `vault.json` records when the key was made and when a method was last removed or replaced since (`key`, in `status` as `key.created`, `key.last_removal` and `key.tracked`). A key file from before this has no record (`tracked: false`), and the page says what is not known.
- **Needs:** the profile closed, and free space for a second copy while it runs.

## Backing up a protected profile

A protected profile `P` is one folder, `P.vault/`: the encrypted volume (`cipher/`) and the key file (`vault.json`). The two belong together. The volume holds a small record of which key file is current, and the key file says that the volume has that record ([U-T21](../security/threat-model-unlock.md)).

- **A backup is the whole folder, copied with the profile locked.** Copied while the profile is open, the files may be from different moments.
- **Restore the whole folder too.** Putting back only one part is what Nulavio refuses:
  - an older `vault.json` over a newer volume: "the profile's key file is older than the profile" (`rollback`);
  - a volume whose record is missing, with a key file that says there was one: "the record inside the profile … is missing" (`record-missing`). Nothing is opened in either case.
  - a `P.vault` that is a link (to another profile's folder, say), not a folder, or another user's, and a `state.lock` that is not a regular file of this user's with no other name: "the profile's encrypted storage could not be opened or checked" (`storage-failed`), before anything in it is read, locked, mounted or written (#841). A `P.vault` or a `state.lock` put back with a broader mode is made 0700 or 0600 first. A `P.vault` that is a link (one that leads nowhere too) or not a folder is a broken restore, not a profile that is not protected: whether a profile is protected is asked only after that check, so `nulavio run` and `status` refuse it and write nothing into the profile's folder, while a missing `P.vault` is a plain profile; a lock request and the watcher still close an open profile, and "lock on exit" watches one only while its folder is mounted from its own encrypted folder (#954).
- **A backup does not replace the secrets.** The restored profile opens with the password, the recovery code or the other methods it had when it was copied. Nulavio has no master key.
- **A backup keeps the secrets it was made with.** A copy made before an unlock method was removed or replaced still opens with that method's secret, restored whole in Nulavio or outside it, and a new key for the profile does not reach copies made earlier ([R70](../security/residual-risks.md), [U-T33](../security/threat-model-unlock.md)). After removing a lost phone or a code someone else saw, delete the older backups or keep them as safe as that secret.
- **The computer's login stays on the computer.** "Protect with my computer login" keeps its key in the system keyring (Secret Service), not in the folder. A backup opens with the login only on this computer and while the keyring still holds that key; on another computer, or after the method was removed or the keyring was lost, it opens with the password or the recovery code.
- **There is no way to make a new record without the old one** (decided for 1.0, #413): that would be the same act someone holding an older key file wants. A profile whose record is lost and that has no backup does not open in Nulavio.

The profile's unlock-methods page says the first point in its "why" text.

## Effective protection matrix

| State | Copy of the profile taken offline | Other local users | Same-user malware, profile **locked** | Same-user malware, profile **unlocked** |
|---|---|---|---|---|
| `encrypted_at_rest` (any method below) | Protected | Protected | Depends on the method | **Not protected** |
| `os_user_protected` | Protected (unless the keyring is copied and the login password known) | Protected | **Not protected** (can read the unlocked keyring) | Not protected |
| `password_protected` | Protected by password strength (Argon2id) | Protected | Protected unless the password is captured | Not protected |
| `hardware_bound` | Protected (needs this TPM or that key) | Protected | TPM without PIN: not protected; security key: needs a touch/PIN | Not protected |
| `phone_approved` | **No protection** (approval only) | — | — | — |
| `phone_key_release_verified` | Protected | Protected | Protected (needs the phone and biometrics) | Not protected |
