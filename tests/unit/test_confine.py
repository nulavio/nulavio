"""Optional outer confinement with bubblewrap (launcher/nulavio_launcher/confine.py, docs/security/phase5-spikes.md)."""

from __future__ import annotations

import ctypes
import errno
import os
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))

from nulavio_launcher import confine  # noqa: E402
from nulavio_launcher.vault import storage  # noqa: E402


def listen(path: Path) -> socket.socket:
    """A listening Unix socket at `path`, closed when the test ends."""
    path.parent.mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Bound through a descriptor of its folder: a resolved $TMPDIR can make the whole path longer than AF_UNIX takes,
    # and binding from the folder as the working directory would depend on the one the suite runs in (#961).
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        server.bind(f"/proc/self/fd/{folder}/{path.name}")
    except BaseException:
        server.close()
        raise
    finally:
        os.close(folder)
    server.listen(4)
    return server


def bwrap_runs() -> bool:
    """bubblewrap is installed and can run a program here (the probe's answer is not asked)."""
    binary = confine.bwrap()
    if not binary:
        return False
    return subprocess.run([binary, "--ro-bind", "/", "/", "--dev", "/dev", "--", "/bin/true"],
                          capture_output=True, timeout=20, check=False).returncode == 0  # fmt: skip


class WrapTest(unittest.TestCase):
    def setUp(self):
        # Resolved: a $TMPDIR through a link would add a hidden link of its own to every walk (#961 round 1).
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-confine-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.profile = self.home / ".local/share/nulavio/data/profiles/p"
        self.engine = self.tmp / "engine"
        for folder in (self.profile, self.engine, self.home / ".config/fontconfig"):
            folder.mkdir(parents=True)
        self.runtime = self.tmp / "run"
        self.runtime.mkdir(mode=0o700)
        # The host's session must not decide what these tests see.
        env = {"XDG_RUNTIME_DIR": str(self.runtime), "NULAVIO_HOME": str(self.tmp / "nulavio-home"), "DISPLAY": ""}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for variable in ("WAYLAND_DISPLAY", "DISPLAY"):
            os.environ.pop(variable, None)
        self.addCleanup(lambda: [s.close() for s in self.sockets])
        self.sockets: list[socket.socket] = []

    def socket(self, path: Path) -> Path:
        self.sockets.append(listen(path))
        return path

    def wrap(self, **kwargs):
        return confine.wrap(["/engine/nulavio", "--profile", str(self.profile)], profile_dir=self.profile,
                            engine_dir=self.engine, home=self.home, binary="/usr/bin/bwrap", **kwargs)  # fmt: skip

    def pairs(self, args: list[str], option: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args[: args.index("--")]) if a == option]

    def test_a_socket_fixture_deeper_than_af_unix_allows_is_still_made(self):
        # #961 round 2: the resolved temporary root can be long; the fixture's sockets must not depend on it.
        deep = self.runtime / ("d" * 120)
        self.socket(deep / "wayland-7")
        self.assertGreater(len(str(deep / "wayland-7")), 108)
        self.assertTrue(stat.S_ISSOCK((deep / "wayland-7").stat().st_mode))

    def test_a_socket_fixture_does_not_depend_on_the_working_directory(self):
        # #961 round 3: the suite may run from a folder that is gone by then; the fixture's path is absolute.
        here = os.open(".", os.O_RDONLY | os.O_DIRECTORY)  # not getcwd(): the folder may already be gone
        self.addCleanup(os.close, here)
        self.addCleanup(os.fchdir, here)
        gone = self.tmp / "gone"
        gone.mkdir()
        os.chdir(gone)
        gone.rmdir()
        self.socket(self.runtime / "wayland-8")
        self.assertTrue(stat.S_ISSOCK((self.runtime / "wayland-8").stat().st_mode))

    def test_the_command_has_no_copy_of_a_lock(self):
        # #1561: only confine.start() adds `--sync-fd`, for a real start; a printed command (--dry-run) has none.
        for supervised in (False, True):
            with self.subTest(supervised=supervised):
                self.assertNotIn("--sync-fd", self.wrap(supervised=supervised))

    def test_home_is_hidden_and_only_profile_and_downloads_are_writable(self):
        args = self.wrap()
        self.assertEqual(args[:4], ["/usr/bin/bwrap", "--ro-bind", "/", "/"])
        self.assertIn(str(self.home.resolve()), self.pairs(args, "--tmpfs"))
        self.assertEqual(self.pairs(args, "--bind")[0], "/proc")
        writable = [p for p in self.pairs(args, "--bind") if p != "/proc"]
        self.assertEqual(writable, [str(self.profile.resolve()), str((self.home / "Downloads").resolve())])
        self.assertTrue((self.home / "Downloads").is_dir())
        self.assertEqual(args[args.index("--") + 1 :], ["/engine/nulavio", "--profile", str(self.profile)])

    def test_read_only_settings_only_when_present(self):
        read_only = self.pairs(self.wrap(), "--ro-bind")
        self.assertIn(str(self.home.resolve() / ".config/fontconfig"), read_only)
        self.assertNotIn(str(self.home.resolve() / ".mozilla/native-messaging-hosts"), read_only)
        self.assertIn(str(self.engine.resolve()), read_only)
        for path in read_only:
            self.assertFalse(path.endswith((".ssh", ".gnupg", ".aws")), path)

    def test_runtime_folder_is_hidden_and_only_display_and_sound_come_back(self):
        wayland = self.socket(self.runtime / "wayland-7")
        kept = [wayland, self.socket(self.runtime / "pipewire-0"), self.socket(self.runtime / "pulse/native")]
        for name in ("bus", "systemd/private", "pipewire-0-manager", "ssh-agent.socket", "gnupg/S.gpg-agent"):
            self.socket(self.runtime / name)
        (self.runtime / "nulavio/temporary/tmp-0123456789ab").mkdir(parents=True)
        os.environ["WAYLAND_DISPLAY"] = "wayland-7"
        args = self.wrap()
        self.assertIn(str(self.runtime.resolve()), self.pairs(args, "--tmpfs"))
        at = args.index(str(self.runtime.resolve()))
        self.assertEqual(args[at - 3 : at], ["--perms", "0700", "--tmpfs"], "still private inside")
        from_run = [p for o in ("--bind", "--ro-bind") for p in self.pairs(args, o) if p.startswith(str(self.runtime))]
        self.assertEqual(sorted(from_run), sorted(str(p) for p in kept), "only the display and sound sockets")
        self.assertNotIn(str(self.runtime / "pulse/native"), self.pairs(args, "--bind"), "put back read-only")
        for variable in ("DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "XAUTHORITY"):
            self.assertIn(variable, self.pairs(args, "--unsetenv"))

    def test_everything_is_hidden_before_anything_is_put_back(self):
        # A temporary profile lives in the runtime folder: an empty folder mounted after it would hide it.
        profile = self.runtime / "nulavio/temporary/tmp-0123456789ab"
        profile.mkdir(parents=True)
        args = confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=self.engine, home=self.home,
                            binary="/usr/bin/bwrap")  # fmt: skip
        options = args[: args.index("--")]
        hides = [i for i, a in enumerate(options) if a == "--tmpfs"]
        put_back = [i for i, a in enumerate(options) if a in ("--bind", "--ro-bind") and options[i + 1] not in ("/", "/proc")]
        self.assertTrue(hides and put_back)
        self.assertLess(max(hides), min(put_back))
        self.assertIn(str(profile.resolve()), self.pairs(args, "--bind"))

    def test_no_x_server_and_an_x11_only_session_is_refused(self):
        (self.home / ".Xauthority").write_text("artificial\n")
        os.environ["DISPLAY"] = ":0"
        with self.assertRaises(confine.ConfineError) as refused:
            self.wrap()
        self.assertIn("X11", str(refused.exception))
        self.assertIn("without --confined", str(refused.exception))
        self.socket(self.runtime / "wayland-0")
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        args = self.wrap()  # a Wayland session: started, with no X server inside
        bound = [p for o in ("--bind", "--ro-bind") for p in self.pairs(args, o)]
        self.assertFalse([p for p in bound if p.endswith((".Xauthority", ".X11-unix"))], bound)
        self.assertIn("DISPLAY", self.pairs(args, "--unsetenv"))

    def test_nulavio_folders_are_hidden_wherever_they_are(self):
        # A data folder outside the home folder holds the other profiles too: only this one comes back.
        elsewhere = self.tmp / "srv/nulavio"
        profile = elsewhere / "data/profiles/p"
        (elsewhere / "data/profiles/other").mkdir(parents=True)
        profile.mkdir(parents=True)
        (elsewhere / "state").mkdir()
        os.environ["NULAVIO_HOME"] = str(elsewhere)
        args = confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=self.engine, home=self.home,
                            binary="/usr/bin/bwrap")  # fmt: skip
        hidden = self.pairs(args, "--tmpfs")
        self.assertIn(str((elsewhere / "data").resolve()), hidden)
        self.assertIn(str((elsewhere / "state").resolve()), hidden)
        self.assertIn(str(profile.resolve()), self.pairs(args, "--bind"))
        self.assertFalse([p for p in self.pairs(args, "--ro-bind") if "other" in p])
        if Path("/dev/shm").is_dir():
            self.assertIn("/dev/shm", hidden)  # its own, not the host's

    def test_dev_is_bubblewraps_own_with_only_the_gpu_and_cameras_put_back(self):
        args = self.wrap()
        self.assertEqual(self.pairs(args, "--dev"), ["/dev"])
        self.assertNotIn("/dev", self.pairs(args, "--dev-bind"), "never the host's whole /dev")
        self.assertEqual(self.pairs(args, "--dev-bind"), [str(p) for p in confine.device_nodes()])
        self.assertIn("--unshare-ipc", args)  # System V IPC is its own

    def test_device_nodes_are_the_gpu_and_cameras_only_and_never_a_link(self):
        dev = self.tmp / "dev"
        for name in ("dri", "input", "pts", "bus/usb"):
            (dev / name).mkdir(parents=True)
        for name in ("video0", "uinput", "hidraw0", "nvidiactl"):
            (dev / name).write_text("")  # regular files: not device nodes
        (dev / "nvidia-caps").symlink_to(dev / "input")
        (dev / "video9").symlink_to("/dev/null")
        self.assertEqual(confine.device_nodes(dev), [dev / "dri"])
        found = confine.device_nodes()
        for node in found:
            self.assertRegex(node.name, r"^(dri|nvidia.*|video[0-9]+)$")
            self.assertFalse(node.is_symlink())

    def test_engine_sandboxes_are_left_alone(self):
        args = self.wrap(supervised=True)
        for option in ("--unshare-pid", "--unshare-user", "--disable-userns", "--unshare-all", "--cap-add"):
            self.assertNotIn(option, args)  # PIDs stay real (profile lock); user namespaces stay available
        self.assertIn("--new-session", args)
        self.assertIn("--die-with-parent", args)
        self.assertNotIn("--die-with-parent", self.wrap())

    def test_downloads_folder_from_the_desktop_never_the_home_folder(self):
        config = self.home / ".config"
        (config / "user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Transferências"\n')
        self.assertEqual(confine.download_dir(self.home), self.home / "Transferências")
        (config / "user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/"\n')
        self.assertEqual(confine.download_dir(self.home), self.home / "Downloads")
        (config / "user-dirs.dirs").write_text("# nothing\n")
        self.assertEqual(confine.download_dir(self.home), self.home / "Downloads")

    def test_missing_bubblewrap_is_an_error_never_an_unconfined_start(self):
        with mock.patch.object(confine, "bwrap", return_value=None), self.assertRaises(confine.ConfineError):
            confine.check()

    def destinations(self, args: list[str]) -> list[str]:
        options = args[: args.index("--")]
        return [options[i + 2] for i, a in enumerate(options) if a in ("--bind", "--ro-bind", "--dev-bind")]

    def triples(self, args: list[str]) -> list[tuple[str, str, str]]:
        options = args[: args.index("--")]
        return [(a, options[i + 1], options[i + 2]) for i, a in enumerate(options) if a.endswith("bind")]

    def absolute_setting_root(self) -> Path:
        # Some layouts need an absolute XDG setting. Give those a plain prefix so these tests exercise the mount
        # layout even when the resolved TMPDIR cannot round-trip through user-dirs.dirs.
        folder = Path(tempfile.mkdtemp(prefix="nv-confine-xdg-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def visible_folder(self, *, absolute_setting: bool = False) -> tuple[Path, tuple[str, ...]]:
        # A folder that stays visible inside, and EMPTY_DIRS without the one holding it. Never in /home, which confined
        # mode always hides, wherever $TMPDIR is (no skip, I12).
        parent = Path("/tmp") if absolute_setting or self.tmp.is_relative_to("/home") else self.tmp
        folder = Path(tempfile.mkdtemp(prefix="nv-confine-srv-", dir=parent))
        self.addCleanup(shutil.rmtree, folder, True)
        shown = tuple(f for f in confine.EMPTY_DIRS if not folder.resolve().is_relative_to(Path(f).resolve()))
        return folder, shown

    def binds(self, args: list[str]) -> list[tuple[str, str]]:
        options = args[: args.index("--")]
        return [(options[i + 1], options[i + 2]) for i, a in enumerate(options) if a == "--bind"]

    def test_a_downloads_folder_through_a_link_is_put_back_where_the_browser_looks(self):
        # ~/Downloads as a link to another disk (#711): the link is in the hidden home folder, so the folder is bound
        # at ~/Downloads too, or the engine would make an empty one there, in memory.
        real = self.tmp / "disk/Downloads"
        real.mkdir(parents=True)
        (self.home / "Downloads").symlink_to(real)
        binds = self.binds(self.wrap())
        self.assertIn((str(real.resolve()), str(real.resolve())), binds)
        self.assertIn((str(real.resolve()), str(self.home.resolve() / "Downloads")), binds)
        self.assertEqual(len(binds), 4, binds)  # /proc, the profile, Downloads twice: nothing else writable

    def test_a_home_folder_that_is_a_hidden_link_gets_downloads_and_settings_where_the_browser_looks(self):
        # #722: $HOME a link in a folder hidden inside (/home/u -> /data/u; `users` stands in for /home). The engine
        # uses $HOME as given, so Downloads (from the desktop's setting, with $HOME as given) and the read-only
        # settings are put back there too, or it would find an empty in-memory folder.
        users = self.tmp / "users"
        users.mkdir()
        linked = users / "u"
        linked.symlink_to(self.home)
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Transfers"\n')
        profile = linked / ".local/share/nulavio/data/profiles/p"  # as the launcher finds it from $HOME
        with mock.patch.object(confine, "EMPTY_DIRS", (*confine.EMPTY_DIRS, str(users))):
            args = confine.wrap(["/engine/nulavio", "--profile", str(profile)], profile_dir=profile,
                                engine_dir=self.engine, home=linked, binary="/usr/bin/bwrap")  # fmt: skip
        home = self.home.resolve()
        self.assertIn(str(users), self.pairs(args, "--tmpfs"))
        self.assertTrue((home / "Transfers").is_dir())
        real_profile, real_downloads = str(self.profile.resolve()), str(home / "Transfers")
        self.assertEqual(
            sorted(self.binds(args)),
            sorted([("/proc", "/proc"), (real_profile, real_profile), (real_profile, str(profile)),
                    (real_downloads, real_downloads), (real_downloads, str(linked / "Transfers"))]),
        )  # fmt: skip
        triples = self.triples(args)
        for relative in (".config/fontconfig", ".config/user-dirs.dirs"):
            self.assertIn(("--ro-bind", str(home / relative), str(home / relative)), triples)
            self.assertIn(("--ro-bind", str(home / relative), str(linked / relative)), triples)
        self.assertNotIn(str(linked / ".mozilla/native-messaging-hosts"), self.destinations(args))
        self.assertEqual(args[args.index("--chdir") + 1], str(home))

    def test_a_home_folder_that_is_a_visible_link_keeps_downloads_in_a_read_only_put_back_as_before(self):
        # OpenCodeReview on #950: $HOME a link outside the hidden folders (/srv/u -> /data/u) is still there inside,
        # so the resolved path is enough, as before #722. A plain ~/.fonts/Downloads is bound writable at itself over
        # the read-only ~/.fonts, and not refused as a path through a link into it.
        srv, shown = self.visible_folder()
        linked = srv / "u"
        linked.symlink_to(self.home)
        (self.home / ".fonts/Downloads").mkdir(parents=True)
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        with mock.patch.object(confine, "EMPTY_DIRS", shown):  # the folder holding `srv` stays visible inside
            args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                                binary="/usr/bin/bwrap")  # fmt: skip
        home = self.home.resolve()
        real, profile = str(home / ".fonts/Downloads"), str(self.profile.resolve())
        self.assertIn(("--ro-bind", str(home / ".fonts"), str(home / ".fonts")), self.triples(args))
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (real, real)])
        self.assertFalse([d for d in self.destinations(args) if d.startswith(str(srv))], "the link is there inside")

    def test_a_home_link_inside_the_resolved_home_gets_downloads_and_settings_where_the_browser_looks(self):
        # OpenCodeReview round 2 on #950: HOME=/data/u/alias with alias -> /data/u. The resolved home is hidden, so
        # that link is not there inside either: Downloads and the settings are put back at $HOME too.
        linked = self.home / "alias"
        linked.symlink_to(self.home)
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Transfers"\n')
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                            binary="/usr/bin/bwrap")  # fmt: skip
        home = self.home.resolve()
        real = str(home / "Transfers")
        self.assertIn((real, str(linked / "Transfers")), self.binds(args))
        self.assertIn(("--ro-bind", str(home / ".config/user-dirs.dirs"), str(linked / ".config/user-dirs.dirs")),
                      self.triples(args))  # fmt: skip

    def test_a_home_link_in_a_runtime_folder_put_back_whole_starts_as_before(self):
        # OpenCodeReview round 2 on #950: a link in KeePassXC's runtime folder, which is put back read-only whole, is
        # there inside, so the resolved home is enough (as on main), and Downloads is not refused as a path into it.
        keepassxc = self.runtime / "app/org.keepassxc.KeePassXC"
        keepassxc.mkdir(parents=True)
        linked = keepassxc / "home"
        linked.symlink_to(self.home)
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                            binary="/usr/bin/bwrap")  # fmt: skip
        downloads, profile = str(self.home.resolve() / "Downloads"), str(self.profile.resolve())
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (downloads, downloads)])
        self.assertFalse([d for d in self.destinations(args) if d.startswith(str(linked) + "/")])

    def test_a_home_link_in_the_read_only_settings_starts_as_before(self):
        # Independent check of round 2 on #950: ~/.fonts is put back from the host, so a link in it is there inside and
        # the resolved home is enough, as on main (HOME=/data/u/.fonts/alias, alias -> /data/u).
        (self.home / ".fonts").mkdir()
        linked = self.home / ".fonts/alias"
        linked.symlink_to(self.home)
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                            binary="/usr/bin/bwrap")  # fmt: skip
        downloads, profile = str(self.home.resolve() / "Downloads"), str(self.profile.resolve())
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (downloads, downloads)])
        self.assertFalse([d for d in self.destinations(args) if d.startswith(str(linked) + "/")])

    def test_a_home_walk_that_ends_under_the_resolved_home_is_refused_naming_the_path(self):
        # #960 (OpenCodeReview round 3 on #950): ~/.fonts -> /data/fonts, /data/fonts/alias -> ../u and
        # HOME=/data/u/.fonts/alias. The host resolves $HOME to /data/u; inside, ~/.fonts is put back at /data/u/.fonts,
        # so ../u leads to /data/u/u, which the hidden home does not have: no settings and no Downloads there.
        fonts = self.tmp / "fonts"
        fonts.mkdir()
        (self.home / ".fonts").symlink_to(fonts)
        (fonts / "alias").symlink_to(Path("..") / self.home.name)
        linked = self.home / ".fonts/alias"
        home = self.home.resolve()
        self.assertEqual(linked.resolve(), home)
        with self.assertRaises(confine.ConfineError) as refused:
            confine.wrap(["/engine/nulavio"], profile_dir=self.profile.resolve(), engine_dir=self.engine, home=linked,
                         binary="/usr/bin/bwrap")  # fmt: skip
        message = str(refused.exception)
        self.assertIn(f"the home folder {linked} would lead to {home / home.name}, not to {home},", message)
        self.assertIn("or run without --confined", message)

    def test_a_home_link_in_the_profile_starts_as_before(self):
        # Independent check of round 2 on #950: the profile is put back writable, so a link in it is there inside and
        # the resolved home is enough, as on main (HOME=<profile>/h, h -> /data/u).
        linked = self.profile / "h"
        linked.symlink_to(self.home)
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                            binary="/usr/bin/bwrap")  # fmt: skip
        downloads, profile = str(self.home.resolve() / "Downloads"), str(self.profile.resolve())
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (downloads, downloads)])
        self.assertFalse([d for d in self.destinations(args) if d.startswith(str(linked) + "/")])

    def test_a_visible_home_link_keeps_a_downloads_folder_outside_the_home_at_itself(self):
        # Independent check of round 2 on #950: XDG_DOWNLOAD_DIR may be an absolute path outside $HOME. With a home
        # link that is there inside, that folder is bound at itself, not rewritten from the resolved home.
        srv, shown = self.visible_folder(absolute_setting=True)
        linked = srv / "u"
        linked.symlink_to(self.home)
        elsewhere = srv / "elsewhere-dl"
        (self.home / ".config/user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="{elsewhere}"\n')
        self.assertEqual(confine.download_dir(linked), elsewhere)
        with mock.patch.object(confine, "EMPTY_DIRS", shown):
            args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                                binary="/usr/bin/bwrap")  # fmt: skip
        real = str(elsewhere.resolve())
        self.assertEqual(self.binds(args)[-1], (real, real))

    def hidden_home_link(self, parent: Path | None = None) -> tuple[Path, Path]:
        # $HOME a link in a folder hidden inside (`users` stands in for /home), as in #722.
        users = (parent or self.tmp) / "users"
        users.mkdir()
        linked = users / "u"
        linked.symlink_to(self.home)
        patcher = mock.patch.object(confine, "EMPTY_DIRS", (*confine.EMPTY_DIRS, str(users)))
        patcher.start()
        self.addCleanup(patcher.stop)
        return users, linked

    def test_a_downloads_link_under_a_hidden_home_link_keeps_its_resolved_home_path_too(self):
        # OpenCodeReview round 3 on #950: HOME=/home/u -> /data/u and /data/u/Downloads -> /storage/dl. main binds the
        # folder at /data/u/Downloads (a saved download folder may name it); that bind stays, next to $HOME/Downloads.
        _, linked = self.hidden_home_link()
        real = self.tmp / "disk/dl"
        real.mkdir(parents=True)
        (self.home / "Downloads").symlink_to(real)
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                            binary="/usr/bin/bwrap")  # fmt: skip
        binds = self.binds(args)
        for at in (real.resolve(), self.home.resolve() / "Downloads", linked / "Downloads"):
            self.assertIn((str(real.resolve()), str(at)), binds)

    def test_a_home_link_in_a_folder_bound_later_starts_as_before(self):
        # OpenCodeReview round 3 on #950: the engine's folder, the real Downloads folder and the profile at the path
        # the browser is given are put back from the host, so a home link in them is there inside, as on main.
        (self.home / ".config/fontconfig").mkdir(parents=True, exist_ok=True)  # a setting that would get a copy
        engine = self.home / "eng"
        engine.mkdir()
        downloads = self.absolute_setting_root() / "dl"
        downloads.mkdir()
        (self.tmp / "profiles-disk/p").mkdir(parents=True)
        (self.tmp / "plink").symlink_to(self.tmp / "profiles-disk")
        profile = self.tmp / "plink/p"
        for case, linked, setting in (
            ("engine", engine / "h", ""),
            ("Downloads", downloads / "h", f'XDG_DOWNLOAD_DIR="{downloads}"\n'),
            ("profile seen", profile / "h", ""),
        ):
            with self.subTest(case):
                linked.symlink_to(self.home)
                (self.home / ".config/user-dirs.dirs").write_text(setting)
                try:
                    self.assertEqual(confine.download_dir(linked), downloads if setting else linked / "Downloads")
                    args = confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=engine, home=linked,
                                        binary="/usr/bin/bwrap")  # fmt: skip
                finally:
                    linked.unlink()  # one home link at a time
                self.assertFalse([d for d in self.destinations(args) if d.startswith(str(linked) + "/")])

    def test_a_plain_downloads_in_a_read_only_setting_under_a_hidden_home_link_is_bound_at_both_paths(self):
        # OpenCodeReview round 3 on #950: XDG_DOWNLOAD_DIR="/home/u/.fonts/Downloads" (as given) started on main, with
        # binds at both paths. It is bound writable over the read-only copy of ~/.fonts at $HOME too, as at the
        # resolved home, and not refused as a path through a link into it. So is "$HOME/.fonts/Downloads".
        (self.home / ".fonts/Downloads").mkdir(parents=True)
        home = self.home.resolve()
        real = str(home / ".fonts/Downloads")
        _, linked = self.hidden_home_link(self.absolute_setting_root())
        downloads = linked / ".fonts/Downloads"
        for setting in (str(downloads), "$HOME/.fonts/Downloads"):
            with self.subTest(setting):
                (self.home / ".config/user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="{setting}"\n')
                self.assertEqual(confine.download_dir(linked), downloads)
                args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine,
                                    home=linked, binary="/usr/bin/bwrap")  # fmt: skip
                triples = self.triples(args)
                self.assertIn(("--ro-bind", str(home / ".fonts"), str(linked / ".fonts")), triples)
                self.assertIn((real, real), self.binds(args))
                self.assertIn((real, str(linked / ".fonts/Downloads")), self.binds(args))
                self.assertGreater(triples.index(("--bind", real, str(linked / ".fonts/Downloads"))),
                                   triples.index(("--ro-bind", str(home / ".fonts"), str(linked / ".fonts"))))  # fmt: skip

    def test_the_desktops_downloads_setting_is_read_once(self):
        # OpenCodeReview round 2 on #950: with a visible home link, a second read of user-dirs.dirs could pick a
        # folder changed in between, never made, and bubblewrap would refuse its bind. One read for both.
        srv, shown = self.visible_folder()
        linked = srv / "u"
        linked.symlink_to(self.home)
        settings = self.home / ".config/user-dirs.dirs"
        settings.write_text('XDG_DOWNLOAD_DIR="$HOME/Transfers"\n')
        read = confine.download_dir

        def changed_after_reading(home):
            folder = read(home)
            settings.write_text('XDG_DOWNLOAD_DIR="$HOME/Later"\n')  # the desktop changes it meanwhile
            return folder

        with (
            mock.patch.object(confine, "EMPTY_DIRS", shown),
            mock.patch.object(confine, "download_dir", side_effect=changed_after_reading),
        ):
            args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=self.engine, home=linked,
                                binary="/usr/bin/bwrap")  # fmt: skip
        real = str(self.home.resolve() / "Transfers")
        self.assertEqual(self.binds(args)[-1], (real, real))
        self.assertTrue(all(Path(source).exists() for source, _ in self.binds(args)))

    def test_a_data_folder_through_a_link_is_put_back_at_the_profile_path_the_engine_is_given(self):
        disk = self.tmp / "disk/nulavio"
        (disk / "data/profiles/p").mkdir(parents=True)
        (disk / "data/profiles/other").mkdir()
        link = self.home / ".local/share/nulavio-linked"
        link.symlink_to(disk)
        os.environ["NULAVIO_HOME"] = str(link)  # the data folder is reached through the link, as ~/.local/share may be
        profile = link / "data/profiles/p"
        args = confine.wrap(["/engine/nulavio", "--profile", str(profile)], profile_dir=profile,
                            engine_dir=self.engine, home=self.home, binary="/usr/bin/bwrap")  # fmt: skip
        real = str((disk / "data/profiles/p").resolve())
        self.assertIn((real, real), self.binds(args))
        self.assertIn((real, str(profile)), self.binds(args))
        self.assertIn(str((disk / "data").resolve()), self.pairs(args, "--tmpfs"), "the other profiles stay hidden")
        self.assertFalse([b for b in self.binds(args) if "other" in b[0] or "other" in b[1]])
        self.assertEqual(args[args.index("--") + 1 :], ["/engine/nulavio", "--profile", str(profile)])

    def test_a_downloads_link_inside_the_profile_is_put_back_by_the_profile_bind_and_never_mounted_on(self):
        # The profile bind already puts the link back inside; bubblewrap refuses to mount on a link ("Can't mount on
        # symlink destination"), so a second bind there would stop the confined start.
        real = self.tmp / "disk/Downloads"
        real.mkdir(parents=True)
        (self.profile / "Downloads").symlink_to(real)
        dirs = self.home / ".config/user-dirs.dirs"
        dirs.write_text('XDG_DOWNLOAD_DIR="$HOME/.local/share/nulavio/data/profiles/p/Downloads"\n')
        args = self.wrap()
        self.assertFalse([d for d in self.destinations(args) if Path(d).is_symlink()], self.destinations(args))
        self.assertEqual(self.binds(args)[1:], [(str(self.profile.resolve()),) * 2, (str(real.resolve()),) * 2])
        # Seen from the walk: a link under a folder bound writable is followed; one in a folder still hidden is not.
        writable = [self.profile.resolve(), real.resolve()]
        self.assertIsNone(confine.seen_inside(self.profile / "Downloads", [self.home.resolve()], [], writable))
        (self.home / "Downloads").symlink_to(real)
        found = confine.seen_inside(self.home / "Downloads", [self.home.resolve()], [], writable)
        self.assertEqual(found, self.home.resolve() / "Downloads")

    def test_a_downloads_link_inside_a_profile_reached_through_a_hidden_link_is_never_mounted_on(self):
        # The profile is at ~/link/p with ~/link a link: it is bound at ~/link/p too, and that bind puts back the
        # Downloads link inside it. ~/link is then a plain folder inside, holding only p.
        disk = self.tmp / "disk"
        for folder in (disk / "x/p", disk / "x/dl", disk / "Downloads"):
            folder.mkdir(parents=True)
        (self.home / "link").symlink_to(disk / "x")
        (disk / "x/p/Downloads").symlink_to(disk / "Downloads")
        profile, home, dirs = self.home / "link/p", self.home.resolve(), self.home / ".config/user-dirs.dirs"
        for downloads, expected in (("p/Downloads", None), ("dl", home / "link/dl")):
            with self.subTest(downloads=downloads):
                dirs.write_text(f'XDG_DOWNLOAD_DIR="$HOME/link/{downloads}"\n')
                args = confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=self.engine, home=self.home,
                                    binary="/usr/bin/bwrap")  # fmt: skip
                self.assertFalse([d for d in self.destinations(args) if Path(d).is_symlink()])
                real = (self.home / "link" / downloads).resolve()
                extra = [(str(real), str(expected))] if expected else []
                self.assertEqual(self.binds(args)[1:], [(str((disk / "x/p").resolve()),) * 2,
                                                        (str((disk / "x/p").resolve()), str(home / "link/p")),
                                                        (str(real),) * 2, *extra])  # fmt: skip

    def test_a_plain_downloads_in_a_profile_bound_at_a_hidden_links_path_is_reached_inside_that_bind(self):
        # #960: unlike $HOME, the walk for Downloads may end anywhere under a folder bound writable. With ~/link ->
        # disk/x, the profile at ~/link/p is bound at ~/link/p too, so a plain $HOME/link/p/dl is the real disk/x/p/dl
        # inside that bind: no bind of its own there, and not refused.
        disk = self.tmp / "disk"
        (disk / "x/p/dl").mkdir(parents=True)
        (self.home / "link").symlink_to(disk / "x")
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/link/p/dl"\n')
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.home / "link/p", engine_dir=self.engine,
                            home=self.home, binary="/usr/bin/bwrap")  # fmt: skip
        profile, real = str((disk / "x/p").resolve()), str((disk / "x/p/dl").resolve())
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (profile, str(self.home.resolve() / "link/p")),
                                                (real, real)])  # fmt: skip

    def test_a_downloads_folder_through_a_read_only_put_back_is_refused_with_what_to_do(self):
        # ~/.fonts is a link and is put back read-only, so ~/.fonts/Downloads is there inside but not writable. Binding
        # it there would mean emulating the read-only put-back (where a relative link with '..' leaves it differently
        # inside and outside): refused instead, with the path, the reason and what to do.
        fonts = self.home / "dotfiles/gui/fonts"  # '../../../data/dl' from there is ~/data/dl
        fonts.mkdir(parents=True)
        (self.home / ".fonts").symlink_to("dotfiles/gui/fonts")
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        layouts = {"a plain folder": None, "an absolute link": fonts.parent / "dl2", "a relative link": "dl2",
                   "a relative link with '..'": "../../../data/dl"}  # fmt: skip
        for layout, target in layouts.items():
            with self.subTest(layout):
                downloads = fonts / "Downloads"
                if downloads.is_symlink():
                    downloads.unlink()
                elif downloads.is_dir():
                    downloads.rmdir()
                if target is None:
                    downloads.mkdir()
                else:
                    (fonts / target if isinstance(target, str) else target).mkdir(parents=True, exist_ok=True)
                    downloads.symlink_to(target)
                with self.assertRaises(confine.ConfineError) as refused:
                    self.wrap()
                message = str(refused.exception)
                home = self.home.resolve()
                self.assertIn(f"the Downloads folder {home}/.fonts/Downloads goes through a link into {home}/.fonts", message)
                self.assertIn("puts back read-only", message)
                self.assertIn(
                    f"Give the folder's own path (no link), or one outside {home}/.fonts, or run without --confined", message
                )

    def test_a_writable_bind_over_a_hidden_or_put_back_folder_or_over_root_is_refused(self):
        # A writable bind over a folder hidden or put back before would undo it (the whole home folder writable, the
        # other profiles back): refused, never started.
        cases = {
            "the profile is the home folder": (self.home, None, f"put back writable at {self.home.resolve()}"),
            "Downloads holds the profile": (self.profile, "$HOME/.local/share", f"over {self.profile.resolve()}"),
            "Downloads is /": (self.profile, "/", "put back writable at /, over /"),
            "Downloads is a link to the home folder": (self.profile, "link-home", "over "),
            "Downloads is a link above the home folder": (self.profile, "link-up", "over "),
            # #712: values of the desktop's folder names above the home folder.
            "Downloads is above the home folder": (self.profile, "$HOME/..", f"put back writable at {self.tmp.resolve()}"),
        }
        if Path("/home").is_dir() and not Path("/home").is_symlink():  # hidden, so covered, only where it is a folder
            cases["Downloads is /home"] = (self.profile, "/home", "put back writable at /home, over /home")
        for case, (profile, downloads, expected) in cases.items():
            with self.subTest(case):
                link = self.home / "Downloads"
                if link.is_symlink():
                    link.unlink()
                dirs = self.home / ".config/user-dirs.dirs"
                dirs.unlink(missing_ok=True)
                if downloads in ("link-home", "link-up"):
                    if link.is_dir():
                        link.rmdir()
                    link.symlink_to(self.home if downloads == "link-home" else self.home.parent)
                elif downloads is not None:
                    dirs.write_text(f'XDG_DOWNLOAD_DIR="{downloads}"\n')
                with self.assertRaises(confine.ConfineError) as refused:
                    confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=self.engine, home=self.home,
                                 binary="/usr/bin/bwrap")  # fmt: skip
                self.assertIn(expected, str(refused.exception))
                self.assertIn("confined mode hides or puts back on its own", str(refused.exception))
                self.assertIn("run without --confined", str(refused.exception))
            if link.is_symlink():
                link.unlink()

    def test_a_link_before_a_read_only_put_back_is_refused_too(self):
        # A1 of the review of 3abd4851: ~/.local/share is a link, and Downloads is in fonts/ there, which is put back
        # read-only. The walk ends at the hidden link, so the rest of the path is checked too.
        disk = self.tmp / "disk"
        (disk / "dl").mkdir(parents=True)
        home = self.home.resolve()
        parents = {".local/share": "fonts", ".local": "share/fonts", ".config": "fontconfig", ".mozilla":
                   "native-messaging-hosts"}  # fmt: skip
        for parent, put_back in parents.items():
            for variant in ("a plain folder", "an absolute link", "a relative link"):
                with self.subTest(parent=parent, variant=variant):
                    shutil.rmtree(self.home, True)
                    self.profile.mkdir(parents=True)
                    shutil.rmtree(disk / parent, True)
                    (disk / parent / put_back).mkdir(parents=True)
                    if (self.home / parent).is_dir():
                        shutil.rmtree(self.home / parent)
                    (self.home / parent).parent.mkdir(parents=True, exist_ok=True)
                    (self.home / parent).symlink_to(disk / parent)
                    downloads = disk / parent / put_back / "Downloads"
                    if variant == "a plain folder":
                        downloads.mkdir()
                    else:
                        downloads.symlink_to(disk / "dl" if variant == "an absolute link" else "rel")
                        (disk / parent / put_back / "rel").mkdir(exist_ok=True)
                    (self.home / ".config").mkdir(exist_ok=True)
                    (self.home / ".config/user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="$HOME/{parent}/{put_back}/Downloads"\n')
                    if parent.startswith(".local"):  # the profile is under ~/.local/share too: put it elsewhere
                        profile = self.tmp / "nulavio-home/data/profiles/p"
                        profile.mkdir(parents=True, exist_ok=True)
                    else:
                        profile = self.profile
                    with self.assertRaises(confine.ConfineError) as refused:
                        confine.wrap(["/engine/nulavio"], profile_dir=profile, engine_dir=self.engine, home=self.home,
                                     binary="/usr/bin/bwrap")  # fmt: skip
                    self.assertIn(f"goes through a link into {home}/{parent}/{put_back}, which confined mode puts back "
                                  "read-only", str(refused.exception))  # fmt: skip

    def test_a_folder_with_no_link_in_a_read_only_put_back_is_bound_at_itself_as_before(self):
        # A2: ~/.fonts is a plain folder and Downloads is ~/.fonts/Downloads. There is no link, so the folder is the
        # same inside and is bound writable at itself over the read-only put-back, as on main.
        (self.home / ".fonts/Downloads").mkdir(parents=True)
        (self.home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        args = self.wrap()
        real, profile = str(self.home.resolve() / ".fonts/Downloads"), str(self.profile.resolve())
        self.assertIn(("--ro-bind", str(self.home.resolve() / ".fonts"), str(self.home.resolve() / ".fonts")), self.triples(args))
        self.assertEqual(self.binds(args)[1:], [(profile, profile), (real, real)])
        # The same for a profile in the engine's folder, an unpacked build kept with its profile.
        inside = self.engine / "profile"
        inside.mkdir()
        args = confine.wrap(["/engine/nulavio"], profile_dir=inside, engine_dir=self.engine, home=self.home,
                            binary="/usr/bin/bwrap")  # fmt: skip
        self.assertEqual(self.binds(args)[1], (str(inside.resolve()),) * 2)

    def test_an_engine_inside_downloads_is_refused_with_what_to_do(self):
        # A3: the engine unpacked in ~/Downloads (NULAVIO_ENGINE): binding Downloads writable would make the engine
        # writable from inside, and the next start would run what the browser wrote.
        engine = self.home / "Downloads/nulavio-build"
        engine.mkdir(parents=True)
        with self.assertRaises(confine.ConfineError) as refused:
            confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=engine, home=self.home,
                         binary="/usr/bin/bwrap")  # fmt: skip
        message = str(refused.exception)
        self.assertIn(f"holds the engine's folder {engine.resolve()}", message)
        self.assertIn(f"Move the engine out of {self.home / 'Downloads'}, or run without --confined", message)

    def test_an_engine_folder_that_is_or_holds_a_hidden_folder_is_refused_with_what_to_do(self):
        # #712: the engine's folder is put back read-only after the home folder is hidden; the home folder itself (an
        # engine straight in it, NULAVIO_ENGINE=~/nulavio), a folder above it or / would show the hidden files again.
        (self.home / ".ssh").mkdir()
        cases = {
            "the home folder": (self.home, f"over {self.home.resolve()}"),
            "above the home folder": (self.tmp, "over "),
            "/": (Path("/"), "would be put back read-only over /,"),
            "a folder that holds a read-only put-back": (self.home / ".config", f"over {self.home.resolve()}/.config/fontconfig"),
        }  # fmt: skip
        for case, (engine, expected) in cases.items():
            with self.subTest(case), self.assertRaises(confine.ConfineError) as refused:
                confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=engine, home=self.home,
                             binary="/usr/bin/bwrap")  # fmt: skip
            message = str(refused.exception)
            self.assertIn(f"the engine's folder {engine.resolve()} would be put back read-only", message)
            self.assertIn(expected, message)
            self.assertIn("confined mode hides or puts back on its own", message)
            self.assertIn("(not the home folder itself), or run without --confined", message)

    def test_a_bind_over_a_hidden_folder_reached_through_a_linked_parent_is_refused(self):
        # OCR on #779: a hidden folder under a linked parent (/var/tmp with /var a link) is emptied where the link
        # leads, since the link is still there inside. An engine or Downloads folder bound over that real place
        # would show it again, though it does not hold the folder as spelled.
        root = self.absolute_setting_root()
        real, link = root / "var-real", root / "var-link"
        (real / "tmp").mkdir(parents=True)
        link.symlink_to(real)
        dirs = self.home / ".config/user-dirs.dirs"
        self.addCleanup(dirs.unlink, missing_ok=True)
        for case, engine, downloads in (("the engine", real, None), ("Downloads", self.engine, real)):
            with self.subTest(case), mock.patch.object(confine, "EMPTY_DIRS", (str(link / "tmp"),)):
                dirs.unlink(missing_ok=True)
                if downloads is not None:
                    dirs.write_text(f'XDG_DOWNLOAD_DIR="{downloads}"\n')
                    self.assertEqual(confine.download_dir(self.home), downloads)
                with self.assertRaises(confine.ConfineError) as refused:
                    confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=engine, home=self.home,
                                 binary="/usr/bin/bwrap")  # fmt: skip
                self.assertIn(f"over {real.resolve() / 'tmp'}", str(refused.exception))
                self.assertIn("confined mode hides or puts back on its own", str(refused.exception))

    def test_a_hidden_folder_reached_through_a_link_in_another_hidden_folder_is_emptied_where_it_leads(self):
        # #798: `mnt` and `var/tmp` stand in for /mnt and /var/tmp. Emptied as spelled, `var/tmp` after `mnt` goes
        # through a link that is no longer there inside, and bubblewrap stops ("Can't mkdir parents").
        layouts = {
            "a link in the other hidden folder": "var-link",
            "a plain folder in the other hidden folder": "var-real",
            "a link outside the hidden folders, as before": None,
        }
        for layout, name in layouts.items():
            with self.subTest(layout):
                root = Path(tempfile.mkdtemp(prefix="nv-confine-798-", dir=self.tmp))
                mnt, srv = root / "mnt", root / "srv"
                (srv / "tmp").mkdir(parents=True)
                mnt.mkdir()
                if name == "var-link":
                    (mnt / name).symlink_to(srv)
                elif name == "var-real":
                    (mnt / name / "tmp").mkdir(parents=True)
                (root / "var").symlink_to(mnt / name if name else srv)
                place = (root / "var/tmp").resolve()
                self.assertNotEqual(place, root / "var/tmp")
                with mock.patch.object(confine, "EMPTY_DIRS", (str(mnt), str(root / "var/tmp"))):
                    args = self.wrap()
                emptied = self.pairs(args, "--tmpfs")
                self.assertIn(str(mnt), emptied)
                self.assertIn(str(place), emptied, "emptied where it leads, with no link on the way")
                self.assertNotIn(str(root / "var/tmp"), emptied)
                self.assertLess(emptied.index(str(mnt)), emptied.index(str(place)), "a folder before those inside it")
                # Still counted as hidden there: an engine's folder put back over that place is refused, as since #779.
                with mock.patch.object(confine, "EMPTY_DIRS", (str(mnt), str(root / "var/tmp"))), \
                        self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
                    confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=place, home=self.home,
                                 binary="/usr/bin/bwrap")  # fmt: skip
                self.assertIn(f"would be put back read-only over {place},", str(refused.exception))

    def test_an_engine_folder_inside_the_home_folder_is_put_back_read_only(self):
        engine = self.home / "nulavio"
        engine.mkdir()
        args = confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=engine, home=self.home,
                            binary="/usr/bin/bwrap")  # fmt: skip
        self.assertIn(str(engine.resolve()), self.pairs(args, "--ro-bind"))
        self.assertNotIn(str(self.home.resolve()), self.pairs(args, "--ro-bind"))

    def test_a_link_then_dots_names_the_folder_and_the_way_out(self):
        # A4: ~/Downloads -> disk, then '..' in what follows the link.
        (self.tmp / "disk/x").mkdir(parents=True)
        (self.home / "Downloads").symlink_to(self.tmp / "disk")
        with self.assertRaises(confine.ConfineError) as refused:
            confine.seen_inside(self.home / "Downloads/x/../x", [self.home.resolve()], name="Downloads")
        message = str(refused.exception)
        self.assertIn(f"the Downloads folder {self.home}/Downloads/x/../x goes through a link and then '..'", message)
        self.assertIn("or run without --confined", message)

    def test_layouts_that_keep_working_bind_the_folder_where_the_browser_looks(self):
        # Links in hidden folders, nested, relative and absolute; Downloads as the profile itself or inside it.
        disk = self.tmp / "disk"
        (disk / "dl").mkdir(parents=True)
        (disk / "nested").mkdir()
        home, profile = self.home.resolve(), str(self.profile.resolve())
        downloads = self.home / "Downloads"
        cases = {
            "a relative link": ("../disk/dl", None, [(str(disk / "dl"), str(home / "Downloads"))]),
            "a link to a link": (str(self.home / "middle"), disk / "nested", [(str(disk / "nested"), str(home / "Downloads"))]),
            "Downloads is the profile": (None, "$HOME/.local/share/nulavio/data/profiles/p", []),
            "Downloads is inside the profile": (None, "$HOME/.local/share/nulavio/data/profiles/p/dl", []),
        }  # fmt: skip
        (self.home / "middle").symlink_to(disk / "nested")  # ~/Downloads -> ~/middle -> disk/nested
        for case, (target, value, extra) in cases.items():
            with self.subTest(case):
                if downloads.is_symlink():
                    downloads.unlink()
                dirs = self.home / ".config/user-dirs.dirs"
                dirs.unlink(missing_ok=True)
                if target is not None:
                    downloads.symlink_to(target)
                if isinstance(value, str):
                    dirs.write_text(f'XDG_DOWNLOAD_DIR="{value}"\n')
                args = self.wrap()
                real = str(confine.download_dir(self.home).resolve())
                first = [(profile, profile)] + ([] if real == profile else [(real, real)])
                self.assertEqual(self.binds(args)[1:], first + extra)

    def test_a_link_still_there_inside_adds_no_bind(self):
        # A home folder reached through a link outside the hidden folders (/home -> var/home): the link is there
        # inside, so the resolved path bound at itself is what the browser's path leads to.
        users = self.tmp / "var/home/u"
        (users / ".local/share/p").mkdir(parents=True)
        (self.tmp / "home-link").symlink_to("var/home")
        bound = [users.resolve() / ".local/share/p"]  # the resolved path, bound writable at itself
        profile = self.tmp / "home-link/u/.local/share/p"
        self.assertIsNone(confine.seen_inside(profile, [users], [], bound))
        with self.assertRaises(confine.ConfineError) as refused:
            confine.seen_inside(profile, [users])  # nothing bound there
        self.assertIn(f"{profile} would lead to {bound[0]}, not to the folder put back writable", str(refused.exception))
        with self.assertRaisesRegex(confine.ConfineError, "puts back read-only"):
            confine.seen_inside(profile, [users], [users / ".local"], bound)
        (self.tmp / "disk").mkdir()
        (users / "Downloads").symlink_to(self.tmp / "disk")
        self.assertEqual(confine.seen_inside(self.tmp / "home-link/u/Downloads", [users]), users / "Downloads")
        (users / "loop").symlink_to(users / "loop")
        with self.assertRaises(confine.ConfineError):
            confine.seen_inside(self.tmp / "home-link/u/loop/x", [self.tmp / "elsewhere"])
        with self.assertRaises(confine.ConfineError):
            confine.seen_inside(Path("relative/p"), [users])
        # A hidden folder written under a linked parent (/var/tmp with /var a link) still ends the walk.
        (self.tmp / "realvar/tmp").mkdir(parents=True)
        (self.tmp / "var-link").symlink_to("realvar")
        (self.tmp / "realvar/tmp/x").symlink_to(self.tmp / "disk")
        found = confine.seen_inside(self.tmp / "var-link/tmp/x", [self.tmp / "var-link/tmp"])
        self.assertEqual(found, (self.tmp / "realvar").resolve() / "tmp/x")

    def test_a_link_replaced_by_a_folder_while_it_is_walked_is_walked_as_that_folder(self):
        # #955: an install or a move may replace a link with a folder between two looks at it. is_symlink() is patched
        # to give the first look (still a link) for a path that is a folder by the time it is read: readlink() then
        # raised OSError (EINVAL) out of the walk. Each link is now read once, so the folder is walked as it is now.
        disk = self.tmp / "disk/Downloads"
        disk.mkdir(parents=True)
        (self.tmp / "moved").mkdir()
        (self.tmp / "moved/Downloads").symlink_to(disk)
        replaced = self.tmp / "moved"
        is_symlink = Path.is_symlink
        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p == replaced or is_symlink(p)):
            found = confine.seen_inside(replaced / "Downloads", [self.home.resolve()], [], [disk.resolve()], "Downloads")
        self.assertIsNone(found)  # the link in it is followed to the folder bound writable

    def test_a_link_that_cannot_be_read_while_it_is_walked_is_refused_with_a_message(self):
        # #955: an error other than "not a link" from the one read of a link stops the start with a ConfineError that
        # names the path, never an OSError.
        disk = self.tmp / "disk/Downloads"
        disk.mkdir(parents=True)
        (self.home / "Downloads").symlink_to(disk)
        readlink = os.readlink

        def unreadable(path, *args, **kwargs):
            # Only the walk's own read (a Path): os.path.realpath() reads with a str and takes an error as "no link".
            if isinstance(path, Path) and path == self.home / "Downloads":
                raise PermissionError(13, "Permission denied", str(path))
            return readlink(path, *args, **kwargs)

        with mock.patch.object(confine.os, "readlink", side_effect=unreadable), \
             self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
            confine.seen_inside(self.home / "Downloads", [self.tmp / "elsewhere"], [], [disk.resolve()], "Downloads")
        message = str(refused.exception)
        self.assertIn(str(self.home / "Downloads").replace("\n", r"\n"), message)
        self.assertIn("Permission denied", message)
        self.assertNotIn("\n", message)

    def test_a_hidden_link_on_the_way_to_an_earlier_bind_is_not_read_while_it_is_walked(self):
        # #976 round 2: ~/link is a plain folder bubblewrap makes on the way to the profile bound at ~/link/p, so the
        # walk does not read the host's link there, as on main: an error from that read does not refuse the start.
        disk = self.tmp / "disk"
        (disk / "x/p/dl").mkdir(parents=True)
        (self.home / "link").symlink_to(disk / "x")
        readlink = os.readlink

        def unreadable(path, *args, **kwargs):
            if isinstance(path, Path) and path == self.home / "link":
                raise OSError(5, "Input/output error", str(path))
            return readlink(path, *args, **kwargs)

        writable = [(disk / "x/p").resolve(), self.home / "link/p"]
        with mock.patch.object(confine.os, "readlink", side_effect=unreadable):
            found = confine.seen_inside(self.home / "link/p/dl", [self.home], [], writable, "Downloads")
        self.assertIsNone(found)  # reached inside the profile bound at ~/link/p

    def test_a_symlink_loop_or_a_replaced_link_met_while_resolving_is_refused_with_a_message(self):
        # #955: Python 3.11 and 3.12 raise RuntimeError from Path.resolve() on a symlink loop (later versions return),
        # and resolving raises OSError when a link is replaced by a folder as it is read. A concurrent install or move
        # can do either after the paths were checked. Simulated by patching Path.resolve(): wrap() and seen_inside()
        # end with a one-line ConfineError that names the path, never a traceback.
        (self.home / "Downloads").mkdir()
        loop = [
            ("the home folder", self.home),
            ("the profile folder", self.profile),
            ("the Downloads folder", self.home / "Downloads"),
            ("the engine's folder", self.engine),
            ("a hidden folder", self.runtime),
        ]
        resolve = Path.resolve
        for case, target in loop:
            for error in (RuntimeError(f"Symlink loop from {str(target)!r}"), OSError(22, "Invalid argument")):
                with self.subTest(case, error=type(error).__name__):

                    def failing(path, *args, target=target, error=error, **kwargs):
                        if path == target:
                            raise error
                        return resolve(path, *args, **kwargs)

                    with mock.patch.object(Path, "resolve", autospec=True, side_effect=failing), \
                         self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
                        self.wrap()
                    message = str(refused.exception)
                    self.assertIn(str(target).replace("\n", r"\n"), message)
                    self.assertTrue(message.startswith("not starting: "), message)
                    self.assertNotIn("\n", message)
        # In seen_inside()'s own walk: the hidden folder a link is in loops when it is resolved.
        (self.home / "Downloads").rmdir()
        disk = self.tmp / "disk/Downloads"
        disk.mkdir(parents=True)
        (self.home / "Downloads").symlink_to(disk)

        def looping(path, *args, **kwargs):
            if path == self.home:
                raise RuntimeError(f"Symlink loop from {str(path)!r}")
            return resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=looping), \
             self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
            confine.seen_inside(self.home / "Downloads", [self.home], [], [disk.resolve()], "Downloads")
        self.assertIn(str(self.home).replace("\n", r"\n"), str(refused.exception))

    def test_a_real_symlink_loop_is_refused_on_every_python_version(self):
        # #976 round 1: from Python 3.13 a non-strict resolve() returns a looping path without raising, so a loop in
        # the engine's folder gave a bubblewrap command with a bind that cannot be made, and seen_inside() took a
        # looping path for one with no link in it. A real loop now ends with a ConfineError on every version.
        loop = self.tmp / "loop"
        loop.symlink_to(loop)
        with self.assertRaises(confine.ConfineError) as refused:
            confine.wrap(["/engine/nulavio"], profile_dir=self.profile, engine_dir=loop, home=self.home,
                         binary="/usr/bin/bwrap")  # fmt: skip
        self.assertIn(f"the engine's folder {loop}".replace("\n", r"\n"), str(refused.exception))
        with self.assertRaises(confine.ConfineError) as refused:
            confine.seen_inside(loop / "Downloads", [self.home], [], [], "Downloads")
        self.assertIn(f"the Downloads folder {loop / 'Downloads'}".replace("\n", r"\n"), str(refused.exception))
        # A missing part is still resolved as before: a Downloads folder not made yet, a link to an unplugged disk.
        (self.tmp / "unplugged-link").symlink_to(self.tmp / "unplugged/Downloads")
        self.assertEqual(confine._resolved(self.tmp / "unplugged-link"), self.tmp / "unplugged/Downloads")
        self.assertEqual(confine._resolved(self.home / "Desktop/new"), self.home / "Desktop/new")

    def test_a_loop_that_appears_between_the_strict_and_the_non_strict_lookup_is_refused(self):
        # #982: a concurrent install or move can leave the engine's folder missing for the strict lookup (ENOENT) and
        # put a looping link there before the non-strict one, which returns the looping path on Python 3.13 and
        # later. wrap() then gave bubblewrap a --ro-bind it cannot make, and seen_inside() took the looping path for
        # one with no link in it. Simulated with a real engine -> engine loop and the strict lookup patched to find
        # nothing there once: both now end with a ConfineError that names the path.
        self.engine.rmdir()
        self.engine.symlink_to(self.engine)
        resolve = Path.resolve

        def missing_once(seen: list[Path]):
            def lookup(path, strict=False):
                if strict and not seen and path.is_relative_to(self.engine):
                    seen.append(path)
                    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
                return resolve(path, strict=strict)

            return lookup

        cases = [
            ("the engine's folder", self.engine, self.wrap),
            ("the Downloads folder", self.engine / "Downloads",
             lambda: confine.seen_inside(self.engine / "Downloads", [self.home], [], [], "Downloads")),
        ]  # fmt: skip
        for name, path, call in cases:
            with self.subTest(name):
                seen: list[Path] = []
                with mock.patch.object(Path, "resolve", autospec=True, side_effect=missing_once(seen)), \
                     self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
                    call()
                self.assertEqual(seen, [path])  # the race was taken: the loop was met only after the fallback
                message = str(refused.exception)
                self.assertIn(f"{name} {path}".replace("\n", r"\n"), message)
                self.assertTrue(message.startswith("not starting: "), message)
        # A path that is really missing still falls back to the non-strict lookup, as before.
        seen = []
        with mock.patch.object(Path, "resolve", autospec=True, side_effect=missing_once(seen)):
            self.assertEqual(confine._resolved(self.tmp / "missing/Downloads"), self.tmp / "missing/Downloads")

    def test_the_new_refusals_stay_on_one_line_when_a_path_has_a_line_break(self):
        # #976 round 1: the path is part of the message, and the CLI prints the message as it is.
        odd = self.tmp / "a\nb"
        odd.mkdir()
        (odd / "loop").symlink_to(odd / "loop")
        with self.assertRaises(confine.ConfineError) as refused:
            confine.seen_inside(odd / "loop", [self.home], [], [], "Downloads")
        self.assertNotIn("\n", str(refused.exception))
        self.assertIn("a\\nb/loop", str(refused.exception))
        readlink = os.readlink

        def unreadable(path, *args, **kwargs):
            if isinstance(path, Path) and path == odd / "link":
                raise PermissionError(13, "Permission denied", str(path))
            return readlink(path, *args, **kwargs)

        (odd / "link").symlink_to(self.tmp)
        with mock.patch.object(confine.os, "readlink", side_effect=unreadable), \
             self.assertRaises(confine.ConfineError) as refused:  # fmt: skip
            confine.seen_inside(odd / "link", [self.tmp / "elsewhere"], [], [self.tmp], "Downloads")
        self.assertNotIn("\n", str(refused.exception))
        self.assertIn("a\\nb/link", str(refused.exception))

    def test_a_downloads_link_to_a_missing_folder_or_a_missing_profile_is_refused(self):
        (self.home / "Downloads").symlink_to(self.tmp / "unplugged-disk/Downloads")
        with self.assertRaises(confine.ConfineError) as refused:
            self.wrap()
        self.assertIn("Downloads", str(refused.exception))
        self.assertIn("without --confined", str(refused.exception))
        self.assertFalse((self.tmp / "unplugged-disk").exists(), "nothing made where the link points")
        (self.home / "Downloads").unlink()
        with self.assertRaises(confine.ConfineError) as refused:
            confine.wrap(["/engine/nulavio"], profile_dir=self.home / "missing", engine_dir=self.engine,
                         home=self.home, binary="/usr/bin/bwrap")  # fmt: skip
        self.assertIn("profile folder", str(refused.exception))


class StartTest(unittest.TestCase):
    """#1561: confine.start() gives bubblewrap a copy of a confined start's hold of the protection's lock (`--sync-fd`),
    and changes nothing else."""

    COMMAND = ("/usr/bin/bwrap", "--ro-bind", "/", "/", "--", "/engine/nulavio", "--profile", "/p")

    def test_a_hold_with_a_lock_is_passed_to_bubblewrap_alone(self):
        hold = storage.StartHold(Path("/p"), 7)
        with mock.patch.object(confine.subprocess, "Popen") as popen:
            child = confine.start(list(self.COMMAND), hold, env={"A": "1"}, start_new_session=True)
        popen.assert_called_once_with(
            ["/usr/bin/bwrap", "--sync-fd", "7", *self.COMMAND[1:]], pass_fds=(7,), env={"A": "1"}, start_new_session=True
        )
        self.assertIs(child, popen.return_value)
        self.assertIs(hold.child, child)
        self.assertTrue(hold.spawning)
        hold.fd = None  # not a real descriptor

    def test_no_hold_or_a_hold_without_a_lock_starts_the_command_as_it_is(self):
        for hold in (None, storage.StartHold(Path("/p"), None)):
            with self.subTest(hold), mock.patch.object(confine.subprocess, "Popen") as popen:
                confine.start(list(self.COMMAND), hold, env={"A": "1"})
                popen.assert_called_once_with(list(self.COMMAND), env={"A": "1"})
                if hold is not None:
                    self.assertFalse(hold.spawning)
                    self.assertIsNone(hold.child)

    def test_a_start_that_fails_leaves_no_copy_counted(self):
        hold = storage.StartHold(Path("/p"), 7)
        with (
            mock.patch.object(confine.subprocess, "Popen", side_effect=FileNotFoundError(errno.ENOENT, "no bwrap")),
            self.assertRaises(FileNotFoundError),
        ):
            confine.start(list(self.COMMAND), hold)
        self.assertFalse(hold.spawning)
        self.assertIsNone(hold.child)
        hold.fd = None


class CheckTest(unittest.TestCase):
    """Each answer of the check before a confined start (#282)."""

    def check(self, returncode: int, stderr: str = ""):
        answer = subprocess.CompletedProcess([], returncode, "", stderr)
        with mock.patch.object(confine, "bwrap", return_value="/usr/bin/bwrap"), \
             mock.patch.object(confine.subprocess, "run", return_value=answer) as run:  # fmt: skip
            try:
                return confine.check(), run.call_args.args[0]
            except confine.ConfineError as exc:
                return exc, run.call_args.args[0]

    def test_the_probe_runs_inside_bubblewrap_and_asks_for_the_engines_namespaces(self):
        binary, args = self.check(0)
        self.assertEqual(binary, "/usr/bin/bwrap")
        self.assertEqual(args[0], "/usr/bin/bwrap")
        self.assertEqual(args[args.index("--") + 1 :], [sys.executable, "-I", "-c", confine.NAMESPACE_PROBE])
        # CLONE_NEWUSER, NEWPID, NEWNET, NEWIPC and NEWUTS in one call, then a capability used in them.
        self.assertIn("0x10000000 | 0x20000000 | 0x40000000 | 0x08000000 | 0x04000000", confine.NAMESPACE_PROBE)
        self.assertIn("sethostname", confine.NAMESPACE_PROBE)

    def test_namespaces_refused_inside_bubblewrap_refuse_the_start_and_say_the_trade_off(self):
        error, _ = self.check(confine.NAMESPACES_REFUSED, "Operation not permitted\n")
        self.assertIsInstance(error, confine.ConfineError)
        message = str(error)
        self.assertIn("not starting", message)
        self.assertIn("Operation not permitted", message)
        self.assertIn("bwrap-userns-restrict", message)
        self.assertIn("whole home folder", message)  # what running without --confined costs

    def test_bubblewrap_that_cannot_run_is_an_error(self):
        error, _ = self.check(1, "bwrap: No permissions to create new namespace\n")
        self.assertIsInstance(error, confine.ConfineError)
        self.assertIn("bubblewrap cannot run here (bwrap: No permissions to create new namespace)", str(error))
        self.assertNotIn("not starting", str(error))


# Run inside bubblewrap: connect to each Unix socket named in argv and print which ones answered.
CONNECT = (
    "import socket, sys\n"
    "for path in sys.argv[1:]:\n"
    "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
    "    try:\n"
    "        s.connect(path)\n"
    "        print('connected', path)\n"
    "    except OSError:\n"
    "        pass\n"
    "    finally:\n"
    "        s.close()\n"
)

# Run inside bubblewrap: argv is pairs of a name and a folder; write a file in each and print "<name>-ok", or
# "<name>-<errno name>" (downloads-EROFS) when it could not be written.
WRITE = (
    "import errno, sys\n"
    "from pathlib import Path\n"
    "for name, folder in zip(sys.argv[1::2], sys.argv[2::2]):\n"
    "    try:\n"
    "        (Path(folder) / 'written').touch()\n"
    "        print(name + '-ok')\n"
    "    except OSError as exc:\n"
    "        print(name + '-' + errno.errorcode.get(exc.errno, 'error'))\n"
)


@unittest.skipUnless(bwrap_runs(), "bubblewrap is not installed or cannot run here")
class RealBubblewrapTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for variable in ("WAYLAND_DISPLAY", "DISPLAY", "NULAVIO_HOME"):
            os.environ.pop(variable, None)

    def mkdtemp(self, prefix: str) -> Path:
        """A fixture folder in $TMPDIR, removed after the test. Resolved, as WrapTest's root (#961): a $TMPDIR through
        a link would add a hidden link of its own to every walk, and the refusals name the resolved paths (#967).
        Only these: the runtime and /dev/shm folders keep the path the test is about (OpenCodeReview round 1 on #997).
        $TMPDIR is resolved before the folder is made: a resolve() that raises (a link loop, Python 3.11 and 3.12)
        leaves nothing behind, and the removal names the folder itself, not a path through a link that may change
        (OpenCodeReview rounds 2 and 3 on #997)."""
        folder = Path(tempfile.mkdtemp(prefix=prefix, dir=Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def test_bubblewrap_keeps_a_lock_it_was_given_until_the_sandbox_exits_and_the_command_never_gets_it(self):
        # #1561: a launcher stopped mid-start (its own copy closed, not let go: StartHold.release) leaves the lock held
        # by bubblewrap's process inside until the sandbox exits; the sandboxed program has no descriptor of it.
        folder = self.mkdtemp("nv-confine-sync-")
        path = folder / "work"
        path.mkdir()
        hold = storage.hold_for_start(path, protected=False)
        self.addCleanup(hold.release)
        listing = (
            "import os, sys\n"
            "seen = []\n"
            "for fd in os.listdir('/proc/self/fd'):\n"
            "    try:\n"
            "        seen.append(os.readlink('/proc/self/fd/' + fd))\n"
            "    except OSError:\n"
            "        pass\n"  # the listing's own descriptor, closed by then
            "print(sorted(seen), flush=True)\n"
            "sys.stdin.read()\n"
        )
        command = [confine.bwrap(), "--ro-bind", "/", "/", "--dev", "/dev", "--", sys.executable, "-I", "-c", listing]
        child = confine.start(command, hold, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def end() -> None:  # before the hold is let go; the listing ends once its stdin is closed
            child.kill()
            child.stdin.close()
            child.wait(timeout=30)
            child.stdout.close()

        self.addCleanup(end)
        # Bounded: a bubblewrap that stays without printing must not hold the suite (the read below cannot time out).
        ready, _, _ = select.select([child.stdout], [], [], 30)
        self.assertTrue(ready, "the sandboxed listing printed nothing in 30 seconds")
        seen = child.stdout.readline()
        self.assertTrue(seen.startswith("["), seen)
        self.assertNotIn("migrating.lock", seen)
        hold.release()  # spawned, not handed over: our copy only
        self.assertIsNone(storage._migration_lock(path, wait=False), "the lock went with the launcher's copy")
        child.communicate("", timeout=30)
        self.assertEqual(child.returncode, 0)
        again = storage._migration_lock(path, wait=False)
        self.assertIsNotNone(again, "the lock outlived the sandbox")
        storage._release(path, again)

    def test_a_confined_program_reaches_no_session_socket_and_no_other_profile(self):
        # The fixture stands in for the session's runtime folder. It is made inside the real one where there is
        # one, so nothing but the confinement hides it; otherwise in /dev/shm, which is the host's without it.
        runtime = [os.environ.get("XDG_RUNTIME_DIR", ""), f"/run/user/{os.getuid()}"]
        base = next((Path(p) for p in runtime if p.startswith("/") and os.access(p, os.W_OK)), Path("/dev/shm"))
        if not base.is_dir():
            self.skipTest("no runtime folder and no /dev/shm here")
        # Not resolved: through a short link to a long folder, the resolved socket paths can be too long to connect.
        run = Path(tempfile.mkdtemp(prefix="nv-confine-", dir=base))
        self.addCleanup(shutil.rmtree, run, True)
        sockets = {name: listen(run / name) for name in ("wayland-7", "pipewire-0", "bus", "systemd/private",
                                                         "ssh-agent.socket")}  # fmt: skip
        for server in sockets.values():
            self.addCleanup(server.close)
        nulavio = run / "nulavio-home"
        profile, other = nulavio / "data/profiles/p", nulavio / "data/profiles/other"
        for folder in (profile, other):
            folder.mkdir(parents=True)
        (other / "cookies.sqlite").write_text("artificial\n")
        os.environ.update(XDG_RUNTIME_DIR=str(run), WAYLAND_DISPLAY="wayland-7", NULAVIO_HOME=str(nulavio))
        home = self.mkdtemp(prefix="nv-confine-home-")
        args = confine.wrap([sys.executable, "-I", "-c", CONNECT, *(str(run / n) for n in sockets)],
                            profile_dir=profile, engine_dir=Path(sys.executable).resolve().parent, home=home,
                            binary=confine.bwrap())  # fmt: skip
        # A fixed script, the paths as its arguments (I4, #953).
        script = 'test -e "$1/cookies.sqlite" && echo other-profile-visible; echo "runtime-mode-$(stat -c %a "$2")"; true'
        seen = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split("\n")
        shell = [*args[: args.index("--") + 1], "/bin/sh", "-c", script, "sh", str(other), str(run)]
        seen += subprocess.run(shell, capture_output=True, text=True, timeout=30, check=True).stdout.split("\n")
        connected = sorted(Path(line.split(" ", 1)[1]).name for line in seen if line.startswith("connected "))
        self.assertEqual(connected, ["pipewire-0", "wayland-7"], "only the display and sound sockets answer")
        self.assertNotIn("other-profile-visible", seen)
        self.assertIn("runtime-mode-700", seen)

    def test_the_host_shared_memory_folder_is_not_shared(self):
        if not Path("/dev/shm").is_dir():
            self.skipTest("no /dev/shm here")
        # Not resolved: where /dev/shm is a link, its target is another folder that the probe would look at.
        marker = Path(tempfile.mkdtemp(prefix="nv-confine-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, marker, True)
        home = self.mkdtemp(prefix="nv-confine-home-")
        (home / "p").mkdir()
        written = Path(f"{marker}.inside")
        self.addCleanup(written.unlink, missing_ok=True)
        # A fixed script, the paths as its arguments (I4, #953).
        script = 'test -e "$1" && echo host-shm-visible; touch "$2"; true'
        args = confine.wrap(["/bin/sh", "-c", script, "sh", str(marker), str(written)], profile_dir=home / "p",
                            engine_dir=Path("/usr/bin"), home=home, binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.assertNotIn("host-shm-visible", out)
        self.assertFalse(written.exists(), "a write in /dev/shm reached the host")

    def test_a_confined_program_sees_no_host_terminal_input_device_or_ipc_segment(self):
        home = self.mkdtemp(prefix="nv-confine-home-")
        (home / "p").mkdir()
        primary, secondary = os.openpty()  # another terminal of the session
        self.addCleanup(os.close, primary)
        self.addCleanup(os.close, secondary)
        terminal = os.ttyname(secondary)
        libc = ctypes.CDLL(None, use_errno=True)
        segment = libc.shmget(0, 4096, 0o600)  # IPC_PRIVATE: a System V segment made outside
        self.assertGreaterEqual(segment, 0, os.strerror(ctypes.get_errno()))
        self.addCleanup(libc.shmctl, segment, 0, None)  # IPC_RMID, this segment only
        # A fixed script, the terminal and the segment as its arguments (I4, #953).
        script = (
            'test -e "$1" && echo host-terminal-visible;'
            'for n in /dev/input /dev/uinput /dev/hidraw0 /dev/kvm /dev/fuse; do test -e "$n" && echo "visible-$n"; done;'
            'awk -v segment="$2" \'$2 == segment { print "segment-visible" }\' /proc/sysvipc/shm;'
            "echo listing; ls -A /dev; true"
        )
        args = confine.wrap(["/bin/sh", "-c", script, "sh", terminal, str(segment)], profile_dir=home / "p",
                            engine_dir=Path("/usr/bin"), home=home, binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                             check=True).stdout.split()  # fmt: skip
        self.assertNotIn("host-terminal-visible", out)
        self.assertFalse([line for line in out if line.startswith("visible-")], out)
        self.assertNotIn("segment-visible", out)
        put_back = {p.name for p in confine.device_nodes()}
        # bubblewrap's own /dev; "console" is the launcher's own terminal, when it has one.
        own = {"console", "core", "fd", "full", "null", "ptmx", "pts", "random", "shm", "stderr", "stdin", "stdout",
               "tty", "urandom", "zero"}  # fmt: skip
        listed = set(out[out.index("listing") + 1 :])
        self.assertLessEqual(listed, own | put_back)

    def test_the_probe_fails_where_nested_namespaces_are_denied(self):
        # Ubuntu's AppArmor denies them by capability (measured: unpriv_bwrap inside bubblewrap, unprivileged_userns
        # outside); --disable-userns denies them by count: the probe refuses all of them.
        args = ["bwrap", "--unshare-user", "--disable-userns", "--ro-bind", "/", "/", "--dev", "/dev", "--",
                sys.executable, "-I", "-c", confine.NAMESPACE_PROBE]  # fmt: skip
        probe = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        if "--disable-userns" in probe.stderr:
            self.skipTest("this bubblewrap has no --disable-userns")
        self.assertEqual(probe.returncode, confine.NAMESPACES_REFUSED, probe.stderr)

    def test_a_confined_program_sees_only_the_profile_and_downloads(self):
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home, profile = tmp / "home", tmp / "home/.local/share/nulavio/data/profiles/p"
        profile.mkdir(parents=True)
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id_fake").write_text("artificial, not a key\n")
        # A fixed script, the paths as its arguments (I4): a temporary folder with a space in it stays one path (#953).
        script = (
            'test -e "$2/.ssh/id_fake" && echo secret-visible;'
            'touch "$1/written" && echo profile-ok;'
            'touch "$2/Downloads/written" && echo downloads-ok;'
            'touch "$2/elsewhere" 2>/dev/null; test -e "$2/elsewhere" && echo home-writable-but-in-memory;'
            'test -e "$3/.bashrc" -o -e "$4/README.md" && echo real-home-visible; true'
        )
        command = ["/bin/sh", "-c", script, "sh", str(profile), str(home), str(Path.home()), str(ROOT)]
        # binary= : what is hidden is checked even where the probe refuses the engine (Ubuntu), so this still runs there.
        args = confine.wrap(command, profile_dir=profile, engine_dir=Path("/usr/bin"), home=home,
                            binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.assertNotIn("secret-visible", out)
        self.assertNotIn("real-home-visible", out)
        self.assertIn("profile-ok", out)
        self.assertIn("downloads-ok", out)
        self.assertTrue((profile / "written").exists())
        self.assertTrue((home / "Downloads" / "written").exists())
        self.assertFalse((home / "elsewhere").exists(), "a write outside the bound folders reached the disk")

    def test_files_written_through_linked_downloads_and_data_folders_land_in_the_real_folders(self):
        # #711: ~/Downloads and ~/.local/share as links to another disk. Without the second bind the writes go to
        # empty in-memory folders and are lost.
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home, disk = tmp / "home", tmp / "disk"
        (disk / "Downloads").mkdir(parents=True)
        (disk / "share/nulavio/data/profiles/p").mkdir(parents=True)
        (home / ".local").mkdir(parents=True)
        (home / "Downloads").symlink_to(disk / "Downloads")
        (home / ".local/share").symlink_to(disk / "share")
        profile = home / ".local/share/nulavio/data/profiles/p"
        write = [sys.executable, "-I", "-c", WRITE, "profile", str(profile), "downloads", str(home / "Downloads")]
        args = confine.wrap(write, profile_dir=profile, engine_dir=Path(sys.executable).resolve().parent, home=home,
                            binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.assertEqual(out, ["profile-ok", "downloads-ok"])
        self.assertTrue((disk / "share/nulavio/data/profiles/p/written").exists())
        self.assertTrue((disk / "Downloads/written").exists())

    def test_a_home_folder_that_is_a_hidden_link_keeps_downloads_and_its_settings(self):
        # #722, as reported: $HOME a link in a hidden folder (`users` stands in for /home). Without the binds at $HOME
        # the download goes to an empty in-memory folder and the desktop's settings are not there.
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        real, users = tmp / "realhome", tmp / "users"
        (real / ".config").mkdir(parents=True)
        (real / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/Transfers"\n')
        users.mkdir()
        home = users / "u"
        home.symlink_to(real)
        profile = home / ".local/share/nulavio/data/profiles/p"
        profile.mkdir(parents=True)
        settings = home / ".config/user-dirs.dirs"
        # A fixed script, the paths as its arguments (I4): a temporary folder with a space in it stays one path.
        script = (
            'touch "$1/written" && echo profile-ok; touch "$2/Transfers/written" && echo downloads-ok;'
            'grep -q Transfers "$3" && echo settings-ok; touch "$3" 2>/dev/null || echo settings-read-only;'
            'touch "$2/elsewhere" 2>/dev/null; true'
        )
        command = ["/bin/sh", "-c", script, "sh", str(profile), str(home), str(settings)]
        with mock.patch.object(confine, "EMPTY_DIRS", (*confine.EMPTY_DIRS, str(users))):
            args = confine.wrap(command, profile_dir=profile, engine_dir=Path("/usr/bin"), home=home,
                                binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.assertEqual(out, ["profile-ok", "downloads-ok", "settings-ok", "settings-read-only"])
        self.assertTrue((real / ".local/share/nulavio/data/profiles/p/written").exists())
        self.assertTrue((real / "Transfers/written").exists())
        self.assertFalse((real / "elsewhere").exists(), "a write outside the bound folders reached the disk")

    def test_a_plain_downloads_in_a_read_only_setting_under_a_hidden_home_link_starts_and_writes(self):
        # OpenCodeReview round 3 on #950: the writable Downloads over the read-only copy of ~/.fonts at $HOME.
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        real, users = tmp / "realhome", tmp / "users"
        (real / ".config").mkdir(parents=True)
        (real / ".fonts/Downloads").mkdir(parents=True)
        (real / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        users.mkdir()
        home = users / "u"
        home.symlink_to(real)
        profile = home / ".local/share/nulavio/data/profiles/p"
        profile.mkdir(parents=True)
        script = (
            'touch "$1/.fonts/Downloads/written" && echo downloads-ok;'
            'touch "$1/.fonts/elsewhere" 2>/dev/null || echo fonts-read-only'
        )
        command = ["/bin/sh", "-c", script, "sh", str(home)]
        with mock.patch.object(confine, "EMPTY_DIRS", (*confine.EMPTY_DIRS, str(users))):
            args = confine.wrap(command, profile_dir=profile, engine_dir=Path("/usr/bin"), home=home,
                                binary=confine.bwrap())  # fmt: skip
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.assertEqual(out, ["downloads-ok", "fonts-read-only"])
        self.assertTrue((real / ".fonts/Downloads/written").exists())
        self.assertFalse((real / ".fonts/elsewhere").exists())

    def test_a_downloads_link_inside_the_profile_starts_and_writes_to_the_real_folder(self):
        # The profile bind puts the link back; a bind on the link itself would stop the start (bubblewrap refuses it).
        # Twice: the profile at its own path, and reached through a link in the home folder.
        for linked in (False, True):
            with self.subTest(linked=linked):
                tmp = self.mkdtemp(prefix="nv-confine-real-")
                home, disk = tmp / "home", tmp / "disk"
                (home / ".config").mkdir(parents=True)
                (disk / "Downloads").mkdir(parents=True)
                if linked:
                    (disk / "x/p").mkdir(parents=True)
                    (home / "link").symlink_to(disk / "x")
                    profile = home / "link/p"
                else:
                    profile = home / ".local/share/nulavio/data/profiles/p"
                    profile.mkdir(parents=True)
                (profile / "Downloads").symlink_to(disk / "Downloads")
                # $HOME, as the desktop writes it: the resolved fixture path may hold a quote or a line break.
                (home / ".config/user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="$HOME/{profile.relative_to(home)}/Downloads"\n')
                self.assertEqual(confine.download_dir(home), profile / "Downloads")
                write = [sys.executable, "-I", "-c", WRITE, "profile", str(profile), "downloads",
                         str(profile / "Downloads")]  # fmt: skip
                args = confine.wrap(write, profile_dir=profile, engine_dir=Path(sys.executable).resolve().parent,
                                    home=home, binary=confine.bwrap())  # fmt: skip
                run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.split(), ["profile-ok", "downloads-ok"])
                self.assertTrue((profile.resolve() / "written").exists())
                self.assertTrue((disk / "Downloads/written").exists())

    def refusal(self, profile: Path, home: Path, downloads: Path, engine: Path | None = None) -> str:
        """The refusal's message; a start that bubblewrap runs instead fails the test with what bubblewrap said."""
        write = [sys.executable, "-I", "-c", WRITE, "downloads", str(downloads)]
        engine = engine or Path(sys.executable).resolve().parent
        try:
            args = confine.wrap(write, profile_dir=profile, engine_dir=engine, home=home, binary=confine.bwrap())
        except confine.ConfineError as refused:
            return str(refused)
        run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        self.fail(f"not refused; bubblewrap exit {run.returncode}: {run.stderr.strip()} {run.stdout.strip()}")

    def linked_home(self, name: str) -> tuple[Path, Path, str]:
        """A home with ~/<name> a link to a folder k levels down, where k '..' lead to the home on the host but to
        / inside (from the put-back's mount point): the layouts the independent review found (#719)."""
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home = tmp / "home"
        k = len(home.parts)  # the home folder's depth, plus one
        folder = home.joinpath("dotfiles", *["gui"] * (k - 2), name.lstrip("."))
        folder.mkdir(parents=True)
        (home / ".config").mkdir()
        (home / name).symlink_to(folder)
        return home, folder, "/".join([".."] * k)

    def test_a_relative_link_with_dots_in_a_read_only_put_back_is_refused_not_started(self):
        # F1: ~/.fonts -> dotfiles/.../fonts and Downloads -> ../../../data/dl there: on the host it is ~/data/dl, but
        # inside it leaves the read-only put-back from its mount point and leads to /data/dl, under the read-only /.
        home, fonts, up = self.linked_home(".fonts")
        (home / "data/dl").mkdir(parents=True)
        (home / ".local/share/nulavio/data/profiles/p").mkdir(parents=True)
        (fonts / "Downloads").symlink_to(f"{up}/data/dl")
        (home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        message = self.refusal(home / ".local/share/nulavio/data/profiles/p", home, home / ".fonts/Downloads")
        self.assertIn(f"goes through a link into {home}/.fonts, which confined mode puts back read-only", message)
        self.assertIn("run without --confined", message)

    def test_a_profile_that_would_cover_the_root_is_refused_not_started(self):
        # F2: the profile is the home folder, reached through ~/.icons/l2 with l2 -> ../../..: on the host that is the
        # home folder, inside it is /, so a bind there would put the home folder over the whole system.
        home, icons, up = self.linked_home(".icons")
        (icons / "l2").symlink_to(up)
        (home / "Downloads").mkdir()
        message = self.refusal(home / ".icons/l2", home, home / "Downloads")
        self.assertIn(f"the profile folder {home}/.icons/l2 would be put back writable at {home}, over {home}", message)
        self.assertIn("confined mode hides or puts back on its own", message)

    def test_an_engine_in_the_home_folder_or_above_it_is_refused_not_started(self):
        # #712: with the engine's folder put back read-only at the home folder or above it, a confined program read
        # the hidden home folder's files.
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home = tmp / "home"
        profile = home / ".local/share/nulavio/data/profiles/p"
        for folder in (profile, home / ".config", home / ".ssh"):
            folder.mkdir(parents=True)
        (home / ".ssh/id_fake").write_text("artificial, not a key\n")
        for engine in (home, tmp):
            with self.subTest(engine=engine):
                message = self.refusal(profile, home, home / "Downloads", engine=engine)
                self.assertIn(f"the engine's folder {engine.resolve()} would be put back read-only", message)
                self.assertIn("run without --confined", message)

    def test_an_engine_folder_inside_the_home_folder_starts_read_only_and_hides_the_rest(self):
        # What keeps working beside #712: an engine unpacked in a folder of its own in the home folder.
        # Resolved: a $TMPDIR that is a link under /home is not there inside, and the shell gets these paths (OCR on #779).
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home = tmp / "home"
        profile, engine = home / ".local/share/nulavio/data/profiles/p", home / "nulavio"
        for folder in (profile, engine, home / ".config", home / ".ssh"):
            folder.mkdir(parents=True)
        (engine / "nulavio").write_text("artificial engine\n")
        (home / ".ssh/id_fake").write_text("artificial, not a key\n")
        # The paths go as arguments, quoted: a space in $TMPDIR must not turn a check into a shell error (OCR on #779).
        script = (
            'test -e "$1/nulavio" && echo engine-visible;'
            'touch "$1/written" 2>/dev/null && echo engine-writable;'
            'test -e "$2/.ssh/id_fake" && echo secret-visible; true'
        )
        args = confine.wrap(["/bin/sh", "-c", script, "sh", str(engine), str(home)], profile_dir=profile,
                            engine_dir=engine, home=home, binary=confine.bwrap())  # fmt: skip
        run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["engine-visible"])
        self.assertFalse((engine / "written").exists())

    def test_a_link_before_a_read_only_put_back_is_refused_not_started(self):
        # A1 with real bubblewrap: ~/.local/share is a link and Downloads is in its fonts/, put back read-only. A bind
        # there failed the start ("Can't mount on symlink destination") or wrote into the read-only put-back.
        for variant in ("an absolute link", "a relative link", "a plain folder"):
            with self.subTest(variant):
                tmp = self.mkdtemp(prefix="nv-confine-real-")
                home, disk = tmp / "home", tmp / "disk"
                for folder in (home / "nv/data/profiles/p", home / ".config", disk / "share/fonts/rel", disk / "dl"):
                    folder.mkdir(parents=True)
                (home / ".local").mkdir()
                (home / ".local/share").symlink_to(disk / "share")
                downloads = disk / "share/fonts/Downloads"
                if variant == "a plain folder":
                    downloads.mkdir()
                else:
                    downloads.symlink_to(disk / "dl" if variant == "an absolute link" else "rel")
                (home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.local/share/fonts/Downloads"\n')
                message = self.refusal(home / "nv/data/profiles/p", home, home / ".local/share/fonts/Downloads")
                self.assertIn(f"goes through a link into {home}/.local/share/fonts, which confined mode puts back", message)

    def test_a_downloads_folder_with_no_link_in_a_read_only_put_back_starts_and_writes(self):
        # A2 with real bubblewrap: ~/.fonts a plain folder, Downloads in it; this works on main and keeps working.
        tmp = self.mkdtemp(prefix="nv-confine-real-")
        home = tmp / "home"
        profile = home / "nv/data/profiles/p"
        for folder in (profile, home / ".config", home / ".fonts/Downloads"):
            folder.mkdir(parents=True)
        (home / ".config/user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/.fonts/Downloads"\n')
        write = [sys.executable, "-I", "-c", WRITE, "fonts", str(home / ".fonts"), "downloads", str(home / ".fonts/Downloads")]
        args = confine.wrap(write, profile_dir=profile, engine_dir=Path(sys.executable).resolve().parent, home=home,
                            binary=confine.bwrap())  # fmt: skip
        run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["fonts-EROFS", "downloads-ok"], "the put-back stays read-only")
        self.assertTrue((home / ".fonts/Downloads/written").exists())

    def test_layouts_that_keep_working_start_and_write_to_the_real_folder(self):
        # ~/Downloads as a relative link, as a link to a link, and Downloads as the profile itself or inside it.
        for layout in ("a relative link", "a link to a link", "the profile", "inside the profile"):
            with self.subTest(layout):
                tmp = self.mkdtemp(prefix="nv-confine-real-")
                home, disk = tmp / "home", tmp / "disk"
                profile = home / ".local/share/nulavio/data/profiles/p"
                for folder in (profile, home / ".config", disk / "dl"):
                    folder.mkdir(parents=True)
                if layout == "a relative link":
                    (home / "Downloads").symlink_to("../disk/dl")
                elif layout == "a link to a link":
                    (home / "middle").symlink_to(disk / "dl")
                    (home / "Downloads").symlink_to(home / "middle")
                else:
                    value = profile if layout == "the profile" else profile / "dl"
                    (home / ".config/user-dirs.dirs").write_text(f'XDG_DOWNLOAD_DIR="$HOME/{value.relative_to(home)}"\n')
                downloads = confine.download_dir(home)
                intended = {"the profile": profile, "inside the profile": profile / "dl"}.get(layout, home / "Downloads")
                self.assertEqual(downloads, intended, "the setting is the one the layout is about")
                write = [sys.executable, "-I", "-c", WRITE, "profile", str(profile), "downloads", str(downloads)]
                args = confine.wrap(write, profile_dir=profile, engine_dir=Path(sys.executable).resolve().parent,
                                    home=home, binary=confine.bwrap())  # fmt: skip
                run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.split(), ["profile-ok", "downloads-ok"])
                self.assertTrue((downloads.resolve() / "written").exists())

    def test_a_hidden_folder_reached_through_a_link_in_another_hidden_folder_starts_and_stays_hidden(self):
        # #798, as reproduced: `mnt` and `var/tmp` stand in for /mnt and /var/tmp, with var -> mnt/<name>. Emptied as
        # spelled, bubblewrap stopped with "Can't mkdir parents". The host's files where var/tmp leads stay hidden.
        for name in ("var-link", "var-real"):
            with self.subTest(name):
                tmp = self.mkdtemp(prefix="nv-confine-798-")
                mnt, srv, home = tmp / "mnt", tmp / "srv", tmp / "home"
                (home / "p").mkdir(parents=True)
                (srv / "tmp").mkdir(parents=True)
                mnt.mkdir()
                if name == "var-link":
                    (mnt / name).symlink_to(srv)
                else:
                    (mnt / name / "tmp").mkdir(parents=True)
                (tmp / "var").symlink_to(mnt / name)
                place = (tmp / "var/tmp").resolve()
                (place / "host-file").write_text("artificial\n")
                (mnt / "host-file").write_text("artificial\n")
                # A fixed script, the paths as its arguments (I4, #953).
                script = 'for f in "$@"; do test -e "$f/host-file" && echo "visible $f"; done; echo started'
                command = ["/bin/sh", "-c", script, "sh", str(place), str(mnt), str(tmp / "var/tmp")]
                with mock.patch.object(confine, "EMPTY_DIRS", (str(mnt), str(tmp / "var/tmp"))):
                    args = confine.wrap(command, profile_dir=home / "p", engine_dir=Path("/usr/bin"), home=home,
                                        binary=confine.bwrap())  # fmt: skip
                run = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.split("\n"), ["started", ""], "nothing hidden is visible")


class RealBubblewrapFixtureTest(unittest.TestCase):
    """The fixture helper itself, which runs without bubblewrap."""

    def test_no_fixture_folder_is_left_when_resolving_tmpdir_fails(self):
        # OpenCodeReview rounds 2 and 3 on #997: on Python 3.11 and 3.12, resolve() raises on a link loop. $TMPDIR
        # is resolved before mkdtemp() now, so a failed resolve leaves no folder behind to remove.
        parent = Path(tempfile.mkdtemp(prefix="nv-confine-fixture-", dir=Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(shutil.rmtree, parent, True)
        case = RealBubblewrapTest("test_a_confined_program_reaches_no_session_socket_and_no_other_profile")
        with (
            mock.patch.object(tempfile, "tempdir", str(parent)),
            mock.patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")),
            self.assertRaises(RuntimeError),
        ):
            case.mkdtemp("nv-confine-real-")
        self.assertEqual(list(parent.iterdir()), [], "no folder is made when resolving $TMPDIR fails")
        case.doCleanups()
        self.assertEqual(list(parent.iterdir()), [])

    def test_a_fixture_folder_is_removed_even_when_the_tmpdir_link_is_repointed(self):
        # OpenCodeReview round 3 on #997: the removal names the folder itself, not a path through the $TMPDIR link,
        # as the engine-folder test did on main before the helper.
        parent = Path(tempfile.mkdtemp(prefix="nv-confine-fixture-", dir=Path(tempfile.gettempdir()).resolve()))
        self.addCleanup(shutil.rmtree, parent, True)
        (parent / "a").mkdir()
        (parent / "b").mkdir()
        link = parent / "tmp"
        link.symlink_to("a")
        case = RealBubblewrapTest("test_a_confined_program_reaches_no_session_socket_and_no_other_profile")
        with mock.patch.object(tempfile, "tempdir", str(link)):
            folder = case.mkdtemp("nv-confine-real-")
        self.assertEqual(folder.parent, parent / "a")
        link.unlink()
        link.symlink_to("b")
        case.doCleanups()
        self.assertEqual(list((parent / "a").iterdir()), [], "the folder is removed after the test")


if __name__ == "__main__":
    unittest.main()
