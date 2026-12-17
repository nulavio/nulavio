"""Profiles, private filesystem handling, logging and redaction."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))

from nulavio_launcher import cli, confine, doctor, extensions, guard, log, paths, prefs, profile  # noqa: E402
from nulavio_launcher import engine as engine_mod  # noqa: E402
from nulavio_launcher.vault import cli as vault_cli  # noqa: E402
from nulavio_launcher.vault import sodium, storage  # noqa: E402

LOCK_FIXTURE_NOW = 1_800_000_000
# A gocryptfs volume's row at a profile's folder, for a stand-in box's look at P (storage.MountLook).
VOLUME_ROW = storage._MountRow(b"40", b"35", b"/", b"fuse.gocryptfs", b"/p.vault/cipher", b"0:50")
# The bidi formatting controls (#1164): the marks, the embeddings and overrides, and the isolates.
BIDI_CONTROLS = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"


def without_libsodium(test):
    """For a test of `nulavio vault` on plain profiles, which uses no cryptography: it runs on a machine without
    libsodium too, as there the library is missing past the CLI's check, and any call into it fails the test
    (#1056 review, round 3)."""

    def missing():
        raise sodium.SodiumUnavailable("libsodium not found (this test makes no call into it)")

    return mock.patch.object(sodium, "available", new=lambda: True)(mock.patch.object(sodium, "lib", new=missing)(test))


@contextlib.contextmanager
def dead_at(folder: Path, err: int, python: str, *, through_link: bool = False):
    """`folder` cannot be looked at: os.lstat and os.stat on it raise `err`, as on a FUSE mount whose daemon is gone
    (ENOTCONN). With python "3.12", Path.is_symlink() and Path.is_dir() raise it as Python 3.11 to 3.13 do, where 3.14
    returns False (#1056 review, rounds 4 and 5). With `through_link`, `folder` is a link that can be read and only a
    look that follows it raises, as one into a folder this user cannot enter does (EACCES, #1077), for root too."""
    lstat, stat_ = os.lstat, os.stat

    def dead(fn):
        def call(target, *args, **kwargs):
            follows = fn is stat_ and kwargs.get("follow_symlinks", True)
            if not isinstance(target, int) and os.fspath(target) == str(folder) and (follows or not through_link):
                raise OSError(err, os.strerror(err), str(folder))
            return fn(target, *args, **kwargs)

        return call

    def as_3_12(test):
        def check(self):
            try:
                return test(self)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
                    raise
                return False
            except ValueError:
                return False

        return check

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(os, "lstat", dead(lstat)))
        stack.enter_context(mock.patch.object(os, "stat", dead(stat_)))
        if python == "3.12":
            stack.enter_context(mock.patch.object(Path, "is_symlink", as_3_12(lambda p: stat.S_ISLNK(p.lstat().st_mode))))
            stack.enter_context(mock.patch.object(Path, "is_dir", as_3_12(lambda p: stat.S_ISDIR(p.stat().st_mode))))
        yield


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def as_reported(path: str | os.PathLike[str]) -> str:
    """A path, or a text that holds one, as doctor reports it: each byte that came as a lone surrogate (PEP 383) is
    \\xNN on its own, so two bytes that are UTF-8 together read the same under an ASCII file system encoding as the
    report shows them (#975)."""
    return "".join(f"\\x{ord(c) - 0xDC00:02x}" if "\udc80" <= c <= "\udcff" else c for c in os.fspath(path))


# The byte that is not UTF-8 in the tests' NULAVIO_HOME, as the report shows it with this run's file system encoding:
# "\\xff" where it comes as a lone surrogate (UTF-8, ASCII), "ÿ" where it is a character (ISO-8859-1, #986).
ODD_BYTE = as_reported(os.fsdecode(b"\xff"))


def locale_env(home: Path) -> dict[str, str]:
    """The environment of a test home. The start page's language comes from LC_ALL, then LC_MESSAGES, then LANG
    (profile.ui_language): with the first two left empty, LANG says it whatever locale the run has (LC_ALL=C, #986)."""
    return {"NULAVIO_HOME": str(home), "LANG": "pt_BR.UTF-8", "LC_ALL": "", "LC_MESSAGES": ""}


class TempHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self._env = mock.patch.dict(os.environ, locale_env(self.home))
        self._env.start()
        self.old_umask = os.umask(0o022)  # hostile default: code must not rely on umask

    def tearDown(self):
        os.umask(self.old_umask)
        self._env.stop()
        self._tmp.cleanup()


class VaultDependencyTest(TempHome):
    def test_create_lists_install_commands_for_missing_dependencies(self):
        for storage_available, sodium_available, message in (
            (
                False,
                True,
                "encrypted profiles need gocryptfs and FUSE "
                "(run `sudo dnf install gocryptfs fuse3` on Fedora or `sudo apt install gocryptfs fuse3` on Ubuntu)",
            ),
            (
                True,
                False,
                "encrypted profiles need libsodium "
                "(run `sudo dnf install libsodium` on Fedora or `sudo apt install libsodium23` on Ubuntu)",
            ),
        ):
            err = io.StringIO()
            with (
                self.subTest(storage_available=storage_available, sodium_available=sodium_available),
                mock.patch.object(vault_cli, "tools_available", return_value=storage_available),
                mock.patch.object(sodium, "available", return_value=sodium_available),
                redirect_stderr(err),
            ):
                code = cli.main(["vault", "create", "work"])
                self.assertEqual(code, 1)
                self.assertEqual(err.getvalue(), f"nulavio: {message}\n")


class PathsTest(TempHome):
    def test_private_dir_created_and_tightened(self):
        target = self.home / "a" / "b"
        paths.ensure_private_dir(target)
        self.assertEqual(mode(target), 0o700)
        self.assertEqual(mode(self.home / "a"), 0o700)
        os.chmod(target, 0o755)
        problems = paths.check_private(target, 0o700, fix=True)
        self.assertTrue(problems)
        self.assertEqual(mode(target), 0o700)

    def test_symlink_is_refused(self):
        real = self.home / "real"
        paths.ensure_private_dir(real)
        link = self.home / "link"
        link.symlink_to(real)
        with self.assertRaises(paths.UnsafePathError):
            paths.ensure_private_dir(link)

    def test_private_file_is_0600_and_atomic(self):
        paths.ensure_private_dir(self.home)
        target = self.home / "f.json"
        paths.write_private_file(target, "one")
        paths.write_private_file(target, "two")
        self.assertEqual(target.read_text(), "two")
        self.assertEqual(mode(target), 0o600)
        self.assertEqual([p.name for p in self.home.iterdir()], ["f.json"], "no temp files left behind")

    def test_a_temporary_file_left_by_a_dead_writer_does_not_block_a_write(self):
        # #844: a writer killed before its rename (a phone unlock helper stopped by its 20 s timeout) left its
        # temporary file, named after its PID; a later process that got the same PID could then write nothing there.
        paths.ensure_private_dir(self.home)
        target = self.home / "phone-request"
        stale = self.home / f".phone-request.tmp-{os.getpid()}"
        stale.write_text("an earlier writer's")
        paths.write_private_file(target, "a-session")
        self.assertEqual(target.read_text(), "a-session")
        self.assertEqual(mode(target), 0o600)
        self.assertEqual(stale.read_text(), "an earlier writer's")  # someone else's file: left as it is

    def test_a_link_at_the_temporary_name_is_not_followed(self):
        # The temporary name is still opened with O_EXCL | O_NOFOLLOW: a link put there is not written through.
        paths.ensure_private_dir(self.home)
        outside = self.home / "outside"
        outside.write_text("kept")
        with mock.patch.object(paths.secrets, "token_hex", return_value="0123456789abcdef"):
            (self.home / ".f.json.tmp-0123456789abcdef").symlink_to(outside)
            with self.assertRaises(FileExistsError):
                paths.write_private_file(self.home / "f.json", "written")
        self.assertEqual(outside.read_text(), "kept")
        self.assertFalse((self.home / "f.json").exists())

    def test_xdg_layout_never_touches_mozilla_dirs(self):
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": ""}):
            for directory in (paths.data_home(), paths.state_home(), paths.cache_home()):
                self.assertNotIn(".mozilla", directory.parts)
                self.assertNotIn("mozilla", directory.parts)
                self.assertEqual(directory.name, "nulavio")


class RedactionTest(TempHome):
    def test_urls_secrets_and_home_are_redacted(self):
        text = (
            "opened https://bank.example/login?session=abc123 and file:///home/x/secret.pdf "
            f"token=deadbeef password: hunter2 at {Path.home()}/notes"
        )
        out = log.redact(text)
        for leaked in ("bank.example", "abc123", "secret.pdf", "deadbeef", "hunter2", str(Path.home())):
            self.assertNotIn(leaked, out)
        self.assertIn("<url:https>", out)
        self.assertIn("<url:file>", out)
        self.assertIn("~/notes", out)

    def test_log_file_is_private_jsonl(self):
        log.event("unit", url="https://example.org/x", count=2)
        target = log.log_path()
        self.assertEqual(mode(target), 0o600)
        record = json.loads(target.read_text().splitlines()[-1])
        self.assertEqual(record["url"], "<url:https>")
        self.assertEqual(record["count"], 2)

    def test_a_name_that_is_not_utf8_is_written_escaped(self):
        # #1076 review, round 2: a profile folder named with bytes that are not UTF-8 (a surrogate in Python) raised
        # UnicodeEncodeError from the writer, which is no OSError, and stopped the watcher before it unmounted.
        log.event("unit", profile="caf\udce9")
        record = json.loads(log.log_path().read_text().splitlines()[-1])
        self.assertEqual(record["profile"], "caf\udce9")


class ProfileTest(TempHome):
    def make(self, name: str = "work", **kwargs) -> profile.Profile:
        return profile.create(name, **kwargs)

    def test_names_are_validated(self):
        for bad in ("", "-x", "UPPER", "a/b", "../etc", "x" * 40, "with space"):
            with self.subTest(name=bad), self.assertRaises(profile.ProfileError):
                profile.get(bad)

    def test_a_name_with_a_trailing_line_feed_is_refused(self):
        # #1053: `$` also matches before one final line feed, so "work\n" passed and split one-line messages.
        for bad in ("work\n", "work\r\n", "\n"):
            with self.subTest(name=bad), self.assertRaises(profile.ProfileError):
                profile.get(bad)
        with self.assertRaises(profile.ProfileError):
            profile.create("work\n")
        self.assertFalse(paths.profiles_root().joinpath("work\n").exists())

    def test_profile_list_skips_a_folder_named_with_a_trailing_line_feed(self):
        self.make("work")
        paths.profiles_root().joinpath("work\n").mkdir(mode=0o700)
        self.assertEqual([p.name for p in profile.list_profiles()], ["work"])

    def test_create_is_private_and_isolated(self):
        prof = self.make()
        self.assertEqual(mode(prof.path), 0o700)
        self.assertEqual(mode(prof.settings_path), 0o600)
        self.assertTrue(str(prof.path).startswith(str(self.home)))
        settings = prof.load_settings()
        self.assertEqual(settings["provider"], "builtin")
        self.assertEqual(settings["locale"], "pt-BR")
        with self.assertRaises(profile.ProfileError):
            self.make()

    def test_files_the_browser_writes_are_never_read_through_a_link_or_a_fifo(self):
        # The launcher prepares a profile before the engine starts, outside any confinement of the browser, so
        # what it reads there must be the profile's own regular files (I9).
        prof = self.make()
        outside = self.home / "outside.txt"
        outside.write_text("not the profile's\n")
        settings = prof.load_settings()
        settings["pending_prefs"] = {"x.y": 1}
        prof.save_settings(settings)
        prefs_js = prof.path / "prefs.js"
        prefs_js.unlink(missing_ok=True)
        prefs_js.symlink_to(outside)
        with self.assertRaises(paths.UnsafePathError):
            profile.prepare_for_launch(prof, {"engine": "Engine 1", "filter": ""})
        self.assertTrue(prefs_js.is_symlink(), "left as it was")
        self.assertEqual(outside.read_text(), "not the profile's\n")
        with self.assertRaises(paths.UnsafePathError):
            prefs.read_user_prefs(prefs_js)
        prefs_js.unlink()
        os.mkfifo(prefs_js)  # a FIFO would block the start
        with self.assertRaises(paths.UnsafePathError):
            prefs.read_user_prefs(prefs_js)
        prefs_js.unlink()
        settings_link = prof.settings_path
        real = settings_link.with_name("real.json")
        settings_link.rename(real)
        settings_link.symlink_to(real)
        with self.assertRaises(paths.UnsafePathError):
            prof.load_settings()

    def test_the_settings_folder_is_never_another_profiles_through_a_link(self):
        # A link in place of the profile's own nulavio/ folder: its settings are neither read nor rewritten (I9).
        prof, other = self.make(), self.make("other")
        other_settings = other.settings_path.read_bytes()
        shutil.rmtree(prof.meta_dir)
        prof.meta_dir.symlink_to(other.meta_dir)
        with self.assertRaises(paths.UnsafePathError):
            prof.load_settings()
        with self.assertRaises(paths.UnsafePathError):
            profile.prepare_for_launch(prof, {"engine": "Engine 1", "filter": ""})
        self.assertEqual(other.settings_path.read_bytes(), other_settings)
        # doctor goes on, and says what stops `run` (#947).
        self.assertEqual(
            [(c.name, c.status, c.detail) for c in doctor.check_seeds(prof)],
            [("work settings", "fail", f"refusing to use symlink: {as_reported(prof.meta_dir)}")],
        )
        # Also when nothing is at the link's end: a dangling link, or a folder with no settings (#963).
        empty = self.home / "empty"
        empty.mkdir()
        for target in (self.home / "gone", empty):
            with self.subTest(target=target.name):
                prof.meta_dir.unlink()
                prof.meta_dir.symlink_to(target)
                self.assertEqual(
                    [(c.name, c.status, c.detail) for c in doctor.check_seeds(prof)],
                    [("work settings", "fail", f"refusing to use symlink: {as_reported(prof.meta_dir)}")],
                )

    def test_the_preview_theme_is_removed_only_from_the_profiles_own_chrome_folder(self):
        prof, other = self.make(), self.make("other")
        css = other.path / "chrome" / "userChrome.css"
        css.parent.mkdir()
        css.write_text(f"/* {profile.PREVIEW_THEME_MARKER} */\n")
        (prof.path / "chrome").symlink_to(css.parent)
        profile._remove_preview_theme(prof)
        self.assertTrue(css.exists())

    def test_seeds_apply_once_and_user_js_holds_only_enforced(self):
        prof = self.make()
        first = profile.prepare_for_launch(prof, {"engine": "Engine 1", "filter": ""})
        self.assertIn("dom.security.https_only_mode", first)
        values = prefs.read_user_prefs(prof.path / "prefs.js")
        self.assertTrue(values["browser.startup.homepage"].startswith("file://"))
        self.assertIs(values["signon.rememberSignons"], True)
        # Simulate the user turning HTTPS-Only off in Settings: it must stick.
        with open(prof.path / "prefs.js", "a") as handle:
            handle.write('user_pref("dom.security.https_only_mode", false);\n')
        second = profile.prepare_for_launch(prof, {"engine": "Engine 1", "filter": ""})
        self.assertEqual(second, [])
        self.assertIs(prefs.read_user_prefs(prof.path / "prefs.js")["dom.security.https_only_mode"], False)
        user_js = prefs.read_user_prefs(prof.path / "user.js")
        enforced = {p.name for p in profile.baseline_prefs() if p.mode == "enforce"}
        self.assertEqual(set(user_js), enforced)
        self.assertFalse((prof.path / "chrome").exists(), "the preview's chrome theme is gone (#464)")

    # -- a seeded value follows the baseline; a value the person chose stays (#384) --------------------

    OVERRIDES = "privacy.fingerprintingProtection.overrides"
    CHOICE = "browser.newtabpage.enabled"  # a true/false seed pref that is no protection; the baseline seeds false

    def set_pref(self, prof: profile.Profile, name: str, value) -> None:
        """As the engine saves a change made in Settings or about:config: one more line, the last one wins."""
        with open(prof.path / "prefs.js", "a") as handle:
            handle.write(prefs.format_pref(name, value) + "\n")

    def value(self, prof: profile.Profile, name: str):
        return prefs.read_user_prefs(prof.path / "prefs.js").get(name)

    def seeded_before_384(self, value, name: str = "work") -> profile.Profile:
        """A profile the launcher seeded before it recorded what it wrote, with `value` as the set of protections."""
        prof = self.make(name)
        profile.prepare_for_launch(prof, {})
        settings = prof.load_settings()
        del settings["seeded_values"]
        prof.save_settings(settings)
        self.set_pref(prof, self.OVERRIDES, value)
        return prof

    def test_new_seeds_respect_saved_values_and_explain_a_protection_once(self):
        home = "browser.startup.homepage"
        milestone = "browser.startup.homepage_override.mstone"
        protection = "network.http.speculative-parallel-limit"
        newly_added = {home, milestone, protection}
        baseline = profile.baseline_prefs()
        prof = self.make()
        with mock.patch.object(profile, "baseline_prefs", return_value=[p for p in baseline if p.name not in newly_added]):
            profile.prepare_for_launch(prof, {})
        self.set_pref(prof, home, "")
        self.set_pref(prof, milestone, "161.0")  # Gecko itself can write this
        self.set_pref(prof, protection, 3)
        paths.write_private_file(prof.path / "user.js", prefs.format_pref(protection, 0))

        def report():
            files = [prof.path / "prefs.js", prof.path / "user.js", prof.settings_path]
            before = [f.read_bytes() for f in files]
            checks = [c.detail for c in doctor.check_profiles() if c.area == "defaults" and c.name.endswith(protection)]
            self.assertEqual([f.read_bytes() for f in files], before)
            return " ".join(checks)

        upcoming = profile.next_launch_prefs(prof, prof.load_settings())
        self.assertEqual((upcoming[home], upcoming[milestone], upcoming[protection]), ("", "161.0", 0))
        self.assertIn("next start", report())
        self.assertEqual(profile.prepare_for_launch(prof, {}), [protection])
        self.assertEqual((self.value(prof, home), self.value(prof, milestone), self.value(prof, protection)), ("", "161.0", 0))
        self.assertIn("introduced", report())
        self.set_pref(prof, home, "about:blank")
        self.set_pref(prof, protection, 5)
        self.assertEqual(profile.prepare_for_launch(prof, {}), [])
        self.assertEqual((self.value(prof, home), self.value(prof, protection)), ("about:blank", 5))
        self.assertIn("introduced", report())
        self.assertNotIn("next start", report())

    def test_first_encounter_without_seed_records_distinguishes_false_zero_and_absence(self):
        prof = self.make()
        settings = prof.load_settings()
        settings.pop("seeded")
        prof.save_settings(settings)
        self.set_pref(prof, self.CHOICE, 0)  # the ordinary seed wants false
        self.set_pref(prof, "network.http.speculative-parallel-limit", False)  # the protection wants integer zero
        applied = profile.prepare_for_launch(prof, {})
        self.assertNotIn(self.CHOICE, applied)
        self.assertIs(type(self.value(prof, self.CHOICE)), int)
        self.assertIs(type(self.value(prof, "network.http.speculative-parallel-limit")), int)
        self.assertIn("browser.startup.homepage", applied)  # absent ordinary seed still gets installed
        self.assertIn("dom.security.https_only_mode", applied)  # absent protective seed too
        self.assertEqual(profile.prepare_for_launch(prof, {}), [])

    def test_an_interrupted_seed_write_keeps_the_explanation_on_retry(self):
        prof = self.make()
        name = "privacy.query_stripping.strip_list"
        self.set_pref(prof, name, "private-old-value")
        save = prof.save_settings

        def interrupt_final_save(settings):
            if name in settings["seeded"]:
                raise OSError("settings write interrupted")
            save(settings)

        with mock.patch.object(prof, "save_settings", interrupt_final_save), self.assertRaisesRegex(OSError, "interrupted"):
            profile.prepare_for_launch(prof, {})
        self.assertNotIn("private-old-value", prof.settings_path.read_text())
        self.assertNotEqual(self.value(prof, name), "private-old-value")
        # Replace the entire file, dropping even the launcher's comments.
        paths.write_private_file(prof.path / "prefs.js", prefs.format_pref(name, "after-interruption"))
        for _ in range(2):
            self.assertEqual(profile.next_launch_prefs(prof, prof.load_settings())[name], "after-interruption")
            report = [c.detail for c in doctor.check_seeds(prof) if c.name.endswith(name)]
            self.assertEqual(len(report), 1)
            self.assertIn("introduced", report[0])
            self.assertNotIn(name, profile.prepare_for_launch(prof, {}))

    def test_retry_preserves_a_later_edit_to_a_protection_first_introduced_without_conflict(self):
        absent = "browser.newtabpage.activity-stream.showSponsoredTopSites"
        conflict = "network.http.speculative-parallel-limit"
        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                prof = self.make("mixed" if mixed else "fresh")
                if mixed:
                    self.set_pref(prof, conflict, 3)
                save = prof.save_settings

                def interrupt_final_save(settings, save=save):
                    if absent in settings["seeded"]:
                        raise OSError("final settings write interrupted")
                    save(settings)

                with mock.patch.object(prof, "save_settings", interrupt_final_save), self.assertRaises(OSError):
                    profile.prepare_for_launch(prof, {})
                self.assertIs(self.value(prof, absent), False)
                self.set_pref(prof, absent, True)
                self.assertIs(profile.next_launch_prefs(prof, prof.load_settings())[absent], True)
                self.assertNotIn(absent, profile.prepare_for_launch(prof, {}))
                self.assertIs(self.value(prof, absent), True)
                self.assertFalse(any(row.name.endswith(absent) for row in doctor.check_seeds(prof)))
                if mixed:
                    (notice,) = [row for row in doctor.check_seeds(prof) if row.name.endswith(conflict)]
                    self.assertIn("introduced", notice.detail)

    def test_retry_preserves_a_legacy_profiles_default_change_warning(self):
        conflict = "network.http.speculative-parallel-limit"
        prof = self.seeded_before_384("+WebGLRendererConstant,+ScreenOrientation")
        settings = prof.load_settings()
        del settings["seeded"][conflict]
        prof.save_settings(settings)
        self.set_pref(prof, conflict, 3)

        def warnings():
            return [row.detail for row in doctor.check_seeds(prof) if row.name.endswith(self.OVERRIDES) and row.status == "warn"]

        before = warnings()
        self.assertEqual(len(before), 1)
        save = prof.save_settings

        def interrupt_final_save(settings):
            if conflict in settings["seeded"]:
                raise OSError("final settings write interrupted")
            save(settings)

        with mock.patch.object(prof, "save_settings", interrupt_final_save), self.assertRaises(OSError):
            profile.prepare_for_launch(prof, {})
        self.assertEqual(self.value(prof, conflict), 0)
        self.assertEqual(warnings(), before)
        profile.prepare_for_launch(prof, {})
        self.assertEqual(warnings(), before)

    def test_provider_change_after_an_interrupted_checkpoint_keeps_the_new_queue(self):
        prof = self.make()
        name = "browser.newtabpage.activity-stream.showSponsoredTopSites"
        save = prof.save_settings

        def interrupt_final_save(settings):
            if name in settings["seeded"]:
                raise OSError("final settings write interrupted")
            save(settings)

        with mock.patch.object(prof, "save_settings", interrupt_final_save), self.assertRaises(OSError):
            profile.prepare_for_launch(prof, {})
        self.set_pref(prof, name, True)
        selected = profile.set_provider(prof, "proton-pass")
        self.assertEqual(prof.load_settings()["pending_prefs"], selected["prefs"])
        written = profile.prepare_for_launch(prof, {})
        self.assertNotIn(name, written)
        for key, value in selected["prefs"].items():
            self.assertIn(key, written)
            self.assertEqual(self.value(prof, key), value)
        self.assertIs(self.value(prof, name), True)
        self.assertEqual(prof.load_settings()["pending_prefs"], {})

    def test_failure_before_prefs_replacement_retries_the_protective_seed(self):
        prof = self.make()
        name = "browser.newtabpage.activity-stream.showSponsoredTopSites"
        target = prof.path / "prefs.js"
        self.set_pref(prof, name, True)
        replace = os.replace

        def out_of_space(src, dst):
            if dst == target:
                raise OSError(errno.ENOSPC, "test volume full")
            return replace(src, dst)

        with mock.patch.object(os, "replace", out_of_space), self.assertRaises(OSError):
            profile.prepare_for_launch(prof, {})
        self.assertIs(self.value(prof, name), True)
        (staged,) = prof.path.glob(".nulavio-prefs.pending-*")
        self.assertEqual(staged.read_bytes(), b"")
        report = [c.detail for c in doctor.check_seeds(prof) if c.name.endswith(name)]
        self.assertEqual(len(report), 1)
        self.assertIn("will replace", report[0])
        self.assertIs(profile.next_launch_prefs(prof, prof.load_settings())[name], False)
        self.assertIn(name, profile.prepare_for_launch(prof, {}))
        self.assertIs(self.value(prof, name), False)
        self.assertEqual(profile.prepare_for_launch(prof, {}), [])

    def test_an_open_profile_and_an_explicit_pending_value_do_not_report_a_protective_write(self):
        prof = self.make()
        name = "network.http.speculative-parallel-limit"
        self.set_pref(prof, name, 2)
        with mock.patch.object(profile.Profile, "running_pid", return_value=4321):
            self.assertEqual(doctor.check_seeds(prof), [])
            with self.assertRaises(profile.ProfileInUse):
                profile.prepare_for_launch(prof, {})
        settings = prof.load_settings()
        settings["pending_prefs"][name] = 4
        prof.save_settings(settings)
        self.assertEqual(doctor.check_seeds(prof), [])
        self.assertEqual(profile.next_launch_prefs(prof, settings)[name], 4)
        self.assertEqual(profile.prepare_for_launch(prof, {}).count(name), 1)
        self.assertEqual(self.value(prof, name), 4)
        self.assertEqual(doctor.check_seeds(prof), [])

    def test_the_history_is_the_baselines(self):
        data = json.loads((paths.config_dir() / "prefs" / "seed-history.json").read_text(encoding="utf-8"))
        now = {p.name: p.value for p in profile.baseline_prefs() if p.mode == "seed"}
        lines = "\n".join(f"{name}={prefs.format_value(value)}" for name, value in sorted(now.items()))
        self.assertEqual(
            data["baseline"],
            hashlib.sha256(lines.encode()).hexdigest(),
            "a seed pref was added, removed or changed. If a value changed, add its old value to `earlier` in"
            " browser/config/prefs/seed-history.json, so that profiles seeded with it follow; then update `baseline`.",
        )
        for name, earlier in data["earlier"].items():
            with self.subTest(pref=name):
                self.assertIn(name, now)
                self.assertNotIn(now[name], earlier, "the current value is not an earlier one")
                self.assertEqual(len(earlier), len(set(earlier)))
        # The preference this was made for, with every set that was shipped before the current one: before #375,
        # after #375, after #379, and after #380 (the set until engine patch 0012 added its two targets).
        self.assertEqual(len(data["earlier"][self.OVERRIDES]), 4)

    def test_a_profile_seeded_with_each_earlier_value_gets_the_current_one_at_its_next_launch(self):
        current = next(p.value for p in profile.baseline_prefs() if p.name == self.OVERRIDES)
        for number, earlier in enumerate(profile.seed_history()[self.OVERRIDES]):
            with self.subTest(earlier=earlier):
                prof = self.seeded_before_384(earlier, f"shipped-{number}")
                self.assertEqual(profile.seed_states(prof, prof.load_settings())[self.OVERRIDES][0], "follows")
                self.assertEqual(profile.prepare_for_launch(prof, {}), [self.OVERRIDES])
                self.assertEqual(self.value(prof, self.OVERRIDES), current)
                self.assertEqual(profile.prepare_for_launch(prof, {}), [])  # written once

    def test_a_value_the_person_changed_is_kept_and_doctor_says_so(self):
        own = "+WebGLRendererConstant,+ScreenOrientation"
        current = next(p.value for p in profile.baseline_prefs() if p.name == self.OVERRIDES)
        new = self.make("new")
        profile.prepare_for_launch(new, {})
        self.set_pref(new, self.OVERRIDES, own)
        old = self.seeded_before_384(own, "old")
        self.set_pref(old, self.CHOICE, True)  # a choice whose default never changed
        for prof in (old, new):
            with self.subTest(profile=prof.name):
                for _launch in range(2):  # at the next launch, and at every later one
                    self.assertEqual(profile.prepare_for_launch(prof, {}), [])
                    self.assertEqual(self.value(prof, self.OVERRIDES), own)
        # The profile from before #384: when its set was written is not known, and the baseline's set has changed
        # three times. Doctor says so before its next launch and after it, with the value to set.
        for _launch in range(2):
            (check,) = doctor.check_seeds(old)
            self.assertEqual((check.name, check.status), (f"old: {self.OVERRIDES}", "warn"))
            self.assertIn("keeps it", check.detail)
            self.assertIn(prefs.format_value(current), check.detail)
            profile.prepare_for_launch(old, {})
        # A choice about a preference whose default did not move after it is only a choice: nothing to say.
        self.set_pref(new, self.CHOICE, True)
        profile.prepare_for_launch(new, {})
        self.assertEqual(doctor.check_seeds(new), [])

    def test_doctor_names_a_choice_only_when_the_default_moved_after_it(self):
        # The profile is seeded with today's set; the person then writes their own (as the Shell does for them
        # when they let sites see their motion and contrast preferences). Nothing moved since: nothing to say.
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        self.set_pref(prof, self.OVERRIDES, "+WebGLRendererConstant")
        self.assertEqual(doctor.check_seeds(prof), [])
        profile.prepare_for_launch(prof, {})
        self.assertEqual(doctor.check_seeds(prof), [])
        # The baseline's set gains an entry: now the person's set is behind it, and doctor says so, at every
        # launch from then on, with the value to set.
        real = profile.baseline_prefs
        newer = next(p.value for p in real() if p.name == self.OVERRIDES) + ",+SomethingNew"

        def gained():
            return [prefs.Pref(p.name, newer, p.mode) if p.name == self.OVERRIDES else p for p in real()]

        with mock.patch.object(profile, "baseline_prefs", gained):
            for _launch in range(2):
                self.assertEqual(profile.prepare_for_launch(prof, {}), [])
                (check,) = doctor.check_seeds(prof)
                self.assertEqual((check.name, check.status), (f"work: {self.OVERRIDES}", "warn"))
                self.assertIn(prefs.format_value(newer), check.detail)
            # They take it: nothing to say again.
            self.set_pref(prof, self.OVERRIDES, newer)
            self.assertEqual(doctor.check_seeds(prof), [])

    def test_a_value_the_shell_wrote_for_the_persons_setting_is_left_to_the_shell(self):
        # Review of #400. In the Nulavio build, "let sites see my motion and contrast preferences" makes the Shell
        # write the set without three entries, which is exactly a set the baseline shipped earlier. It is not an
        # old seed: the launcher must not put the three entries back, in an old profile or a new one.
        shell = (ROOT / "browser" / "shell" / "modules" / "NulavioFingerprinting.sys.mjs").read_text(encoding="utf-8")
        marker = profile.SHELL_WRITTEN[self.OVERRIDES]
        self.assertIn(f'const WRITTEN = "{marker}";', shell)
        self.assertIn(f'const OVERRIDES = "{self.OVERRIDES}";', shell)
        # The case that was found: with the set as it was after #380, the Shell's value (that set without the three
        # accessibility entries) is the set as it was after #379, an earlier seed.
        after_379, after_380 = profile.seed_history()[self.OVERRIDES][2:4]
        accessibility = ("+CSSPrefersReducedMotion", "+CSSPrefersContrast", "+CSSPrefersReducedTransparency")
        written = ",".join(item for item in after_380.split(",") if item not in accessibility)
        self.assertEqual(written, after_379)
        new = self.make("new")
        profile.prepare_for_launch(new, {})
        self.set_pref(new, self.OVERRIDES, written)
        for prof in (self.seeded_before_384(written, "old"), new):
            with self.subTest(profile=prof.name):
                self.set_pref(prof, marker, written)
                self.assertEqual(profile.seed_states(prof, prof.load_settings())[self.OVERRIDES][0], "managed")
                for _launch in range(2):
                    self.assertEqual(profile.prepare_for_launch(prof, {}), [])
                    self.assertEqual(self.value(prof, self.OVERRIDES), written)
                self.assertEqual(doctor.check_seeds(prof), [])
        # Without the Shell's record the same value in a profile from before #384 is an earlier seed, and follows.
        plain = self.seeded_before_384(written, "plain")
        self.assertEqual(profile.prepare_for_launch(plain, {}), [self.OVERRIDES])
        # The Shell's record of an older value does not cover a set the person wrote since.
        self.set_pref(new, self.OVERRIDES, "+WebGLRendererConstant")
        self.assertEqual(profile.seed_states(new, new.load_settings())[self.OVERRIDES][0], "kept")

    def test_doctor_names_a_moved_default_before_the_next_launch_too(self):
        # Review of #400 (CodeRabbit): a launch records the seed; the person saves their own value; the baseline
        # moves with no launch in between. Doctor says so at once, not only after the next launch.
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        self.set_pref(prof, self.OVERRIDES, "+WebGLRendererConstant")
        real = profile.baseline_prefs
        newer = next(p.value for p in real() if p.name == self.OVERRIDES) + ",+SomethingNew"

        def gained():
            return [prefs.Pref(p.name, newer, p.mode) if p.name == self.OVERRIDES else p for p in real()]

        self.assertEqual(doctor.check_seeds(prof), [])  # nothing moved yet
        with mock.patch.object(profile, "baseline_prefs", gained):
            (check,) = doctor.check_seeds(prof)
            self.assertEqual((check.name, check.status), (f"work: {self.OVERRIDES}", "warn"))

    def test_doctor_says_when_the_next_start_brings_the_current_default(self):
        prof = self.seeded_before_384(profile.seed_history()[self.OVERRIDES][0])
        check = next(c for c in doctor.check_seeds(prof))
        self.assertEqual((check.name, check.status), (f"work: {self.OVERRIDES}", "info"))
        profile.prepare_for_launch(prof, {})
        self.assertEqual(doctor.check_seeds(prof), [])

    def test_a_later_change_of_the_baseline_is_followed_by_the_recorded_value_alone(self):
        # From now on the launcher records what it wrote: no list of earlier values is needed.
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        seeded = self.value(prof, self.CHOICE)
        self.assertIs(seeded, False)
        real = profile.baseline_prefs

        def flipped():
            return [prefs.Pref(p.name, True, p.mode) if p.name == self.CHOICE else p for p in real()]

        with mock.patch.object(profile, "baseline_prefs", flipped):
            self.assertEqual(profile.prepare_for_launch(prof, {}), [self.CHOICE])
            self.assertIs(self.value(prof, self.CHOICE), True)
            # The person turns it off again: theirs now, and the launcher does not turn it back on.
            self.set_pref(prof, self.CHOICE, False)
            self.assertEqual(profile.prepare_for_launch(prof, {}), [])
            self.assertIs(self.value(prof, self.CHOICE), False)
        # Back to the real baseline (false): the value is the baseline's again, by the person's hand.
        self.assertEqual(profile.prepare_for_launch(prof, {}), [])
        self.assertEqual(profile.seed_states(prof, prof.load_settings())[self.CHOICE][0], "current")

    def test_a_missing_value_is_the_engines_default_and_stays_unless_a_true_false_default_changed(self):
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        # The engine does not save a value equal to its own default: the lines are gone after a session.
        kept = [
            line
            for line in (prof.path / "prefs.js").read_text(encoding="utf-8").splitlines()
            if self.OVERRIDES not in line and self.CHOICE not in line
        ]
        (prof.path / "prefs.js").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self.assertEqual(profile.prepare_for_launch(prof, {}), [])
        real = profile.baseline_prefs

        def changed():
            new = {self.OVERRIDES: "+WebGLRendererConstant", self.CHOICE: True}
            return [prefs.Pref(p.name, new[p.name], p.mode) if p.name in new else p for p in real()]

        with mock.patch.object(profile, "baseline_prefs", changed):
            # The true/false one is written: missing, it was what the launcher seeded or the value now asked for.
            # The text one is not: missing, it may be the person's reset.
            self.assertEqual(profile.prepare_for_launch(prof, {}), [self.CHOICE])
            self.assertIsNone(self.value(prof, self.OVERRIDES))

    def test_true_and_one_are_two_values(self):
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        self.set_pref(prof, self.CHOICE, 0)
        self.assertEqual(profile.seed_states(prof, prof.load_settings())[self.CHOICE][0], "kept")

    def test_provider_switch_is_reversible(self):
        prof = self.make()
        profile.prepare_for_launch(prof, {})
        profile.set_provider(prof, "proton-pass")
        profile.prepare_for_launch(prof, {})
        self.assertIs(prefs.read_user_prefs(prof.path / "prefs.js")["signon.rememberSignons"], False)
        profile.set_provider(prof, "builtin")
        profile.prepare_for_launch(prof, {})
        self.assertIs(prefs.read_user_prefs(prof.path / "prefs.js")["signon.rememberSignons"], True)
        with self.assertRaises(profile.ProfileError):
            profile.set_provider(prof, "made-up")

    def test_preview_theme_removed_and_users_css_kept(self):
        # The preview's userChrome.css is no longer installed (#464); a copy an earlier launcher wrote would override
        # the Nulavio build's window theme, so it is removed. A file the person wrote stays.
        prof = self.make()
        css = prof.path / "chrome" / "userChrome.css"
        css.parent.mkdir(mode=0o700)
        css.write_text(f"/* {profile.PREVIEW_THEME_MARKER} */\n#nav-bar {{ background: none; }}\n")
        profile.prepare_for_launch(prof, {})
        self.assertFalse(css.exists())
        self.assertNotIn("toolkit.legacyUserProfileCustomizations.stylesheets", prefs.read_user_prefs(prof.path / "user.js"))
        css.write_text("/* my own chrome tweaks */\n#nav-bar { opacity: 1; }\n")
        profile.prepare_for_launch(prof, {})
        self.assertEqual(css.read_text(), "/* my own chrome tweaks */\n#nav-bar { opacity: 1; }\n", "user's file touched")

    def test_start_page_escapes_values_and_has_no_scripts(self):
        prof = self.make()
        profile.prepare_for_launch(prof, {"engine": "<script>alert(1)</script>", "filter": "uBlock Origin 1.75.0"})
        page = (prof.startpage_dir / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("{{", page)
        self.assertIn('lang="pt-BR"', page)
        for asset in ("tokens.css", "startpage.css", "nulavio-symbol.svg", "nulavio-symbol-dark-on-light.svg"):
            self.assertTrue((prof.startpage_dir / asset).is_file(), asset)

    def test_a_reused_pid_is_not_the_engine(self):
        # Audit V7: after a crash, another process got the engine's PID; the profile never locked
        # and `lock --force` would have sent SIGTERM to that unrelated process.
        prof = self.make()
        lock = prof.path / "lock"
        os.symlink(f"127.0.0.1:+{os.getpid()}", lock)
        made = time.time() - 3600  # the lock is older than this process
        os.utime(lock, (made, made), follow_symlinks=False)
        self.assertIsNone(prof.running_pid())

    def test_a_wrapper_on_a_profile_named_in_another_encoding_is_not_a_reused_pid(self):
        # A process started after the lock whose executable is not the engine's (a wrapper) but that runs on this
        # profile is the profile's, not a later one that got its number. Its command line is read as paths are: a
        # profile directory whose name is not UTF-8 lost its bytes to replacement characters, never matched, and
        # was taken for gone (#942).
        base = Path(self._tmp.name)
        odd = Path(os.fsdecode(os.fsencode(str(base)) + b"/caf\xe9"))
        lock = base / "lock"
        lock.write_text("")
        cmdline = b"\0".join([b"/usr/bin/wrapper", b"--profile", os.fsencode(str(odd))]) + b"\0"
        real = Path.read_bytes

        def read_bytes(path):
            return cmdline if str(path) == "/proc/4242/cmdline" else real(path)

        with (
            mock.patch.object(profile, "_start_time", return_value=time.time()),
            mock.patch.object(profile, "_started_after", return_value=True),
            mock.patch.object(os, "readlink", return_value="/usr/bin/wrapper"),
            mock.patch.object(Path, "read_bytes", read_bytes),
        ):
            self.assertFalse(profile._reused_pid(4242, lock, odd))
            self.assertTrue(profile._reused_pid(4242, lock, base / "other"))

    def test_a_clock_step_does_not_make_a_live_engine_look_gone(self):
        # Review of #44: a wall-clock step moved the computed start time past the lock's
        # mtime, and autolock would have unmounted a profile in use.
        prof = self.make()
        engine = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--profile", str(prof.path)])
        self.addCleanup(engine.wait)
        self.addCleanup(engine.kill)
        # A real engine makes its lock after it has started, so its command line is there by then. This
        # stand-in is still in the middle of exec when Popen returns: for a moment /proc shows an empty
        # command line, which running_pid rightly takes for another process (#280, about 1 run in 100 under
        # load). Wait for the state the test is about.
        cmdline = Path(f"/proc/{engine.pid}/cmdline")
        deadline = time.monotonic() + 10
        while str(prof.path) not in os.fsdecode(cmdline.read_bytes()).split("\0"):  # as running_pid reads it
            self.assertLess(time.monotonic(), deadline, "the stand-in engine never showed its command line")
            time.sleep(0.01)
        lock = prof.path / "lock"
        os.symlink(f"127.0.0.1:+{engine.pid}", lock)
        made = time.time() - 3600  # as if the clock had stepped an hour forward since
        os.utime(lock, (made, made), follow_symlinks=False)
        self.assertEqual(prof.running_pid(), engine.pid)

    def later_process(
        self,
        exe: str,
        argv: list[str],
        profile_dir: Path,
        *,
        exe_file: str | None = None,
        forked: bool = True,
        reading_command_line: Callable[[], None] | None = None,
    ) -> bool:
        """_reused_pid for a process started after the lock, a minute ago, whose executable (/proc/<pid>/exe's target,
        and the file it is: `exe_file`, or a deleted one) and command line are these. `forked`: it was forked and ran
        no exec since (a fork server's child); an engine started from a command line was not. `reading_command_line`:
        called as /proc/<pid>/cmdline is read, before it gives the command line."""
        lock = Path(self._tmp.name) / "lock"
        lock.touch()
        os.utime(lock, (LOCK_FIXTURE_NOW - 120,) * 2)
        cmdline = b"\0".join(os.fsencode(arg) for arg in argv) + b"\0"
        real = Path.read_bytes
        real_readlink = os.readlink
        real_stat = os.stat

        def read_bytes(path):
            if str(path) != "/proc/4242/cmdline":
                return real(path)
            if reading_command_line is not None:
                reading_command_line()
            return cmdline

        def readlink(path, *args, **kwargs):
            return exe if str(path) == "/proc/4242/exe" else real_readlink(path, *args, **kwargs)

        def stat(path, *args, **kwargs):
            if str(path) == "/proc/4242/exe":
                if exe_file is None:
                    raise FileNotFoundError(path)
                return real_stat(exe_file)
            return real_stat(path, *args, **kwargs)

        with (
            mock.patch.object(profile, "_start_time", return_value=LOCK_FIXTURE_NOW - 60),
            mock.patch.object(profile, "_forked_without_exec", return_value=forked),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(os, "stat", stat),
            mock.patch.object(Path, "read_bytes", read_bytes),
        ):
            return profile._reused_pid(4242, lock, profile_dir)

    def test_an_engine_run_by_a_removed_file_named_as_a_childs_title_stays_the_engine(self):
        """#1074 review, round 3: a fork server's child's one-string title (its executable's path, then
        " -contentproc ...") was taken for a child on its own. An engine run with no argument by a file of that very
        name beside its executable, removed since, shows the same one string, and was taken for gone, which `main` never
        did with an engine's name. A child is also forked and ran no exec since (PF_FORKNOEXEC); an engine started from
        a command line ran one."""
        base = Path(self._tmp.name)
        mine = base / "mine"
        mine.mkdir()
        engine = "/usr/lib64/nulavio/nulavio-bin"
        title = [f"{engine} -contentproc -childID 3 -isForBrowser 4242 tab"]
        with self.subTest("an engine run by that removed file"):
            self.assertFalse(self.later_process(engine, title, mine, forked=False))
        with self.subTest("a fork server's child"):
            self.assertTrue(self.later_process(engine, title, mine, forked=True))
        # A child started as `<executable> -contentproc ...` (its second argument) is one whatever its flags.
        with self.subTest("a content process"):
            self.assertTrue(self.later_process(engine, [engine, "-contentproc", "4242", "tab"], mine, forked=False))
        # #1448 review: a whole title, the executable's folder there. From the executable's name to the next "/" (in
        # -greomni's value) it is one entry longer than a file's name can be (ENAMETOOLONG): no file, so a child.
        installed = base / "engine"
        installed.mkdir()
        engine = str(installed / "nulavio-bin")
        whole = " ".join(
            [
                f"{engine} -contentproc -isForBrowser -prefsHandle 0:27109 -prefMapHandle 1:301886",
                "-jsInitHandle 2:161360 -parentBuildID 20261127145149 -sandboxReporter 3 -chrootClient 4 -ipcHandle 5",
                "-initialChannelId {cba1cac4-5f0e-4d1b-9a43-2c7e8b6d1f20} -parentPid 14362",
                f"-greomni {installed}/omni.ja -appomni {installed}/browser/omni.ja -appDir {installed}/browser 2 tab",
            ]
        )
        self.assertGreater(len(os.fsencode(whole[len(str(installed)) + 1 :].split("/")[0])), 255)
        with self.subTest("a fork server's child with a whole title"):
            self.assertTrue(self.later_process(engine, [whole], mine, forked=True))
        with self.subTest("an engine run by a file of that name"):
            self.assertFalse(self.later_process(engine, [whole], mine, forked=False))

    def test_forked_without_exec_reads_the_kernels_flag(self):
        """_forked_without_exec on real processes: a process started by exec is not, its child forked with no exec is
        (as a fork server's children are), and one that cannot be read is not (it stays the engine)."""
        script = "\n".join(
            [
                "import os, sys, time",
                "pid = os.fork()",
                "if pid == 0:",
                "    time.sleep(60)",
                "    os._exit(0)",
                "print(pid, flush=True)",
                "sys.stdin.read()",
                "os.kill(pid, 9)",
            ]
        )
        parent = subprocess.Popen([sys.executable, "-I", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(parent.wait)
        self.addCleanup(parent.stdin.close)
        child = int(parent.stdout.readline())
        self.assertFalse(profile._forked_without_exec(os.getpid()))
        self.assertFalse(profile._forked_without_exec(parent.pid))
        self.assertTrue(profile._forked_without_exec(child))
        self.assertFalse(profile._forked_without_exec(2**22 + 1))  # above pid_max's limit: no such process

    def test_another_profiles_folder_that_does_not_answer_keeps_the_process_for_the_engine(self):
        """#1086: the look at the folder another process's command line names (`_another_profiles_engine`) ran in the
        command's own thread. On a network mount whose server no longer answers, opening that folder does not return,
        and `nulavio vault status` waited as long with the protection's lock held. The look runs in a thread of its own
        now, for at most LOOK_SECONDS: one that does not end in time is not another profile's engine, so the
        process is kept for this profile's engine, the safe side. While it still waits, the next look starts no thread
        and keeps the process at once; once it ends, looks answer again."""
        base = Path(self._tmp.name)
        mine, other = base / "mine", base / "other"
        mine.mkdir()
        other.mkdir()
        (other / "lock").symlink_to("127.0.0.1:+4242")  # made by the engine of that profile, the process asked about
        os.utime(other / "lock", (LOCK_FIXTURE_NOW,) * 2, follow_symlinks=False)
        engine = "/usr/lib64/nulavio/nulavio-bin"
        argv = ["nulavio-bin", "--profile", str(other)]
        self.assertTrue(self.later_process(engine, argv, mine))  # it answers: another profile's engine, a later process
        looked, answers = threading.Event(), threading.Event()
        real_open = os.open

        def hung_open(path, *args, **kwargs):
            if os.fspath(path) == str(other):
                looked.set()
                answers.wait(60)  # a hard mount whose server does not answer
            return real_open(path, *args, **kwargs)

        self.addCleanup(answers.set)
        with mock.patch.object(profile, "LOOK_SECONDS", 0.2), mock.patch.object(os, "open", hung_open):
            began = time.monotonic()
            self.assertFalse(self.later_process(engine, argv, mine))  # kept for this profile's engine
            self.assertTrue(looked.is_set())
            with mock.patch.object(profile.threading, "Thread", side_effect=AssertionError("a second look started")):
                self.assertFalse(self.later_process(engine, argv, mine))
            self.assertLess(time.monotonic() - began, 5)
            answers.set()
            profile._pending_look.join(10)
        self.assertFalse(profile._pending_look.is_alive())
        self.assertTrue(self.later_process(engine, argv, mine))

    def test_an_engine_program_on_a_mount_that_does_not_answer_keeps_the_process_for_the_engine(self):
        """#1448: two more looks ran in the command's own thread, at the engine program's own file system: whether a
        fork server's child's title, which starts with the executable's path, is a file (`_engine_child`), and, for an
        executable an update replaced, whether the file of the literal " (deleted)" name is the process's executable
        (`_executable_path`). For a program installed on a network mount whose server no longer answers, neither
        returned. Both are bounded looks now (`_bounded_look`, as the one at another profile's folder, #1086): one that
        does not end in time keeps the process for this profile's engine, the safe side; once the mount answers, they
        answer again."""
        base = Path(self._tmp.name)
        mine = base / "mine"
        mine.mkdir()
        hung = "/mnt/nas/"  # a network mount whose server does not answer
        engine = f"{hung}nulavio/nulavio-bin"
        title = [f"{engine} -contentproc -childID 3 -isForBrowser 4242 tab"]  # a fork server's child, retitled
        child = [engine, "-contentproc", "-childID", "3", "4242", "tab"]
        looked, answers = threading.Event(), threading.Event()
        real_stat, real_lstat = os.stat, os.lstat

        def hangs(real):
            def look(path, *args, **kwargs):
                if os.fspath(path).startswith(hung):
                    looked.set()
                    answers.wait(10)
                    raise FileNotFoundError(path)  # once it answers: no such file there
                return real(path, *args, **kwargs)

            return look

        self.addCleanup(answers.set)
        cases = {
            "a fork server's child's title": (engine, title),
            "a replaced executable's literal name": (f"{engine} (deleted)", child),
        }
        for name, (exe, argv) in cases.items():
            with self.subTest(name):
                looked.clear()
                answers.clear()
                with (
                    mock.patch.object(profile, "LOOK_SECONDS", 0.2),
                    mock.patch.object(os, "stat", hangs(real_stat)),
                    mock.patch.object(os, "lstat", hangs(real_lstat)),
                ):
                    began = time.monotonic()
                    self.assertFalse(self.later_process(exe, argv, mine, exe_file=engine))  # kept for the engine
                    self.assertLess(time.monotonic() - began, 5)
                    self.assertTrue(looked.is_set())
                    answers.set()
                    profile._pending_look.join(10)
                    self.assertFalse(profile._pending_look.is_alive())
                    # It answers now: a browser's child, a later process.
                    self.assertTrue(self.later_process(exe, argv, mine, exe_file=engine))

    def test_a_command_line_that_cannot_be_read_in_time_keeps_the_process_for_the_engine(self):
        """#1463: the command line (/proc/<pid>/cmdline) was read in the command's own thread. To give it, the kernel
        takes the process's mmap lock, which a process stuck on a network mount whose server no longer answers (its
        program installed there) may keep held, or wanted for writing, as long, so `vault status` could wait with the
        protection's lock held.
        It is a bounded look now (`_bounded_look`, as the looks of #1086 and #1448): one that does not end in time
        keeps the process for this profile's engine, the safe side, whatever its executable; while it still waits, the
        next read starts no thread and keeps the process at once; once it ends, the command line is read again."""
        base = Path(self._tmp.name)
        mine = base / "mine"
        mine.mkdir()
        engine = "/usr/lib64/nulavio/nulavio-bin"
        cases = {
            # Once read: a browser's child, and a program that does not name this profile, both later processes.
            "an engine's child": (engine, [engine, "-contentproc", "-childID", "3", "4242", "tab"]),
            "another program": ("/usr/bin/sleep", ["sleep", "600"]),
        }
        looked, answers = threading.Event(), threading.Event()

        def hung_read():
            looked.set()
            answers.wait(10)  # the process's mmap lock, kept while it waits on the mount

        self.addCleanup(answers.set)
        for name, (exe, argv) in cases.items():
            with self.subTest(name):
                looked.clear()
                answers.clear()
                with mock.patch.object(profile, "LOOK_SECONDS", 0.2):
                    began = time.monotonic()
                    self.assertFalse(self.later_process(exe, argv, mine, reading_command_line=hung_read))
                    self.assertTrue(looked.is_set())
                    with mock.patch.object(profile.threading, "Thread", side_effect=AssertionError("a second look")):
                        self.assertFalse(self.later_process(exe, argv, mine))  # kept at once
                    self.assertLess(time.monotonic() - began, 5)
                    answers.set()
                    profile._pending_look.join(10)
                    self.assertFalse(profile._pending_look.is_alive())
                    self.assertTrue(self.later_process(exe, argv, mine))
        # A command line that cannot be read (the process gone, another user's) keeps it too, as before, and the
        # look's thread prints nothing of it.
        refused = mock.Mock(side_effect=PermissionError("/proc/4242/cmdline"))
        printed = io.StringIO()
        with redirect_stderr(printed):
            self.assertFalse(self.later_process(*cases["another program"], mine, reading_command_line=refused))
        refused.assert_called_once_with()
        self.assertEqual(printed.getvalue(), "")

    def test_a_browser_of_another_profile_that_got_the_pid_is_not_the_engine(self):
        """#1052: a Firefox or Nulavio started after the lock was taken for this profile's engine whatever it ran, so a
        browser of another profile that got a crashed engine's PID held back an interrupted protection's undo
        (`in-use`) until it exited. It is the engine only when it may be on this profile."""
        base = Path(self._tmp.name)
        mine = base / "mine"
        other = base / "other"
        mine.mkdir()
        other.mkdir()
        (other / "lock").symlink_to("127.0.0.1:+4242")  # made by the engine of that profile, the process asked about
        # This profile's lock names the process too, and is as recent: only the comparison of the folders as files
        # tells a link to this folder, or another spelling of it, from another profile's (#1074 review).
        (mine / "lock").symlink_to("127.0.0.1:+4242")
        for folder in (mine, other):
            os.utime(folder / "lock", (LOCK_FIXTURE_NOW,) * 2, follow_symlinks=False)
        (base / "alias").symlink_to(mine)
        engine = "/usr/lib64/nulavio/nulavio-bin"
        another = {
            "--profile, another folder": ["nulavio-bin", "--profile", str(other), "--profiles-activate"],
            "-profile=, another folder": ["firefox", "-new-tab", "https://example.org/", f"-profile={other}"],
            "upper case, as the engine reads it": ["firefox", "-PROFILE", str(other)],
            # A child process (content, the fork server's) never holds a profile's lock, whatever profile it serves.
            "a content process": [engine, "-contentproc", "-childID", "3", "-isForBrowser", "4242", "tab"],
            "a fork server's child, retitled": [f"{engine} -contentproc -childID 3 -isForBrowser 4242 tab"],
        }
        for name, argv in another.items():
            with self.subTest(name):
                self.assertTrue(self.later_process(engine, argv, mine))
        # The engine after a package update replaced its executable reads as "(deleted)": still an engine.
        self.assertTrue(self.later_process(f"{engine} (deleted)", another["a content process"], mine))
        self.assertFalse(self.later_process(f"{engine} (deleted)", ["nulavio-bin"], mine))
        # The engine if it may be on this profile: it names it (by another spelling too), it names no profile (the
        # engine's start-up chooser, its default profile), or what it names cannot be told apart from this one.
        engine_of_this_one = {
            "--profile, this folder": ["nulavio-bin", "--profile", str(mine)],
            "--profile=, this folder": ["nulavio-bin", f"--profile={mine}"],
            "through a link to this folder": ["nulavio-bin", "--profile", str(base / "alias")],
            "another spelling of this folder": ["nulavio-bin", "--profile", f"{base}/./mine"],
            "no profile named": ["nulavio-bin"],
            "a profile by name": ["firefox", "-P", "work"],
            "a relative path": ["firefox", "--profile", "other"],
            "a folder that is not there": ["firefox", "--profile", str(base / "gone")],
            "a file, not a folder": ["firefox", "--profile", str(base / "lock")],
            "-profile with no value": ["firefox", "-profile", "-new-tab", "https://example.org/"],
            # The engine takes the first one: here it is this profile.
            "this folder first": ["firefox", "--profile", str(mine), "--profile", str(other)],
        }
        for name, argv in engine_of_this_one.items():
            with self.subTest(name):
                self.assertFalse(self.later_process(engine, argv, mine))
        # #1074 review: the command line alone does not tell. Another folder whose own lock does not name this process
        # (a link it was started through that leads there now, a restart onto this profile by XRE_PROFILE_PATH), and
        # an engine installed in a folder whose name holds " -contentproc ", stay this profile's engine.
        third = base / "third"
        third.mkdir()
        (third / "lock").symlink_to("127.0.0.1:+5353")
        os.utime(third / "lock", (LOCK_FIXTURE_NOW,) * 2, follow_symlinks=False)
        (base / "retargeted").symlink_to(third)
        installed = base / "my -contentproc build" / "nulavio-bin"
        installed.parent.mkdir()
        installed.touch()
        may_be_this_one = {
            "another folder whose lock names another process": ["nulavio-bin", "--profile", str(third)],
            "a link that leads elsewhere now": ["nulavio-bin", "--profile", str(base / "retargeted")],
            "another folder with no lock": ["nulavio-bin", "--profile", str(base)],
            "installed under a -contentproc folder": [str(installed), "--profile", str(mine)],
            "installed so, with no argument": [str(installed)],
        }
        for name, argv in may_be_this_one.items():
            with self.subTest(name):
                self.assertFalse(self.later_process(str(installed), argv, mine))
        # An executable whose own name ends in " (deleted)" is there: it is no engine an update replaced.
        literal = base / "firefox (deleted)"
        literal.touch()
        self.assertTrue(self.later_process(str(literal), ["firefox (deleted)"], mine, exe_file=str(literal)))
        # A process that is no engine stays another one unless it runs on this profile (audit V7, #942), as before.
        self.assertTrue(self.later_process("/usr/bin/python3", ["python3", "--profile", str(other)], mine))
        self.assertFalse(self.later_process("/usr/bin/wrapper", ["wrapper", "--profile", str(mine)], mine))

    def test_only_positive_evidence_makes_a_live_engine_another_one(self):
        """#1074 review, round 2: what made a live engine no engine of this profile was the absence of something, and
        the undo of an interrupted protection then ran under it (I9). It stays the engine now when:
        - it was run with no argument by a path holding " -contentproc " that is not its executable's path (a relative
          one, resolved in another folder; one an update removed): a fork server's child's one string starts with its
          own executable's path, as the engine starts its children by it;
        - another profile's lock names its PID but was made before it started: a stale lock of the crashed process
          that had the PID before;
        - the link its command line names leads to another folder while that folder is compared and back to this one
          when the lock is read: the lock is read in the folder that was compared;
        - another profile's lock is replaced, or its own time changes, while it is read (round 3, round 4);
        - it is a Firefox whose executable an update replaced, beside a file named "firefox (deleted)": that file is not
          its executable (compared as files).
        Any other executable is this profile's by `--profile=<folder>` too."""
        base = Path(self._tmp.name)
        mine = base / "mine"
        mine.mkdir()
        engine = "/usr/lib64/nulavio/nulavio-bin"
        installed = base / "my -contentproc build" / "nulavio-bin"
        installed.parent.mkdir()
        installed.touch()
        removed = str(base / "old -contentproc build" / "nulavio-bin")
        with self.subTest("run by a relative path"):
            self.assertFalse(self.later_process(str(installed), ["./my -contentproc build/nulavio-bin"], mine))
        with self.subTest("run by a path an update removed"):
            self.assertFalse(self.later_process(f"{removed} (deleted)", [removed], mine))
        # A fork server's child of an engine an update replaced is still a child.
        with self.subTest("a child of a replaced engine"):
            self.assertTrue(self.later_process(f"{engine} (deleted)", [f"{engine} -contentproc -childID 3 4242 tab"], mine))

        stale = base / "stale"
        stale.mkdir()
        (stale / "lock").symlink_to("127.0.0.1:+4242")
        made = LOCK_FIXTURE_NOW - 3600  # an hour ago; the process started a minute ago
        os.utime(stale / "lock", (made, made), follow_symlinks=False)
        with self.subTest("another profile's stale lock"):
            self.assertFalse(self.later_process(engine, ["nulavio-bin", "--profile", str(stale)], mine))

        (mine / "lock").symlink_to("127.0.0.1:+4242")  # this profile's engine's own lock
        elsewhere = base / "elsewhere"
        elsewhere.mkdir()
        # Its own engine's lock, as recent: this profile's lock (the PID), read with that one's time, would pass.
        (elsewhere / "lock").symlink_to("127.0.0.1:+5353")
        for folder in (mine, elsewhere):
            os.utime(folder / "lock", (LOCK_FIXTURE_NOW,) * 2, follow_symlinks=False)
        alias = base / "alias"
        alias.symlink_to(elsewhere)
        real_samefile, real_fstat = os.path.samefile, os.fstat

        def back_to_mine():
            alias.unlink()
            alias.symlink_to(mine)

        def samefile(*args):
            try:
                return real_samefile(*args)
            finally:
                back_to_mine()

        def fstat(*args):
            try:
                return real_fstat(*args)
            finally:
                back_to_mine()

        with (
            self.subTest("a link retargeted while it is read"),
            mock.patch.object(os.path, "samefile", samefile),
            mock.patch.object(os, "fstat", fstat),
        ):
            self.assertFalse(self.later_process(engine, ["nulavio-bin", "--profile", str(alias)], mine))

        # Another profile's lock replaced while it is read, just before or just after its PID is read. Neither lock
        # passes alone; the PID of one with the time of the other did, whichever was read first. A lock is made with
        # the wall clock's time, so after a step back a new one can be older than the one it replaces. One of the same
        # time, to the nanosecond, is another lock still (its inode): kept too, as any change.
        real_readlink = os.readlink
        recent = LOCK_FIXTURE_NOW
        replacements = {
            "a stale lock that names it, replaced after its PID is read": (False, ("4242", made), ("5353", recent)),
            "a recent lock, replaced before its PID is read by a stale one": (True, ("5353", recent), ("4242", made)),
            "replaced by one of the same time that names it": (True, ("5353", recent), ("4242", recent)),
        }
        for number, (name, (first, (old_pid, old_time), (new_pid, new_time))) in enumerate(replacements.items()):
            swapped = base / f"swapped-{number}"
            swapped.mkdir()
            (swapped / "lock").symlink_to(f"127.0.0.1:+{old_pid}")
            os.utime(swapped / "lock", ns=(int(old_time * 1e9),) * 2, follow_symlinks=False)
            pending = [swapped]

            def replace(folder=swapped, new_pid=new_pid, new_time=new_time, pending=pending):
                (folder / "lock.new").symlink_to(f"127.0.0.1:+{new_pid}")
                os.utime(folder / "lock.new", ns=(int(new_time * 1e9),) * 2, follow_symlinks=False)
                os.replace(folder / "lock.new", folder / "lock")
                pending.clear()

            def readlink(path, *args, first=first, replace=replace, pending=pending, **kwargs):
                if path == "lock" and pending and first:
                    replace()
                target = real_readlink(path, *args, **kwargs)
                if path == "lock" and pending:
                    replace()
                return target

            with self.subTest(name), mock.patch.object(os, "readlink", readlink):
                self.assertFalse(self.later_process(engine, ["nulavio-bin", "--profile", str(swapped)], mine))
                self.assertEqual(pending, [], "the lock was not replaced")

        # The same entry (inode) whose own time changes while it is read, from after the process started to before it
        # (#1074 round 4): the time is compared too, not only the inode. Kept.
        touched = base / "touched"
        touched.mkdir()
        (touched / "lock").symlink_to("127.0.0.1:+4242")
        os.utime(touched / "lock", ns=(int(recent * 1e9),) * 2, follow_symlinks=False)
        inode = os.lstat(touched / "lock").st_ino
        stepped = []

        def readlink_touched(path, *args, **kwargs):
            if path == "lock" and not stepped:
                os.utime(touched / "lock", ns=(int(made * 1e9),) * 2, follow_symlinks=False)
                stepped.append(path)
            return real_readlink(path, *args, **kwargs)

        with self.subTest("its time changed while it is read"), mock.patch.object(os, "readlink", readlink_touched):
            self.assertFalse(self.later_process(engine, ["nulavio-bin", "--profile", str(touched)], mine))
            self.assertEqual((stepped, os.lstat(touched / "lock").st_ino), (["lock"], inode), "the time was not changed alone")

        literal = base / "firefox (deleted)"
        literal.touch()
        replaced = base / "replaced"
        replaced.touch()
        with self.subTest("replaced, beside a file of the literal name"):
            self.assertFalse(self.later_process(str(literal), ["firefox"], mine, exe_file=str(replaced)))
        # Not an engine's name: this profile's by `--profile=` (#1074 review; already so on main for the other forms).
        with self.subTest("another name, --profile="):
            self.assertFalse(self.later_process("/opt/custom/mybrowser", ["mybrowser", f"--profile={mine}"], mine))

    def test_the_start_time_is_read_once_for_both_locks(self):
        """#1074 review: the process's start time was read once against this profile's lock and again against another
        profile's, and each reading can be off by a pause between /proc/uptime and the wall clock. A first one after
        this profile's lock and a second one before another profile's stale lock that names the PID made this
        profile's live engine that profile's. It is read once now: after this profile's lock is after that one's."""
        base = Path(self._tmp.name)
        mine, other = base / "mine", base / "other"
        mine.mkdir()
        other.mkdir()
        now = time.time()
        (mine / "lock").symlink_to("127.0.0.1:+4242")
        os.utime(mine / "lock", (now - 60, now - 60), follow_symlinks=False)  # made a second after the engine started
        (other / "lock").symlink_to("127.0.0.1:+4242")
        os.utime(other / "lock", (now - 63, now - 63), follow_symlinks=False)  # stale: before the engine started
        cmdline = b"\0".join([b"nulavio-bin", b"--profile", os.fsencode(str(other))]) + b"\0"
        real_bytes, real_readlink = Path.read_bytes, os.readlink

        def read_bytes(path):
            return cmdline if str(path) == "/proc/4242/cmdline" else real_bytes(path)

        def readlink(path, *args, **kwargs):
            return "/usr/lib64/nulavio/nulavio-bin" if str(path) == "/proc/4242/exe" else real_readlink(path, *args, **kwargs)

        with (
            # Two readings of the same start (now - 61): late by 4 s, then on time.
            mock.patch.object(profile, "_start_time", side_effect=[now - 57, now - 61]),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(Path, "read_bytes", read_bytes),
        ):
            self.assertFalse(profile._reused_pid(4242, mine / "lock", mine))

    def test_another_profiles_folder_is_told_from_the_held_folder_not_from_ps_path(self):
        """#1496 review: with a handle on the profile folder (`vault lock --force`'s, whose mount the lock checked),
        the folder another process's command line names was still compared with the profile folder by its path
        (os.stat(profile_dir)). Something put at that path after the look (here a link to the other folder; a cover
        mounted over a folder above it does the same) made the two the same file: the process was kept for this
        profile's engine, and --force could signal it. It is now compared with the held folder."""
        base = Path(self._tmp.name)
        mine, other, aside = base / "mine", base / "other", base / "checked"
        mine.mkdir()
        other.mkdir()
        now = time.time()
        (mine / "lock").symlink_to("127.0.0.1:+4242")
        os.utime(mine / "lock", (now - 120, now - 120), follow_symlinks=False)  # before the process started
        (other / "lock").symlink_to("127.0.0.1:+4242")
        os.utime(other / "lock", (now - 60, now - 60), follow_symlinks=False)  # made by that process
        cmdline = b"\0".join([b"nulavio-bin", b"--profile", os.fsencode(str(other))]) + b"\0"
        real_bytes, real_readlink = Path.read_bytes, os.readlink

        def read_bytes(path):
            return cmdline if str(path) == "/proc/4242/cmdline" else real_bytes(path)

        def readlink(path, *args, **kwargs):
            return "/usr/lib64/nulavio/nulavio-bin" if str(path) == "/proc/4242/exe" else real_readlink(path, *args, **kwargs)

        held = os.open(mine, os.O_PATH | os.O_DIRECTORY)
        self.addCleanup(os.close, held)
        mine.rename(aside)  # after the look: the checked folder moved aside, and P's path leads to the other folder
        mine.symlink_to(other)
        with (
            mock.patch.object(profile, "_start_time", return_value=now - 61),
            mock.patch.object(os, "readlink", readlink),
            mock.patch.object(Path, "read_bytes", read_bytes),
        ):
            self.assertTrue(profile._reused_pid(4242, mine / "lock", mine, held))  # another profile's engine

    def wait_for_state(self, pid: int, state: str, threads: int) -> None:
        """Waits until /proc shows `pid` in that state with that many threads (it gets there on its own)."""
        deadline = time.monotonic() + 10
        while True:
            # Read as bytes: the process's own name need not be UTF-8; what follows it is ASCII (field 3 first).
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].decode("ascii").split()
            if (fields[0], int(fields[17])) == (state, threads):  # the state, and the thread count (field 20)
                return
            self.assertLess(time.monotonic(), deadline, f"pid {pid} never reached {state} with {threads} threads")
            time.sleep(0.01)

    def test_a_crashed_engine_not_reaped_yet_is_gone(self):
        """#1052: an engine that exited and that its parent has not reaped yet (a zombie) is still in /proc and still
        answers kill(pid, 0); it started before its lock, so it read as the profile's engine, and an interrupted
        protection's undo waited (`in-use`) until it was reaped. It holds nothing: read as gone."""
        prof = self.make()
        engine = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys; sys.stdin.read()", "--profile", str(prof.path)], stdin=subprocess.PIPE
        )
        self.addCleanup(engine.wait)
        self.addCleanup(engine.kill)
        self.wait_for_state(engine.pid, "S", 1)
        lock = prof.path / "lock"
        os.symlink(f"127.0.0.1:+{engine.pid}", lock)  # made after the engine started, as an engine makes it
        made = time.time() + 5  # past the start time whatever the clock's rounding
        os.utime(lock, (made, made), follow_symlinks=False)
        self.assertEqual(prof.running_pid(), engine.pid)
        engine.stdin.close()  # it exits; nobody reaps it until engine.wait()
        self.wait_for_state(engine.pid, "Z", 1)
        self.assertIsNone(prof.running_pid())
        self.assertIsNone(prof.running_pid(strict=True))

    def test_an_engine_whose_first_thread_ended_while_others_run_is_not_gone(self):
        """#1052: a thread-group leader that ended while other threads of its process still run shows Z too; that
        process is not gone, and is still the profile's engine."""
        prof = self.make()
        script = (
            "import ctypes, sys, threading\n"
            "threading.Thread(target=sys.stdin.read).start()\n"
            "ctypes.CDLL(None).pthread_exit(None)\n"  # only the first thread ends; the reader keeps the process alive
        )
        engine = subprocess.Popen([sys.executable, "-I", "-c", script, "--profile", str(prof.path)], stdin=subprocess.PIPE)
        self.addCleanup(engine.wait)
        self.addCleanup(engine.kill)
        self.wait_for_state(engine.pid, "Z", 2)
        lock = prof.path / "lock"
        os.symlink(f"127.0.0.1:+{engine.pid}", lock)
        made = time.time() + 5
        os.utime(lock, (made, made), follow_symlinks=False)
        self.assertEqual(prof.running_pid(), engine.pid)
        engine.stdin.close()  # the last thread ends: the process is gone, a zombie until it is reaped
        self.wait_for_state(engine.pid, "Z", 1)
        self.assertIsNone(prof.running_pid())

    def test_start_page_says_what_is_true_of_the_engine_in_use(self):
        """Audit 2026-11 P-01: the page is static, so the launcher fills in what depends on the engine."""
        prof = self.make()
        unmodified = ("sem modificações", "unmodified")
        development = ("build de desenvolvimento", "development build")
        for engine, patched, key in (("Nulavio 160.0", True, "F"), ("Mozilla Firefox 152.0.1", False, "A"),
                                     ("Mozilla Firefox 159.0", False, "F"), ("unknown engine", False, "A"),
                                     # A version that does not end in a digit: a nightly, an ESR, a package release.
                                     ("Nulavio 160.0a1", True, "F"), ("Mozilla Firefox 159.0esr", False, "F"),
                                     ("Mozilla Firefox 140.5.0esr", False, "A"), ("Nulavio 160.0-0.3", True, "F")):  # fmt: skip
            with self.subTest(engine=engine):
                profile.prepare_for_launch(prof, {"engine": engine})
                page = (prof.startpage_dir / "index.html").read_text(encoding="utf-8")
                # The Nulavio build carries patches: nothing on its page calls the engine unmodified, and a
                # release is not called a development build. Distribution Firefox is unmodified, and says so.
                self.assertEqual(any(word in page for word in unmodified), not patched, page)
                self.assertFalse(any(word in page for word in development), page)
                self.assertIn("Mozilla", page)  # the engine's origin and the "not affiliated" line stay
                # The add-ons shortcut is the engine's own (159 moved it from Ctrl+Shift+A to Ctrl+Shift+F).
                self.assertIn(f"<kbd>Ctrl</kbd> <kbd>Shift</kbd> <kbd>{key}</kbd></span></li>\n        </ul>", page)
                self.assertNotIn("{{", page)
        strings = json.loads((profile.paths.repo_root() / "browser" / "startpage" / "strings.json").read_text(encoding="utf-8"))
        for language, values in strings.items():
            with self.subTest(language=language):
                self.assertFalse(any(word in values["T_ENGINE_NOTE_NULAVIO"] for word in development))
                self.assertFalse(any(word in values["T_FOOTER_NULAVIO"] for word in unmodified))

    def test_running_profile_is_protected(self):
        prof = self.make()
        os.symlink(f"127.0.0.1:+{os.getpid()}", prof.path / "lock")
        self.assertEqual(prof.running_pid(), os.getpid())
        with self.assertRaises(profile.ProfileInUse):
            profile.prepare_for_launch(prof, {})
        with self.assertRaises(profile.ProfileInUse):
            profile.delete(prof)
        os.unlink(prof.path / "lock")
        os.symlink("127.0.0.1:+999999999", prof.path / "lock")
        self.assertIsNone(prof.running_pid(), "stale lock after a crash must not block")

    # -- the engine's own lock on .parentlock (#1083) ----------------------------------------------------------------

    def hold_parentlock(self, folder: Path, *args: str, take: str = "fcntl.lockf(fd, fcntl.LOCK_EX)") -> subprocess.Popen:
        """A stand-in engine: a child process that takes the fcntl lock of `folder`'s `.parentlock` (F_SETLK, as
        nsProfileLock::LockWithFcntl does; not flock, which F_GETLK does not see) and holds it until its stdin closes.
        A child, since F_GETLK never reports the asking process's own lock. `args` follow on its command line. `take`
        is the statement that takes it, on `fd`: another one makes a stand-in for another tool's lock."""
        script = (
            "import fcntl, os, struct, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            f"{take}\n"
            "print('held', flush=True)\n"
            "sys.stdin.read()\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", script, str(folder / ".parentlock"), *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.stdin.close)
        self.assertEqual(child.stdout.readline(), "held\n")
        return child

    def lock_naming(self, prof: profile.Profile, pid: int, *, made: float) -> Path:
        lock = prof.path / "lock"
        lock.unlink(missing_ok=True)
        os.symlink(f"127.0.0.1:+{pid}", lock)
        os.utime(lock, (made, made), follow_symlinks=False)
        return lock

    def test_a_lock_whose_parentlock_nobody_holds_names_no_engine(self):
        """#1083: a crashed engine's lock whose PID went to a process that reads as the profile's engine from /proc (a
        browser on its default profile, or, here, one whose command line names the folder and that started before the
        lock) was taken for the engine, so an interrupted protection's undo answered `in-use` until it exited. Nobody
        holds the folder's .parentlock, which every engine holds for its whole session: no engine, whatever the
        process. Another user's process (PID 1, which os.kill may not signal) is none either."""
        prof = self.make()
        stand_in = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys; sys.stdin.read()", "--profile", str(prof.path)], stdin=subprocess.PIPE
        )
        self.addCleanup(stand_in.wait)
        self.addCleanup(stand_in.stdin.close)
        cmdline = Path(f"/proc/{stand_in.pid}/cmdline")
        deadline = time.monotonic() + 10
        while str(prof.path) not in os.fsdecode(cmdline.read_bytes()).split("\0"):  # past exec (#280)
            self.assertLess(time.monotonic(), deadline, "the stand-in never showed its command line")
            time.sleep(0.01)
        self.lock_naming(prof, stand_in.pid, made=time.time() + 5)  # made after it started, as by its engine
        self.assertEqual(prof.running_pid(), stand_in.pid)  # no .parentlock: read from /proc, as before
        (prof.path / ".parentlock").touch(0o600)  # left by the engine that crashed, and held by nobody now
        self.assertIsNone(prof.running_pid())
        self.assertIsNone(prof.running_pid(strict=True))
        self.lock_naming(prof, 1, made=time.time())
        self.assertIsNone(prof.running_pid())

    def test_a_held_parentlock_is_the_engine_whatever_its_command_line(self):
        """#1083: an engine whose executable has another name (a renamed build, or `firefox (deleted)`, a link to a
        replaced executable) and that started after its lock by the wall clock (a forward step) was taken for a later
        process unless its command line named the folder exactly as the launcher spells it. It holds the folder's
        .parentlock: it is the engine, whatever its name or its spelling of the folder (`P/.` here)."""
        prof = self.make()
        engine = self.hold_parentlock(prof.path, "--profile", f"{prof.path}/.")
        self.lock_naming(prof, engine.pid, made=time.time() - 3600)  # the clock stepped an hour forward since
        with mock.patch.object(profile, "_reused_pid", side_effect=AssertionError("read from /proc")):
            self.assertEqual(prof.running_pid(), engine.pid)
            self.assertEqual(prof.running_pid(strict=True), engine.pid)
        engine.stdin.close()  # the engine is gone, its lock link left behind (a crash)
        engine.wait(10)
        self.assertIsNone(prof.running_pid())

    def test_a_held_parentlock_gives_its_holder_not_a_stale_links_pid(self):
        """#1083: the lock link names a crashed engine's PID, now another process's (this one, which started before the
        link was made, so /proc reads it as the profile's), and a later engine holds .parentlock (it takes that lock
        before it replaces the link). The PID given is the holder's, as the kernel reports it: never the unrelated
        process, which `nulavio vault lock --force` would signal (audit V7; `--force` itself signals only a holder the
        link names: test_force_lock_signals_only_a_holder_the_lock_link_names)."""
        prof = self.make()
        engine = self.hold_parentlock(prof.path)
        self.lock_naming(prof, os.getpid(), made=time.time() + 5)
        self.assertEqual(prof.running_pid(), engine.pid)

    def test_a_holder_in_another_pid_namespace_keeps_the_links_pid(self):
        """#1083: F_GETLK gives 0 for a holder in a PID namespace this process cannot see (a sandbox; measured with
        unshare on a real engine 161, on a folder and on a gocryptfs volume). The lock is held, so an engine is there:
        the PID is the link's, never None."""
        prof = self.make()
        (prof.path / ".parentlock").touch(0o600)
        self.lock_naming(prof, 999999999, made=time.time())  # no such process here

        def getlk(fd, command, arg):
            self.assertEqual(command, profile.fcntl.F_GETLK)
            return struct.pack("hhqqi", profile.fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0).ljust(len(arg), b"\0")

        with mock.patch.object(profile.fcntl, "fcntl", getlk):
            self.assertEqual(prof.running_pid(), 999999999)

    def test_a_strict_look_sees_an_engine_that_holds_parentlock_before_its_link(self):
        """#1168: an engine takes its .parentlock lock before it makes its lock link (nsProfileLock::Lock), so one
        started outside the launcher has the profile with no link for a moment. running_pid() returned None as soon as
        the link was missing, and an interrupted protection's undo (strict) removed P under it. A strict look now gives
        the holder; any other lock held there with no link is a lock that cannot be read (EBUSY). A look that is not
        strict, and one with nothing held, are unchanged."""
        prof = self.make()
        self.assertFalse(os.path.lexists(prof.path / "lock"))
        engine = self.hold_parentlock(prof.path)
        self.assertEqual(prof.running_pid(strict=True), engine.pid)
        self.assertIsNone(prof.running_pid())  # not strict: as before
        engine.stdin.close()
        engine.wait(10)
        self.assertIsNone(prof.running_pid(strict=True))  # free, no link: no engine
        ofd = "fcntl.fcntl(fd, fcntl.F_OFD_SETLK, struct.pack('hhqqi', fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0).ljust(64, b'\\0'))"
        tool = self.hold_parentlock(prof.path, take=ofd)  # a lock whose holder the kernel does not name
        try:
            with self.assertRaises(OSError) as caught:
                prof.running_pid(strict=True)
            self.assertEqual(caught.exception.errno, errno.EBUSY)
            self.assertIsNone(prof.running_pid())
        finally:
            tool.stdin.close()
            tool.wait(10)

        def getlk(fd, command, arg):  # a holder in a PID namespace this process cannot see: PID 0
            return struct.pack("hhqqi", profile.fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0).ljust(len(arg), b"\0")

        with mock.patch.object(profile.fcntl, "fcntl", getlk), self.assertRaises(OSError) as caught:
            prof.running_pid(strict=True)
        self.assertEqual(caught.exception.errno, errno.EBUSY)

    def test_an_engine_lock_that_cannot_be_read_falls_back_to_proc(self):
        """#1083: when .parentlock cannot answer (no POSIX locks on that file system: F_GETLK fails; or it is not a
        file), the PID's process is read from /proc as before, never taken for no engine."""
        prof = self.make()
        lock = self.lock_naming(prof, os.getpid(), made=time.time() + 5)  # read from /proc: the engine
        (prof.path / ".parentlock").touch(0o600)
        with mock.patch.object(profile.fcntl, "fcntl", side_effect=OSError(errno.ENOLCK, "no locks")):
            self.assertEqual(prof.running_pid(), os.getpid())
            # Made before this process started, however long it has run (#1142 review, round 2): a later one.
            os.utime(lock, (profile._start_time(os.getpid()) - 60,) * 2, follow_symlinks=False)
            self.assertIsNone(prof.running_pid())
        os.utime(lock, (time.time() + 5,) * 2, follow_symlinks=False)
        (prof.path / ".parentlock").unlink()
        for kind, make in (("a folder", lambda p: p.mkdir()), ("a fifo", os.mkfifo), ("a link", lambda p: p.symlink_to("x"))):
            with self.subTest(kind):
                make(prof.path / ".parentlock")
                self.assertEqual(prof.running_pid(), os.getpid())
                with contextlib.suppress(IsADirectoryError):
                    (prof.path / ".parentlock").unlink()
                with contextlib.suppress(FileNotFoundError):
                    (prof.path / ".parentlock").rmdir()

    def test_another_profiles_engine_reads_that_folders_engine_lock(self):
        """#1083 (second comment): the process is another profile's engine when it holds that folder's .parentlock,
        whatever that folder's lock link's time says (it may be older than the process by a clock step), and is not
        when nobody holds it (a stale link there that names its PID)."""
        base = Path(self._tmp.name)
        mine, other = base / "mine", base / "other"
        mine.mkdir()
        other.mkdir()
        engine = self.hold_parentlock(other)
        started = profile._start_time(engine.pid)
        (other / "lock").symlink_to(f"127.0.0.1:+{engine.pid}")
        os.utime(other / "lock", (started - 3600,) * 2, follow_symlinks=False)  # older than the process
        argv = ["nulavio-bin", "--profile", str(other)]
        self.assertTrue(profile._another_profiles_engine(argv, mine, engine.pid, started))
        self.assertFalse(profile._another_profiles_engine(argv, mine, os.getpid(), started))  # held by another
        engine.stdin.close()
        engine.wait(10)
        os.utime(other / "lock", (started + 1,) * 2, follow_symlinks=False)  # by its time, made by that process
        self.assertFalse(profile._another_profiles_engine(argv, mine, engine.pid, started))
        (other / ".parentlock").unlink()  # no engine lock there: its link's PID and time, as before
        self.assertTrue(profile._another_profiles_engine(argv, mine, engine.pid, started))

    def test_a_lock_that_is_not_the_engines_falls_back_to_proc(self):
        """#1142 review: a lock on .parentlock that is not the one the engine takes (a write lock over the whole file,
        a POSIX one) does not name this folder's engine: a read lock or one on part of the file (another tool's), an
        open-file-description lock (whose holder F_GETLK gives as -1), or the lock of another folder's engine on a
        .parentlock hard-linked from there (a profile copied with `cp -al`). With a link left by a crash that names a
        dead PID, the launcher read the tool's PID (which `vault lock --force` would signal), or the link's dead one,
        or the other folder's engine's: the PID's process is read from /proc instead, as on main. Any lock held there
        is still one for storage's bare-folder check, which only asks whether one is held."""
        from nulavio_launcher.vault import storage

        prof = self.make()
        self.lock_naming(prof, 999999999, made=time.time())  # a crashed engine's link: no such process here
        ofd = "fcntl.fcntl(fd, fcntl.F_OFD_SETLK, struct.pack('hhqqi', fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0).ljust(64, b'\\0'))"
        for kind, take in (
            ("a read lock", "fcntl.lockf(fd, fcntl.LOCK_SH)"),
            ("a write lock on part of the file", "fcntl.lockf(fd, fcntl.LOCK_EX, 1, 0)"),
            ("an open-file-description lock", ofd),
        ):
            with self.subTest(kind):
                tool = self.hold_parentlock(prof.path, take=take)
                folder = os.open(prof.path, os.O_PATH | os.O_DIRECTORY)
                try:
                    self.assertIsNone(prof.running_pid())
                    self.assertIsNone(prof.running_pid(strict=True))
                    self.assertEqual(profile.parentlock_holder(folder), (True, None))
                    self.assertTrue(storage._engine_in_bare(folder))
                finally:
                    os.close(folder)
                    tool.stdin.close()  # the next stand-in waits for this lock otherwise
                    tool.wait(10)
        other = Path(self._tmp.name) / "copied-from"
        other.mkdir()
        (prof.path / ".parentlock").unlink()
        (other / ".parentlock").touch(0o600)
        os.link(other / ".parentlock", prof.path / ".parentlock")
        self.assertIsNone(prof.running_pid())  # free: no engine in either folder
        self.hold_parentlock(other)  # the other folder's engine
        self.assertIsNone(prof.running_pid())
        self.lock_naming(prof, os.getpid(), made=time.time() + 5)  # read from /proc: the engine, as on main
        self.assertEqual(prof.running_pid(), os.getpid())

    def test_another_profiles_engine_needs_no_link_when_its_lock_is_held(self):
        """#1142 review: an engine starting on another profile holds that folder's .parentlock before it makes its lock
        link there. The kernel's answer settled it only once the link could be read: with none yet, the process was
        taken for this profile's engine, and an interrupted protection's undo answered `in-use`."""
        base = Path(self._tmp.name)
        mine, other = base / "mine", base / "other"
        mine.mkdir()
        other.mkdir()
        engine = self.hold_parentlock(other)
        started = profile._start_time(engine.pid)
        argv = ["nulavio-bin", "--profile", str(other)]
        self.assertTrue(profile._another_profiles_engine(argv, mine, engine.pid, started))
        self.assertFalse(profile._another_profiles_engine(argv, mine, os.getpid(), started))
        engine.stdin.close()
        engine.wait(10)
        self.assertFalse(profile._another_profiles_engine(argv, mine, engine.pid, started))  # free, no link: not

    def test_force_lock_signals_only_a_holder_the_lock_link_names(self):
        """#1142 review, round 2: a crash left the lock link naming a dead PID, and another tool holds a lock of the
        engine's shape on .parentlock (a maintenance script keeping browsers off the profile). `running_pid()` gives the
        holder (the profile is in use), and `vault lock --force` sent it SIGTERM. It now signals only a holder the
        engine's own link names too, and refuses otherwise, signalling nothing; an engine whose link names it is still
        closed."""
        from nulavio_launcher.vault import profiles

        prof = self.make()
        box = mock.Mock()
        box.mountpoint = prof.path  # the folder the lock holds a handle on and reads the engine's lock through (#1496)
        box.mounted.return_value = True
        # The volume's row at P, and nothing hides P (#992): a look with no row at P goes by the bare folder's rule
        # (#1496 review), which this stand-in box, mounted with no row, is not about.
        box._look_at_mountpoint.return_value = storage.MountLook([VOLUME_ROW], None, None)
        tool = self.hold_parentlock(prof.path)
        self.lock_naming(prof, 999999999, made=time.time())  # the crashed engine's link: no such process here
        self.assertEqual(prof.running_pid(), tool.pid)  # in use
        with (
            mock.patch.object(profiles, "_container", return_value=(box, False)),
            mock.patch.object(profiles, "_plain", return_value=False),
        ):
            with self.assertRaisesRegex(profile.ProfileInUse, "not signalled"):
                profiles.lock(prof, force=True, wait=2)
            self.assertIsNone(tool.poll(), "the tool was signalled")
            box.unmount.assert_not_called()
            self.lock_naming(prof, tool.pid, made=time.time())  # the engine's link names it: the engine
            profiles.lock(prof, force=True, wait=10)
            self.assertEqual(tool.wait(10), -signal.SIGTERM)
            box.unmount.assert_called_once_with(strict=True, unless=None)

    def force_lock(self, prof: profile.Profile, **kwargs) -> mock.Mock:
        from nulavio_launcher.vault import profiles

        box = mock.Mock()
        box.mountpoint = prof.path  # the folder the lock holds a handle on and reads the engine's lock through (#1496)
        box.mounted.return_value = True
        # The volume's row at P, and nothing hides P (#992): a look with no row at P goes by the bare folder's rule
        # (#1496 review), which this stand-in box, mounted with no row, is not about.
        box._look_at_mountpoint.return_value = storage.MountLook([VOLUME_ROW], None, None)
        with (
            mock.patch.object(profiles, "_container", return_value=(box, False)),
            mock.patch.object(profiles, "_plain", return_value=False),
        ):
            profiles.lock(prof, force=True, **kwargs)
        return box

    def test_force_lock_does_not_signal_a_later_process_with_the_links_pid(self):
        """#1142 review, round 3: a later process got the crashed engine's PID and holds a lock of the engine's shape
        (a maintenance script keeping browsers off the profile). The link names its PID too, so `vault lock --force`
        sent it SIGTERM, where `main`'s /proc reading took it for a later process and signalled nothing. It started
        after the link was made and its command line does not name the profile: it is not signalled, the profile
        stays in use and nothing is unmounted."""
        prof = self.make()
        tool = self.hold_parentlock(prof.path)
        self.lock_naming(prof, tool.pid, made=time.time() - 3600)  # the crashed engine's link, older than the tool
        self.assertEqual(prof.running_pid(), tool.pid)  # in use
        with self.assertRaisesRegex(profile.ProfileInUse, "not signalled") as ctx:
            self.force_lock(prof, wait=2)
        self.assertIsNone(tool.poll(), "the tool was signalled")
        self.assertIn(str(tool.pid), str(ctx.exception))

    def test_force_lock_locks_a_profile_whose_engine_exits_while_it_is_looked_at(self):
        """#1142 review, round 3: the engine removes its link before it lets its lock go. A `vault lock --force` that
        saw the holder and then no link refused ("not signalled") and left the volume mounted, where `main` signalled
        the exiting engine and locked. The profile is looked at once more: no engine any more, so it is locked and
        nothing is signalled."""
        prof = self.make()
        engine = self.hold_parentlock(prof.path, "--profile", str(prof.path))
        self.lock_naming(prof, engine.pid, made=time.time())
        real = profile.Profile.running_pid
        looks = []

        def running_pid(this, *args, **kwargs):
            found = real(this, *args, **kwargs)
            looks.append(found)
            if len(looks) == 1:  # the engine ends right after the first look: its link first
                (prof.path / "lock").unlink()
                engine.stdin.close()
            return found

        with mock.patch.object(profile.Profile, "running_pid", running_pid), mock.patch.object(os, "kill") as kill:
            box = self.force_lock(prof, wait=2)
        self.assertEqual(looks[:2], [engine.pid, None])
        kill.assert_not_called()
        box.unmount.assert_called_once_with(strict=True, unless=None)

    def test_the_link_and_the_engine_lock_are_read_in_the_same_folder(self):
        """#1142 review, round 3: `running_pid()` read the link by P's path and then opened P again for the engine's
        lock, so a folder moved to P in between (by another process of the user) paired this folder's link, naming its
        live engine, with that folder's free `.parentlock`: no engine, and an interrupted protection's undo could
        remove the folder its engine still uses once it is back. `main` read the link's PID from /proc and kept it.
        Both are read through one handle on the folder now."""
        prof = self.make()
        replacement = prof.path.parent / "replacement"
        replacement.mkdir()
        (replacement / ".parentlock").write_bytes(b"")  # free
        engine = self.hold_parentlock(prof.path, "--profile", str(prof.path))
        self.lock_naming(prof, engine.pid, made=time.time())
        real = os.readlink
        moved = []

        def readlink(path, *args, **kwargs):
            target = real(path, *args, **kwargs)
            if not moved and os.fspath(path).endswith("lock") and not os.fspath(path).startswith("/proc/"):
                moved.append(True)  # right after the link is read, the replacement is put at P
                os.rename(prof.path, prof.path.with_name("moved"))
                os.rename(replacement, prof.path)
            return target

        with mock.patch.object(os, "readlink", readlink):
            found = prof.running_pid()
        os.rename(prof.path, replacement)
        os.rename(prof.path.with_name("moved"), prof.path)
        self.assertEqual(moved, [True])
        self.assertEqual(found, engine.pid)
        self.assertEqual(prof.running_pid(), engine.pid)

    def test_delete_only_inside_profiles_root(self):
        prof = self.make("temp")
        profile.delete(prof)
        self.assertFalse(prof.path.exists())
        self.assertTrue(paths.profiles_root().exists())

    def test_delete_of_a_profile_folder_that_is_a_link_loop_deletes_nothing(self):
        # #1372, the audit of the resolves of P: delete() resolves P only after P.exists(), which is False for a link
        # loop on every Python (3.11 and 3.12 take ELOOP for "not there", 3.13 and later any OSError), so the loop never
        # reaches that resolve, faked here to raise as 3.11 and 3.12 do, and nothing is deleted.
        paths.profiles_root().mkdir(parents=True, exist_ok=True)
        prof = profile.get("work")
        prof.path.symlink_to(prof.path.name)  # P -> P
        real_resolve = Path.resolve

        def resolve(target, *args, **kwargs):
            if target == prof.path:
                raise RuntimeError(f"Symlink loop from {str(target)!r}")
            return real_resolve(target, *args, **kwargs)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve), self.assertRaises(profile.ProfileError):
            profile.delete(prof)
        self.assertTrue(prof.path.is_symlink())
        self.assertTrue(paths.profiles_root().is_dir())


class GuardAtLaunchTest(TempHome):
    """#704: `nulavio run` audits the prefs the engine loads, after the launcher has written prefs.js and user.js."""

    WEAK = 'user_pref("security.sandbox.content.level", 0);\n'  # critical for the Guard; no baseline pref
    PROTECTIVE = 'user_pref("security.sandbox.content.level", 4);\n'

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prof.path.joinpath("prefs.js").write_text(self.WEAK)
        self.prof.path.joinpath("user.js").write_text(self.PROTECTIVE)

    def run_cli(self, *extra: str) -> tuple[int, str]:
        eng = engine_mod.Engine(path=self.home / "engine" / "nulavio", version="160.0.1", vendor="Nulavio")
        err = io.StringIO()
        with (
            mock.patch.object(engine_mod, "find_engine", return_value=eng),
            mock.patch.object(engine_mod, "check_supported"),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            code = cli.main(["run", "--dry-run", "--profile", "work", *extra])
        return code, err.getvalue()

    def test_a_protective_user_js_line_the_launcher_replaces_does_not_hide_a_weakened_value(self):
        code, said = self.run_cli()
        self.assertEqual(code, 3, said)
        self.assertIn("guard [critical] security.sandbox.content.level=0", said)
        self.assertIn("refusing to start", said)
        # The line the audit would have counted is gone: the engine is given the value from prefs.js.
        self.assertNotIn("security.sandbox.content.level", prefs.read_user_prefs(self.prof.path / "user.js"))

    def test_the_audited_value_is_the_one_the_engine_is_given(self):
        code, said = self.run_cli("--allow-weakened")
        self.assertEqual(code, 0, said)
        loaded = prefs.effective_user_prefs(self.prof.path)  # prefs.js with user.js over it, as the engine reads them
        self.assertEqual(loaded["security.sandbox.content.level"], 0)
        self.assertIn(f"security.sandbox.content.level={loaded['security.sandbox.content.level']!r}", said)
        self.assertEqual(
            [(f.pref, f.actual) for f in guard.audit(self.prof.path) if f.severity == "critical"],
            [("security.sandbox.content.level", 0)],
        )

    def test_a_pref_the_launcher_appends_to_prefs_js_is_audited(self):
        self.prof.path.joinpath("prefs.js").write_text("")
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"xpinstall.signatures.required": False}
        self.prof.save_settings(settings)
        code, said = self.run_cli()
        self.assertEqual(code, 3, said)
        self.assertIn("guard [critical] xpinstall.signatures.required=False", said)

    def test_a_user_js_the_audit_refused_still_stops_the_start(self):
        # The launcher replaces user.js before the audit: one that is not the person's own regular file is refused
        # first, as the audit refused it before the order changed, and is left as it was.
        elsewhere = self.home / "elsewhere.js"
        elsewhere.write_text(self.PROTECTIVE)
        self.prof.path.joinpath("prefs.js").write_text("")
        user_js = self.prof.path / "user.js"
        for make, reason in ((lambda: os.symlink(elsewhere, user_js), "symlink"), (lambda: os.mkfifo(user_js), "regular")):
            with self.subTest(reason):
                user_js.unlink()
                make()
                code, said = self.run_cli()
                self.assertEqual(code, 1, said)
                self.assertIn(reason, said)
                self.assertFalse(user_js.is_file() and not user_js.is_symlink(), "user.js was replaced")
        self.assertEqual(elsewhere.read_text(), self.PROTECTIVE)

    def test_a_malformed_profile_file_is_reported_not_a_traceback(self):
        # Preparing now comes before the audit: a file it cannot read ends the start with a message, not a crash.
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"browser.startup.page": 1}
        self.prof.save_settings(settings)
        self.prof.path.joinpath("prefs.js").write_bytes(b'user_pref("a", "\xff");\n' + self.WEAK.encode())
        code, said = self.run_cli()
        self.assertEqual(code, 1, said)
        self.assertIn("prefs.js", said)
        for broken in ('{"schema": ', "null", "[]", '"settings"'):
            with self.subTest(broken):
                paths.write_private_file(self.prof.settings_path, broken)
                code, said = self.run_cli()
                self.assertEqual(code, 1, said)
                self.assertIn("settings", said)

    def test_an_extension_registry_of_the_wrong_shape_does_not_stop_the_audit(self):
        for registry in (
            "[]",
            '{"addons": null}',
            '{"addons": {"id": "x"}}',
            '{"addons": [null, 3, "x"]}',
            '{"addons": [{"type": "extension", "location": "app-profile"}]}',
            '{"addons": [{"id": 7, "type": "extension", "location": "app-profile"}]}',
            '{"addons": [{"id": "x@y", "type": "extension", "location": "app-profile", "defaultLocale": "x"}]}',
        ):
            with self.subTest(registry):
                self.prof.path.joinpath("extensions.json").write_text(registry)
                code, said = self.run_cli()
                self.assertEqual(code, 3, said)
                self.assertIn("guard [critical] security.sandbox.content.level=0", said)

    def test_a_profile_that_closes_during_the_open_profile_audit_is_prepared_and_audited(self):
        # The engine exits while its profile is being audited: the start is a fresh one, not a forward.
        calls = iter([os.getpid()])
        with mock.patch.object(profile.Profile, "running_pid", lambda _self: next(calls, None)):
            code, said = self.run_cli()
        self.assertEqual(code, 3, said)  # prepared: the protective user.js line is gone, the weakened value counts
        self.assertIn("guard [critical] security.sandbox.content.level=0", said)

    def test_a_profile_that_closes_during_an_open_profile_audit_that_refused_it_is_prepared(self):
        # #805: the open-profile audit finds a critical user.js line, and the engine exits during it. Preparing
        # replaces that user.js, so the start is not refused on it: the stopped-profile audit decides.
        self.prof.path.joinpath("prefs.js").write_text("")
        self.prof.path.joinpath("user.js").write_text(self.WEAK)
        calls = iter([os.getpid()])
        with mock.patch.object(profile.Profile, "running_pid", lambda _self: next(calls, None)):
            code, said = self.run_cli()
        self.assertEqual(code, 0, said)
        self.assertNotIn("refusing to start", said)
        self.assertNotIn("security.sandbox.content.level", said)
        self.assertNotIn("security.sandbox.content.level", prefs.read_user_prefs(self.prof.path / "user.js"))

    def test_confinement_is_set_up_only_after_the_guard_allows_the_start(self):
        for effect in (lambda command, **_: command, confine.ConfineError("not starting: no bubblewrap")):
            with self.subTest(effect), mock.patch.object(confine, "wrap", side_effect=effect) as wrap:
                code, said = self.run_cli("--confined")
                self.assertEqual(code, 3, said)
                self.assertIn("refusing to start", said)
                wrap.assert_not_called()
        with mock.patch.object(confine, "wrap", side_effect=lambda command, **_: command) as wrap:
            code, said = self.run_cli("--confined", "--allow-weakened")
        self.assertEqual(code, 0, said)
        wrap.assert_called_once()
        self.prof.path.joinpath("user.js").write_text(self.PROTECTIVE)
        os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
        with mock.patch.object(confine, "wrap") as wrap:
            code, said = self.run_cli("--confined")
        self.assertEqual(code, 1, said)  # an open profile: audited, then refused as already open
        self.assertIn("already open", said)
        wrap.assert_not_called()

    def test_a_profile_opened_while_the_start_is_checked_is_not_started_again(self):
        # Preparing checked the lock; the audit and the confinement come after it. A profile another start opened
        # meanwhile is refused as in use, as preparing refused it when it came last.
        self.prof.path.joinpath("prefs.js").write_text("")

        def open_it(command, **_):
            os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
            return command

        for extra, patch in ((("--confined",), mock.patch.object(confine, "wrap", side_effect=open_it)),
                             ((), mock.patch.object(cli, "_guard_allows", side_effect=lambda *_: open_it(True)))):  # fmt: skip
            with self.subTest(extra), patch:
                try:
                    code, said = self.run_cli(*extra)
                finally:
                    (self.prof.path / "lock").unlink(missing_ok=True)
                self.assertEqual(code, 1, said)  # with --dry-run, 0 is the command printed for a start
                self.assertIn("is open", said)

    def test_an_open_profile_is_audited_as_it_is_and_not_prepared(self):
        os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
        code, said = self.run_cli()
        self.assertEqual(code, 0, said)  # the running engine loaded user.js as it is
        self.assertEqual(self.prof.path.joinpath("user.js").read_text(), self.PROTECTIVE)
        self.prof.path.joinpath("user.js").write_text('user_pref("marionette.port", 2828);\n')
        code, said = self.run_cli()
        self.assertEqual(code, 3, said)
        self.assertIn("marionette.port", said)


class ConfinedStartHoldTest(TempHome):
    """#1561: `nulavio run --confined` holds the protection's lock beside the profile from before it looks inside the
    profile until its engine holds the profile's lock (storage.hold_for_start), and lets it go on every refusal."""

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prof.path.joinpath("prefs.js").write_text("")
        self.prof.path.joinpath("user.js").write_text(GuardAtLaunchTest.PROTECTIVE)
        self.lock = self.prof.path.with_name("work.migrating.lock")

    def run_cli(self, *extra: str, dry_run: bool = True) -> tuple[int, str]:
        eng = engine_mod.Engine(path=self.home / "engine" / "nulavio", version="160.0.1", vendor="Nulavio")
        err = io.StringIO()
        with (
            mock.patch.object(engine_mod, "find_engine", return_value=eng),
            mock.patch.object(engine_mod, "check_supported"),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            code = cli.main(["run", *(["--dry-run"] if dry_run else []), "--profile", "work", *extra])
        return code, err.getvalue()

    def free(self) -> bool:
        fd = storage._migration_lock(self.prof.path, wait=False)
        if fd is None:
            return False
        storage._release(self.prof.path, fd)
        return True

    def assert_let_go(self) -> None:
        self.assertFalse(os.path.lexists(self.lock), "the lock's name was left")
        self.assertTrue(self.free())

    @staticmethod
    def wrapped(command, **_):
        return ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--", *command]

    def test_a_held_lock_refuses_the_start_before_the_profile_is_looked_at(self):
        held = storage._migration_lock(self.prof.path, wait=False)
        self.addCleanup(storage._release, self.prof.path, held)
        before = {name: self.prof.path.joinpath(name).read_bytes() for name in ("user.js", "prefs.js")}
        with (
            mock.patch.object(storage, "MIGRATION_WAIT", 0.2),
            mock.patch.object(profile, "prepare_for_launch") as prepare,
            mock.patch.object(confine, "wrap") as wrap,
        ):
            code, said = self.run_cli("--confined")
        self.assertEqual(code, 1, said)
        self.assertEqual(said, f"nulavio: {vault_cli.MESSAGES['migration-busy']}\n")
        prepare.assert_not_called()
        wrap.assert_not_called()
        self.assertEqual({name: self.prof.path.joinpath(name).read_bytes() for name in before}, before)
        self.assertEqual(os.stat(self.lock).st_ino, os.fstat(held).st_ino)
        self.assertFalse(self.free())

    def test_every_refusal_under_the_hold_lets_it_go(self):
        def opened(command, **_):
            os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
            return command

        weak = 'user_pref("security.sandbox.content.level", 0);\n'
        refused = confine.ConfineError("no bubblewrap")
        cases = {
            "the Guard": (3, "refusing to start", mock.patch.object(confine, "wrap", side_effect=self.wrapped), weak),
            "the confinement": (1, "no bubblewrap", mock.patch.object(confine, "wrap", side_effect=refused), ""),
            "opened meanwhile": (1, "is open", mock.patch.object(confine, "wrap", side_effect=opened), ""),
            "a dry run": (0, "", mock.patch.object(confine, "wrap", side_effect=self.wrapped), ""),
        }  # fmt: skip
        for case, (expected, words, patch, prefs_js) in cases.items():
            with self.subTest(case), patch:
                self.prof.path.joinpath("prefs.js").write_text(prefs_js)
                try:
                    code, said = self.run_cli("--confined")
                finally:
                    (self.prof.path / "lock").unlink(missing_ok=True)
                self.assertEqual(code, expected, said)
                self.assertIn(words, said)
                self.assert_let_go()
        os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
        code, said = self.run_cli("--confined")
        self.assertEqual(code, 1, said)
        self.assertIn("already open", said)
        self.assert_let_go()

    def test_a_profile_changed_before_the_hold_was_taken_is_not_started(self):
        real = storage._migration_lock
        staging = self.prof.path.with_name("work.plaintext-migrating")
        key_file = storage.Container(self.prof.path).vault_path

        def change(make):
            def taken(*args, **kwargs):
                fd = real(*args, **kwargs)
                if fd is not None and not os.path.lexists(staging) and not key_file.exists():
                    make()
                return fd

            return taken

        for name, make, undo in (
            ("a staged folder", lambda: staging.mkdir(), lambda: staging.rmdir()),
            ("a key file", lambda: (key_file.parent.mkdir(), key_file.write_text("{}")), lambda: shutil.rmtree(key_file.parent)),
        ):
            with self.subTest(name), mock.patch.object(storage, "_migration_lock", side_effect=change(make)):
                code, said = self.run_cli("--confined")
                self.assertEqual(code, 1, said)
                self.assertEqual(said, f"nulavio: {vault_cli.MESSAGES['changed-while-starting']}\n")
            self.assert_let_go()
            undo()

    def test_a_linked_profile_folder_that_cannot_be_followed_is_refused_before_any_lock(self):
        # Its folder renamed away for a moment, as its own protection does under that folder's lock: the start is
        # refused before it takes a lock beside the link's name, which would not wait for that protection.
        folder = self.prof.path.with_name("elsewhere")
        self.prof.path.rename(folder)
        self.prof.path.symlink_to(folder.with_name("gone"))
        with (
            mock.patch.object(profile, "prepare_for_launch", side_effect=AssertionError("prepared")),
            mock.patch.object(confine, "wrap", side_effect=AssertionError("wrapped")),
        ):
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    code, said = self.run_cli("--confined", dry_run=dry_run)
                    self.assertEqual(code, 1, said)
                    self.assertEqual(said, f"nulavio: {vault_cli.MESSAGES['link-unresolved']}\n")
                    self.assertFalse(os.path.lexists(self.lock))
                    self.assertFalse(os.path.lexists(folder.with_name("gone.migrating.lock")))
        self.prof.path.unlink()
        self.prof.path.symlink_to(folder)
        with mock.patch.object(confine, "wrap", side_effect=self.wrapped):
            code, said = self.run_cli("--confined")
        self.assertEqual(code, 0, said)
        self.assertFalse(os.path.lexists(self.lock))
        self.assertFalse(os.path.lexists(folder.with_name("elsewhere.migrating.lock")))

    def test_an_unconfined_or_temporary_start_takes_no_hold(self):
        with (
            mock.patch.object(storage, "hold_for_start", side_effect=AssertionError("held")),
            mock.patch.object(confine, "wrap", side_effect=self.wrapped),
        ):
            for extra in ((), ("--temporary", "--confined")):
                with self.subTest(extra):
                    code, said = self.run_cli(*extra)
                    self.assertEqual(code, 0, said)

    def started(
        self,
        code: int,
        *,
        interrupts: int = 0,
        interrupt_wait: bool = False,
        signum: int = signal.SIGINT,
        then: tuple[int, ...] = (),
        in_release: int = 0,
        exits_first: bool = False,
    ):
        """A real start with stand-ins for bubblewrap's process and the engine's lock: the engine's lock names the
        stand-in on the third read after the start. `interrupts`: Ctrl+C (`signum`) pressed that many times at the
        first wait for the hand-over (the handler then in place is called), then each of `then`; `in_release`: that
        many more as the lock is let go (_release); `exits_first`: bubblewrap exits at that first wait, before the
        engine holds the profile; `interrupt_wait`: Ctrl+C while waiting for the browser. Returns (exit status, what was
        said, what the start saw)."""
        seen: dict = {"reads": 0, "events": []}
        path = self.prof.path

        class Child:
            pid = 4242
            returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                seen["at_wait"] = (os.path.lexists(path.with_name("work.migrating.lock")), seen_free())
                seen["handler_at_wait"] = signal.getsignal(signal.SIGINT)
                if interrupt_wait:
                    raise KeyboardInterrupt
                self.returncode = code
                return code

            def terminate(self):
                pass

        def seen_free() -> bool:
            fd = storage._migration_lock(path, wait=False)
            if fd is None:
                return False
            storage._release(path, fd)
            return True

        def popen(argv, **kwargs):
            seen["argv"], seen["kwargs"] = argv, kwargs
            seen["handlers"] = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGHUP)}
            seen["held"] = not seen_free()
            seen["child"] = Child()
            return seen["child"]

        real = profile.Profile.running_pid

        def running_pid(prof, *args, **kwargs):
            if "child" not in seen:
                return real(prof, *args, **kwargs)
            seen["reads"] += 1
            return Child.pid if seen["reads"] >= 3 and not exits_first else None

        real_sleep = time.sleep

        def sleep(interval):
            if threading.current_thread() is not threading.main_thread():
                return real_sleep(interval)  # storage.time is the time module: another test's leftover thread
            if seen.get("pressed") is None:
                seen["pressed"] = 0
                for each in (signum,) * interrupts + then:
                    signal.getsignal(each)(each, None)  # raises KeyboardInterrupt when it is not waited
                    seen["pressed"] += 1
                if exits_first:
                    seen["child"].returncode = code

        real_release = storage._release

        def let_go(*args):
            for _ in range(in_release):
                signal.getsignal(signum)(signum, None)  # before _release's own try/finally, as in StartHold.release
                seen["pressed"] += 1
            return real_release(*args)

        sleep = mock.patch.object(storage.time, "sleep", side_effect=sleep)
        release = mock.patch.object(storage, "_release", side_effect=let_go)
        real_event = cli.log.event
        with (
            mock.patch.object(confine, "wrap", side_effect=self.wrapped),
            mock.patch.object(confine.subprocess, "Popen", side_effect=popen),
            mock.patch.object(profile.Profile, "running_pid", autospec=True, side_effect=running_pid),
            mock.patch.object(cli.os, "execve", side_effect=AssertionError("execve")),
            sleep,
            release as released,
            mock.patch.object(
                cli.log, "event", side_effect=lambda name, **kw: (seen["events"].append(name), real_event(name, **kw))
            ),
        ):
            status, said = self.run_cli("--confined", dry_run=False)
        seen["released"] = released.call_count
        return status, said, seen

    def test_a_confined_start_holds_the_lock_until_its_engine_holds_the_profile(self):
        for code, expected in ((7, 7), (-15, 143), (0, 0)):
            with self.subTest(code):
                status, said, seen = self.started(code)
                self.assertEqual(status, expected, said)
                self.assertTrue(seen["held"], "the lock was not held when bubblewrap started")
                fd = seen["kwargs"]["pass_fds"][0]
                self.assertEqual(seen["argv"][:3], ["/usr/bin/bwrap", "--sync-fd", str(fd)])
                self.assertEqual(seen["argv"][3:5], ["--ro-bind", "/"])
                self.assertTrue(seen["kwargs"]["start_new_session"])
                self.assertEqual(seen["reads"], 3)
                self.assertEqual(seen["at_wait"], (False, True), "the lock was not let go once the engine held the profile")
                self.assert_let_go()

    def test_ctrl_c_before_the_hand_over_waits_for_it_then_leaves_the_browser(self):
        before = signal.getsignal(signal.SIGINT)
        status, said, seen = self.started(0, interrupts=1)
        self.assertEqual(status, 130, said)
        self.assertEqual(seen["pressed"], 1)
        self.assertEqual(seen["reads"], 3, "the hand-over was not waited for")
        self.assertNotIn("at_wait", seen)  # the browser is not waited for
        self.assertGreaterEqual(seen["released"], 1)
        self.assert_let_go()
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_ctrl_c_during_the_browser_returns_130_with_the_lock_let_go(self):
        before = signal.getsignal(signal.SIGINT)
        status, said, seen = self.started(0, interrupt_wait=True)
        self.assertEqual(status, 130, said)
        self.assertEqual(seen["at_wait"], (False, True))
        self.assertIs(seen["handler_at_wait"], before)  # Ctrl+C acts at once again once the hand-over is done
        self.assert_let_go()
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_second_ctrl_c_before_the_hand_over_leaves_the_browser_and_the_lock_to_bubblewrap(self):
        before = signal.getsignal(signal.SIGINT)
        status, said, seen = self.started(0, interrupts=2)
        self.assertEqual(status, 130, said)
        self.assertEqual(seen["pressed"], 1)  # the second raised
        self.assertNotIn("at_wait", seen)
        self.assertEqual(seen["released"], 0, "let go through our copy, which bubblewrap's shares")
        self.assertTrue(os.path.lexists(self.lock))  # the name stays with the lock bubblewrap's process holds (R97)
        self.assertTrue(self.free())  # here no copy was really made
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_second_ctrl_c_while_the_handed_over_lock_is_let_go_does_not_stop_that(self):
        # Once the hand-over is done, the lock is let go through our copy, which bubblewrap's shares: a Ctrl+C then
        # must not leave it held, with its name, until the browser closes.
        before = signal.getsignal(signal.SIGINT)
        status, said, seen = self.started(0, interrupts=1, in_release=1)
        self.assertEqual(status, 130, said)
        self.assertEqual(seen["pressed"], 2)
        self.assertEqual(seen["reads"], 3)
        self.assertNotIn("at_wait", seen)
        self.assert_let_go()
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_ctrl_c_then_a_bubblewrap_that_exits_before_the_hand_over_gives_its_status(self):
        status, said, seen = self.started(1, interrupts=1, exits_first=True)
        self.assertEqual(status, 1, said)
        self.assertIn("at_wait", seen)
        self.assertIn("engine.exit", seen["events"])
        self.assert_let_go()

    def test_a_closed_terminal_before_the_hand_over_waits_for_it_too(self):
        before = signal.getsignal(signal.SIGHUP)
        status, said, seen = self.started(0, interrupts=1, signum=signal.SIGHUP)
        self.assertEqual(status, 129, said)
        self.assertEqual(seen["pressed"], 1)
        self.assertEqual(seen["reads"], 3, "the hand-over was not waited for")
        self.assertNotIn("at_wait", seen)
        self.assert_let_go()
        self.assertIs(signal.getsignal(signal.SIGHUP), before)

    def test_a_closed_terminal_that_sends_sighup_twice_still_waits_for_the_hand_over(self):
        # bash resends SIGHUP to its jobs and the kernel sends one more when the session leader exits: a SIGHUP is
        # never a second Ctrl+C, so the lock is still let go under our engine.
        before = signal.getsignal(signal.SIGHUP)
        status, said, seen = self.started(0, interrupts=2, signum=signal.SIGHUP)
        self.assertEqual(status, 129, said)
        self.assertEqual(seen["pressed"], 2)
        self.assertEqual(seen["reads"], 3, "the hand-over was not waited for")
        self.assertGreaterEqual(seen["released"], 1)
        self.assertNotIn("at_wait", seen)
        self.assert_let_go()
        self.assertIs(signal.getsignal(signal.SIGHUP), before)

    def test_a_closed_terminal_then_two_ctrl_c_before_the_hand_over_gives_the_first_signals_status(self):
        # The second Ctrl+C stops the wait; the status is still 128 plus the first signal's number.
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGHUP)}
        status, said, seen = self.started(0, interrupts=1, signum=signal.SIGHUP, then=(signal.SIGINT, signal.SIGINT))
        self.assertEqual(status, 129, said)
        self.assertEqual(seen["pressed"], 2)  # the second Ctrl+C raised
        self.assertNotIn("at_wait", seen)
        self.assertEqual(seen["released"], 0, "let go through our copy, which bubblewrap's shares")
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)

    def test_a_signal_the_launcher_was_started_with_ignored_stays_ignored(self):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, before)
        status, said, seen = self.started(0)
        self.assertEqual(status, 0, said)
        self.assertIs(seen["handlers"][signal.SIGHUP], signal.SIG_IGN)  # nohup: a closed terminal still does nothing
        self.assertIsNot(seen["handlers"][signal.SIGINT], signal.default_int_handler)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_a_launcher_started_with_sigint_ignored_keeps_it_ignored(self):
        before = signal.signal(signal.SIGINT, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        status, said, seen = self.started(0)
        self.assertEqual(status, 0, said)
        self.assertIs(seen["handlers"][signal.SIGINT], signal.SIG_IGN)  # a Ctrl+C still does nothing
        self.assertIs(seen["handler_at_wait"], signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    def test_a_supervised_confined_start_returns_0_and_restores_the_signal_handlers(self):
        args = cli.build_parser().parse_args(["run", "--confined", "--profile", "work"])
        eng = engine_mod.Engine(path=self.home / "engine" / "nulavio", version="160.0.1", vendor="Nulavio")
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        child = mock.Mock(pid=4242, returncode=9)
        child.poll.return_value = None
        child.wait.return_value = 9
        handlers: list = []

        def popen(argv, **kwargs):
            handlers.append(signal.getsignal(signal.SIGINT))
            return child

        with (
            mock.patch.object(confine, "wrap", side_effect=self.wrapped),
            mock.patch.object(confine.subprocess, "Popen", side_effect=popen),
            mock.patch.object(storage.StartHold, "hand_over", autospec=True, side_effect=lambda hold: hold.release()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli._run(args, eng, self.prof, supervise=True, coordinate=True), 0)
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)
        child.wait.assert_called_once_with()
        self.assertEqual(handlers, [before[signal.SIGINT]])  # set after the start, as before


def gone_pid() -> int:
    """The PID of a process that has exited and been reaped."""
    child = subprocess.Popen([sys.executable, "-I", "-c", ""])
    child.wait()
    return child.pid


class KilledBridgeMarksTest(TempHome):
    """#827 (R36): a bridge killed while it drove one of the user's profiles left its four values in prefs.js. The next
    `nulavio run` of that profile takes them out before its audit, so it starts without --allow-weakened; what is not
    surely that bridge's is left, and the Guard refuses it as before."""

    OTHER = 'user_pref("termsofuse.acceptedVersion", 4);\n// a comment the engine wrote\n'
    TAIL = 'user_pref("browser.shell.checkDefaultBrowser", false);\n'

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prefs_js = self.prof.path / "prefs.js"

    def marks(self, mark: str | None) -> str:
        lines = ['user_pref("remote.prefs.recommended", false);\n']
        if mark is not None:
            lines += [
                f'user_pref("nulavio.ai.workspace", "{mark}");\n',
                'user_pref("nulavio.ai.target", "profile");\n',
                'user_pref("nulavio.ai.target.label", "Trabalho \\"casa\\"");\n',
            ]
        return "".join(lines)

    def write(self, mark: str | None) -> bytes:
        data = (self.OTHER + self.marks(mark) + self.TAIL).encode()
        self.prefs_js.write_bytes(data)
        return data

    def run_cli(self, *extra: str) -> tuple[int, str]:
        return GuardAtLaunchTest.run_cli(self, *extra)

    def test_a_killed_bridges_marks_go_and_the_profile_starts(self):
        self.write(f"ag-0123456789ab:{gone_pid()}")
        code, said = self.run_cli()
        self.assertEqual(code, 0, said)
        self.assertNotIn("remote.prefs.recommended", said)
        # Every other line stays as the engine wrote it, in its place; the launcher's own block follows them.
        self.assertTrue(self.prefs_js.read_text().startswith(self.OTHER + self.TAIL), self.prefs_js.read_text())
        self.assertEqual(sorted(profile.AI_TEMPORARY_PREFS & prefs.read_user_prefs(self.prefs_js).keys()), [])
        self.assertEqual([f.pref for f in guard.audit(self.prof.path) if f.severity == "critical"], [])

    def test_what_is_not_surely_a_killed_bridges_stays_and_is_refused(self):
        cases = {
            "an AI Workspace's bare mark": "ag-0123456789ab",
            "no mark": None,
            "a mark whose bridge lives": f"ag-0123456789ab:{os.getpid()}",
            "a process number no process can have": "ag-0123456789ab:99999999999999999999",
            "a mark with no agent": f":{gone_pid()}",
            "a mark that is not a process number": "ag-0123456789ab:12a",
        }
        for case, mark in cases.items():
            with self.subTest(case):
                data = self.write(mark)
                code, said = self.run_cli()
                self.assertEqual(code, 3, said)
                self.assertIn("guard [critical] remote.prefs.recommended=False", said)
                self.assertTrue(self.prefs_js.read_bytes().startswith(data))

    def test_a_line_that_also_sets_another_pref_stays_whole(self):
        both = 'user_pref("remote.prefs.recommended", false); user_pref("browser.startup.page", 1);\n'
        self.prefs_js.write_text(self.marks(f"ag-0123456789ab:{gone_pid()}") + both)
        profile.prepare_for_launch(self.prof, {"engine": "test"})
        self.assertEqual(self.prefs_js.read_text().splitlines(keepends=True)[0], both)

    def test_an_open_profile_is_left_as_it_is(self):
        data = self.write(f"ag-0123456789ab:{gone_pid()}")
        os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
        code, said = self.run_cli()
        self.assertEqual(code, 3, said)
        self.assertEqual(self.prefs_js.read_bytes(), data)

    def test_a_prefs_js_that_is_a_link_is_not_followed(self):
        elsewhere = self.home / "elsewhere.js"
        data = (self.OTHER + self.marks(f"ag-0123456789ab:{gone_pid()}")).encode()
        elsewhere.write_bytes(data)
        os.symlink(elsewhere, self.prefs_js)
        code, said = self.run_cli()
        self.assertNotEqual(code, 0, said)
        self.assertEqual(elsewhere.read_bytes(), data)
        self.assertTrue(self.prefs_js.is_symlink())

    def test_doctor_rates_the_start_as_run_does_and_writes_nothing(self):
        for mark, rated in ((f"ag-0123456789ab:{gone_pid()}", None), (f"ag-0123456789ab:{os.getpid()}", "fail")):
            with self.subTest(mark):
                data = self.write(mark)
                checks = dict((c.name, c.status) for c in doctor.check_profiles() if c.area == "guard")
                self.assertEqual(checks.get("work: remote.prefs.recommended"), rated, checks)
                self.assertEqual(self.prefs_js.read_bytes(), data)


ENGINE_STAND_IN = """\
import fcntl, os, sys
folder = sys.argv[1]
fd = os.open(os.path.join(folder, ".parentlock"), os.O_WRONLY | os.O_CREAT, 0o600)
try:
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # F_SETLK over the whole file, as nsProfileLock::LockWithFcntl
except OSError:
    print("refused", flush=True)  # one try: the engine tries again for up to 5 s (LockProfile), the test starts it again
    sys.exit(0)
link = os.path.join(folder, "lock")
os.symlink(f"127.0.0.1:+{os.getpid()}", link)  # after the lock, as the engine makes it
path = os.path.join(folder, "prefs.js")
try:
    with open(path, "rb") as f:
        loaded = f.read()  # the engine loads prefs.js once it has the profile
except FileNotFoundError:
    loaded = b""
print("open", flush=True)
change = sys.stdin.readline().rstrip("\\n")
with open(path + ".new", "wb") as f:
    f.write(loaded + change.encode() + b"\\n")  # it saves what it loaded, with its own change
os.replace(path + ".new", path)
os.unlink(link)
print("saved", flush=True)
sys.stdin.read()
"""


def engine_stand_in(test: unittest.TestCase, folder: Path) -> tuple[subprocess.Popen, str]:
    """An engine started on `folder` from outside the launcher (#842): a child process that takes the fcntl lock of
    the folder's `.parentlock` as the engine does (F_SETLK, which does not wait), and only then makes its `+` link and
    loads prefs.js. Gives the child and what it said: "refused" when the lock was held (one try; the engine tries again
    every 100 ms for up to 5 s, which a test does by starting it again), "open" when it has the profile; then a line
    on its stdin is its change, saved over prefs.js as the engine saves it (what it loaded, with that change), and it
    says "saved"."""
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", ENGINE_STAND_IN, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    test.addCleanup(child.stdout.close)
    test.addCleanup(child.wait, 10)
    test.addCleanup(child.stdin.close)
    return child, child.stdout.readline().strip()


def engine_saves(child: subprocess.Popen, change: str) -> None:
    child.stdin.write(change + "\n")
    child.stdin.flush()
    assert child.stdout.readline().strip() == "saved"


class EngineStartedDuringPrepareTest(TempHome):
    """#842: `nulavio run` replaces prefs.js only while no engine uses the profile, and an engine started from outside
    the launcher (the packaged browser run directly, its own profile menu) does not take prefs_js_lock. The launcher
    holds the engine's own lock from its look at the profile to the end of the replace: such an engine started in
    between opens the profile only once the launcher is done, and one that took the profile first is left its
    prefs.js."""

    ENGINE_CHANGE = 'user_pref("browser.engine.saved", true);'

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prefs_js = self.prof.path / "prefs.js"
        (self.prof.path / ".parentlock").touch(0o600)  # as an engine that opened the profile before left it

    def test_an_engine_started_during_the_replace_opens_the_profile_only_after_it(self):
        self.prefs_js.write_text('user_pref("termsofuse.acceptedVersion", 4);\n')
        real_write = paths.write_private_file
        said = []

        def write(path, data, **kw):
            if Path(path).name == "prefs.js" and not said:
                said.append(engine_stand_in(self, self.prof.path)[1])  # after the look, before the replace
            return real_write(path, data, **kw)

        with mock.patch.object(paths, "write_private_file", write):
            written = profile.prepare_for_launch(self.prof, {"engine": "test"})
        self.assertTrue(written, "nothing to append: the replace was not reached")
        self.assertEqual(said, ["refused"])
        replaced = self.prefs_js.read_text()
        self.assertIn("Nulavio launcher: applied", replaced)
        # Once the launcher is done, the engine opens the profile, loads the replaced file and saves over it.
        engine, said_now = engine_stand_in(self, self.prof.path)
        self.assertEqual(said_now, "open")
        engine_saves(engine, self.ENGINE_CHANGE)
        self.assertEqual(self.prefs_js.read_text(), replaced + self.ENGINE_CHANGE + "\n")

    def test_an_engine_that_opened_the_profile_after_the_look_is_left_its_prefs_js(self):
        # A killed bridge's marks: before #842 they were taken out right after the look, with no look again before.
        original = (
            'user_pref("termsofuse.acceptedVersion", 4);\n'
            'user_pref("remote.prefs.recommended", false);\n'
            f'user_pref("nulavio.ai.workspace", "ag-0123456789ab:{gone_pid()}");\n'
        ).encode()
        self.prefs_js.write_bytes(original)
        real_running_pid = profile.Profile.running_pid
        engines = []

        def running_pid(prof, **kw):
            pid = real_running_pid(prof, **kw)
            if pid is None and not engines:
                engines.append(engine_stand_in(self, prof.path))  # right after the launcher's look
            return pid

        with mock.patch.object(profile.Profile, "running_pid", running_pid), self.assertRaises(profile.ProfileInUse):
            profile.prepare_for_launch(self.prof, {"engine": "test"})
        engine, said = engines[0]
        self.assertEqual(said, "open")
        self.assertEqual(self.prefs_js.read_bytes(), original, "the launcher wrote into a profile an engine has open")
        engine_saves(engine, self.ENGINE_CHANGE)
        self.assertEqual(self.prefs_js.read_bytes(), original + self.ENGINE_CHANGE.encode() + b"\n")
        self.assertNotIn("pending_seed_write", self.prof.load_settings())

    def test_the_lock_holds_while_the_launcher_reads_the_engines_lock_itself(self):
        """The lock is an open-file-description one: `running_pid` opening and closing `.parentlock` in this process
        (parentlock_holder) does not let it go, as it would a POSIX lock. A crashed engine's `+` link is there, so
        `running_pid` gets past the link to that read. Free again after the block."""
        lock_link = self.prof.path / "lock"
        os.symlink(f"127.0.0.1:+{gone_pid()}", lock_link)
        read = []
        real_holder = profile.parentlock_holder

        def parentlock_holder(*args, **kw):
            read.append(True)
            return real_holder(*args, **kw)

        with profile.engine_lock(self.prof.path, "work") as held:
            self.assertTrue(held)
            with mock.patch.object(profile, "parentlock_holder", parentlock_holder):
                self.assertIsNone(self.prof.running_pid())
            self.assertEqual(read, [True], "running_pid did not read the engine's lock")
            lock_link.unlink()  # gone, as the stand-in makes its own
            self.assertEqual(engine_stand_in(self, self.prof.path)[1], "refused")
        engine, said = engine_stand_in(self, self.prof.path)
        self.assertEqual(said, "open")
        with self.assertRaises(profile.ProfileInUse), profile.engine_lock(self.prof.path, "work"):
            self.fail("the engine's lock was taken while the engine held it")
        engine_saves(engine, self.ENGINE_CHANGE)

    def test_no_lock_is_taken_where_it_is_not_the_profiles_own(self):
        """No `.parentlock` (none is made), a link, a hard link from another profile, or a file system that does not
        lock: no lock, and the caller looks again right before the replace, as before #842."""
        lock = self.prof.path / ".parentlock"
        lock.unlink()
        with profile.engine_lock(self.prof.path, "work") as held:
            self.assertFalse(held)
        self.assertFalse(os.path.lexists(lock))
        other = self.home / "other.parentlock"
        other.touch(0o600)
        for make in (lambda: os.symlink(other, lock), lambda: os.link(other, lock)):
            with self.subTest(make):
                make()
                try:
                    with profile.engine_lock(self.prof.path, "work") as held:
                        self.assertFalse(held)
                finally:
                    lock.unlink()
        lock.touch(0o600)
        no_locks = OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        with mock.patch.object(profile.fcntl, "fcntl", side_effect=no_locks), profile.engine_lock(self.prof.path, "w") as held:
            self.assertFalse(held)

    def test_without_the_engines_lock_the_profile_is_looked_at_again_before_the_replace(self):
        (self.prof.path / ".parentlock").unlink()
        calls = iter([None])  # the first look finds no engine; the one right before the replace finds one
        with (
            mock.patch.object(profile.Profile, "running_pid", lambda _self, **_: next(calls, 4242)),
            self.assertRaises(profile.ProfileInUse),
        ):
            profile.prepare_for_launch(self.prof, {"engine": "test"})
        self.assertFalse(self.prefs_js.exists())


class DryRunCommandTest(TempHome):
    """#956: `nulavio run --dry-run` prints the engine command quoted for a POSIX shell, so that a path with a space
    in it reads back as one argument (the integration harness starts the engine from this line)."""

    def setUp(self):
        super().setUp()
        self.home = Path(self._tmp.name) / "a home" / "with spaces"
        self._env.stop()
        self._env = mock.patch.dict(os.environ, locale_env(self.home))
        self._env.start()
        self.prof = profile.create("work")
        self.prof.path.joinpath("prefs.js").write_text("")
        self.eng = engine_mod.Engine(path=self.home / "engine dir" / "nulavio", version="160.0.1", vendor="Nulavio")

    def dry_run(self, *extra: str) -> str:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(engine_mod, "find_engine", return_value=self.eng),
            mock.patch.object(engine_mod, "check_supported"),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(["run", "--dry-run", "--profile", "work", *extra])
        self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def test_each_argument_reads_back_whole(self):
        url = "https://example.org/a b?x=1&y='2'"
        printed = self.dry_run(url)
        # The whole output is the command and its line end: a quoted argument keeps any line feed or U+2028 that
        # TMPDIR holds, so lines are not counted; the exact form of a plain command is the next test's.
        self.assertTrue(printed.endswith("\n"), printed)
        self.assertEqual(shlex.split(printed), engine_mod.build_command(self.eng, self.prof.path, url=url))
        command = shlex.split(printed)
        self.assertEqual(command[0], str(self.eng.path))
        self.assertEqual(command[command.index("--profile") + 1], str(self.prof.path))

    def test_a_command_with_nothing_to_quote_reads_as_before(self):
        # The home must be a path with nothing to quote, whatever TMPDIR holds: under TMPDIR if its name has
        # nothing to quote and it can be written, else under /tmp.
        plain = None
        for base in (b for b in (tempfile.gettempdir(), "/tmp") if shlex.quote(b) == b):
            try:
                plain = tempfile.TemporaryDirectory(prefix="nulavio-plain-", dir=base)
                break
            except OSError:
                continue
        if plain is None:
            self.skipTest("no writable temporary folder whose path has nothing to quote")
        self.addCleanup(plain.cleanup)
        self.eng = engine_mod.Engine(path=Path("/opt/nulavio/nulavio"), version="160.0.1", vendor="Nulavio")
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": str(Path(plain.name) / "plain")}):
            prof = profile.create("work")
            prof.path.joinpath("prefs.js").write_text("")
            printed = self.dry_run()
        self.assertEqual(printed, " ".join(engine_mod.build_command(self.eng, prof.path)) + "\n")


class DoctorGuardTest(TempHome):
    """#782: `nulavio doctor` rates a stopped profile's prefs as its next launch loads them, not a user.js line that
    launch removes; it writes nothing."""

    WEAK = GuardAtLaunchTest.WEAK
    PROTECTIVE = GuardAtLaunchTest.PROTECTIVE

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prof.path.joinpath("prefs.js").write_text(self.WEAK)
        self.prof.path.joinpath("user.js").write_text(self.PROTECTIVE)

    def guard_checks(self) -> list[tuple[str, str]]:
        return [(c.name, c.status) for c in doctor.check_profiles() if c.area == "guard"]

    def files(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(self.prof.path.iterdir()) if p.is_file()}

    def test_a_protective_user_js_line_the_next_launch_removes_does_not_hide_a_weakened_value(self):
        before = self.files()
        self.assertIn(("work: security.sandbox.content.level", "fail"), self.guard_checks())
        self.assertEqual(self.files(), before, "doctor wrote to the profile")

    def test_a_pref_the_next_launch_appends_to_prefs_js_is_rated(self):
        self.prof.path.joinpath("prefs.js").write_text("")
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"xpinstall.signatures.required": False}
        self.prof.save_settings(settings)
        self.assertIn(("work: xpinstall.signatures.required", "fail"), self.guard_checks())
        self.assertEqual(self.prof.load_settings()["pending_prefs"], {"xpinstall.signatures.required": False})

    def test_doctor_rates_what_the_launch_audit_rates(self):
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"xpinstall.signatures.required": False, "browser.startup.page": 1}
        self.prof.save_settings(settings)
        said = {name.removeprefix("work: "): status for name, status in self.guard_checks()}
        profile.prepare_for_launch(self.prof, {"engine": "test"})
        status = {"critical": "fail", "warning": "warn", "info": "info"}
        self.assertEqual(said, {f.pref: status[f.severity] for f in guard.audit(self.prof.path)})
        self.assertIn("security.sandbox.content.level", said)

    def test_an_open_profile_is_rated_as_it_is(self):
        # Its engine loaded user.js when it started; the protective line is in effect until it closes.
        os.symlink(f"127.0.0.1:+{os.getpid()}", self.prof.path / "lock")
        self.assertNotIn(("work: security.sandbox.content.level", "fail"), self.guard_checks())
        self.prof.path.joinpath("user.js").write_text(self.WEAK)
        self.assertIn(("work: security.sandbox.content.level", "fail"), self.guard_checks())

    def test_settings_that_cannot_be_read_still_leave_user_js_out(self):
        paths.write_private_file(self.prof.settings_path, "null")
        self.assertIn(("work: security.sandbox.content.level", "fail"), self.guard_checks())

    def test_a_file_the_next_launch_refuses_is_reported_not_a_traceback(self):
        elsewhere = self.home / "elsewhere.js"
        elsewhere.write_text(self.PROTECTIVE)
        for name in ("user.js", "prefs.js"):
            with self.subTest(name):
                target = self.prof.path / name
                saved = target.read_bytes()
                target.unlink()
                os.symlink(elsewhere, target)
                try:
                    checks = [c for c in doctor.check_profiles() if c.area == "guard"]
                finally:
                    target.unlink()
                    target.write_bytes(saved)
                self.assertEqual([(c.name, c.status) for c in checks], [("work", "fail")])
                self.assertIn("symlink", checks[0].detail)

    # Review of #962: what stops the next launch is one `fail` for the profile, not a traceback or a clean report.

    def assert_refused(self, words: str) -> None:
        checks = [c for c in doctor.check_profiles() if c.area == "guard"]
        self.assertEqual([(c.name, c.status) for c in checks], [("work", "fail")])
        self.assertIn(words, checks[0].detail)

    def test_a_seeded_pref_whose_value_is_not_text_is_reported(self):
        # JSON lets prefs.js hold an escaped lone surrogate; the launch stops on its digest (UnicodeEncodeError).
        settings = self.prof.load_settings()
        settings["seeded"] = {"app.normandy.enabled": "1"}
        self.prof.save_settings(settings)
        self.prof.path.joinpath("prefs.js").write_text(self.WEAK + 'user_pref("app.normandy.enabled", "\\ud800");\n')
        self.assert_refused("UTF-8")
        with self.assertRaises(UnicodeEncodeError):
            profile.prepare_for_launch(self.prof, {"engine": "test"})

    @unittest.skipIf(os.getuid() == 0, "root opens a file of mode 0000")
    def test_a_file_the_launcher_cannot_open_is_reported(self):
        # As another user's file of mode 0600 is: os.open fails before its owner is looked at.
        for name in ("user.js", "prefs.js"):
            with self.subTest(name):
                target = self.prof.path / name
                target.chmod(0)
                try:
                    self.assert_refused("Permission denied")
                finally:
                    target.chmod(0o600)

    def test_prefs_js_the_next_launch_cannot_append_to_is_reported(self):
        # A fresh profile has seed prefs to append; the launch decodes prefs.js strictly before it appends.
        self.prof.path.joinpath("prefs.js").write_bytes(self.WEAK.encode() + b"// \xff\n")
        self.assert_refused("not valid UTF-8")
        with self.assertRaises(profile.ProfileError):
            profile.prepare_for_launch(self.prof, {"engine": "test"})

    def test_a_pending_pref_prefs_js_cannot_hold_is_reported(self):
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"browser.startup page": 1}
        self.prof.save_settings(settings)
        self.assert_refused("invalid pref name")
        with self.assertRaises(prefs.PrefFileError):
            profile.prepare_for_launch(self.prof, {"engine": "test"})

    def test_a_pending_pref_named_with_a_trailing_line_feed_is_reported(self):
        # #1053: settings.json is the profile's own file; a name ending in a line feed would split the prefs.js line.
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"browser.startup.page\n": 1}
        self.prof.save_settings(settings)
        self.assert_refused("invalid pref name")
        with self.assertRaises(prefs.PrefFileError):
            profile.prepare_for_launch(self.prof, {"engine": "test"})

    def test_a_value_is_rated_as_the_launch_writes_and_reads_it(self):
        # A line separator in a string value: the launch audit reads the line written for it in two parts and skips
        # it, so the seed value before it stays the one rated. Doctor rates the same.
        settings = self.prof.load_settings()
        settings["pending_prefs"] = {"browser.contentblocking.category": "custom\u2028"}
        self.prof.save_settings(settings)
        said = {name.removeprefix("work: "): status for name, status in self.guard_checks()}
        profile.prepare_for_launch(self.prof, {"engine": "test"})
        status = {"critical": "fail", "warning": "warn", "info": "info"}
        self.assertEqual(said, {f.pref: status[f.severity] for f in guard.audit(self.prof.path)})

    # Review 2 of #962.

    def test_settings_the_next_launch_refuses_are_reported(self):
        saved = self.prof.settings_path.read_bytes()
        elsewhere = self.home / "elsewhere.json"
        elsewhere.write_bytes(saved)
        self.prof.settings_path.unlink()
        os.symlink(elsewhere, self.prof.settings_path)
        self.assert_refused("symlink")
        with self.assertRaises(paths.UnsafePathError):
            profile.prepare_for_launch(self.prof, {"engine": "test"})

    @unittest.skipIf(os.getuid() == 0, "root opens a file of mode 0000")
    def test_settings_the_launcher_cannot_open_are_reported(self):
        self.prof.settings_path.chmod(0)
        try:
            self.assert_refused("Permission denied")
            with self.assertRaises(PermissionError):
                profile.prepare_for_launch(self.prof, {"engine": "test"})
        finally:
            self.prof.settings_path.chmod(0o600)

    def test_a_value_that_is_not_text_is_reported_escaped(self):
        # A pref outside the seed list, so the launch gets as far as its audit, which prints the value with repr.
        self.prof.path.joinpath("prefs.js").write_text(self.WEAK + 'user_pref("marionette.port", "\\ud800");\n')
        checks = [c for c in doctor.check_profiles() if c.area == "guard" and c.name == "work: marionette.port"]
        self.assertEqual([c.status for c in checks], ["fail"])
        self.assertIn("'\\ud800'", checks[0].detail)
        doctor.to_json(checks).encode("utf-8")  # what `doctor --json` prints

    # Review 3 of #962.

    def test_a_malformed_seed_history_is_reported_not_a_traceback(self):
        # The next launch reads seed-history.json to know which seed prefs to append; doctor now reads it too.
        config = self.home / "config"
        shutil.copytree(paths.config_dir(), config)
        for name, body in (("not JSON", b"{not json"), ("not UTF-8", b'{"earlier": {}} \xff')):
            with self.subTest(name), mock.patch.object(paths, "config_dir", return_value=config):
                config.joinpath("prefs", "seed-history.json").write_bytes(body)
                self.assert_refused("seed-history.json")
                with self.assertRaises(prefs.PrefFileError):  # `run` says so and exits 1 (cli.main)
                    profile.prepare_for_launch(self.prof, {"engine": "test"})


class DoctorProfileAccessTest(TempHome):
    """#969: a profile folder, or its nulavio/ folder, that its owner cannot write to or enter is a fail with
    the chmod that puts it right; `nulavio run` stops there. Doctor finds it from the mode and writes nothing."""

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.changed: list[Path] = []

    def tearDown(self):
        for folder in self.changed:  # before the temporary folder is removed
            folder.chmod(0o700)
        super().tearDown()

    def set_mode(self, folder: Path, value: int) -> None:
        self.changed.append(folder)
        folder.chmod(value)

    def snapshot(self) -> dict[str, tuple[int, int, int] | None]:
        found = {}
        for folder, subfolders, files in os.walk(self.home):
            for name in subfolders + files:
                try:
                    st = os.lstat(Path(folder) / name)
                except PermissionError:  # in a folder of mode 0600 or 0400, which can be listed but not entered
                    found[os.path.relpath(Path(folder) / name, self.home)] = None
                    continue
                found[os.path.relpath(Path(folder) / name, self.home)] = (st.st_mode, st.st_size, st.st_mtime_ns)
        return found

    def permissions(self, name: str = "work") -> doctor.Check:
        found = [c for c in doctor.check_profiles() if c.area == "profile" and c.name == f"{name} permissions"]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_a_profile_folder_the_owner_cannot_write_to_or_enter_is_a_fail(self):
        # Only what the mode takes away is named: 0500 can still be entered, 0600 cannot (#969 review).
        for folder, value, missing in (
            (self.prof.path, 0o500, "write to it"),
            (self.prof.path, 0o600, "enter it"),
            (self.prof.path, 0o400, "write to it or enter it"),
            (self.prof.meta_dir, 0o500, "write to it"),
            (self.prof.meta_dir, 0o600, "enter it"),
            (self.prof.meta_dir, 0o400, "write to it or enter it"),
        ):
            with self.subTest(folder=folder.name, mode=oct(value)):
                self.set_mode(folder, value)
                try:
                    before = self.snapshot()
                    check = self.permissions()
                    self.assertEqual(before, self.snapshot())  # nothing written, no mode changed
                finally:
                    folder.chmod(0o700)
                self.assertEqual(check.status, "fail")
                self.assertEqual(
                    check.detail,
                    f"{folder}: mode {value:04o} does not let you {missing}, so `nulavio run` cannot start this"
                    f" profile; run `chmod 0700 {profile.shell_quoted(folder)}`",
                )

    def test_the_chmod_given_is_the_one_that_puts_it_right(self):
        self.set_mode(self.prof.path, 0o500)
        command = self.permissions().detail.rsplit("; run `", 1)[1].removesuffix("`")
        self.assertTrue(command.startswith("chmod 0700 "), command)
        subprocess.run(["bash", "-c", command], check=True)  # as pasted into a shell
        self.assertEqual((self.permissions().status, self.permissions().detail), ("ok", "0700, owned by you"))

    def test_a_folder_that_is_also_broader_than_0700_says_both(self):
        self.set_mode(self.prof.path, 0o577)
        detail = self.permissions().detail
        self.assertIn(f"{self.prof.path}: mode 0577 broader than 0700; ", detail)
        self.assertIn(f"`chmod 0700 {profile.shell_quoted(self.prof.path)}`", detail)

    def test_a_profile_the_owner_can_write_to_is_ok(self):
        self.assertEqual((self.permissions().status, self.permissions().detail), ("ok", "0700, owned by you"))

    def test_a_locked_protected_profile_is_not_a_fail(self):
        # Its folder stays 0500 while no volume is mounted on it (I8): `nulavio run` unlocks it, and no chmod is asked.
        folder = paths.profiles_root() / "vaulted"
        storage.Container(folder).root.mkdir(mode=0o700)
        folder.mkdir(mode=storage.LOCKED_MODE)
        self.changed.append(folder)
        check = self.permissions("vaulted")
        self.assertEqual((check.status, check.detail), ("ok", "0700, owned by you"))
        self.assertNotIn("chmod", " ".join(c.detail for c in doctor.check_profiles()))

    @unittest.skipIf(os.getuid() == 0, "root writes to a folder of mode 0500")
    def test_the_launch_doctor_warns_of_stops_there(self):
        for folder in (self.prof.path, self.prof.meta_dir):
            for value in (0o500, 0o600):
                with self.subTest(folder=folder.name, mode=oct(value)):
                    self.set_mode(folder, value)
                    try:
                        self.assertEqual(self.permissions().status, "fail")
                        with self.assertRaises(PermissionError):
                            profile.prepare_for_launch(self.prof, {"engine": "test"})
                    finally:
                        folder.chmod(0o700)


class MalformedInputTest(TempHome):
    """#675: a malformed URL, settings.json, extensions.json or native-messaging manifest gives a message, not a
    traceback."""

    # Nested values of the wrong type in a settings object that is otherwise valid, with the field the message names.
    BAD_SETTINGS = (
        ("pending_prefs", None),
        ("pending_prefs", {"browser.startup.page": 1.5}),
        ("locale", 5),
        ("provider", 5),
        ("baseline_version", ["x"]),
        ("seeded", []),
        ("seeded_values", {"browser.startup.page": 1}),
        # A lone surrogate: JSON allows it, but it cannot be printed or written as UTF-8.
        ("provider", "\ud800"),
        ("baseline_version", "\udcff"),
        ("pending_prefs", {"browser.startup.page": "\ud800"}),
        ("pending_prefs", {"\ud800": 1}),
        ("seeded_values", {"browser.startup.page": "\ud800"}),
    )

    def setUp(self):
        super().setUp()
        self.prof = profile.create("work")
        self.prof.path.joinpath("prefs.js").write_text("")

    def cli(self, *argv: str) -> tuple[int, str, str]:
        eng = engine_mod.Engine(path=self.home / "engine" / "nulavio", version="160.0.1", vendor="Nulavio")
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(engine_mod, "find_engine", return_value=eng),
            mock.patch.object(engine_mod, "check_supported"),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def assertOneLineError(self, said: str, *parts: str) -> None:
        self.assertEqual(len(said.splitlines()), 1, said)
        self.assertTrue(said.startswith("nulavio: "), said)
        for part in parts:
            self.assertIn(part, said)

    def test_a_malformed_url_is_refused_with_a_message(self):
        for url in ("http://[x", "https://ex／ample.com/"):  # an unclosed IPv6 host; a "/" after NFKC
            with self.subTest(url):
                with self.assertRaisesRegex(engine_mod.EngineError, "malformed"):
                    engine_mod.validate_url(url)
                code, out, said = self.cli("run", "--dry-run", "--profile", "work", url)
                self.assertEqual(code, 1, said)
                self.assertEqual(out, "")
                self.assertOneLineError(said, "URL is malformed")

    def test_a_settings_field_of_another_type_is_reported_by_name(self):
        good = self.prof.settings_path.read_text()
        weak = 'user_pref("security.sandbox.content.level", 0);\n'  # the Guard's refusal came first before #781
        for field, value in self.BAD_SETTINGS:
            for prefs_js in ("", weak):
                with self.subTest(field=field, value=value, critical=bool(prefs_js)):
                    self.prof.path.joinpath("prefs.js").write_text(prefs_js)
                    settings = json.loads(good)
                    settings[field] = value
                    paths.write_private_file(self.prof.settings_path, json.dumps(settings))
                    for argv in (("run", "--dry-run", "--profile", "work"), ("provider", "show", "--profile", "work")):
                        code, _out, said = self.cli(*argv)
                        self.assertEqual(code, 1, said)
                        self.assertOneLineError(said, "unreadable Nulavio settings", f"'{field}'")
        paths.write_private_file(self.prof.settings_path, good)
        self.prof.path.joinpath("prefs.js").write_text("")
        self.assertEqual(self.cli("run", "--dry-run", "--profile", "work")[0], 0)

    def test_profile_list_lists_the_others_when_one_settings_file_is_damaged(self):
        profile.create("other")
        profile.create("third")
        paths.write_private_file(profile.get("other").settings_path, '{"schema": ')
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "unreadable Nulavio settings", "other")
        listed = [line.split()[0] for line in out.splitlines()]
        self.assertEqual(listed, ["other", "third", "work"])
        self.assertIn("provider=?", out.splitlines()[0])
        self.assertIn("provider=builtin", out.splitlines()[2])

    def test_a_line_feed_in_the_profile_path_is_escaped_only_for_display(self):
        with mock.patch.dict(os.environ, locale_env(self.home / "a '\"\\dir\nnext")):
            prof = profile.create("work")
            path = str(prof.path)
            shown = path.replace("\n", r"\n")
            self.assertEqual(self.cli("profile", "path", "work"), (0, path + "\n", ""))
            with self.subTest("profile list"):
                code, out, said = self.cli("profile", "list")
                self.assertEqual((code, said), (0, ""))
                self.assertEqual(out.splitlines(), [f"{'work':16} provider={'builtin':12} {'stopped':8} {shown}"])

            for argv, warning in (
                (("setup", "--profile", "work"), f"profile 'work' already exists at {shown}"),
                (
                    ("profile", "delete", "work"),
                    f"this permanently deletes {shown} (history, cookies, saved logins). Re-run with --yes",
                ),
            ):
                with self.subTest(argv=argv):
                    self.assertEqual(self.cli(*argv), (1, "", f"nulavio: {warning}\n"))
                    self.assertTrue(prof.exists())

            paths.write_private_file(prof.settings_path, '{"schema": 1, "provider": 5}')
            detail = f"unreadable Nulavio settings in {prof.settings_path}: 'provider' is not a string"
            for argv in (("profile", "list"), ("provider", "show", "--profile", "work")):
                with self.subTest(argv=argv):
                    code, _, said = self.cli(*argv)
                    self.assertEqual(code, 1)
                    self.assertEqual(said.splitlines(), ["nulavio: " + detail.replace("\n", r"\n")])
            with mock.patch.object(doctor, "run_all", side_effect=doctor.check_profiles):
                code, report, said = self.cli("doctor", "--json")
                self.assertEqual((code, said), (1, ""))
                self.assertEqual([c["detail"] for c in json.loads(report) if c["name"] == "work settings"], [as_reported(detail)])
                code, report, said = self.cli("doctor")
                self.assertEqual((code, said), (1, ""))
                self.assertIn("  ✗ work settings: " + as_reported(detail).replace("\n", r"\n"), report.splitlines())

    def test_a_native_messaging_manifest_of_another_shape_is_reported_and_doctor_goes_on(self):
        hosts = self.home / "native-messaging-hosts"
        hosts.mkdir(parents=True)
        manifests = {
            "a-list.json": "[]",
            "b-path.json": '{"name": "b", "path": 5}',
            "c-allowed.json": '{"name": "c", "path": "/bin/sh", "allowed_extensions": [1]}',
            "d-name.json": '{"name": 3, "path": "/nonexistent/host"}',
            "e-name.json": '{"name": "\\ud800", "path": "/nonexistent/host"}',
            "f-path.json": '{"name": "f", "path": "/bin/\\ud800"}',
            "g-allowed.json": '{"name": "g", "path": "/bin/sh", "allowed_extensions": ["\\ud800"]}',
            "h-nul.json": '{"name": "h", "path": "/usr/bin/a\\u0000b"}',
        }
        for name, text in manifests.items():
            hosts.joinpath(name).write_text(text)
        with mock.patch.object(doctor, "NATIVE_MANIFEST_DIRS", [hosts]):
            checks = {c.name: c for c in doctor.check_native_messaging() if c.area == "native-messaging"}
        self.assertEqual(checks["a-list.json"].detail, "unreadable manifest: not a JSON object")
        self.assertEqual(checks["b"].detail, "unreadable manifest: 'path' is not a string")
        self.assertIn("'allowed_extensions'", checks["c"].detail)
        self.assertIn("host binary missing", checks["d-name"].detail)  # a name of another type: the file's own
        self.assertIn("host binary missing", checks["e-name"].detail)  # a name that cannot be printed: the same
        self.assertEqual(checks["f"].detail, "unreadable manifest: 'path' is not a string")
        self.assertIn("'allowed_extensions'", checks["g"].detail)
        self.assertIn("host binary missing", checks["h"].detail)  # a path os.stat refuses (NUL): not a traceback
        for name in ("a-list.json", "b", "c", "d-name", "e-name", "f", "g", "h"):
            self.assertEqual(checks[name].status, "warn", checks[name])
            self.assertEqual(len(checks[name].detail.splitlines()), 1)
            f"{checks[name].name} {checks[name].detail}".encode()  # what doctor prints

    def test_a_malformed_extension_list_never_hides_a_writable_host(self):
        hosts = self.home / "native-messaging-hosts"
        hosts.mkdir(parents=True)
        real = self.home / "host"
        real.write_text("#!/bin/sh\n")
        os.chmod(real, 0o777)
        # A manifest is UTF-8 JSON, so the host it names is text, which an ASCII file system encoding cannot turn
        # back into a path under a temporary folder named with 'é' (#986). The manifest names the same file through
        # a descriptor of it: a path in ASCII whatever the folder is called, and the file's own mode.
        descriptor = os.open(real, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        host = Path(f"/proc/self/fd/{descriptor}")
        for listed in ('"abc"', "[1]", '["\\ud800"]'):
            with self.subTest(listed=listed):
                manifest = hosts / "h.json"
                manifest.write_text(f'{{"name": "h", "path": "{host}", "allowed_extensions": {listed}}}', encoding="utf-8")
                check = doctor._check_manifest(manifest)
                self.assertEqual((check.status, check.detail), ("fail", f"host {host} is group/world-writable"))

    def test_a_host_removed_during_doctor_is_reported_as_missing(self):
        manifest = self.home / "h.json"
        manifest.write_text('{"name": "h", "path": "/usr/lib/h/host"}')
        # The host was there when its existence was checked and is gone when its mode is read.
        with (
            mock.patch.object(Path, "exists", return_value=True),
            mock.patch.object(doctor.os, "stat", side_effect=FileNotFoundError(2, "gone")),
        ):
            check = doctor._check_manifest(manifest)
        self.assertEqual((check.status, check.detail), ("warn", "host binary missing: /usr/lib/h/host"))

    def test_provider_set_repairs_a_provider_of_another_type_and_checks_the_rest(self):
        good = json.loads(self.prof.settings_path.read_text())
        for provider in (5, "\ud800"):
            with self.subTest(provider=provider):
                paths.write_private_file(self.prof.settings_path, json.dumps({**good, "provider": provider}))
                code, _out, said = self.cli("provider", "set", "builtin", "--profile", "work")
                self.assertEqual(code, 0, said)
                self.assertEqual(self.prof.load_settings()["provider"], "builtin")
        paths.write_private_file(self.prof.settings_path, json.dumps({**good, "provider": 5, "pending_prefs": None}))
        code, _out, said = self.cli("provider", "set", "builtin", "--profile", "work")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "unreadable Nulavio settings", "'pending_prefs'")

    def test_profile_list_reports_a_settings_link_that_leads_nowhere(self):
        profile.create("other")
        settings = profile.get("other").settings_path
        settings.unlink()
        settings.symlink_to(self.home / "nowhere.json")
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "symlink", str(settings).replace("\n", r"\n"))
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])

    @without_libsodium
    def test_a_folder_an_older_launcher_named_with_a_trailing_line_feed_is_reported_not_hidden(self):
        # #1056 review: a launcher before #1053 made and listed "work\n". This one no longer opens it, but says where
        # it is and how to get it back, as one line, in every place that would otherwise leave it out unseen.
        folder = paths.profiles_root() / "work\n"
        folder.mkdir(mode=0o700)
        shown = profile.shell_quoted(folder)  # as bash reads it back (round 2)
        with self.subTest("profile list"):
            code, out, said = self.cli("profile", "list")
            self.assertEqual(code, 1, said)
            self.assertOneLineError(said, shown, "rename", f"nulavio vault lock --path {shown}", "'.vault'")
            # A name to rename to is one with nothing of a profile there yet, its protection's staging folder too.
            self.assertIn("no NEW, NEW.vault or NEW.plaintext-migrating exists yet", said)
            # And what a name NEW may be, with one that is: `Work` would be refused too, and then shown nowhere (#1078).
            self.assertIn(profile.NAME_RULES, said)
            self.assertIn("such as work-2", said)
            self.assertEqual([line.split()[0] for line in out.splitlines()], ["work"])
        for argv in (("profile", "path", "work\n"), ("run", "--dry-run", "--profile", "work\n")):
            with self.subTest(argv=argv):
                code, out, said = self.cli(*argv)
                self.assertNotEqual(code, 0, said)
                self.assertOneLineError(said, shown, "rename")
                self.assertEqual(out, "")
        with self.subTest("doctor"):
            # A fail: what doctor checks in a listed profile is not looked at in it (round 3).
            failed = [c for c in doctor.check_profiles() if c.area == "profile" and c.status == "fail"]
            self.assertEqual(len(failed), 1, failed)
            self.assertEqual(failed[0].name, "'work\\n'")
            self.assertIn(shown, failed[0].detail)
            self.assertNotIn("\n", failed[0].detail)
        with self.subTest("vault status"):
            code, out, said = self.cli("vault", "status", "--json")
            self.assertEqual(code, 1, said)
            self.assertOneLineError(said, shown, "rename")
            self.assertEqual([item["profile"] for item in json.loads(out)], ["work"])
        # A name ending in a line feed is still refused where no such folder is there.
        folder.rmdir()
        code, out, said = self.cli("profile", "path", "work\n")
        self.assertNotEqual(code, 0, said)
        self.assertOneLineError(said, "profile names: 1-32 chars")

    def test_a_refused_folder_is_quoted_as_bash_reads_it_back(self):
        # Round 2 of the #1056 review: a repr pasted into a shell is another path, with a backslash and an "n".
        for name in ("work\n", "it's\n", "a\\b\n", "tab\there\n", "caf\u00e9\n", "raw\udcff\n"):
            # #1078: a Unicode line separator in the parent path (NULAVIO_HOME, XDG_DATA_HOME) is written as its bytes,
            # so that a reader splitting with str.splitlines() sees one line too. #1164: so is a bidi formatting
            # control, which would draw the rest of the path, the name too, in another order than bash reads it.
            for parent in (self.home, self.home / "a\u2028b\x85c\u2029d", self.home / "data\u202eatad"):
                with self.subTest(name=name, parent=str(parent)):
                    path = parent / name
                    quoted = profile.shell_quoted(path)
                    self.assertNotIn("\n", quoted)
                    self.assertEqual(len(quoted.splitlines()), 1, quoted)
                    self.assertEqual([c for c in quoted if c in BIDI_CONTROLS], [], quoted)
                    said = subprocess.run(["bash", "-c", f"printf %s {quoted}"], capture_output=True, check=True).stdout
                    self.assertEqual(said, os.fsencode(path))
        self.assertEqual(
            profile.shell_quoted(Path("/h/a\u2028b\x85c\u2029d")), "$'/h/a\\xe2\\x80\\xa8b\\xc2\\x85c\\xe2\\x80\\xa9d'"
        )
        # Every one of them, the Arabic letter mark's two bytes included, and as bash reads it back.
        path = Path("/h/" + "".join(BIDI_CONTROLS))
        quoted = profile.shell_quoted(path)
        self.assertEqual([c for c in quoted if c in BIDI_CONTROLS], [], quoted)
        self.assertTrue(quoted.isprintable(), quoted)
        self.assertEqual(
            quoted,
            "$'/h/\\xd8\\x9c\\xe2\\x80\\x8e\\xe2\\x80\\x8f\\xe2\\x80\\xaa\\xe2\\x80\\xab\\xe2\\x80\\xac"
            "\\xe2\\x80\\xad\\xe2\\x80\\xae\\xe2\\x81\\xa6\\xe2\\x81\\xa7\\xe2\\x81\\xa8\\xe2\\x81\\xa9'",
        )
        said = subprocess.run(["bash", "-c", f"printf %s {quoted}"], capture_output=True, check=True).stdout
        self.assertEqual(said, os.fsencode(path))

    def test_a_refused_folder_under_a_unicode_line_separator_is_said_in_one_line(self):
        # #1078: with U+2028, U+0085 or U+2029 in NULAVIO_HOME or XDG_DATA_HOME, the way back and an entry refused at
        # P.plaintext-migrating stay one line for str.splitlines(), not only for a split on "\n".
        for separator in ("\u2028", "\x85", "\u2029"):
            root = self.home / f"data{separator}home"
            folder = root / "work\n"
            vault_folder = root / "work\n.vault"
            vault_folder.mkdir(mode=0o700, parents=True)
            with self.subTest(separator=separator, state="vault"):
                said = "nulavio: " + profile.refused_folder_message(folder)
                self.assertEqual(len(said.splitlines()), 1, said)
                self.assertIn("NEW.vault", said)
            folder.mkdir(mode=0o700)
            with self.subTest(separator=separator, state="folder"):
                said = "nulavio: " + profile.refused_folder_message(folder)
                self.assertEqual(len(said.splitlines()), 1, said)
                self.assertIn("rename that folder", said)
            with self.subTest(separator=separator, state="staging"):
                # What tests/integration/test_vault_profiles.py counts with splitlines() when TMPDIR carries one.
                said = "nulavio: " + vault_cli.staging_refused(root / "work.plaintext-migrating", "a link")
                self.assertEqual(len(said.splitlines()), 1, said)

    def test_the_name_a_refused_folder_is_renamed_to_is_said_with_the_rules_and_a_valid_example(self):
        # #1078: the rules said are the ones the launcher applies, and the example is a name it opens.
        self.assertEqual(profile.validate_name("work-2"), "work-2")
        for name in ("Work", "-work", "a" * 33, "", "work_2"):
            with self.subTest(name=name), self.assertRaises(profile.ProfileError) as refused:
                profile.validate_name(name)
            self.assertEqual(str(refused.exception), f"profile names: {profile.NAME_RULES}")

    @without_libsodium
    def test_a_refused_name_whose_protection_was_interrupted_is_settled_by_path_first(self):
        # Round 2 of the #1056 review: an older launcher stopped while it protected "work\n" left the profile's files
        # in "work\n.plaintext-migrating", with no "work\n" beside it. That is said, with `vault status --path` first,
        # and that command preserves the legacy copy or puts a proven v1 copy back (#1181).
        folder = paths.profiles_root() / "work\n"
        staging = paths.profiles_root() / "work\n.plaintext-migrating"
        staging.mkdir(mode=0o700)
        (staging / "prefs.js").write_text("// the person's own\n")
        step = f"nulavio vault status --path {profile.shell_quoted(folder)}"
        for argv in (("profile", "list"), ("profile", "path", "work\n"), ("vault", "status")):
            with self.subTest(argv=argv):
                code, _out, said = self.cli(*argv)
                self.assertEqual(code, 1, said)
                self.assertOneLineError(said, step, "interrupted")
                self.assertNotIn("rename", said)
        with self.subTest("doctor"):
            said = [c for c in doctor.check_profiles() if c.name == "'work\\n'"]
            self.assertEqual([(c.status, step in c.detail) for c in said], [("fail", True)])
        argv = shlex.split(step.replace(profile.shell_quoted(folder), "PATH"))
        command = [str(folder) if a == "PATH" else a for a in argv[1:]]
        code, _out, said = self.cli(*command)
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "nothing was deleted", "move nothing")
        self.assertFalse(folder.exists())
        self.assertEqual((staging / "prefs.js").read_text(), "// the person's own\n")
        # The same path with genuine v1 records can be recovered without a cryptographic operation.
        root = storage.Container(folder).root
        root.mkdir(mode=0o700)
        record = b"0123456789abcdef" * 2 + b":" + str(staging.stat().st_ino).encode()  # the ID, and the folder's inode
        for stamped in (staging, root):
            os.setxattr(stamped, storage.MIGRATION_ATTR, record)
        code, _out, said = self.cli(*command)
        self.assertEqual(code, 0, said)
        self.assertEqual((folder / "prefs.js").read_text(), "// the person's own\n")
        self.assertFalse(staging.exists())
        # Put back, it is a refused folder again, with the rename that gets it back.
        code, _out, said = self.cli("profile", "list")
        self.assertOneLineError(said, "rename")
        # Its folder still there beside the staging folder (a copy stopped half way): the same step first.
        staging.mkdir(mode=0o700)
        code, _out, said = self.cli("vault", "status")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, step)

    @without_libsodium
    def test_a_refused_name_interrupted_over_a_dead_volume_still_says_the_path_step(self):
        # Round 4 of the #1056 review: on Python 3.11 to 3.13, Path.is_symlink() and Path.is_dir() raise any errno
        # but ENOENT, ENOTDIR, EBADF and ELOOP, and lstat on a protection's volume left at P with no daemon raises
        # ENOTCONN. On main `vault status 'work\n'` reached recover_interrupted(), which handles that; the look at P
        # this PR added must not end it in a bare OSError, and still sends to `vault status --path`.
        folder = paths.profiles_root() / "work\n"
        (paths.profiles_root() / "work\n.plaintext-migrating").mkdir(mode=0o700)
        step = f"nulavio vault status --path {profile.shell_quoted(folder)}"
        for python in ("3.14", "3.12"):
            with dead_at(folder, errno.ENOTCONN, python):
                for argv in (("vault", "status", "work\n"), ("profile", "path", "work\n")):
                    with self.subTest(python=python, argv=argv):
                        code, _out, said = self.cli(*argv)
                        self.assertEqual(code, 1, said)
                        self.assertOneLineError(said, step, "interrupted")
                        self.assertNotIn("fusermount", said)

    @without_libsodium
    def test_a_refused_name_over_a_dead_volume_is_unmounted_first_and_never_taken_for_its_vault_folder(self):
        # Round 5 of the #1056 review: a protected, unlocked profile under a refused name whose gocryptfs daemon is
        # gone, with no interrupted protection. Its P cannot be looked at (ENOTCONN; EACCES and EIO alike): on 3.11 to
        # 3.13 that ended `vault status 'work\n'` in a bare OSError, where main gave a status line, and on 3.14 it was
        # said as a lone P.vault, with a rename and a `mkdir NEW` beside a stale mount. It is said as there, unmounted
        # first, then settled by path.
        folder = paths.profiles_root() / "work\n"
        (paths.profiles_root() / "work\n.vault").mkdir(mode=0o700)
        quoted = profile.shell_quoted(folder)
        steps = (f"`fusermount -u {quoted}`", f"`nulavio vault status --path {quoted}`", "close Nulavio")
        for python in ("3.14", "3.12"):
            for err in (errno.ENOTCONN, errno.EACCES, errno.EIO):
                with dead_at(folder, err, python):
                    for argv in (("vault", "status", "work\n"), ("profile", "path", "work\n")):
                        with self.subTest(python=python, errno=errno.errorcode[err], argv=argv):
                            code, _out, said = self.cli(*argv)
                            self.assertEqual(code, 1, said)
                            self.assertOneLineError(said, *steps)
                            for wrong in ("mkdir", "NEW.vault", "encrypted folder", "rename"):
                                self.assertNotIn(wrong, said)
        # The listings too, with the volume's folder there to be listed: on 3.11 to 3.13 they stopped at that entry
        # before its name was checked (#1077).
        folder.mkdir(mode=0o700)
        for python in ("3.14", "3.12"):
            with dead_at(folder, errno.ENOTCONN, python):
                for argv in (("profile", "list"), ("vault", "status")):
                    with self.subTest(python=python, argv=argv):
                        code, out, said = self.cli(*argv)
                        self.assertEqual(code, 1, said)
                        self.assertOneLineError(said, *steps)
                        self.assertEqual([line.split()[0] for line in out.splitlines()], ["work"])
                failed = [c for c in doctor.check_profiles() if c.status == "fail"]
                self.assertEqual([(c.name, steps[0] in c.detail) for c in failed], [("'work\\n'", True)])
        folder.rmdir()
        # With no P.vault either, it is still said, not refused as a bad name.
        (paths.profiles_root() / "work\n.vault").rmdir()
        with dead_at(folder, errno.ENOTCONN, "3.14"):
            code, _out, said = self.cli("profile", "path", "work\n")
            self.assertEqual(code, 1, said)
            self.assertOneLineError(said, *steps)

    @without_libsodium
    def test_a_refused_name_whose_staging_or_vault_folder_cannot_be_looked_at_is_said_and_the_others_listed(self):
        # #1077 review: the look at what is beside a refused name, its staging folder and its P.vault, went through
        # Path.is_dir(), which raises on 3.11 to 3.13 for an errno but ENOENT, ENOTDIR, EBADF and ELOOP: the three
        # listings, which look for refused names, ended in a traceback (and `vault status` printed no row), and on
        # 3.14 a P.vault that cannot be looked at, with no P, was left out unseen. Such an entry is there: a staging
        # folder is the interrupted protection (`vault status --path` first, never a rename that would leave it
        # behind), a P.vault is the protected profile's encrypted folder. The same in both versions.
        folder = paths.profiles_root() / "work\n"
        quoted = profile.shell_quoted(folder)
        interrupted = (f"nulavio vault status --path {quoted}", "interrupted")
        restored = ("encrypted folder", "NEW.vault")
        cases = [(".plaintext-migrating", True, interrupted), (".plaintext-migrating", False, interrupted)]
        cases.append((".vault", False, restored))
        for suffix, with_folder, words in cases:
            beside = paths.profiles_root() / f"work\n{suffix}"
            beside.mkdir(mode=0o700)
            if with_folder:
                folder.mkdir(mode=0o700)
            for python in ("3.14", "3.12"):
                for err in (errno.ENOTCONN, errno.EIO):
                    case = dict(beside=suffix, folder=with_folder, python=python, errno=errno.errorcode[err])
                    with dead_at(beside, err, python):
                        listings = (("profile", "list"), ("vault", "status"))
                        for argv in (*listings, ("profile", "path", "work\n"), ("vault", "status", "work\n")):
                            with self.subTest(argv=argv, **case):
                                code, out, said = self.cli(*argv)
                                self.assertEqual(code, 1, said)
                                self.assertOneLineError(said, quoted, *words)
                                if argv in listings:
                                    self.assertEqual([line.split()[0] for line in out.splitlines()], ["work"])
                                if words is interrupted:
                                    self.assertNotIn("rename", said)
                        if words is interrupted:
                            # The step it gives, over a staging folder it cannot look at: refused in one line, and
                            # nothing is moved.
                            with self.subTest("vault status --path", **case):
                                code, out, said = self.cli("vault", "status", "--path", str(folder))
                                self.assertEqual((code, out), (1, ""), said)
                                self.assertOneLineError(said, "nothing was changed")
                                self.assertEqual(folder.is_dir(), with_folder)
                        with self.subTest("vault status --json", **case):
                            code, out, said = self.cli("vault", "status", "--json")
                            self.assertEqual(code, 1, said)
                            self.assertOneLineError(said, quoted, *words)
                            self.assertEqual(json.loads(out), [{"profile": "work", "encrypted": False}])
                        with self.subTest("doctor", **case):
                            failed = [c for c in doctor.check_profiles() if c.status == "fail"]
                            self.assertEqual([c.name for c in failed], ["'work\\n'"])
                            for part in words:
                                self.assertIn(part, failed[0].detail)
            beside.rmdir()
            if with_folder:
                folder.rmdir()
        # A link at P.vault is still not taken for its encrypted folder, followed or not: with nothing else there,
        # no refused name is said.
        link = paths.profiles_root() / "work\n.vault"
        link.symlink_to(self.home / "closed" / "inside")
        for python in ("3.14", "3.12"):
            with self.subTest("link at P.vault", python=python), dead_at(link, errno.EACCES, python, through_link=True):
                code, out, said = self.cli("profile", "list")
                self.assertEqual((code, said), (0, ""))
                self.assertEqual([line.split()[0] for line in out.splitlines()], ["work"])

    @without_libsodium
    def test_the_listings_say_an_entry_they_cannot_look_at_and_list_the_others(self):
        # #1077: on Python 3.11 to 3.13, Path.is_dir() raises any errno but ENOENT, ENOTDIR, EBADF and ELOOP, and the
        # listings looked at every entry with it before checking its name: a protected profile's volume whose daemon
        # is gone (ENOTCONN) or a link into a folder this user cannot enter (EACCES) ended `profile list`, doctor and
        # `vault status` with a traceback, and on 3.14 the entry was left out unseen. It is said, as one line, and the
        # other profiles are still listed. Both versions are reproduced here, whichever one runs the test.
        profile.create("other")
        entry = paths.profiles_root() / "mid"  # between "other" and "work"
        entry.mkdir(mode=0o700)
        cases = [(errno.ENOTCONN, False, "fusermount -u"), (errno.EIO, False, "cannot be looked at")]
        cases.append((errno.EACCES, True, "is a link"))
        for python in ("3.14", "3.12"):
            for err, through_link, words in cases:
                if through_link:
                    entry.rmdir()
                    entry.symlink_to(self.home / "closed" / "inside")
                looked_at = dead_at(entry, err, python, through_link=through_link)
                with self.subTest(python=python, errno=errno.errorcode[err]), looked_at:
                    code, out, said = self.cli("profile", "list")
                    self.assertEqual(code, 1, said)
                    self.assertOneLineError(said, profile.shell_quoted(entry), os.strerror(err), words, "so it is skipped")
                    self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])
                    if err != errno.ENOTCONN:
                        self.assertNotIn("fusermount", said)

                    failed = [c for c in doctor.check_profiles() if c.status == "fail"]
                    self.assertEqual([c.name for c in failed], ["mid"])
                    self.assertIn(words, failed[0].detail)
                    self.assertNotIn("\n", failed[0].detail)
                    # "Skipped", not "not listed": doctor checks rather than lists, and `vault status` lists it as a
                    # row (#1077 review).
                    self.assertIn("so it is skipped", failed[0].detail)
                    self.assertNotIn("listed", failed[0].detail)
                    named = {c.name for c in doctor.check_profiles()}
                    self.assertTrue({"other permissions", "work permissions"} <= named, named)

                    code, out, said = self.cli("vault", "status", "--json")
                    self.assertEqual((code, said), (1, ""))
                    listing = json.loads(out)
                    self.assertEqual([item["profile"] for item in listing], ["mid", "other", "work"])
                    self.assertEqual(listing[0], {"profile": "mid", "error": "entry-unreadable", "errno": errno.errorcode[err]})
                    self.assertEqual(listing[1:], [{"profile": n, "encrypted": False} for n in ("other", "work")])
                    code, out, said = self.cli("vault", "status")
                    self.assertEqual((code, said), (1, ""))
                    lines = out.splitlines()
                    self.assertEqual([line.split()[0] for line in lines], ["mid", "other", "work"])
                    self.assertIn(profile.shell_quoted(entry), lines[0])
                    self.assertIn(words, lines[0])
                    self.assertIn("so it is skipped", lines[0])
                    self.assertNotIn("listed", lines[0])
                if through_link:
                    entry.unlink()
                    entry.mkdir(mode=0o700)
        # Looked at again once it can be: a folder, listed as a profile.
        code, out, said = self.cli("profile", "list")
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["mid", "other", "work"])

    def test_a_refused_name_that_is_a_link_is_never_followed(self):
        # Round 2 of the #1056 review: a lock through it would lock what it leads to, and a rename would move only
        # the link. It is said as a link, with no lock or rename of a profile, and doctor still fails it.
        link = paths.profiles_root() / "work\n"
        link.symlink_to(self.prof.path)
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, profile.shell_quoted(link), "is a link")
        self.assertNotIn("vault lock", said)
        self.assertNotIn("NEW", said)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["work"])
        failed = [c for c in doctor.check_profiles() if c.status == "fail"]
        self.assertEqual([c.name for c in failed], ["'work\\n'", "'work\\n' permissions"])
        self.assertIn("symlink", failed[1].detail)
        self.assertNotIn("\n", failed[1].detail)

    def test_doctor_still_fails_a_refused_folder_open_to_others(self):
        # Round 2 of the #1056 review: listed by the older launcher, its mode failed doctor; refused, it still does.
        folder = paths.profiles_root() / "work\n"
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o755)
        failed = [c for c in doctor.check_profiles() if c.status == "fail"]
        self.assertEqual([c.name for c in failed], ["'work\\n'", "'work\\n' permissions"])
        self.assertIn("0755", failed[1].detail)
        self.assertIn(profile.shell_quoted(folder), failed[1].detail)
        self.assertNotIn("\n", failed[1].detail)
        os.chmod(folder, 0o700)
        self.assertEqual([c.name for c in doctor.check_profiles() if c.status == "fail"], ["'work\\n'"])

    def test_doctor_fails_a_refused_folder_whose_settings_it_does_not_read(self):
        # Round 3 of the #1056 review: listed by the older launcher, a folder of the user's with mode 000 failed
        # doctor at its settings, and an open one at the Guard's audit. Refused, those are not looked at, and doctor
        # still fails (it passed with a warning before).
        folder = paths.profiles_root() / "work\n"
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0)
        try:
            # A fail makes `nulavio doctor` exit 1 (cmd_doctor).
            self.assertEqual([c.name for c in doctor.check_profiles() if c.status == "fail"], ["'work\\n'"])
        finally:
            os.chmod(folder, 0o700)

    def test_a_refused_name_with_only_its_vault_folder_says_how_to_get_it_back(self):
        # Round 3 of the #1056 review: a protected profile restored as its one P.vault folder, with no P, which a
        # launcher before #1053 showed by name (`vault status`). It is said, with its own way back: no lock or
        # rename of a P that is not there, and the empty folder NEW its volume is opened at.
        vault_folder = paths.profiles_root() / "work\n.vault"
        vault_folder.mkdir(mode=0o700)
        folder = paths.profiles_root() / "work\n"
        for argv in (("profile", "list"), ("profile", "path", "work\n")):
            with self.subTest(argv=argv):
                code, _out, said = self.cli(*argv)
                self.assertEqual(code, 1, said)
                self.assertOneLineError(
                    said, profile.shell_quoted(folder), profile.shell_quoted(vault_folder), "NEW.vault", "mkdir -m 700 NEW"
                )
                self.assertIn("no NEW, NEW.vault or NEW.plaintext-migrating exists yet", said)
                self.assertIn(profile.NAME_RULES, said)  # #1078
                self.assertIn("such as work-2", said)
                self.assertNotIn("vault lock", said)
        failed = [c for c in doctor.check_profiles() if c.status == "fail"]
        self.assertEqual([c.name for c in failed], ["'work\\n'"])
        # A link there is not taken for it.
        vault_folder.rmdir()
        vault_folder.symlink_to(self.prof.path)
        self.assertEqual(profile.refused_folders(), [])

    def test_a_lock_with_a_pid_no_process_can_have_is_not_running(self):
        os.symlink("127.0.0.1:+99999999999999999999", self.prof.path / "lock")
        self.assertIsNone(self.prof.running_pid())
        profile.create("other")
        paths.write_private_file(self.prof.settings_path, '{"schema": ')
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])
        self.assertIn("stopped", out.splitlines()[1])

    def test_a_lock_with_pid_zero_is_not_running(self):
        # os.kill(0, 0) asks about the caller's own process group, which is always there.
        os.symlink("127.0.0.1:+0", self.prof.path / "lock")
        self.assertIsNone(self.prof.running_pid())

    def test_provider_set_replaces_a_provider_pref_of_another_type_and_checks_the_others(self):
        good = json.loads(self.prof.settings_path.read_text())
        paths.write_private_file(self.prof.settings_path, json.dumps({**good, "pending_prefs": {"signon.rememberSignons": None}}))
        code, _out, said = self.cli("provider", "set", "builtin", "--profile", "work")
        self.assertEqual(code, 0, said)
        self.assertIs(self.prof.load_settings()["pending_prefs"]["signon.rememberSignons"], True)
        paths.write_private_file(self.prof.settings_path, json.dumps({**good, "pending_prefs": {"browser.startup.page": None}}))
        code, _out, said = self.cli("provider", "set", "builtin", "--profile", "work")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "unreadable Nulavio settings", "'pending_prefs'")

    def test_doctor_reports_malformed_settings_and_not_missing_ones(self):
        good = json.loads(self.prof.settings_path.read_text())
        paths.write_private_file(self.prof.settings_path, json.dumps({**good, "pending_prefs": None}))
        checks = doctor.check_seeds(self.prof)
        self.assertEqual([(c.area, c.name, c.status) for c in checks], [("profile", "work settings", "fail")])
        self.assertIn("'pending_prefs'", checks[0].detail)
        self.prof.settings_path.unlink()  # a profile not set up, or a locked protected one
        self.assertEqual(doctor.check_seeds(self.prof), [])

    def test_doctor_reports_settings_it_cannot_open_and_not_missing_ones(self):
        # #947: settings that are there but cannot be read stop `run`, so doctor fails the profile too.
        settings = self.prof.settings_path
        shown = as_reported(settings)  # as the report shows it under any temporary folder (#986)
        denied = PermissionError(13, "Permission denied", str(settings))
        with mock.patch.object(paths, "read_private_file", side_effect=denied):  # mode 000, as root sees it too
            checks = doctor.check_seeds(self.prof)
        self.assertEqual(
            [(c.area, c.name, c.status, c.detail) for c in checks],
            [("profile", "work settings", "fail", f"{shown}: Permission denied")],
        )
        settings.unlink()
        settings.mkdir()  # a folder in its place
        checks = doctor.check_seeds(self.prof)
        self.assertEqual([(c.area, c.name, c.status) for c in checks], [("profile", "work settings", "fail")])
        # Python's file object refuses the folder (EISDIR) before read_private_file's own check would.
        self.assertIn(checks[0].detail, (f"{shown}: Is a directory", f"not a regular file: {shown}"))
        settings.rmdir()  # a profile not set up
        self.assertEqual(doctor.check_seeds(self.prof), [])
        # The error of the open is the one reported, with no second look at the path (#963 round 2): settings gone
        # since, or a regular file in place of the nulavio/ folder, which `run` refuses (ENOTDIR).
        with mock.patch.object(paths, "read_private_file", side_effect=denied):
            checks = doctor.check_seeds(self.prof)
        self.assertEqual(
            [(c.name, c.status, c.detail) for c in checks], [("work settings", "fail", f"{shown}: Permission denied")]
        )
        self.prof.meta_dir.rmdir()
        self.prof.meta_dir.write_text("")
        self.prof.meta_dir.chmod(0o700)
        self.assertEqual(
            [(c.name, c.status, c.detail) for c in doctor.check_seeds(self.prof)],
            [("work settings", "fail", f"{shown}: Not a directory")],
        )
        self.prof.meta_dir.unlink()
        shutil.rmtree(self.prof.path)
        self.prof.path.mkdir(mode=0o500)  # a locked protected profile: its empty, read-only mount point
        try:
            self.assertEqual(doctor.check_seeds(self.prof), [])
        finally:
            os.chmod(self.prof.path, 0o700)

    def test_doctor_reports_settings_it_cannot_open_under_a_path_that_is_not_utf8(self):
        # #963 round 3: a byte that is not UTF-8 in NULAVIO_HOME comes as a lone surrogate; the report stays UTF-8.
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": os.fsdecode(bytes(self.home) + b"-\xff")}):
            prof = profile.create("odd")
            denied_error = PermissionError(13, "Permission denied", str(prof.settings_path))
            with mock.patch.object(paths, "read_private_file", side_effect=denied_error):
                denied = doctor.check_seeds(prof)
            shutil.rmtree(prof.meta_dir)
            prof.meta_dir.symlink_to(self.home)
            linked = doctor.check_seeds(prof)
        shown = as_reported(prof.path)
        self.assertEqual(
            [(c.name, c.status, c.detail) for c in denied + linked],
            [
                ("odd settings", "fail", f"{shown}/nulavio/settings.json: Permission denied"),
                ("odd settings", "fail", f"refusing to use symlink: {shown}/nulavio"),
            ],
        )
        self.assertIn(f"-{ODD_BYTE}/", shown)
        doctor.to_json(denied + linked).encode("utf-8")  # what `doctor --json` prints

    def test_doctor_reports_a_refused_guard_file_under_a_path_that_is_not_utf8(self):
        # #962 round 3: the Guard's refusal names the path; with a byte that is not UTF-8 in NULAVIO_HOME the
        # report stays UTF-8, as `main` gave a clean refusal there and not a traceback.
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": os.fsdecode(bytes(self.home) + b"-\xff")}):
            prof = profile.create("odd")
            prof.path.joinpath("user.js").symlink_to(self.home / "elsewhere.js")
            checks = [c for c in doctor.check_guard(prof) if c.status == "fail"]
        shown = as_reported(prof.path)
        self.assertEqual(len(checks), 1, checks)
        self.assertIn(f"{shown}/user.js", checks[0].detail)
        self.assertIn(f"-{ODD_BYTE}/", checks[0].detail)
        doctor.to_json(checks).encode("utf-8")  # what `doctor --json` prints

    @unittest.skipUnless(sys.getfilesystemencoding() == "utf-8", "only a UTF-8 file system encoding gives a lone surrogate")
    def test_doctor_prints_every_detail_as_utf8_under_a_path_that_is_not_utf8(self):
        # #971: a profile folder of mode 0755 (check_profiles), a settings.json that is not JSON (check_seeds) and a
        # native-messaging folder (a manifest file name, and the folder named in a detail) under NULAVIO_HOME with a
        # byte that is not UTF-8. `doctor` printed the lone surrogate those paths come with, and UTF-8 output ended in
        # UnicodeEncodeError, in both forms.
        home = Path(os.fsdecode(bytes(self.home) + b"-\xff"))
        with mock.patch.dict(os.environ, {"NULAVIO_HOME": str(home)}):
            prof = profile.create("odd")
            os.chmod(prof.path, 0o755)
            paths.write_private_file(prof.settings_path, b"{not json")
            hosts = home / "hosts"
            hosts.mkdir()
            # A manifest is JSON, so the host it names is text: the root folder is a path that is UTF-8 whatever the
            # temporary folder is called (review 1 of #975). Its mode is the system's, so it is read as 0755 here: a
            # container's root may be writable, which this test is not about (review 2).
            host = Path("/")
            real_stat = os.stat

            def host_stat(path, *args, **kwargs):
                st = real_stat(path, *args, **kwargs)
                if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(host):
                    return os.stat_result((stat.S_IFDIR | 0o755, *tuple(st)[1:]))
                return st

            hosts.joinpath("odd.host.json").write_text(json.dumps({"name": "odd.host", "path": str(host)}))
            hosts.joinpath(os.fsdecode(b"\xff.json")).write_text("{not json")  # named by its file name
            system = ("check_engine", "check_platform", "check_media", "check_secrets", "check_1password")
            with (
                mock.patch.object(doctor, "NATIVE_MANIFEST_DIRS", [hosts]),
                mock.patch.object(doctor.os, "stat", host_stat),
                mock.patch.multiple(doctor, **{name: mock.DEFAULT for name in system}) as stubs,
            ):
                for stub in stubs.values():
                    stub.return_value = []
                code, as_json, said = self.cli("doctor", "--json")
                text_code, as_text, text_said = self.cli("doctor")
        shown = as_reported(prof.path)
        self.assertIn("-\\xff/", shown)
        self.assertEqual((code, text_code, said, text_said), (1, 1, "", ""))
        as_json.encode("utf-8")  # what a UTF-8 stdout takes
        as_text.encode("utf-8")
        details = {(c["area"], c["name"]): c["detail"] for c in json.loads(as_json)}
        self.assertEqual(details[("profile", "odd permissions")], f"{shown}: mode 0755 broader than 0700")
        self.assertEqual(details[("profile", "odd settings")], f"unreadable Nulavio settings in {shown}/nulavio/settings.json")
        hosts_shown = as_reported(hosts)
        self.assertEqual(details[("native-messaging", "odd.host")], f"{host} (allowed: none) [{hosts_shown}]")
        self.assertRegex(details[("native-messaging", "\\xff.json")], "^unreadable manifest: ")
        for (area, name), detail in details.items():
            self.assertNotRegex(detail, "[\ud800-\udfff]", (area, name))
            row = f"{name}: {detail}"
            self.assertIn(row.replace("\n", r"\n") if area in ("profile", "guard") else row, as_text)

    def test_doctor_escapes_each_lone_surrogate_on_its_own(self):
        # Review 1 of #975: two escaped bytes that are UTF-8 together (as a rule's text in guard-rules.json may hold)
        # stay two bytes, and one reads the same whatever else the text holds.
        check = doctor.Check("guard", "\udcc3\udca9", "info", "\udcff \ud800 é")
        self.assertEqual((check.name, check.detail), ("\\xc3\\xa9", "\\xff \\ud800 é"))
        self.assertEqual(doctor.Check("guard", "x", "info", "\udcff").detail, "\\xff")
        self.assertEqual(doctor.Check("guard", "x", "info", check.detail).detail, check.detail)  # idempotent

    def test_an_explicit_null_extension_name_or_version_is_reported(self):
        # #947: a key that is there with null is damaged, like a number; a key that is not there is not.
        for entry in ({"version": None, "defaultLocale": {"name": "X"}}, {"version": "1", "defaultLocale": {"name": None}}):
            with self.subTest(entry=entry):
                registry = {"addons": [{"id": "x@y", "type": "extension", "location": "app-profile", "active": True, **entry}]}
                self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
                code, out, said = self.cli("extensions", "list", "--profile", "work")
                self.assertEqual(code, 1, said)
                self.assertOneLineError(said, "extensions.json", "x@y", "not text")
        registry = {"addons": [{"id": "x@y", "type": "extension", "location": "app-profile", "defaultLocale": {}}]}
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        code, out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual((code, said), (0, ""))
        self.assertIn(["(unpinned)", "?", "x@y"], [line.split() for line in out.splitlines()])

    def test_a_missing_host_does_not_hide_a_malformed_extension_list(self):
        # #947: reinstalling the host does not make this manifest usable, so its own list is named too.
        manifest = self.home / "h.json"
        bad_list = "unreadable manifest: 'allowed_extensions' is not a list of strings"
        for listed in ("null", '"abc"', "[1]"):
            with self.subTest(listed=listed):
                manifest.write_text(f'{{"name": "h", "path": "/nonexistent/host", "allowed_extensions": {listed}}}')
                check = doctor._check_manifest(manifest)
                self.assertEqual((check.status, check.detail), ("warn", f"host binary missing: /nonexistent/host; {bad_list}"))
                with mock.patch.object(doctor.os, "stat", side_effect=PermissionError(13, "Permission denied")):
                    check = doctor._check_manifest(manifest)
                self.assertEqual(
                    (check.status, check.detail),
                    ("warn", f"host binary cannot be inspected: /nonexistent/host: Permission denied; {bad_list}"),
                )

    def test_profile_list_names_a_settings_folder_link_into_a_folder_it_cannot_enter(self):
        # #947: on Python 3.11 to 3.13, Path.is_symlink() and Path.exists() raise PermissionError for a path through
        # a link into a folder this user cannot enter; 3.14 says False. Those versions are reproduced here, for root
        # too, who enters every folder.
        profile.create("other")
        meta = profile.get("other").meta_dir
        shutil.rmtree(meta)
        locked = self.home / "locked"
        locked.mkdir(mode=0o700)
        meta.symlink_to(locked)
        real_is_symlink, real_exists = Path.is_symlink, Path.exists

        def through_link(path: Path) -> None:
            if meta in path.parents:
                raise PermissionError(13, "Permission denied", str(path))

        def is_symlink(path: Path) -> bool:
            through_link(path)
            return real_is_symlink(path)

        def exists(path: Path, *args, **kwargs) -> bool:
            through_link(path)
            return real_exists(path, *args, **kwargs)

        os.chmod(locked, 0)
        try:
            with mock.patch.object(Path, "is_symlink", is_symlink), mock.patch.object(Path, "exists", exists):
                code, out, said = self.cli("profile", "list")
        finally:
            os.chmod(locked, 0o700)
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, f"refusing to use symlink: {meta}".replace("\n", r"\n"))
        self.assertNotIn("settings.json", said)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])

    def test_json_nested_deeper_than_the_decoder_goes_is_unreadable(self):
        deep = "[" * 200000 + "]" * 200000
        profile.create("other")
        paths.write_private_file(profile.get("other").settings_path, f'{{"schema": 1, "x": {deep}}}')
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "unreadable Nulavio settings", "other")
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])
        manifest = self.home / "h.json"
        manifest.write_text(f'{{"name": "h", "path": "/bin/sh", "allowed_extensions": {deep}}}')
        check = doctor._check_manifest(manifest)
        self.assertEqual(check.status, "warn")
        self.assertTrue(check.detail.startswith("unreadable manifest: "), check.detail)
        self.prof.path.joinpath("extensions.json").write_text(f'{{"addons": {deep}}}')
        self.assertEqual(extensions.installed_in_profile(self.prof.path), [])

    def test_profile_list_reports_a_settings_folder_link_that_leads_nowhere(self):
        profile.create("other")
        meta = profile.get("other").meta_dir
        meta.rename(self.home / "moved")
        meta.symlink_to(self.home / "nowhere")
        code, out, said = self.cli("profile", "list")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "symlink", str(meta).replace("\n", r"\n"))
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["other", "work"])

    def test_a_host_that_cannot_be_inspected_is_not_called_missing(self):
        manifest = self.home / "h.json"
        manifest.write_text('{"name": "h", "path": "/usr/lib/h/host"}')
        with mock.patch.object(doctor.os, "stat", side_effect=PermissionError(13, "Permission denied")):
            check = doctor._check_manifest(manifest)
        self.assertEqual(
            (check.status, check.detail), ("warn", "host binary cannot be inspected: /usr/lib/h/host: Permission denied")
        )

    def test_an_extension_version_of_another_type_is_listed_as_unknown_and_reported(self):
        registry = {
            "addons": [
                {"id": "x@y", "type": "extension", "location": "app-profile", "version": {"a": 1}, "active": True,
                 "defaultLocale": {"name": ["not", "a", "name"]}},
            ]
        }  # fmt: skip
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        code, out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "extensions.json", "x@y", "not text")
        unpinned = [line for line in out.splitlines() if line.startswith("(unpinned)")]
        self.assertEqual(len(unpinned), 1, out)
        self.assertEqual(unpinned[0].split(), ["(unpinned)", "?", "x@y"])

    def test_a_damaged_entry_whose_id_has_a_line_break_is_reported_on_one_line(self):
        # The id comes from a file the browser can write: a line break must not split the message, or start a forged one.
        registry = {
            "addons": [
                {"id": "x@y\nnulavio: forged", "type": "extension", "location": "app-profile", "version": 5, "active": True,
                 "defaultLocale": {"name": "X"}},
            ]
        }  # fmt: skip
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        code, _out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "'x@y\\nnulavio: forged'", "not text")

    def test_a_well_formed_registry_lists_with_exit_zero(self):
        registry = {"addons": [{"id": "x@y", "type": "extension", "location": "app-profile", "version": "1.2", "active": True}]}
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        code, out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual((code, said), (0, ""))
        self.assertIn(["(unpinned)", "1.2", "x@y"], [line.split() for line in out.splitlines()])

    def test_extension_text_that_cannot_be_printed_is_listed_as_unknown(self):
        registry = {
            "addons": [
                {"id": "x@y", "type": "extension", "location": "app-profile", "version": "\ud800", "active": True,
                 "defaultLocale": {"name": "\udcff"}},
                {"id": "\ud800@y", "type": "extension", "location": "app-profile", "version": "1", "active": True},
            ]
        }  # fmt: skip
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        code, out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual(code, 1, said)
        self.assertOneLineError(said, "x@y", "not text")
        out.encode()  # what a UTF-8 terminal gets
        unpinned = [line for line in out.splitlines() if line.startswith("(unpinned)")]
        self.assertEqual([line.split() for line in unpinned], [["(unpinned)", "?", "x@y"]])

    def test_the_start_page_never_shows_the_pinned_filter_version_for_an_unknown_registered_one(self):
        ublock = extensions.load_lock()["ublock-origin"]
        registry = {"addons": [{"id": ublock.id, "type": "extension", "location": "app-profile", "version": 3, "active": True}]}
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        self.assertEqual(cli._filter_context(self.prof)["filter"], ublock.name)
        self.prof.path.joinpath("extensions.json").unlink()
        self.prof.path.joinpath("extensions").mkdir()
        self.prof.path.joinpath("extensions", f"{ublock.id}.xpi").write_bytes(b"")
        self.assertEqual(cli._filter_context(self.prof)["filter"], f"{ublock.name} {ublock.version}")  # not registered yet

    @contextlib.contextmanager
    def unenterable(self, value: int, folder: Path | None = None):
        """The profile folder (or `folder`, its nulavio/ one) at mode `value`, which can be listed but not entered,
        with Path.exists() and Path.is_dir() raising PermissionError for what is in it, as Python 3.12's do (#1293);
        3.14 and later return False. Reproduced from the mode, so that it holds on every Python and for root too, who
        enters every folder."""
        folder = folder or self.prof.path
        before = stat.S_IMODE(os.stat(folder).st_mode)

        def as_on_312(real):
            def check(path, *args, **kwargs):
                if folder in Path(path).parents and not os.stat(folder).st_mode & stat.S_IXUSR:
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return real(path, *args, **kwargs)

            return check

        folder.chmod(value)
        try:
            with (
                mock.patch.object(Path, "exists", as_on_312(Path.exists)),
                mock.patch.object(Path, "is_dir", as_on_312(Path.is_dir)),
            ):
                yield
        finally:
            folder.chmod(before)  # before the temporary folder is removed

    def put_ublock(self) -> extensions.LockedExtension:
        """uBlock Origin registered, and waiting in extensions/: what an unenterable folder hides."""
        ublock = extensions.load_lock()["ublock-origin"]
        registry = {"addons": [{"id": ublock.id, "type": "extension", "location": "app-profile", "version": "1", "active": True}]}
        self.prof.path.joinpath("extensions.json").write_text(json.dumps(registry))
        self.prof.path.joinpath("extensions").mkdir()
        self.prof.path.joinpath("extensions", f"{ublock.id}.xpi").write_bytes(b"")
        return ublock

    def test_the_extensions_of_a_profile_folder_that_cannot_be_entered_are_read_as_unreadable(self):
        # #1293: like a registry that is not JSON, and with nothing raised, whatever the Python.
        self.put_ublock()
        for value in (0o600, 0o400):
            with self.subTest(mode=oct(value)), self.unenterable(value):
                self.assertEqual(extensions.installed_in_profile(self.prof.path), [])
        self.assertEqual(len(extensions.installed_in_profile(self.prof.path)), 1)  # entered again, it is read

    def test_the_start_page_filter_of_a_profile_folder_that_cannot_be_entered_is_absent(self):
        # #1293: `nulavio run` reads it before it prepares the profile.
        self.put_ublock()
        for value in (0o600, 0o400):
            with self.subTest(mode=oct(value)), self.unenterable(value):
                self.assertEqual(cli._filter_context(self.prof), {"filter": "", "filter_state": "absent"})

    def test_extensions_list_refuses_a_profile_folder_that_cannot_be_entered_and_gives_the_chmod(self):
        # #1293: not a list of pins said to be absent from a folder it could not look into.
        self.put_ublock()
        quoted = profile.shell_quoted(self.prof.path)
        for value in (0o600, 0o400):
            with self.subTest(mode=oct(value)):
                with self.unenterable(value):
                    code, out, said = self.cli("extensions", "list", "--profile", "work")
                self.assertEqual((code, out), (1, ""), said)
                self.assertOneLineError(said, f"{quoted}: ", "cannot be entered", f"run `chmod 0700 {quoted}`")
        code, out, said = self.cli("extensions", "list", "--profile", "work")  # after that chmod
        self.assertEqual((code, said), (0, ""))
        self.assertIn("active", out.split())
        with self.unenterable(0o500):  # as a locked protected profile's folder: it can be entered, and is listed
            code, out, said = self.cli("extensions", "list", "--profile", "work")
        self.assertEqual((code, said), (0, ""))
        self.assertIn("active", out.split())

    def test_run_refuses_a_profile_folder_that_cannot_be_entered_and_gives_the_chmod(self):
        # #1294: not a bare PermissionError (Python 3.12), nor "does not exist yet; run `nulavio setup`" (newer ones).
        quoted = profile.shell_quoted(self.prof.path)
        for value in (0o600, 0o400):
            with self.subTest(mode=oct(value)):
                with self.unenterable(value):
                    code, out, said = self.cli("run", "--dry-run", "--profile", "work")
                self.assertEqual((code, out), (1, ""), said)
                self.assertOneLineError(said, f"{quoted}: ", "cannot be entered", f"run `chmod 0700 {quoted}`")
        code, out, said = self.cli("run", "--dry-run", "--profile", "work")  # after that chmod
        self.assertEqual((code, said), (0, ""))
        self.assertIn(str(self.prof.path), shlex.split(out))
        # As a locked protected profile's folder: it can be entered, so it is not refused here. Preparing writes to
        # it, which this mode does not allow but root does: that is left out, so the start goes on to the end.
        with self.unenterable(0o500), mock.patch.object(profile, "prepare_for_launch", return_value=[]):
            code, out, said = self.cli("run", "--dry-run", "--profile", "work")
        self.assertEqual((code, said), (0, ""))
        self.assertIn(str(self.prof.path), shlex.split(out))

    def test_run_refuses_a_nulavio_folder_that_cannot_be_entered_and_gives_the_chmod(self):
        # #1302: the profile folder can be entered, its nulavio/ folder cannot. Not a bare PermissionError (Python
        # 3.12) from reading settings.json, nor "does not exist yet; run `nulavio setup`" (newer ones).
        quoted = profile.shell_quoted(self.prof.meta_dir)
        for value in (0o600, 0o400):
            with self.subTest(mode=oct(value)):
                with self.unenterable(value, self.prof.meta_dir):
                    code, out, said = self.cli("run", "--dry-run", "--profile", "work")
                self.assertEqual((code, out), (1, ""), said)
                self.assertOneLineError(said, f"{quoted}: ", "cannot be entered", f"run `chmod 0700 {quoted}`")
                self.assertNotIn("nulavio setup", said)
        code, out, said = self.cli("run", "--dry-run", "--profile", "work")  # after that chmod
        self.assertEqual((code, said), (0, ""))
        self.assertIn(str(self.prof.path), shlex.split(out))

    def test_run_names_no_chmod_for_a_nulavio_entry_that_is_not_a_folder(self):
        # #1302: only a folder is told to be entered; a file in its place (no search bit) is what it was before.
        shutil.rmtree(self.prof.meta_dir)
        self.prof.meta_dir.write_text("")
        self.prof.meta_dir.chmod(0o600)
        code, out, said = self.cli("run", "--dry-run", "--profile", "work")
        self.assertEqual((code, out), (1, ""), said)
        self.assertNotIn("chmod", said)
        self.assertNotIn("cannot be entered", said)


class OnePasswordDoctorTest(unittest.TestCase):
    """#81: doctor says how the 1Password desktop app learns the Nulavio build, and never writes its file."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.app = self.tmp / "opt" / "1password"
        self.allowed = self.tmp / "etc" / "1password" / "custom_allowed_browsers"
        for name, value in (("ONEPASSWORD_APP", (self.app,)), ("ONEPASSWORD_ALLOWED", self.allowed)):
            patcher = mock.patch.object(doctor, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root_owned = mock.patch.object(doctor, "_root_owned", return_value=True)
        self.root_owned.start()
        self.addCleanup(self.root_owned.stop)

    def test_nothing_without_the_desktop_app(self):
        self.assertEqual(doctor.check_1password(Path("/usr/lib64/nulavio/nulavio")), [])

    def test_a_name_that_is_not_plain_gets_no_command(self):
        # The command is pasted into a root shell: a file name with shell characters never goes into it.
        self.app.parent.mkdir(parents=True)
        self.app.touch()
        (check,) = doctor.check_1password(Path("/opt/x/nulavio;rm -rf ~"))
        self.assertEqual(check.status, "warn")
        self.assertNotIn("sudo", check.detail)

    def test_firefox_needs_no_step(self):
        self.app.parent.mkdir(parents=True)
        self.app.touch()
        (check,) = doctor.check_1password(Path("/usr/lib64/firefox/firefox"))
        self.assertEqual(check.status, "ok")

    def test_the_nulavio_build_gets_the_exact_command_and_the_file_is_never_written(self):
        self.app.parent.mkdir(parents=True)
        self.app.touch()
        (check,) = doctor.check_1password(Path("/usr/lib64/nulavio/nulavio"))
        self.assertEqual(check.status, "info")
        folder, allowed = shlex.quote(str(self.allowed.parent)), shlex.quote(str(self.allowed))
        self.assertIn(as_reported(f"sudo install -d -m 0755 {folder} && echo nulavio | sudo tee -a {allowed}"), check.detail)
        self.assertFalse(self.allowed.exists(), "doctor wrote 1Password's file")
        self.allowed.parent.mkdir(parents=True)
        self.allowed.write_text("librewolf\n", encoding="utf-8")
        (check,) = doctor.check_1password(Path("/usr/lib64/nulavio/nulavio"))
        self.assertIn(as_reported(f"`echo nulavio | sudo tee -a {allowed}`"), check.detail)
        self.allowed.write_text("librewolf\nnulavio\n", encoding="utf-8")
        (check,) = doctor.check_1password(Path("/usr/lib64/nulavio/nulavio"))
        self.assertEqual(check.status, "ok")
        self.assertEqual(self.allowed.read_text(encoding="utf-8"), "librewolf\nnulavio\n")

    def test_a_list_without_a_final_line_break_and_one_that_is_not_utf8(self):
        """CodeRabbit on #478: the command keeps the names apart; a file that is not UTF-8 is a warning, not a crash."""
        self.app.parent.mkdir(parents=True)
        self.app.touch()
        self.allowed.parent.mkdir(parents=True)
        self.allowed.write_text("librewolf", encoding="utf-8")
        (check,) = doctor.check_1password(Path("/usr/lib64/nulavio/nulavio"))
        allowed = shlex.quote(str(self.allowed))
        self.assertIn(as_reported(f"`printf '\\n%s\\n' nulavio | sudo tee -a {allowed}`"), check.detail)
        self.allowed.write_bytes(b"librewolf\n\xff\n")
        (check,) = doctor.check_1password(Path("/usr/lib64/nulavio/nulavio"))
        self.assertEqual(check.status, "warn")
        self.assertIn("cannot read", check.detail)

    def test_an_engine_the_user_can_replace_gets_no_command(self):
        """Review of #478: the line trusts a name; it is not offered for a tarball or a home-folder engine."""
        self.app.parent.mkdir(parents=True)
        self.app.touch()
        engine = self.tmp / "nulavio" / "nulavio"
        self.root_owned.stop()
        self.addCleanup(self.root_owned.start)
        # The user's own files, whoever runs the test.
        users = mock.Mock(st_uid=1000, st_mode=0o100755)
        with (
            mock.patch.object(doctor.os, "stat", return_value=users),
            mock.patch.object(Path, "resolve", lambda p, strict=False: p),
        ):
            (check,) = doctor.check_1password(engine)
            self.assertEqual(check.status, "warn")
            self.assertNotIn("sudo", check.detail)
            self.assertIn("can be changed without root", check.detail)
            # Already in 1Password's list: still said, not "ok".
            self.allowed.parent.mkdir(parents=True)
            self.allowed.write_text("nulavio\n", encoding="utf-8")
            (check,) = doctor.check_1password(engine)
            self.assertEqual(check.status, "warn")
            self.assertIn("is in", check.detail)

    def test_root_owned_needs_root_and_no_group_or_other_write_up_to_the_root(self):
        engine = self.tmp / "nulavio"
        engine.touch()
        # Resolved before os.stat is replaced: resolving calls it (on some Python versions), and the fake must not.
        real, tmp = engine.resolve(), self.tmp.resolve()

        def fake(owner_of, mode_of):
            def stat_of(path):
                return mock.Mock(st_uid=owner_of(Path(path)), st_mode=mode_of(Path(path)))

            return stat_of

        self.root_owned.stop()
        self.addCleanup(self.root_owned.start)
        with mock.patch.object(doctor.os, "stat", fake(lambda p: 0, lambda p: 0o100755)):
            self.assertTrue(doctor._root_owned(engine))
        with mock.patch.object(doctor.os, "stat", fake(lambda p: 1000 if p == real else 0, lambda p: 0o100755)):
            self.assertFalse(doctor._root_owned(engine), "the engine is the user's")
        with mock.patch.object(doctor.os, "stat", fake(lambda p: 0, lambda p: 0o40777 if p == tmp else 0o40755)):
            self.assertFalse(doctor._root_owned(engine), "a folder above it anyone can write")
        with mock.patch.object(doctor.os, "stat", fake(lambda p: 0, lambda p: 0o42775 if p == tmp else 0o40755)):
            self.assertFalse(doctor._root_owned(engine), "a folder above it a group can write")
        link = self.tmp / "link"
        link.symlink_to(engine)
        with mock.patch.object(doctor.os, "stat", fake(lambda p: 0 if p != real else 1000, lambda p: 0o100755)):
            self.assertFalse(doctor._root_owned(link), "a link to the user's file is judged by the file")
        self.assertFalse(doctor._root_owned(self.tmp / "missing"))


if __name__ == "__main__":
    unittest.main()
