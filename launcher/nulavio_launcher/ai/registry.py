"""Agent Registry and approvals for the AI Bridge.

Each connected agent has an id, an autonomy preset, explicit grants, an
optional site list and a secret token. The registry keeps only the token's
SHA-256, which is what it compares; the token itself is also kept in clear in
the agent's key file, tokens/<agent>.token (0600), which the agent's MCP
configuration points to. So it identifies *that configuration*, not the
program (any process of the same user that reads the key file can present it,
R27). The bridge re-reads the registry on every call, so revocation,
grant changes and the emergency stop apply to the next call, also in a profile
of the user's that the session has open (tools.Bridge._sync_profiles and
_enter_profile).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .. import paths
from .policy import (
    CAPABILITIES,
    FULL_CONTROL_WARNING,
    MODES,
    PRESETS,
    INTERNAL_CAPABILITY,
    RISK,
    Decision,
    effective_mode,
    in_scope,
    now,
)

CLIENTS = ("claude-code", "codex", "other", "nulavio-assistant")
NAME_RE = re.compile(r"^[\w .+-]{1,48}$")


class RegistryError(RuntimeError):
    """`code` is what the browser shows (a locale key err_<code>); the message is for the CLI and logs."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def ai_state() -> Path:
    return paths.ensure_private_dir(paths.state_home() / "ai")


def _registry_path() -> Path:
    return ai_state() / "agents.json"


def stop_path() -> Path:
    return ai_state() / "STOP"


def token_file(agent_id: str) -> Path:
    """Where an agent's key lives (0600). Agent configurations point here instead of holding the key."""
    return paths.ensure_private_dir(ai_state() / "tokens") / f"{agent_id}.token"


def read_token_file(path: str | None) -> str | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(256).strip() or None
    except OSError:
        return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@contextlib.contextmanager
def _locked():
    lock = ai_state() / "agents.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def load() -> dict:
    path = _registry_path()
    if not path.exists():
        return {"version": 1, "agents": {}}
    paths.check_private(path, paths.PRIVATE_FILE_MODE, fix=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("agents"), dict):
        raise RegistryError("unsupported agents.json")
    return data


def _save(data: dict) -> None:
    paths.write_private_file(_registry_path(), json.dumps(data, indent=1, sort_keys=True))


def _update(fn):
    with _locked():
        data = load()
        result = fn(data)
        _save(data)
        return result


def stopped() -> bool:
    return stop_path().exists()


def set_stopped(value: bool) -> None:
    if value:
        paths.write_private_file(stop_path(), now().isoformat(timespec="seconds"))
    else:
        stop_path().unlink(missing_ok=True)


# -- agents -------------------------------------------------------------------------


def add(name: str, client: str, autonomy: str, *, domains: list[str] | None = None, disposable: bool = False,
        accept_full_control: bool = False) -> tuple[dict, str]:  # fmt: skip
    """Register an agent; returns (record, token). The token is shown once."""
    if not NAME_RE.fullmatch(name):  # not `match`: `$` also matches before one final line feed (#1053)
        raise RegistryError("name: 1-48 letters, digits, spaces, '.', '+', '-'")
    if client not in CLIENTS:
        raise RegistryError(f"client must be one of {', '.join(CLIENTS)}")
    if autonomy not in PRESETS:
        raise RegistryError(f"autonomy must be one of {', '.join(PRESETS)}")
    if autonomy == "full_control" and not accept_full_control:
        raise RegistryError("full control needs an explicit acceptance: " + FULL_CONTROL_WARNING, "full-control-not-accepted")
    clean_domains = sorted({_domain(d) for d in domains or []})
    token = secrets.token_urlsafe(32)
    record = {
        "id": "ag-" + secrets.token_hex(6), "name": name, "client": client, "autonomy": autonomy,
        "grants": {}, "domains": clean_domains, "workspace": "disposable" if disposable else "persistent",
        "token_sha256": _hash(token), "created": now().isoformat(timespec="seconds"), "revoked": None,
        "full_control_accepted": now().isoformat(timespec="seconds") if autonomy == "full_control" else None,
    }  # fmt: skip

    def apply(data):
        data["agents"][record["id"]] = record

    _update(apply)
    paths.write_private_file(token_file(record["id"]), token)
    return record, token


def _domain(text: str) -> str:
    text = text.strip().lower().rstrip(".")
    if not re.fullmatch(r"(?=.{1,253}$)([a-z0-9-]{1,63}\.)*[a-z0-9-]{1,63}", text):
        raise RegistryError(f"not a domain: {text!r}")
    return text


def get(agent_id: str) -> dict:
    agent = load()["agents"].get(agent_id)
    if agent is None:
        raise RegistryError(f"no agent {agent_id}")
    return agent


def by_token(token: str | None) -> dict | None:
    if not token:
        return None
    digest = _hash(token)
    for agent in load()["agents"].values():
        if hmac.compare_digest(agent["token_sha256"], digest):
            return agent
    return None


def revoke(agent_id: str) -> None:
    def apply(data):
        if agent_id not in data["agents"]:
            raise RegistryError(f"no agent {agent_id}")
        data["agents"][agent_id]["revoked"] = now().isoformat(timespec="seconds")

    _update(apply)


def remove(agent_id: str) -> None:
    def apply(data):
        if data["agents"].pop(agent_id, None) is None:
            raise RegistryError(f"no agent {agent_id}")

    _update(apply)
    from .workspace import workspaces_root

    shutil.rmtree(workspaces_root() / agent_id, ignore_errors=True)
    token_file(agent_id).unlink(missing_ok=True)


def set_autonomy(agent_id: str, autonomy: str, accept_full_control: bool = False) -> None:
    if autonomy not in PRESETS:
        raise RegistryError(f"autonomy must be one of {', '.join(PRESETS)}")
    if autonomy == "full_control" and not accept_full_control:
        raise RegistryError("full control needs an explicit acceptance: " + FULL_CONTROL_WARNING, "full-control-not-accepted")

    def apply(data):
        agent = data["agents"].get(agent_id)
        if agent is None:
            raise RegistryError(f"no agent {agent_id}")
        agent["autonomy"] = autonomy
        agent.pop("session_grants", None)  # answers given under the old level do not outlive it
        if autonomy == "full_control":
            agent["full_control_accepted"] = now().isoformat(timespec="seconds")

    _update(apply)


def grant(agent_id: str, capability: str, mode: str, *, minutes: int | None = None) -> dict:
    """The user sets one capability to allow/ask/block, forever or for N minutes. It replaces an
    "allow for this session" answer for that capability (grant_session), so what the user sets wins.

    The internal pages (policy.INTERNAL_CAPABILITY) are offered to no agent since raw automation was removed (#463).
    """
    if capability not in CAPABILITIES:
        raise RegistryError(f"unknown capability {capability}")
    if capability == INTERNAL_CAPABILITY and mode != "block":
        raise RegistryError("the browser's internal pages are not offered to agents (raw automation was removed)",
                            "internal-pages-off")  # fmt: skip
    if mode not in MODES:
        raise RegistryError(f"mode must be one of {', '.join(MODES)}")
    entry = {"mode": mode, "set": now().isoformat(timespec="seconds"), "until": None, "session": None}
    if minutes is not None:
        if not 1 <= minutes <= 60 * 24 * 365:
            raise RegistryError("minutes out of range")
        entry["until"] = (now() + _dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")

    def apply(data):
        agent = data["agents"].get(agent_id)
        if agent is None:
            raise RegistryError(f"no agent {agent_id}")
        agent["grants"][capability] = entry
        agent.get("session_grants", {}).pop(capability, None)

    _update(apply)
    return entry


SESSION_SCOPES_KEPT = 64  # sites and places one capability keeps a session answer for; the oldest goes first
# Sessions one capability keeps answers for (#705): those of bridges that were killed stay until the user changes that
# capability or the level; past this many the one answered longest ago goes first (the session answering now is always
# kept), and a session that still runs is then asked again.
SESSION_ANSWERS_KEPT = 16


def _answers(held: dict, capability: str) -> dict:
    """The sessions' answers kept for one capability, by session (policy.session_answer). A record kept as before #705
    (one session's answer in place of the sessions) is dropped: no session's answer is in it."""
    entry = held.get(capability)
    return {s: a for s, a in entry.items() if isinstance(a, dict)} if isinstance(entry, dict) else {}


def grant_session(agent_id: str, capability: str, session_id: str, scope: tuple[str | None, str] = (None, ""),
                  cancel: threading.Event | None = None) -> bool:  # fmt: skip
    """The answer "allow until the agent disconnects": kept apart from the user's grants, never over them. It is for
    what the request showed, `scope` = (target, place): that site (or none) in that place, not the capability
    everywhere (policy.effective_mode). It is this session's: kept under the capability for `session_id` alone, so it
    never replaces another session's answer for the same capability, and end_session takes it alone (#705). False,
    with nothing kept, when `cancel` is set by the time the registry's lock is held: the call that asked was
    cancelled, or its client went away (#646)."""
    if capability not in CAPABILITIES or capability == INTERNAL_CAPABILITY or not session_id:
        raise RegistryError("bad session grant")
    target, place = scope
    if not (target is None or isinstance(target, str)) or not isinstance(place, str):
        raise RegistryError("bad session grant")

    def apply(data):
        if cancel is not None and cancel.is_set():
            return False
        agent = data["agents"].get(agent_id)
        if agent is None:
            raise RegistryError(f"no agent {agent_id}")
        held = agent.setdefault("session_grants", {})
        answers = _answers(held, capability)
        entry = answers.pop(session_id, None)
        scopes = list(entry.get("scopes") or []) if entry else []
        scopes = [s for s in scopes if s != [target, place]] + [[target, place]]
        others = sorted(answers.items(), key=lambda item: str(item[1].get("set")), reverse=True)  # newest first
        held[capability] = {
            **dict(others[: SESSION_ANSWERS_KEPT - 1]),
            session_id: {"set": now().isoformat(timespec="seconds"), "scopes": scopes[-SESSION_SCOPES_KEPT:]},
        }
        return True

    return _update(apply)


def end_session(agent_id: str, session_id: str) -> None:
    """The bridge session ended: its "allow until the agent disconnects" answers go with it, and only its own (#705)."""

    def apply(data):
        held = (data["agents"].get(agent_id) or {}).get("session_grants") or {}
        for capability in list(held):
            answers = _answers(held, capability)  # another session's stay; a record kept as before #705 goes
            answers.pop(session_id, None)
            if answers:
                held[capability] = answers
            else:
                del held[capability]

    _update(apply)


def forget_raw_automation(agent_id: str) -> None:
    """The person read that raw automation was removed (#463): the opt-in an earlier version recorded, and any grant
    of the internal pages, leave the registry. They granted nothing since the update (policy.effective_mode)."""

    def apply(data):
        agent = data["agents"].get(agent_id)
        if agent is None:
            raise RegistryError(f"no agent {agent_id}")
        agent.pop("raw_automation_accepted", None)
        agent.get("grants", {}).pop(INTERNAL_CAPABILITY, None)
        agent.get("session_grants", {}).pop(INTERNAL_CAPABILITY, None)

    _update(apply)


def _change(agent_id: str, fn) -> None:
    def apply(data):
        agent = data["agents"].get(agent_id)
        if agent is None:
            raise RegistryError(f"no agent {agent_id}")
        fn(agent)

    _update(apply)


def pause(agent_id: str, paused: bool) -> None:
    """Hold an agent without revoking it: its calls are refused until resumed."""
    _change(agent_id, lambda a: a.__setitem__("paused", now().isoformat(timespec="seconds") if paused else None))


def set_domains(agent_id: str, domains: list[str]) -> None:
    clean = sorted({_domain(d) for d in domains})
    _change(agent_id, lambda a: a.__setitem__("domains", clean))


LABEL_RE = re.compile(r"^[\w .+-]{1,40}$")


def set_profiles(agent_id: str, profiles: list[dict]) -> None:
    """Real browser profiles this agent may use, besides its AI Workspace: [{"label", "path"}]."""
    clean = []
    for item in profiles:
        label, path = str(item.get("label", "")).strip(), str(item.get("path", ""))
        if not LABEL_RE.match(label) or not path.startswith("/") or "\x00" in path:
            raise RegistryError(f"bad profile entry {label!r}")
        if label.lower() in ("workspace", "ai workspace") or any(p["label"] == label for p in clean):
            raise RegistryError(f"profile label {label!r} is reserved or repeated")
        clean.append({"label": label, "path": str(Path(path))})
    _change(agent_id, lambda a: a.__setitem__("profiles", clean))


def set_routes(agent_id: str, routes: list[dict]) -> None:
    """Per-agent routing: sites that open in one of the agent's authorised profiles: [{"site", "profile"}]."""
    agent = get(agent_id)
    labels = {p["label"] for p in agent.get("profiles", [])}
    clean = []
    for item in routes:
        site, label = _domain(str(item.get("site", ""))), str(item.get("profile", ""))
        if label not in labels:
            raise RegistryError(f"route to {label!r}: not one of this agent's profiles")
        clean.append({"site": site, "profile": label})
    _change(agent_id, lambda a: a.__setitem__("routes", clean))


def route_for(agent: dict, host: str | None) -> str | None:
    """The profile label a site goes to for this agent (the most specific site wins), or None (its workspace)."""
    if not host:
        return None
    host = host.lower().rstrip(".")
    matches = [r for r in agent.get("routes", []) if host == r["site"] or host.endswith("." + r["site"])]
    return max(matches, key=lambda r: len(r["site"]))["profile"] if matches else None


def rotate_token(agent_id: str) -> str:
    """A new token for the agent's configuration; the old one stops working at once. A request still open for a
    session that connected with the old one is closed as expired by its approver at its next look (#817)."""
    token = secrets.token_urlsafe(32)
    _change(agent_id, lambda a: a.__setitem__("token_sha256", _hash(token)))
    paths.write_private_file(token_file(agent_id), token)
    return token


# Program names that each client runs as (the bridge's parent process). Evidence only:
# a mismatch is shown to the user, never used to grant anything.
CLIENT_EXECUTABLES = {"claude-code": {"claude", "node", "bun"}, "codex": {"codex", "codex-exec", "node"}}


def parent_executable() -> str | None:
    try:
        return Path(os.readlink(f"/proc/{os.getppid()}/exe")).name
    except OSError:
        return None


def record_client(agent_id: str, executable: str | None) -> bool:
    """Remember which program started the bridge; returns False when it does not look like the registered client."""
    agent = load()["agents"].get(agent_id) or {}
    expected = CLIENT_EXECUTABLES.get(agent.get("client"))
    matches = expected is None or executable is None or executable in expected
    _change(agent_id, lambda a: a.__setitem__("last_client", {
        "executable": executable, "seen": now().isoformat(timespec="seconds"), "matches": matches}))  # fmt: skip
    return matches


def clear_grant(agent_id: str, capability: str) -> None:
    def apply(data):
        agent = data["agents"].get(agent_id, {})
        agent.get("grants", {}).pop(capability, None)
        agent.get("session_grants", {}).pop(capability, None)

    _update(apply)


# -- approvals ------------------------------------------------------------------------


class Approver:
    """Asks the person at the computer. `None` means there is no way to ask (fail closed).

    `place`: where the call acts, "" for the agent's AI Workspace or the label of one of the
    user's own profiles the agent was given. `key_sha256`: the key the calling session connected with, if
    it has one; a question for it is called off once the agent's key is another (#817).
    """

    def ask(self, agent: dict, capability: str, target: str | None, place: str = "",
            cancel: threading.Event | None = None, key_sha256: str | None = None) -> str | None:  # fmt: skip
        return None


class KDialogApprover(Approver):
    """A KDE dialog, outside the browser the agent controls. Allow once / until the agent disconnects / deny."""

    def __init__(self, executable: str | None = None, timeout: float = 120, poll: float = 0.2):
        self.executable = executable or shutil.which("kdialog")
        self.timeout, self.poll = timeout, poll

    def available(self) -> bool:
        return bool(self.executable) and bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))

    def ask(self, agent: dict, capability: str, target: str | None, place: str = "",
            cancel: threading.Event | None = None, key_sha256: str | None = None) -> str | None:  # fmt: skip
        # Closed as a denial as soon as the call is cancelled (the agent's client went away, #646), the stop is
        # on, the agent is paused or revoked, or the session's key was replaced (#817), as BrowserApprover does;
        # decide() checks them again after it.
        if not self.available():
            return None
        if _called_off(agent["id"], cancel, key_sha256):
            return "deny"
        where = f"in your profile {place}" if place else "in its AI Workspace"
        text = (f"{agent['name']} ({agent['autonomy'].replace('_', ' ')}) wants to: {CAPABILITIES[capability]}"
                + (f"\non {target}" if target else "") + f"\n{where}"
                + "\n\nOnly allow this if you asked the agent to do it.")  # fmt: skip
        if _off(cancel):
            return "deny"  # cancelled or stopped while the registry was read above: no dialog starts (#838)
        try:
            dialog = subprocess.Popen(
                [self.executable, "--title", "Nulavio AI Bridge", "--yes-label", "Allow once",
                 "--no-label", "Allow until the agent disconnects", "--cancel-label", "Deny", "--yesnocancel", text],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )  # fmt: skip
        except OSError:
            return "deny"
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                if _called_off(agent["id"], cancel, key_sha256):
                    return "deny"
                left = deadline - time.monotonic()  # after the registry read, which may have taken a while
                if left <= 0:
                    return "deny"
                try:
                    code = dialog.wait(timeout=min(self.poll, left))
                    answered = time.monotonic()
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if dialog.poll() is None:
                dialog.kill()  # the dialog goes away: an answer given now does nothing
                dialog.wait()
        if answered > deadline or _off(cancel):
            return "deny"  # an answer seen after the deadline, or as the call was cancelled, counts for nothing
        return {0: "once", 1: "session"}.get(code, "deny")


class BrowserApprover(Approver):
    """Ask in the user's Nulavio window (Shell page "Agent permission request").

    The bridge writes a request file; a running Nulavio (never the AI Workspace
    itself) marks it seen, shows it, and writes the answer. If no browser
    picks it up quickly, the next approver is asked (the KDE dialog, or no).
    The file is written as `<id>.tmp`, which no window and no overview picks up,
    and published as `<id>.json` only after a last check (#838).
    """

    def __init__(self, fallback: Approver | None = None, notice: float = 4.0, timeout: float = 120.0, poll: float = 0.2,
                 on_request=None):  # fmt: skip
        self.fallback = fallback or Approver()
        self.notice, self.timeout, self.poll = notice, timeout, poll
        self.on_request = on_request  # told about each request written (the assistant's stream, UX5-C1)

    def ask(self, agent: dict, capability: str, target: str | None, place: str = "",
            cancel: threading.Event | None = None, key_sha256: str | None = None) -> str | None:  # fmt: skip
        """Denies as soon as the emergency stop is on, the agent is paused or revoked, the calling session's key was
        replaced (#817), or the call was cancelled: the request page then closes as expired, and nothing waits for an
        answer. One called off already is never written, so the person never sees a request that is moot (#764); one
        called off while it is written is never published, and the assistant's stream is not told of it (#838)."""
        if _called_off(agent["id"], cancel, key_sha256):
            return "deny"
        folder = requests_dir()
        request_id = secrets.token_hex(8)
        base = folder / request_id
        body = {"id": request_id, "agent_id": agent["id"], "agent": agent["name"], "client": agent.get("client"),
                "autonomy": agent["autonomy"], "capability": capability, "label": CAPABILITIES[capability],
                "risk": RISK.get(capability, "critical"), "target": target,
                "place": {"kind": "profile", "profile": place} if place else {"kind": "workspace"},
                "created": now().isoformat(timespec="seconds"),
                "expires": (now() + _dt.timedelta(seconds=self.timeout)).isoformat(timespec="seconds")}  # fmt: skip
        if _off(cancel):
            return "deny"  # cancelled or stopped while the registry was read above: still never written (#764)
        # Written where no window looks (#838): a call called off meanwhile (a cancel, the stop, a pause, a revocation,
        # a new key) is never published, so no window takes it, and no one is told of it.
        paths.write_private_file(base.with_suffix(".tmp"), json.dumps(body))
        try:
            if _called_off(agent["id"], cancel, key_sha256) or _off(cancel):
                return "deny"  # called off while it was written, or cancelled or stopped as the registry was read
            try:
                # Its time is the publication's, not the write's: the window's watcher leaves a request this young to
                # the task's own event (PLACE_GRACE_MS), and the last check above may have taken a while.
                os.utime(base.with_suffix(".tmp"))
                os.replace(base.with_suffix(".tmp"), base.with_suffix(".json"))  # published: windows now see it
            except FileNotFoundError:
                return "deny"  # removed by someone else meanwhile: no one is told of a request that is not there
            if self.on_request:
                self.on_request(body)
            deadline = time.monotonic() + self.notice
            while not base.with_suffix(".seen").exists():
                if _called_off(agent["id"], cancel, key_sha256):
                    return "deny"
                if time.monotonic() > deadline:
                    base.with_suffix(".json").unlink(missing_ok=True)
                    return self.fallback.ask(agent, capability, target, place, cancel, key_sha256)
                time.sleep(self.poll)
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                if base.with_suffix(".answer").exists():
                    if _off(cancel):
                        # Cancelled as the person answered (the agent's client went away, #646): not taken, so the page
                        # is told the request is no longer waiting (#1328).
                        return "deny"
                    return _take(base)
                if _called_off(agent["id"], cancel, key_sha256):
                    return "deny"
                time.sleep(self.poll)
            return "deny"
        finally:
            _remove_request(base)


# The person's answer is acknowledged (#1328): the approver takes it by renaming `<id>.answer` to `<id>.taken`, and
# answer_request() tells the page "answered" only when it finds, and removes, that acknowledgement. A rename is one
# step, so an answer is either taken by the approver or withdrawn by answer_request(), never both.
# How long answer_request() waits for it: the approver looks every `poll` (0.2 s) after reading the registry, and
# a bridge that was killed never does.
ANSWER_WAIT = 5.0
# How long the approver waits for answer_request() to see the acknowledgement before it removes the request's files.
TAKEN_WAIT = 2.0
ACK_POLL = 0.02


def _take(base: Path) -> str:
    """Take the person's answer for the call that asked, and acknowledge it (`<id>.taken`): the answer returned is
    the one taken. Gone meanwhile (answer_request() withdrew it), it is a denial the page already says is over.

    The answer is opened before the rename and read through that descriptor (#1340 review): answer_request() may see
    the acknowledgement and remove it as soon as it exists, so `<id>.taken` cannot be read by its name after the
    rename. If `<id>.taken` is still there and is another file (another answer replaced it in between), nothing is
    acknowledged and the call is denied. An answer that cannot be opened (a link, too many open files) is denied
    without the rename, so answer_request() withdraws it and the page says the request expired."""
    answer, taken = base.with_suffix(".answer"), base.with_suffix(".taken")
    try:
        fd = os.open(answer, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return "deny"
    try:
        before = os.fstat(fd)
        try:
            os.rename(answer, taken)
        except FileNotFoundError:
            return "deny"
        try:
            now = os.stat(taken, follow_symlinks=False)
        except FileNotFoundError:
            now = None  # answer_request() saw it and removed it already: the one the descriptor holds
        if now is not None and (now.st_dev, now.st_ino) != (before.st_dev, before.st_ino):
            value = ""
        else:
            try:
                value = os.read(fd, 64).decode("ascii").strip()
            except (OSError, UnicodeDecodeError):
                value = ""
    finally:
        os.close(fd)
    if value not in ("once", "session", "deny"):
        taken.unlink(missing_ok=True)  # not an answer answer_request() writes: nothing is acknowledged
        return "deny"
    deadline = time.monotonic() + TAKEN_WAIT
    while taken.exists() and time.monotonic() < deadline:
        time.sleep(ACK_POLL)  # answer_request() removes it when it sees it; the request's files stay until then
    return value


def _remove_request(base: Path) -> None:
    """A request's files. One not published yet first (#838); the answer next and once more at the end, for one
    written as the request ended; the acknowledgement last, so an answer_request() that looks late, after the
    request's file went, still finds it."""
    for suffix in (".tmp", ".answer", ".json", ".seen", ".answer", ".taken"):
        base.with_suffix(suffix).unlink(missing_ok=True)


def _off(cancel: threading.Event | None) -> bool:
    """The call was cancelled or the stop is on (read from memory and one file: nothing slow)."""
    return (cancel is not None and cancel.is_set()) or stopped()


def _called_off(agent_id: str, cancel: threading.Event | None, key_sha256: str | None = None) -> bool:
    """While a request waits: the call was cancelled, the stop is on, the agent was paused or revoked, or the key the
    calling session connected with (`key_sha256`, when it has one) was replaced (#817)."""
    if _off(cancel):
        return True
    try:
        agent = load()["agents"].get(agent_id)
    except (OSError, ValueError, RegistryError):
        return True  # the registry cannot be read: fail closed
    return agent is None or bool(agent.get("revoked") or agent.get("paused")) or _rekeyed(agent, key_sha256)


def _rekeyed(agent: dict, key_sha256: str | None) -> bool:
    """The session that connected with `key_sha256` holds a key the agent no longer has (audit A11, #817)."""
    return bool(key_sha256) and not hmac.compare_digest(str(agent.get("token_sha256") or ""), key_sha256)


def requests_dir() -> Path:
    return paths.ensure_private_dir(ai_state() / "requests")


def sessions_dir() -> Path:
    return paths.ensure_private_dir(ai_state() / "sessions")


def mark_session(agent: dict, session_id: str) -> Path:
    """While a bridge session runs: who is connected and the process that serves it (UX5-I2). The band
    of the user's windows reads these files (never a process) and checks that the pid still lives; a
    file left by a process that was killed is then ignored."""
    marker = sessions_dir() / f"{session_id}.json"
    paths.write_private_file(marker, json.dumps({"agent": agent["id"], "name": agent["name"], "client": agent.get("client"),
                                                 "pid": os.getpid(), "since": now().isoformat(timespec="seconds")}))  # fmt: skip
    return marker


# A request whose time has passed may still have a bridge reading its answer for a moment: the approver waits for one
# `timeout` from when a window took the request, at most `notice` after it was written, while `expires` counts from
# the writing. Its files are removed only this long after `expires` (#850).
STALE_REQUEST_GRACE = _dt.timedelta(seconds=30)
REQUEST_ID_RE = re.compile(r"[0-9a-f]{16}")


def _request_expires(body: object) -> _dt.datetime | None:
    """When a request's time ends, or None for one that says no time the bridge would write."""
    if not isinstance(body, dict):
        return None
    try:
        expires = _dt.datetime.fromisoformat(body["expires"])
    except (KeyError, TypeError, ValueError):
        return None
    return expires if expires.tzinfo is not None else None


def pending_requests() -> list[dict]:
    """The requests waiting for the person's answer (Settings' overview). A bridge killed before its clean-up leaves
    its request's files (#850): one whose time has passed is left out, and its files are removed once no bridge can
    be reading them; one that cannot be read, or says no time, is left out and removed at once. A request its bridge
    has not published yet (`<id>.tmp`, #838) is never listed, and is removed by the same rules: a bridge killed
    before it published the request leaves that file."""
    out = []
    current = now()
    folder = requests_dir()
    for item in sorted(folder.glob("*.json")) + sorted(folder.glob("*.tmp")):
        if not REQUEST_ID_RE.fullmatch(item.stem):
            continue  # not a request's file: never removed from here
        try:
            body = json.loads(item.read_text())
        except FileNotFoundError:
            continue  # its bridge removed it, or published it, meanwhile
        except (OSError, ValueError):
            body = None
        expires = _request_expires(body)
        if expires is not None and current < expires:
            if item.suffix == ".json":
                out.append(body)
        elif expires is None or current >= expires + STALE_REQUEST_GRACE:
            with contextlib.suppress(OSError):
                _remove_request(folder / item.stem)
    return out


def answer_request(request_id: str, answer: str) -> None:
    """The person's answer to a request. Returns once the call that asked took it (#1328); raises when the request
    is no longer waiting: it ended, it ends now, or no bridge took the answer in time (one killed while its page was
    open). The answer is then withdrawn, so no call uses it later, and the page shows the request as expired."""
    if not REQUEST_ID_RE.fullmatch(request_id) or answer not in ("once", "session", "deny"):
        raise RegistryError("bad answer")
    base = requests_dir() / request_id
    request = base.with_suffix(".json")
    try:
        body = json.loads(request.read_text())
    except FileNotFoundError:
        raise RegistryError("no such request (expired?)") from None
    except (OSError, ValueError):
        body = None
    wait = ANSWER_WAIT
    expires = _request_expires(body)
    if expires is not None:
        # Within the request's time: its bridge waits a little past `expires` (from when a window took it), never past
        # the margin after which Settings' overview removes its files.
        wait = min(wait, (expires + STALE_REQUEST_GRACE - now()).total_seconds())
        if wait <= 0:
            raise RegistryError("no such request (expired?)")
    paths.write_private_file(base.with_suffix(".answer"), answer)
    deadline = time.monotonic() + wait
    while True:
        if _acknowledged(base):
            return
        if not request.exists() or time.monotonic() >= deadline:
            break
        time.sleep(ACK_POLL)
    # The call that asked ended (BrowserApprover.ask removed its files), or no bridge took the answer in time: the
    # answer is withdrawn, rather than stay on disk for no one (#646) or be taken after the page was told otherwise.
    try:
        base.with_suffix(".answer").unlink()
    except FileNotFoundError:
        if _acknowledged(base):
            return  # taken just now
    raise RegistryError("no such request (expired?)")


def _acknowledged(base: Path) -> bool:
    """The approver took the answer (`<id>.taken`, which it waits for this to remove)."""
    try:
        base.with_suffix(".taken").unlink()
    except FileNotFoundError:
        return False
    return True


def default_approver() -> Approver:
    if os.environ.get("NULAVIO_AI_APPROVER") == "none":  # only ever makes the bridge stricter
        return Approver()
    kdialog = KDialogApprover()
    return BrowserApprover(fallback=kdialog if kdialog.available() else Approver())


def _held(agent: dict | None, host: str | None, key_sha256: str | None = None) -> str | None:
    """Why nothing this agent asks for may happen now, or None. `key_sha256`: the calling session's key, if any."""
    if stopped():
        return "stopped"
    if agent is None or agent.get("revoked"):
        return "revoked"
    if _rekeyed(agent, key_sha256):
        return "key-replaced"
    if agent.get("paused"):
        return "paused"
    if not in_scope(agent, host):
        return "out-of-scope"
    return None


def decide(agent_id: str, capability: str, *, host: str | None, target: str | None, session_id: str,
           approver: Approver, place: str = "", cancel: threading.Event | None = None,
           key_sha256: str | None = None) -> Decision:  # fmt: skip
    """The single decision point: stop switch, revocation, the session's key, site scope, grant/preset, then a
    prompt if needed. `key_sha256`: the key the calling session connected with, when it has one; another key in the
    registry refuses the call as "key-replaced" (audit A11), and the approver is given it to call its question off.

    A prompt can stay open for minutes, so everything is checked again after the answer: a stop, a pause,
    a revocation, a key replaced, a smaller site list or a block set meanwhile wins over "allow" (UX5-0, #817)."""
    agent = load()["agents"].get(agent_id)
    held = _held(agent, host, key_sha256)
    if held:
        return Decision(False, "block", capability, held)
    scope = (target, place)  # what a request shows: a session answer is for that, not the capability everywhere
    mode, source = effective_mode(agent, capability, session_id, scope=scope)
    if mode == "allow":
        return Decision(True, mode, capability, source)
    if mode == "block":
        return Decision(False, mode, capability, source)
    answer = approver.ask(agent, capability, target, place, cancel, key_sha256)
    if answer is None:
        return Decision(False, mode, capability, "no-approver")
    # Whatever the answer: an approver closes its question as a denial when the stop comes on, the agent is paused
    # or revoked, or the session's key is replaced, and the call is told that reason, so the Bridge closes the session
    # on a stop, a revocation or a new key; an answer "session" is then never kept for it (#817).
    agent = load()["agents"].get(agent_id)
    held = _held(agent, host, key_sha256)
    if held:
        return Decision(False, "block", capability, held)
    if answer in ("once", "session"):
        now_mode, now_source = effective_mode(agent, capability, session_id, scope=scope)
        if now_mode == "block":
            return Decision(False, now_mode, capability, now_source)
        if cancel is not None and cancel.is_set():
            # The call was cancelled while the person answered or the registry was read again (or its client went
            # away, #646): an "allow" does nothing, and an answer for the session is not kept for a client that is gone.
            return Decision(False, mode, capability, "cancelled")
    if answer == "session":
        if not grant_session(agent_id, capability, session_id, scope, cancel):
            return Decision(False, mode, capability, "cancelled")  # cancelled while the grant waited for the lock
        return Decision(True, mode, capability, "approved-session")
    if answer == "once":
        return Decision(True, mode, capability, "approved-once")
    return Decision(False, mode, capability, "denied")
