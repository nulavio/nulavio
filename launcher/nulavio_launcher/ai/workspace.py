"""AI Workspace: an isolated engine profile that one agent drives through WebDriver BiDi.

This is the only place where Nulavio starts the engine's remote agent. Normal
profiles keep refusing remote-control flags (engine.FORBIDDEN_FLAGS). The
workspace has its own cookies, history, downloads and storage, one per agent,
and can be disposable (deleted when the bridge exits).

Protections stay on: sandboxes are untouched (engine.launch_env), and the
remote agent's "recommended preferences" are switched off because they
disable Safe Browsing, updates and the pop-up blocker for test automation.
The endpoint listens on 127.0.0.1 on a random port; the engine refuses
WebSocket upgrades that carry an Origin header (web pages) or a foreign Host.

What the Shell in these windows reads (NulavioAI.sys.mjs workspaceAgent()):
WORKSPACE_ENV, else the pref `nulavio.ai.workspace`, for which agent drives the
window: a bare agent id is an AI Workspace, "agent:pid" one of the user's own
profiles (with `nulavio.ai.target.label` for its name), which counts only in
the engine that bridge started and never by the pref alone (#827). The pref
`nulavio.ai.target` is still written, though the Shell goes by the mark.
NulavioAgentNetwork.sys.mjs reads the engine's environment (WORKSPACE_ENV,
LOCAL_ENV) and checks the address each page loads from.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .. import engine as engine_mod
from .. import paths, prefs, profile
from .bidi import Bidi, Cancelled
from .websocket import WebSocketError

APP_ID = "nulavio-ai-workspace"
# The same value as the nulavio.ai.workspace pref, in the engine's environment: nothing in the
# browser (about:config included) can change it, so the window's lock does not rest on a pref
# something in the engine could reset (audit A6). browser/shell/modules/NulavioAI.sys.mjs.
WORKSPACE_ENV = "NULAVIO_AI_WORKSPACE"
# The engine's Local Network Access does not check what its driver opens (it runs as the system principal), nor a
# redirect on the way there. The Shell does, in every engine started here: a page whose response comes from an address
# the engine reads as this computer or the local network is not shown unless local_resources allows that place now
# (#243, R29; browser/shell/modules/NulavioAgentNetwork.sys.mjs). Which places those are is in a file the Bridge keeps
# (tools.Bridge._write_local); its path is in the engine's environment, where nothing in the browser can change it.
# An engine with patch 0015 (#561) reads the same file, and refuses such a load before it is sent.
LOCAL_ENV = "NULAVIO_AI_LOCAL"
# The Shell writes this file in the profile once that check is on; until then the Bridge does not use the engine.
GUARD_READY = "nulavio-ai-guard"
# Held (flock) by the one Bridge session that uses an agent's persistent AI Workspace, in the agent's folder beside its
# profile, from its first start until the workspace stops (#705). Never removed: a session that waited for it would
# otherwise hold a lock on a file no other session opens (the #434 trap of storage._migration_lock).
SESSION_LOCK = "session.lock"
# Left in a workspace's profile by a version that had raw automation (removed in #463); deleted when it starts.
OLD_RAW_MARKER = "nulavio-raw.json"
WORKSPACE_PREFS: dict[str, object] = {
    # Keep Safe Browsing, updates, the pop-up blocker and the rest of the
    # baseline: never apply the remote agent's test-automation preferences.
    "remote.prefs.recommended": False,
    # Mozilla's official builds show a Terms of Use modal on first run that blocks new tabs.
    # The engine's own automation prefs skip it; it is a notice, not a protection, so keep only this one.
    "termsofuse.bypassNotification": True,
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "startup.homepage_welcome_url": "",
    "browser.aboutwelcome.enabled": False,
    # The Bridge holds a page's requests through WebDriver BiDi (R29), which shows it only the requests of a
    # tab: a service worker's are not, so the workspace runs none. Nor does it reopen the pages of a session
    # that ended in a crash, which would load before the Bridge is connected.
    "dom.serviceWorkers.enabled": False,
    "browser.sessionstore.resume_from_crash": False,
    # The engine's own Local Network Access decides on the address it connects to, after its own DNS lookup,
    # which the Bridge cannot see: a name that answers the Bridge with a public address and the engine with a
    # local one (rebinding, LESIS 929cb094, #243). A public page's request to this computer or the local network
    # is refused here with no prompt (nobody should answer one in an agent's window), and a page's own top-level
    # navigation (a pop-up, a link it follows) is checked too. The agent's own navigation is not (the engine lets
    # its driver through) up to engine patch 0015 (#561), which checks it against LOCAL_ENV's file before it is sent;
    # the Shell checks those pages too (LOCAL_ENV).
    "network.lna.enabled": True,
    "network.lna.blocking": True,
    "network.lna.allow_top_level_navigation": False,
    "permissions.default.local-network": 2,
    "permissions.default.loopback-network": 2,
}


EVENTS = [
    "browsingContext.navigationStarted", "browsingContext.load",
    "browsingContext.userPromptOpened", "browsingContext.userPromptClosed",
    "browsingContext.downloadWillBegin", "browsingContext.downloadEnd",
    "browsingContext.contextDestroyed",  # a closed tab's dialog is dropped (Bidi._keep, #679)
]  # fmt: skip


class WorkspaceError(RuntimeError):
    pass


class WorkspaceInUse(WorkspaceError):
    """Another Bridge session of the same agent holds its AI Workspace (#705). The words the agent reads are the
    Bridge's (tools.WORKSPACE_REFUSALS); this one names no path."""

    code = "workspace-in-use"

    def __init__(self) -> None:
        super().__init__("the AI Workspace is in use by another session of this agent")


def workspaces_root() -> Path:
    return paths.data_home() / "ai" / "workspaces"


def held_elsewhere(agent_id: str) -> bool:
    """Another session holds this agent's persistent AI Workspace now (Workspace.claim, #705): a look the Bridge takes
    before a call's first question, so a call that can only be refused asks nothing first. It writes nothing: no
    folder, no lock file. It takes the lock, shared, for an instant and lets it go, which claim() waits out (CLAIM_WAIT). Only
    a look: claim() decides. Never asked by the session that holds it (a second descriptor of one process is refused
    too)."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK  # a FIFO there never holds the call
        fd = os.open(workspaces_root() / agent_id / SESSION_LOCK, flags)
    except OSError:
        return False  # none yet (no session started there), or one that claim() refuses itself
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared: two looks at once never refuse each other
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


class Workspace:
    # Seconds a stopped engine whose connection had already closed gets before SIGTERM: an engine that quits by itself
    # (its last window closed, #640) drops its connection first and may still be writing its profile. The AI Workspace's
    # profile is the agent's, and its engine gets the 10 s of one asked to close; one of the user's profiles gets more
    # (ProfileTarget, #1343). A connection the Bridge's reader dropped because it refused a frame is not that (#1350).
    QUITTING_WAIT = 10.0
    # Seconds after SIGTERM for an engine that still ran, whose connection the reader dropped (#1350): SIGTERM starts its
    # clean quit. The AI Workspace's engine gets the 5 s every other SIGTERM gets; one of the user's profiles gets more
    # (ProfileTarget).
    TERM_QUIT_WAIT = 5.0
    # The descriptor holding SESSION_LOCK, from claim() until stop(); a class default, so ProfileTarget (whose
    # __init__ is its own) has it too, and never takes one (#705).
    _session_fd: int | None = None
    # Only ProfileTarget starts an engine while holding a user's migration lock.
    _migration_fd: int | None = None
    CLAIM_WAIT = 0.5  # seconds claim() waits out a look (held_elsewhere) or a session that is letting the lock go

    @property
    def claimed(self) -> bool:
        """This workspace holds its agent's AI Workspace for its session (claim)."""
        return self._session_fd is not None

    def __init__(self, agent_id: str, *, disposable: bool = False, headless: bool = False, engine=None,
                 uploads: bool = False):  # fmt: skip
        self.agent_id = agent_id
        self.uploads = uploads
        self.disposable = disposable
        self.headless = headless
        self.engine = engine
        self.process: subprocess.Popen | None = None
        self.port: int | None = None  # the engine's WebDriver BiDi port (loopback)
        self.bidi: Bidi | None = None
        self.local_file: Path | None = None  # LOCAL_ENV: set by the Bridge before start()
        # Set by the Bridge: its session ended or the current call was cancelled. A start in progress gives up then (#864).
        self.called_off: Callable[[], bool] | None = None
        # start() launches the engine and stop_engine() takes it under this lock, and stop() marks the workspace closed
        # under it: a stop on another thread (Bridge.end) ends an engine launched before it, or comes first and none is
        # launched (#864).
        self._engine_lock = threading.Lock()
        # Held by stop_engine() from taking the engine until it has exited: a stop on another thread (Bridge.end) that
        # finds the engine taken by a start that gives up waits for it to exit (review 2 of #864).
        self._stop_lock = threading.Lock()
        self._closed = False  # stop() came: this workspace starts no engine any more, and a start in progress gives up
        if disposable:
            self.dir = Path(tempfile.mkdtemp(prefix="nulavio-ai-"))
        else:
            self.dir = paths.ensure_private_dir(workspaces_root() / agent_id)
        self.profile_dir = self.dir / "profile"
        # Downloads land here (only when the agent may use files); uploads come only from here,
        # where the user puts the files an agent may send.
        self.downloads_dir = self.dir / "downloads"
        self.uploads_dir = self.dir / "uploads"
        for folder in (self.downloads_dir, self.uploads_dir):
            folder.mkdir(mode=0o700, exist_ok=True)

    def marker(self) -> str:
        """Which agent drives this window (nulavio.ai.workspace and WORKSPACE_ENV)."""
        return self.agent_id

    def _write_prefs(self) -> None:
        paths.ensure_private_dir(self.profile_dir)
        merged = {p.name: p.value for p in profile.baseline_prefs()}
        merged["browser.startup.homepage"] = "about:blank"  # the start page belongs to user profiles
        merged.update(WORKSPACE_PREFS)
        # Tells Nulavio's own pages in this window that an agent drives it: they show who, and never
        # answer permission requests here (the agent could click them).
        merged["nulavio.ai.workspace"] = self.marker()
        merged["nulavio.ai.target"] = "workspace"
        if self.uploads:
            # Only for agents that may use files. The content sandbox stays on; page processes may
            # also *read* this one folder, where the user puts files meant for upload, and turn a
            # path into a File (what a file field needs). Nothing else becomes readable.
            merged["security.sandbox.content.read_path_whitelist"] = str(self.uploads_dir) + "/"
            merged["dom.file.createInChild"] = True
        unresolved = [k for k, v in merged.items() if isinstance(v, str) and "@" in v]
        for key in unresolved:
            del merged[key]
        paths.write_private_file(
            self.profile_dir / "user.js", prefs.render(list(merged.items()), "Nulavio AI Workspace (generated)")
        )
        (self.profile_dir / OLD_RAW_MARKER).unlink(missing_ok=True)

    def command(self) -> list[str]:
        command = [
            str(self.engine.path), "--profile", str(self.profile_dir), "--no-remote",
            "--remote-debugging-port=0", "--name", APP_ID, "--class", APP_ID,
        ]  # fmt: skip
        if self.headless:
            command.append("--headless")
        return command

    def start(self, timeout: float = 60.0) -> Bidi:
        """Launches the engine and waits for its automation endpoint and the Shell's check of local addresses.

        A start in progress follows the end of the session (#864): a stop() on another thread (Bridge.end, once the
        server's wait for the call is over) or `called_off` (the call's cancel, the client gone) is looked at before
        the profile is written, under the lock the engine is launched under, at each wait for the engine to come up and
        once its connection is made. The start then gives up: it launches nothing, or stops the engine it launched, and
        in a disposable workspace that stop() removed it removes again what it wrote there."""
        if self.bidi is not None:
            return self.bidi
        self._give_up_if_called_off()
        self.claim()  # before anything of this workspace is written or removed: another session's engine may use it
        if self.engine is None:
            self.engine = engine_mod.find_engine()
            engine_mod.check_supported(self.engine)
        # Before anything is written to the profile: the band, the lock and the guards an agent's window relies on
        # are in the Nulavio build, so another browser is never driven in its place (engine.BRIDGE_NEEDS_NULAVIO).
        engine_mod.require_nulavio(self.engine, refusal=engine_mod.BRIDGE_NEEDS_NULAVIO)
        bidi: Bidi | None = None
        try:
            self._give_up_if_called_off()  # nothing is written to a folder a stop() removed meanwhile
            self._write_prefs()
            port_file = self.profile_dir / "WebDriverBiDiServer.json"
            port_file.unlink(missing_ok=True)
            ready_file = self.profile_dir / GUARD_READY
            ready_file.unlink(missing_ok=True)
            env = engine_mod.launch_env()  # sandboxes stay on; no MOZ_* debugging knobs
            env["MOZ_APP_REMOTINGNAME"] = APP_ID
            env[WORKSPACE_ENV] = self.marker()
            pass_fds = ()
            if self._migration_fd is not None:
                # A fresh open, even by the child, would contend with our own flock.
                env["NULAVIO_AI_MIGRATION_FD"] = str(self._migration_fd)
                pass_fds = (self._migration_fd,)
            if self.local_file is not None:
                env[LOCAL_ENV] = str(self.local_file)
            # Outside the engine's lock: a look at a folder that cannot be answered (a stalled cover) never holds up a
            # stop() on another thread (#864).
            self._before_launch()
            with self._engine_lock:  # a stop() either comes before and no engine is launched, or sees this one (#864)
                self._give_up_if_called_off()
                process = self.process = subprocess.Popen(
                    [*die_with_parent(), *self.command()], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, pass_fds=pass_fds, start_new_session=True, preexec_fn=lambda: os.umask(0o077),
                )  # fmt: skip
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                self._give_up_if_called_off()
                # The process as launched: a stop() on another thread may have taken self.process meanwhile.
                if process.poll() is not None:
                    self._give_up_if_called_off()  # the stop ended it
                    raise WorkspaceError(f"engine exited with {process.returncode}")
                try:
                    port = int(json.loads(port_file.read_text())["ws_port"])
                except (OSError, ValueError, KeyError):
                    time.sleep(0.2)
                    continue
                if self.guarded() and not ready_file.exists():
                    time.sleep(0.2)  # the Shell's check of local addresses is not on yet: nothing is opened before it
                    continue
                bidi = Bidi(port)
                bidi.command("session.subscribe", {"events": EVENTS})
                with self._engine_lock:  # published only to a session that still lasts, and while the engine is ours
                    self._give_up_if_called_off()
                    if self.process is not process:
                        raise WorkspaceError("the engine was stopped while it started")
                    self.port, self.bidi = port, bidi
                return bidi
            raise WorkspaceError("the engine's automation endpoint, or its check of local addresses, did not start")
        except Exception as exc:
            # Only the engine: the folders stay while the Bridge holds this workspace, and a later start() can use
            # them; stop() at the end of the session removes a disposable one (#640). A connection the start made but
            # did not publish asks the engine it reaches to close, unless a stop() took that engine already, and then
            # closes.
            self.stop_engine(connection=bidi if bidi is not None and self.bidi is not bidi else None)
            if self._closed and self.disposable:
                shutil.rmtree(self.dir, ignore_errors=True)  # what this start wrote after stop() removed the folder
            if not isinstance(exc, Cancelled) and self._gone():
                raise Cancelled() from exc  # what the stop or the end did to the start (a folder removed under it)
            raise

    def claim(self) -> None:
        """This session's hold on the agent's persistent AI Workspace (#705): an exclusive flock on SESSION_LOCK in the
        agent's folder, kept from start() until stop(), across the engines started there meanwhile (#640), and let go
        by the kernel when the process dies. Another session of the same agent that holds it (two clients with one
        agent's key) gets WorkspaceInUse, after CLAIM_WAIT and before anything of this workspace is written or removed:
        its profile, port file and Shell's check are the other session's engine's. A disposable workspace is a folder
        of its own and needs none; one of the user's profiles is kept by its engine's own lock (ProfileTarget.check).
        The wait is outside the engine's lock, so it never holds up a stop() on another thread (#864); the hold is kept
        under that lock, after a last look at stop(): a stop() either comes first and the hold goes at once, or lets
        this one go once the engine has exited.

        A lock file that is a link, not a regular file, not this user's or with another name too is refused
        (WorkspaceError), as I9 asks. A file system that does not lock (flock fails otherwise) leaves the workspace
        unheld, as before #705."""
        if self.disposable or self._session_fd is not None:
            return
        self._give_up_if_called_off()
        try:
            fd = os.open(self.dir / SESSION_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, paths.PRIVATE_FILE_MODE)
        except OSError as exc:
            raise WorkspaceError(f"the AI Workspace's session lock cannot be opened ({exc.strerror})") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
                raise WorkspaceError("the AI Workspace's session lock is not a private regular file")
            if stat.S_IMODE(st.st_mode) & ~paths.PRIVATE_FILE_MODE:
                os.fchmod(fd, paths.PRIVATE_FILE_MODE)
            deadline = time.monotonic() + self.CLAIM_WAIT
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise WorkspaceInUse() from None
                    self._give_up_if_called_off()
                    time.sleep(0.05)
                except OSError:
                    os.close(fd)  # a file system that does not lock: as before #705
                    return
            with self._engine_lock:
                self._give_up_if_called_off()  # stop() came while the lock was taken: it lets go of none
                self._session_fd = fd
        except BaseException:
            os.close(fd)
            raise

    def _let_go(self) -> None:
        """The end of this session's hold (claim), once its engine has exited."""
        with self._engine_lock:
            fd, self._session_fd = self._session_fd, None
        if fd is not None:
            os.close(fd)  # the kernel lets the flock go; the file stays (SESSION_LOCK)

    def _before_launch(self) -> None:
        """The last look before the engine is launched, once its profile is prepared. Nothing for an AI Workspace; one
        of the user's protected profiles looks at its folder again (ProfileTarget)."""

    def _gone(self) -> bool:
        """stop() came, or the Bridge's session ended or its call was cancelled (called_off)."""
        return self._closed or (self.called_off is not None and self.called_off())

    def _give_up_if_called_off(self) -> None:
        if self._gone():
            raise Cancelled()

    def guarded(self) -> bool:
        """The engine carries the Shell, which checks local addresses (GUARD_READY). start() drives only the Nulavio
        build (engine.require_nulavio, #563); the one other engine it accepts is the test harness's distribution
        Firefox in a source checkout (engine.HARNESS_FIREFOX_ENV), which has no Shell, so there is nothing to wait
        for, and test_27, test_29 and test_30 need the Nulavio build."""
        return getattr(self.engine, "vendor", None) == "Nulavio"

    def stop(self) -> None:
        """The end of this workspace: its engine stops, a start in progress gives up (#864), the session's hold on it
        goes (claim, #705), and a disposable workspace's folder goes. It starts no engine afterwards."""
        with self._engine_lock:
            self._closed = True
        try:
            self.stop_engine()
        finally:
            self._let_go()  # only once the engine has exited: another session may then write its profile (#705)
        if self.disposable:
            shutil.rmtree(self.dir, ignore_errors=True)

    def stop_engine(self, connection: Bidi | None = None) -> None:
        """The engine ends; the folders stay, and start() can start a new engine in them (#640). The engine is taken
        under the lock it was launched under, so a start in progress on another thread and this stop never both end
        it, and the start no longer uses it (#864).

        `connection`: one a start that gives up made to its engine and did not publish; the engine is asked to close
        through it, or it only closes when there is no engine left to ask.

        A stop that finds the engine taken by another one still under way (a start that gave up stops it on the call's
        thread while Bridge.end closes the workspace) returns only once that one is over, the engine exited: the end of
        the session waits for it as long as the stop takes (up to 5 s for the answer to `browser.close`, 10 s, SIGTERM
        and 5 s, SIGKILL; for an engine of one of the user's profiles that quits by itself, QUITTING_WAIT in place of the
        10 s; for one whose connection the reader refused, SIGTERM at once and TERM_QUIT_WAIT in place of the 5 s), and
        one of the user's profiles is cleaned up only once its engine is gone (review 2 of #864).
        """
        with self._stop_lock:
            self._stop_engine(connection)

    def _stop_engine(self, connection: Bidi | None) -> None:
        with self._engine_lock:
            bidi, process = self.bidi, self.process
            self.bidi, self.process = None, None
        # Its published connection closed before this stop asked it anything: the engine is quitting by itself (#1343),
        # unless the Bridge's reader dropped it, refusing a frame the engine sent while it still runs (#1350). Read before
        # browser.close and ws.close below, which close it too; a start's own connection (`connection`) is to an engine
        # still coming up.
        dropped = bidi is not None and bidi.disconnected is True
        refused = dropped and bidi.refused is True
        quitting = dropped and not refused
        if connection is not None:
            if bidi is None and process is not None:
                bidi = connection
            else:
                connection.ws.close()
        if bidi is not None:
            with contextlib.suppress(Exception):  # shutting down anyway
                bidi.command("browser.close", {}, timeout=5)
            bidi.ws.close()
        if process is not None:
            try:
                # An engine asked to close gets 10 s to. One nothing asked, because it has no connection yet (a start
                # that gives up while the engine comes up, or a stop() that meets it then), would only wait them out:
                # it ends at once, unless it has ended already (review of #864). One whose connection had closed gets
                # QUITTING_WAIT, though browser.close could not be sent: an engine that quits by itself (its last window
                # closed, #640) drops its connection first and may still be writing the profile (review 2 of #864,
                # #1343). One whose connection the reader refused still runs, and nothing could ask it to close: the
                # wait would be for nothing, and it gets SIGTERM at once (#1350).
                process.wait(timeout=self.QUITTING_WAIT if quitting else 10 if bidi is not None and not refused else 0)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    # SIGTERM starts a clean quit of an engine that is not quitting yet (read in the Firefox 161.0 source,
                    # not run): one whose connection the reader refused gets TERM_QUIT_WAIT for it (#1350). An engine
                    # already quitting ignores it until the last step of its shutdown, and the rest keep 5 s.
                    process.wait(timeout=self.TERM_QUIT_WAIT if refused else 5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def die_with_parent() -> list[str]:
    """A prefix that ends the engine if the bridge dies without closing it (killed, crashed).

    An engine left running would keep its automation endpoint open, and in a
    user's profile also the temporary automation lines. `setpriv --pdeathsig`
    (util-linux) sets the kernel's parent-death signal and then runs the engine
    in its place. The bridge starts engines from its long-lived tool thread, so
    the signal comes when the bridge process ends, not before.
    """
    setpriv = shutil.which("setpriv", path="/usr/bin:/bin")
    return [setpriv, "--pdeathsig", "TERM", "--"] if setpriv else []


TEMPORARY = "// nulavio-ai-temporary"
# The prefs a ProfileTarget writes as TEMPORARY lines in a user's profile. The engine saves them in prefs.js too (#639):
# remote.prefs.recommended there is a critical Guard finding. `nulavio run` takes the four out of prefs.js before its
# audit when the mark's bridge process is gone (profile.without_killed_bridge_marks, #827), and refuses the start
# otherwise. The Shell reads the nulavio.ai.* ones as "an agent drives this window" only in the engine this bridge
# started (#827), and takes what a killed bridge left out at the start of an engine no bridge started
# (NulavioAI.clearStaleMarks, the same four).
TEMPORARY_PREFS = profile.AI_TEMPORARY_PREFS


class TargetError(WorkspaceError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


class ProfileTarget(Workspace):
    """One of the user's own profiles, which the user authorised this agent to use (ADR 0007, S8).

    It opens in its own engine instance only while it is not open elsewhere and
    not locked: an agent never gets a profile's keys, and never takes over a
    window the user is using. Four temporary lines go into its user.js (no
    remote-agent test preferences; this window is driven by an agent, and it is
    the user's profile by this name; TEMPORARY_PREFS). The engine loads them as
    user values and saves them in prefs.js, so when the agent's session ends
    they are removed from both files once the engine has exited (#639). A bridge
    that is killed leaves them in both until the next agent session in that
    profile, which removes them before it writes its own (R36). Meanwhile a
    `nulavio run` writes user.js anew and, once this process is gone, takes the
    values out of prefs.js before its audit; the Shell of an engine no bridge
    started takes them out of its prefs at its start (#827).
    """

    # An engine of the user's profile that quits by itself (its connection closed) may be writing prefs.js, the session
    # store and the history: it gets the time Gecko gives a clean shutdown before SIGTERM. Gecko's terminator crashes the
    # engine when one shutdown phase takes longer than toolkit.asyncshutdown.crash_timeout (60 s) and
    # crash_timeout_additional_wait (10 s), and Marionette's client waits 70 s for a quit for that reason (#1343).
    QUITTING_WAIT = 70.0
    # One whose connection the reader refused gets SIGTERM at once, which starts the same clean quit, and the same time
    # for it before SIGKILL (#1350). Either way the stop takes at most 75 s.
    TERM_QUIT_WAIT = 70.0

    def __init__(self, agent_id: str, label: str, path: Path, *, downloads_dir: Path, headless: bool = False, engine=None):
        self.agent_id = agent_id
        self.label = label
        self.uploads = False
        self.disposable = False
        self.headless = headless
        self.engine = engine
        self.process = None
        self.port = None
        self.bidi = None
        self.local_file = None
        self.called_off = None
        self._engine_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._closed = False
        # The path as the grant names it (the registry's), which _sync_profiles compares; and the folder it leads to,
        # resolved once, strictly, which everything else goes by: the Vault beside it, the mount table, the state lock,
        # the engine's lock, the files written and the engine's --profile. A link to a protected profile is that
        # profile, never an unprotected one beside the link (#702). A folder that cannot be resolved is looked at again
        # when the target starts, and refused then if it still cannot be (`unresolved`), never here.
        self.granted = str(Path(path))
        self.unresolved: str | None = None
        self._resolve()
        self.downloads_dir = downloads_dir
        self.uploads_dir = None
        self.wrote_prefs = False  # this target put its lines in the profile: stop() takes them out of prefs.js too
        # The thread that holds this protected profile's state lock (_held), and the stops on other threads that run under
        # it: that thread lets the lock go only once they are over (#1333). Both under _holding.
        self._holder: int | None = None
        self._borrowers = 0
        self._holding = threading.Condition()
        self.vault_box = None  # check() found a Vault beside the profile: _before_launch() looks at its folder again
        self._stopping = threading.Lock()  # a failed start and the Bridge's shutdown can both try to stop this target

    def _resolve(self) -> None:
        """The granted path's folder resolved as `nulavio run`'s looks resolve it (storage.resolved_folder, strict), into
        `dir` and `profile_dir`. A link loop at it or above it (on every Python, #1109), a folder that is gone or one
        this user cannot reach leave the path as granted, and `unresolved` says which refusal a start gets."""
        from ..vault.storage import resolved_folder

        given = Path(self.granted)
        try:
            folder, self.unresolved = resolved_folder(given, strict=True), None
        except FileNotFoundError:
            folder, self.unresolved = given, "profile-missing"
        except (OSError, RuntimeError):  # a link loop is storage.UnresolvedFolder, a RuntimeError
            folder, self.unresolved = given, "profile-unchecked"
        self.dir = self.profile_dir = folder

    def _refuse_unresolved(self) -> None:
        """A folder that could not be resolved is looked at again (one made since the target was), and refused if it
        still cannot be. Once resolved, it stays as it was resolved for this target's life."""
        if self.unresolved is not None:
            self._resolve()
        if self.unresolved is not None:
            raise TargetError(self.unresolved, self.label)

    def _check_staging(self) -> None:
        """Refuse a profile with a staging entry beside its folder (#1471): either a protection is copying into a
        half-built volume now, or one was stopped mid-copy and has not been settled yet. Agents never settle or undo a
        protection; they refuse as `nulavio run` and the helper do (#1191). Read with lstat so a link (even dangling)
        is seen as an entry; any other OSError refuses as `profile-unchecked`."""
        staging = self.profile_dir.with_name(f"{self.profile_dir.name}.plaintext-migrating")
        try:
            os.lstat(staging)
        except FileNotFoundError:
            return
        except OSError:
            raise TargetError("profile-unchecked", self.label) from None
        raise TargetError("profile-migrating", self.label)

    def check(self) -> None:
        from ..profile import Profile
        from ..vault.storage import Container

        self._refuse_unresolved()
        self._check_staging()
        if not self.profile_dir.is_dir():
            raise TargetError("profile-missing", self.label)
        box = Container(self.profile_dir)
        self.vault_box = box if box.vault_path.exists() else None
        if self.vault_box is not None:
            self._check_volume(self.vault_box)
        if Profile(name=self.label, path=self.profile_dir).running_pid():
            raise TargetError("profile-in-use", self.label)

    def claim(self) -> None:
        """Nothing: the engine's own profile lock and check() keep a second engine out of one of the user's profiles,
        and no file of the Bridge's goes into it (#705)."""

    def _check_volume(self, box) -> None:
        """A protected profile is open only with its gocryptfs volume at its folder P, by the mount table's type field
        from one read of it, as `nulavio run` goes by it (#984, #1041): no volume there is a locked profile, and another
        file system there (SSHFS, say), alone or over or under the volume, is refused with its own code, never read as
        the open profile, and so is a lone gocryptfs volume there that is not served from the profile's own
        P.vault/cipher (another encrypted folder's, by the rule an unlock goes by: #801, #1438). The read is strict,
        as `nulavio run`'s: a mount table that cannot be read, or a P that cannot be resolved (a link loop is
        storage.UnresolvedFolder, a RuntimeError), is refused, never taken for an answer (#1050). Only that look is in
        the `try`: a TargetError is a RuntimeError too."""
        try:
            gocryptfs, other = box.mount_kinds(strict=True)
        except (OSError, RuntimeError):
            raise TargetError("profile-unchecked", self.label) from None
        if other:
            raise TargetError("profile-other-mount", self.label)
        if not gocryptfs:
            raise TargetError("profile-locked", self.label)

    def _before_launch(self) -> None:
        """check() looked at P before the temporary prefs were written, and the engine is handed P as a path: a
        protection started meanwhile (P.plaintext-migrating appeared, #1471), a file system mounted over the volume in
        between, the volume unmounted meanwhile (by hand, say: the watcher locks under the state lock this start holds)
        or a mount table that cannot be read now is refused as check() refuses it, as the last step before the engine
        starts (as #1013 for `nulavio run`). This narrows the gap to the engine's own start, it does not close it
        (vault-and-unlock.md)."""
        self._check_staging()
        if self.vault_box is not None:
            self._check_volume(self.vault_box)

    def marker(self) -> str:
        return f"{self.agent_id}:{os.getpid()}"  # counts only while this bridge process lives

    def _write_prefs(self) -> None:
        user_js = self.profile_dir / "user.js"
        self._remove_temporary()  # after check(): the profile is not open, so what a killed session left goes too
        try:
            existing = _read_user_js(user_js) or ""
        except (paths.UnsafePathError, PermissionError):
            # A link, a FIFO, a socket, a file that is not the user's, or one the user cannot read: left as it is, never
            # followed, waited on or replaced, and the start is refused; _remove_temporary has cleaned prefs.js all the
            # same (#848).
            raise TargetError("profile-unsafe-file", self.label) from None
        lines = [
            f'user_pref("remote.prefs.recommended", false); {TEMPORARY}',
            f'user_pref("nulavio.ai.workspace", "{self.marker()}"); {TEMPORARY}',
            # The window says that an agent uses *this* profile of the user's, not an AI Workspace.
            f'user_pref("nulavio.ai.target", "profile"); {TEMPORARY}',
            f"{prefs.format_pref('nulavio.ai.target.label', self.label)} {TEMPORARY}",
        ]
        if existing and not existing.endswith("\n"):
            existing += "\n"
        paths.write_private_file(user_js, existing + "\n".join(lines) + "\n")
        # Once they are in: a stop() on another thread while this start runs (Bridge.end, #864) either finds them and
        # takes them out, or finds none and the start, which then gives up, stops this target itself (start()).
        self.wrote_prefs = True

    def _remove_temporary(self) -> None:
        """The temporary lines out of user.js and the values the engine saved from them out of prefs.js.

        Only while no engine uses the profile: the engine writes prefs.js as it exits and would put them back. prefs.js
        is cleared even when user.js cannot be (review 2 of #826), and never raises OSError (_remove_saved). A user.js
        that is a link, a FIFO, a socket, a file that is not the user's or one the user cannot read is left as it is: it
        is read as prefs.js is, never followed or waited on, so the end of a session always reaches prefs.js and
        Bridge.close() its other engines (#848)."""
        try:
            (self.profile_dir / GUARD_READY).unlink(missing_ok=True)
            user_js = self.profile_dir / "user.js"
            try:
                existing = _read_user_js(user_js)
            except (paths.UnsafePathError, PermissionError):
                existing = None  # left as it is (#848)
            if existing is not None:
                kept = [line for line in existing.splitlines() if TEMPORARY not in line]
                if kept:
                    paths.write_private_file(user_js, "\n".join(kept) + "\n")
                else:
                    user_js.unlink()
        finally:
            self._remove_saved()

    # How long the clean-up waits for a `nulavio run` that is changing prefs.js (review 2 of #826).
    PREFS_WAIT = 10.0

    def _remove_saved(self) -> None:
        """The lines of prefs.js that set one of TEMPORARY_PREFS; every other line stays as the engine wrote it.

        Under prefs_js_lock, which `nulavio run` holds while it appends to prefs.js: what it wrote meanwhile stays.
        And under the engine's own lock on the profile from the look at its engine to the replace (profile.engine_lock,
        #842): an engine started meanwhile from outside the Bridge (the browser run directly, its profile menu) waits
        for it (the engine tries again for up to 5 s) and opens the profile once the replace is done, so it neither
        loads the old file nor saves over the new one; one that took it first is found, and the file is left to it. A
        prefs.js that cannot be read or replaced, or a lock still held after PREFS_WAIT, leaves the file as it is: the
        next agent session clears it (R36), and this one starts or ends all the same (review 2 of #826)."""
        prefs_js = self.profile_dir / "prefs.js"
        try:
            with profile.prefs_js_lock(self.profile_dir, wait=self.PREFS_WAIT):
                target = profile.Profile(name=self.label, path=self.profile_dir)
                if target.running_pid():
                    return  # opened again meanwhile: that engine owns prefs.js now, and the next agent session clears it
                with profile.engine_lock(self.profile_dir, self.label) as engine_locked:
                    try:
                        data = paths.read_private_file(prefs_js)
                    except paths.UnsafePathError:
                        return  # a link or a file not the user's: never followed or replaced (I9)
                    lines = data.splitlines(keepends=True)
                    kept = [line for line in lines if not _sets_temporary(line)]
                    if len(kept) == len(lines):
                        return
                    if not engine_locked and target.running_pid():
                        return  # no engine lock here (engine_lock): looked at again right before the replace
                    paths.write_private_file(prefs_js, b"".join(kept))
        except (OSError, profile.ProfileInUse):
            # None (FileNotFoundError); one that cannot even be opened (another user's) or replaced (an immutable
            # file); the lock held too long (profile.PrefsJsBusy); or an engine that took the profile's own lock
            # between the look and the lock (ProfileInUse, #842): that engine owns prefs.js now.
            return

    @contextlib.contextmanager
    def _migration_guard(self):
        """Hold the profile's migration lock (non-blocking) across check(), _write_prefs(), _before_launch() and any
        rollback stop() (#1471).

        While another process holds it (encrypt_existing() copying now, or recover_interrupted() settling), the start
        refuses at once with `profile-migrating` before writing anything into P. While this start holds it, no
        protection can rename P to P.plaintext-migrating after _write_prefs() and copy the Bridge's temporary user.js
        lines into the encrypted volume. The child takes its profile lock under this same open file description
        (#1037). Only the Bridge removes the lock file, after startup or rollback. Never waits for _held() here."""
        from ..vault import storage

        try:
            fd = storage._migration_lock(self.profile_dir, wait=False)
        except FileNotFoundError:
            raise TargetError("profile-missing", self.label) from None
        except OSError:
            raise TargetError("profile-unchecked", self.label) from None
        if fd is None:
            raise TargetError("profile-migrating", self.label)
        self._migration_fd = fd
        try:
            yield
        finally:
            self._migration_fd = None
            storage._release(self.profile_dir, fd)

    def start(self, timeout: float = 60.0) -> Bidi:
        if self.bidi is not None:
            return self.bidi
        self._refuse_unresolved()  # before a Vault or its lock is looked for beside a path not resolved
        self._check_staging()
        if not self.profile_dir.is_dir():
            raise TargetError("profile-missing", self.label)
        with self._migration_guard(), self._held():
            self.check()
            try:
                return super().start(timeout)
            except Exception as exc:
                # Clean up before letting the Vault watcher or migration lock go: the start stopped only the engine.
                if self.wrote_prefs:
                    self.stop()
                if isinstance(exc, (OSError, WebSocketError)):
                    raise WorkspaceError(f"could not start the engine for {self.label}: {exc}") from exc
                raise

    @contextlib.contextmanager
    def _held(self, *, stopping: bool = False):
        """A protected profile's state lock, from the check until its engine runs. The auto-lock watcher locks the
        profile under the same lock and looks for a running engine first (vault.profiles._unmount_unless_taken), so
        an engine started here is either seen there and followed, or starts after the profile was locked and is
        refused by check().

        `stopping`: stop() holds it from before the engine exits until the temporary prefs are out of the profile,
        so the watcher, which sees the engine exit, locks the volume only after that (review of #826). A lock that
        cannot be had does not keep the engine running there. Already held by this thread (a start that failed stops
        under it), it is not asked for again. Held by a start on another thread (the end of the session, Bridge.end,
        stops the target while a start that gives up still holds it), the stop runs under that start's hold without
        waiting for it, and the start lets the lock go only once that stop is over (#1333): the watcher never locks
        the volume while the lines are being removed, and neither thread waits for the other to let go. A start on
        another thread while a stop holds it waits for that stop, and gives up once the stop has closed the target."""
        from ..vault.storage import Container, StorageError

        box = Container(self.profile_dir)
        try:
            protected = box.vault_path.exists()
        except (OSError, ValueError):
            # Python 3.11 raises PermissionError for a folder that cannot be looked into, and a grant with no folder
            # name ("/") has no Vault path (ValueError).
            if not stopping:
                raise
            protected = False  # the engine is stopped all the same (reviews 2 and 3 of #826)
        if not protected:
            yield
            return
        me = threading.get_ident()
        with contextlib.ExitStack() as held:
            with self._holding:
                deadline = time.monotonic() + 10.0
                while not stopping and self._holder not in (None, me):
                    if self._gone():
                        raise Cancelled()  # the stop that holds it closed this target, or the session ended
                    if time.monotonic() >= deadline:
                        raise TargetError("profile-busy", self.label)
                    self._holding.wait(0.2)
                if self._holder == me:
                    mine = False  # held by this thread already: its own hold lets it go
                elif self._holder is not None:
                    mine = None  # a stop under another thread's hold
                    self._borrowers += 1
                else:
                    mine = False  # True once this hold has the lock
                    try:
                        held.enter_context(box._state_lock(wait=10.0))
                    except StorageError:
                        if not stopping:
                            raise TargetError("profile-busy", self.label) from None
                    else:
                        self._holder, mine = me, True
            try:
                yield
            finally:
                with self._holding:  # before the lock goes (ExitStack): the stops under this hold are over first
                    if mine is None:
                        self._borrowers -= 1
                    elif mine:
                        while self._borrowers:
                            self._holding.wait()
                        self._holder = None
                    self._holding.notify_all()

    def stop(self) -> None:
        with self._stopping, self._held(stopping=True):
            super().stop()  # the engine has exited (or was never started): prefs.js is as it left it
            if not self.wrote_prefs:
                return  # this target has no lines to clear, or already cleared them
            self.wrote_prefs = False
            try:
                if profile.Profile(name=self.label, path=self.profile_dir).running_pid(strict=True):
                    return  # another engine took over before the Bridge noticed this one had ended
                self._remove_temporary()
            except (OSError, ValueError, paths.UnsafePathError):
                # A user.js that cannot be cleaned (one saved in another encoding: UnicodeDecodeError) is left; the
                # next agent session in this profile clears it (R36); the Bridge still closes its other engines.
                pass


def _read_user_js(user_js: Path) -> str | None:
    """A profile's user.js as text, None when there is none. Read as prefs.js is (paths.read_private_file: the last
    component never followed, a FIFO never waited on, a regular file of the user's only, else UnsafePathError); a
    socket, which that open refuses with ENXIO, is a special file too (UnsafePathError); one the user cannot read
    raises PermissionError, and one that is not UTF-8 UnicodeDecodeError, as Path.read_text did (#848)."""
    try:
        return paths.read_private_file(user_js).decode("utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise paths.UnsafePathError(f"not a regular file: {user_js}") from None
        raise


# One user_pref() of one literal value, as the engine writes prefs.js, and nothing else on the line: a line that also
# sets another pref stays whole (review 2 of #826). The same test as `nulavio run`'s clean-up (#827).
_sets_temporary = profile.sets_ai_temporary
