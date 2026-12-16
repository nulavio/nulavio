"""Tests for engine patch 0018: profile lock coordination with Vault migration (#1037).

Verifies both the patch's shape/pins against launcher/nulavio_launcher/vault/storage.py
and the actual compiled C++ POSIX implementation (NulavioMigrationLock.h/.cpp extracted
directly from the patch) in multi-process ordering tests against storage._migration_lock,
storage._release, storage.recover_interrupted and profile.Profile.running_pid(strict=True).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "launcher"))
sys.path.insert(0, str(ROOT / "scripts" / "build"))

from nulavio_launcher import engine  # noqa: E402
from nulavio_launcher.ai import workspace  # noqa: E402
from nulavio_launcher import profile as prof_mod  # noqa: E402
from nulavio_launcher.vault import storage  # noqa: E402

PATCH_NAME = "0018-profiles-coordinate-profile-lock-with-vault-migration.patch"
PATCH_PATH = ROOT / "browser" / "patches" / PATCH_NAME
SERIES_PATH = ROOT / "browser" / "patches" / "series"


def _extract_new_file(patch_text: str, rel_path: str) -> str:
    """Extract the exact contents of a newly added file from a unified git diff."""
    marker = f"+++ b/{rel_path}\n"
    idx = patch_text.find(marker)
    if idx < 0:
        raise AssertionError(f"{rel_path} not found in {PATCH_NAME}")
    rest = patch_text[idx + len(marker) :]
    lines = []
    in_hunk = False
    for line in rest.splitlines(keepends=True):
        if line.startswith("diff --git "):
            break
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            lines.append(line[1:])
    if not lines:
        raise AssertionError(f"{rel_path} had no added lines in {PATCH_NAME}")
    return "".join(lines)


HARNESS_CPP = r"""
#include "NulavioMigrationLock.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include <string>

using mozilla::nulavio::CheckCanCreateProfileDirPath;
using mozilla::nulavio::CheckMissingProfileDirPath;
using mozilla::nulavio::MigrationLockGuard;
using mozilla::nulavio::MigrationLockPurpose;
using mozilla::nulavio::MigrationLockStatus;

static const char* StatusName(MigrationLockStatus s) {
  switch (s) {
    case MigrationLockStatus::Acquired:
      return "acquired";
    case MigrationLockStatus::Busy:
      return "busy";
    case MigrationLockStatus::Staged:
      return "staged";
    case MigrationLockStatus::Failed:
      return "failed";
  }
  return "unknown";
}

// Simulates nsProfileLock::LockWithFcntl + LockWithSymlink in the same order
// as toolkit/profile/nsProfileLock.cpp (LockWithFcntl, then LockWithSymlink).
static int AcquireProfileLocks(const std::string& dir, bool holdBeforeSymlink,
                               int& outFcntlFd, std::string& outSymlinkPath) {
  std::string parentlock = dir + "/.parentlock";
  int fd = open(parentlock.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC,
                0666);
  if (fd < 0) {
    return -1;
  }
  struct flock fl;
  memset(&fl, 0, sizeof(fl));
  fl.l_start = 0;
  fl.l_len = 0;
  fl.l_type = F_WRLCK;
  fl.l_whence = SEEK_SET;
  if (fcntl(fd, F_SETLK, &fl) != 0) {
    close(fd);
    return -1;
  }
  outFcntlFd = fd;

  if (holdBeforeSymlink) {
    printf("FCNTL_HELD pid=%ld\n", (long)getpid());
    fflush(stdout);
    char buf[16];
    if (!fgets(buf, sizeof(buf), stdin)) {
      return -1;
    }
  }

  outSymlinkPath = dir + "/lock";
  char target[64];
  snprintf(target, sizeof(target), "127.0.0.1:+%ld", (long)getpid());
  (void)unlink(outSymlinkPath.c_str());
  if (symlink(target, outSymlinkPath.c_str()) != 0) {
    return -1;
  }
  return 0;
}

int main(int argc, char** argv) {
  if (argc < 3) {
    fprintf(stderr, "usage: harness <cmd> <profile-path>\n");
    return 2;
  }
  const std::string cmd = argv[1];
  const char* path = argv[2];

  if (cmd == "bridge-start") {
    MigrationLockGuard guard;
    if (guard.AcquirePath(path) != MigrationLockStatus::Acquired ||
        !guard.HoldsLockFile()) {
      return 43;
    }
    // Simulate Gecko retrying when its own profile lock was briefly busy.
    guard.KeepForProfileRetry();
    if (guard.AcquirePath(path) != MigrationLockStatus::Acquired ||
        !guard.HoldsLockFile()) {
      return 45;
    }
    guard.Release();
    if (getenv("NULAVIO_AI_MIGRATION_FD")) {
      return 46;
    }
    // A separate open must still see the Bridge's lock during startup.
    if (guard.AcquirePath(path) != MigrationLockStatus::Busy) {
      return 44;
    }
    return 42;  // simulate an engine that then fails to start
  }

  if (cmd == "acquire") {
    MigrationLockGuard guard;
    MigrationLockStatus s = guard.AcquirePath(path);
    printf("status=%s holds=%d\n", StatusName(s),
           guard.HoldsLockFile() ? 1 : 0);
    return 0;
  }

  if (cmd == "acquire-to-remove") {
    MigrationLockGuard guard;
    MigrationLockStatus s =
        guard.AcquirePath(path, MigrationLockPurpose::Remove);
    printf("status=%s holds=%d\n", StatusName(s),
           guard.HoldsLockFile() ? 1 : 0);
    return 0;
  }

  if (cmd == "can-create") {
    MigrationLockStatus s = CheckCanCreateProfileDirPath(path);
    printf("status=%s\n", StatusName(s));
    return 0;
  }

  if (cmd == "missing") {
    MigrationLockStatus s = CheckMissingProfileDirPath(path);
    printf("status=%s\n", StatusName(s));
    return 0;
  }

  if (cmd == "try-full-lock") {
    MigrationLockGuard guard;
    MigrationLockStatus s = guard.AcquirePath(path);
    if (s != MigrationLockStatus::Acquired) {
      printf("status=%s profile=skipped\n", StatusName(s));
      return 0;
    }
    int fcntlFd = -1;
    std::string symlinkPath;
    if (AcquireProfileLocks(path, false, fcntlFd, symlinkPath) != 0) {
      guard.Release();
      printf("status=acquired profile=denied\n");
      return 0;
    }
    guard.Release();
    if (!symlinkPath.empty()) {
      (void)unlink(symlinkPath.c_str());
    }
    if (fcntlFd >= 0) {
      close(fcntlFd);
    }
    printf("status=acquired profile=locked\n");
    return 0;
  }

  if (cmd == "hold-then-lock" || cmd == "hold-between-fcntl-and-symlink") {
    MigrationLockGuard guard;
    MigrationLockStatus s = guard.AcquirePath(path);
    if (s != MigrationLockStatus::Acquired) {
      printf("FAILED status=%s\n", StatusName(s));
      fflush(stdout);
      return 1;
    }
    printf("MIGRATION_HELD pid=%ld holds=%d\n", (long)getpid(),
           guard.HoldsLockFile() ? 1 : 0);
    fflush(stdout);

    // Wait for coordinator signal to proceed to profile locking.
    char buf[16];
    if (!fgets(buf, sizeof(buf), stdin)) {
      return 1;
    }

    int fcntlFd = -1;
    std::string symlinkPath;
    if (AcquireProfileLocks(path, cmd == "hold-between-fcntl-and-symlink",
                            fcntlFd, symlinkPath) != 0) {
      printf("PROFILE_LOCK_FAILED\n");
      fflush(stdout);
      return 1;
    }

    // Release migration lock ONLY after both .parentlock and lock symlink exist.
    guard.Release();
    printf("PROFILE_LOCKED pid=%ld\n", (long)getpid());
    fflush(stdout);

    // Keep profile locks alive until coordinator tells us to exit.
    (void)fgets(buf, sizeof(buf), stdin);
    if (!symlinkPath.empty()) {
      (void)unlink(symlinkPath.c_str());
    }
    if (fcntlFd >= 0) {
      close(fcntlFd);
    }
    return 0;
  }

  fprintf(stderr, "unknown cmd: %s\n", cmd.c_str());
  return 2;
}
"""


class EngineMigrationLockPatchPinTest(unittest.TestCase):
    """Static pin checks on patch 0018 and its agreement with storage.py."""

    @classmethod
    def setUpClass(cls):
        cls.patch_text = PATCH_PATH.read_text(encoding="utf-8")
        cls.storage_text = (ROOT / "launcher" / "nulavio_launcher" / "vault" / "storage.py").read_text(encoding="utf-8")

    def test_patch_is_registered_and_scoped_to_profile_locking(self):
        series = [
            line.strip()
            for line in SERIES_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(PATCH_NAME, series)
        self.assertRegex(self.patch_text, r"(?m)^Owner: ")
        self.assertRegex(self.patch_text, r"(?m)^Upstream: ")
        touched = set(re.findall(r"(?m)^\+\+\+ b/(\S+)", self.patch_text))
        self.assertEqual(
            touched,
            {
                "toolkit/profile/NulavioMigrationLock.h",
                "toolkit/profile/NulavioMigrationLock.cpp",
                "toolkit/profile/moz.build",
                "toolkit/profile/nsToolkitProfileService.cpp",
                "toolkit/xre/nsAppRunner.cpp",
            },
        )
        # Non-profile callers (nsRemoteService /tmp startup lock, nsUpdateMutex, BackgroundTasks)
        # use nsProfileLock::Lock directly and must stay untouched.
        self.assertNotIn("toolkit/profile/nsProfileLock.cpp", touched)

    def test_patch_matches_launcher_migration_lock_and_staging_protocol(self):
        # Exact suffix pins shared with launcher/nulavio_launcher/vault/storage.py.
        self.assertIn('".migrating.lock"', self.storage_text)
        self.assertIn('".plaintext-migrating"', self.storage_text)
        self.assertIn('kMigrationLockSuffix[] = ".migrating.lock";', self.patch_text)
        self.assertIn('kStagingSuffix[] = ".plaintext-migrating";', self.patch_text)

        cpp = _extract_new_file(self.patch_text, "toolkit/profile/NulavioMigrationLock.cpp")
        self.assertIn("O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK", cpp)
        self.assertIn("0600", cpp)
        self.assertIn("flock(fd, LOCK_EX | LOCK_NB)", cpp)
        self.assertIn("named.st_dev == held.st_dev", cpp)
        self.assertIn("named.st_ino == held.st_ino", cpp)
        self.assertIn("held.st_uid != geteuid()", cpp)
        self.assertIn("lstat(aStagingPath.c_str(), &st)", cpp)
        # Unlink must happen while flock is still held, before close().
        release_body = cpp.split("void MigrationLockGuard::Release()", 1)[1].split("MigrationLockStatus CheckCanCreate", 1)[0]
        self.assertLess(release_body.index("unlink(mLockPath.c_str())"), release_body.index("close(mFd)"))

    def test_patch_reads_no_mount_source_or_mount_id_and_uses_no_timer_as_lock(self):
        for forbidden in ("mountinfo", "/proc/mounts", "statfs", "statvfs", "getmntent", "mount_id", "usleep", "nanosleep"):
            self.assertNotIn(forbidden, self.patch_text)
        # MigrationLockGuard is held across the entire mLock.Lock call in nsToolkitProfileLock::Init.
        tps_hunk = self.patch_text.split("nsToolkitProfileLock::Init(nsIFile* aDirectory", 1)[1].split("EnsureDirExists", 1)[0]
        self.assertLess(
            tps_hunk.index("migrationLock.Acquire(aDirectory, purpose)"),
            tps_hunk.index("rv = mLock.Lock(aDirectory, aUnlocker);"),
        )
        self.assertNotIn("migrationLock.Release()", tps_hunk)
        self.assertIn("if (NS_FAILED(rv)) {\n+    migrationLock.KeepForProfileRetry();", tps_hunk)
        # Only RemoveProfileFiles locks to remove: it marks its own NS_LockProfilePath call, and nothing else does.
        tps_text = self.patch_text.split("+++ b/toolkit/profile/nsToolkitProfileService.cpp", 1)[1].split("diff --git", 1)[0]
        self.assertEqual(tps_text.count("NulavioLockingToRemove removing;"), 1)
        remove_hunk = tps_text.split("NulavioLockingToRemove removing;", 1)[1]
        self.assertTrue(remove_hunk.lstrip("+# \nendif").startswith("rv = NS_LockProfilePath(aRootDir, aLocalDir, nullptr"))
        self.assertEqual(tps_text.count("MigrationLockPurpose::Remove"), 1)
        # A --profile path realpath() cannot resolve is checked for a migration before upstream's error.
        select_hunk = tps_text.split("rv = XRE_GetFileFromPath(arg, getter_AddRefs(lf));", 1)[1]
        self.assertLess(
            select_hunk.index("mozilla::nulavio::CheckMissingProfileDir(arg)"), select_hunk.index("NS_ENSURE_SUCCESS(rv, rv);")
        )
        # LockProfile and XRE_mainStartup release gStartupLock and skip ProfileLockedDialog on migration refusal.
        app_hunk = self.patch_text.split("+++ b/toolkit/xre/nsAppRunner.cpp", 1)[1]
        self.assertEqual(app_hunk.count("rv == NS_ERROR_FILE_IS_LOCKED || rv == NS_ERROR_FILE_CORRUPTED"), 2)
        self.assertEqual(app_hunk.count("gStartupLock = nullptr;"), 2)
        self.assertIn("if (rv == NS_ERROR_FILE_CORRUPTED) {\n+      break;\n+    }", app_hunk)


class EngineMigrationLockBehaviourTest(unittest.TestCase):
    """Multi-process ordering and edge-case tests running the compiled C++ helper from patch 0018."""

    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("g++") or shutil.which("c++")
        if not compiler:
            raise AssertionError("g++ or c++ is required to compile NulavioMigrationLock.cpp")
        cls.build_dir = Path(tempfile.mkdtemp(prefix="nv-mlock-", dir="/var/tmp"))
        patch_text = PATCH_PATH.read_text(encoding="utf-8")
        (cls.build_dir / "NulavioMigrationLock.h").write_text(
            _extract_new_file(patch_text, "toolkit/profile/NulavioMigrationLock.h"),
            encoding="utf-8",
        )
        (cls.build_dir / "NulavioMigrationLock.cpp").write_text(
            _extract_new_file(patch_text, "toolkit/profile/NulavioMigrationLock.cpp"),
            encoding="utf-8",
        )
        (cls.build_dir / "harness.cpp").write_text(HARNESS_CPP, encoding="utf-8")
        cls.binary = cls.build_dir / "harness"
        compiled = subprocess.run(
            [
                compiler,
                "-std=c++17",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-fno-exceptions",
                "-fno-rtti",
                "-DNULAVIO_MIGRATION_LOCK_STANDALONE",
                "-DXP_UNIX",
                str(cls.build_dir / "NulavioMigrationLock.cpp"),
                str(cls.build_dir / "harness.cpp"),
                "-o",
                str(cls.binary),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if compiled.returncode != 0:
            raise AssertionError(f"Compiling NulavioMigrationLock.cpp failed:\n{compiled.stderr}")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.build_dir, ignore_errors=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nv-ml-", dir="/var/tmp"))
        self.profile_dir = self.tmp / "work"
        self.profile_dir.mkdir(mode=0o700)
        self.lock_file = self.tmp / "work.migrating.lock"
        self.staging = self.tmp / "work.plaintext-migrating"

    def tearDown(self):
        # Restore permissions before cleanup if a test made a directory read-only.
        for dirpath, _dirnames, _filenames in os.walk(self.tmp):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, cmd: str, path: Path | str) -> dict[str, str]:
        res = subprocess.run([str(self.binary), cmd, str(path)], capture_output=True, text=True, check=True)
        out = {}
        for token in res.stdout.strip().split():
            k, v = token.split("=", 1)
            out[k] = v
        return out

    def test_bridge_child_can_lock_the_profile_without_a_gap_before_rollback(self):
        target = workspace.ProfileTarget(
            "ag-1",
            "Work",
            self.profile_dir,
            downloads_dir=self.tmp / "dl",
            engine=engine.Engine(path=self.binary, version="161.0.1", vendor="Nulavio"),
        )
        self.addCleanup(target.stop)
        command = [str(self.binary), "bridge-start", str(self.profile_dir)]
        with (
            mock.patch.object(engine, "require_nulavio"),
            mock.patch.object(target, "command", return_value=command),
            self.assertRaisesRegex(workspace.WorkspaceError, "engine exited with 42"),
        ):
            target.start(timeout=5)
        self.assertFalse(self.lock_file.exists())
        self.assertFalse((self.profile_dir / "user.js").exists())
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "acquired", "holds": "1"})

    def test_bridge_descriptor_must_lock_the_named_file_and_staging_still_refuses(self):
        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        self.addCleanup(storage._release, self.profile_dir, fd)

        def start(passed):
            result = subprocess.run(
                [str(self.binary), "acquire", str(self.profile_dir)],
                env={"NULAVIO_AI_MIGRATION_FD": str(passed)},
                pass_fds=(passed,),
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()

        with (self.tmp / "other").open("wb") as other, self.lock_file.open("r+b") as independent:
            self.assertEqual(start(other.fileno()), "status=busy holds=0")
            self.assertEqual(start(independent.fileno()), "status=busy holds=0")
        self.staging.mkdir()
        self.assertEqual(start(fd), "status=staged holds=0")
        self.assertTrue(self.lock_file.is_file())
        self.assertIsNone(storage._migration_lock(self.profile_dir, wait=False))

    def test_normal_acquire_and_release_cleans_up_lock_file(self):
        out = self._run("acquire", self.profile_dir)
        self.assertEqual(out, {"status": "acquired", "holds": "1"})
        self.assertFalse(self.lock_file.exists())

    def test_protection_holding_migration_lock_refuses_engine_without_unlinking(self):
        """#1037 ordering 1: protection holds _migration_lock after launch-path look, before engine locks."""
        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        try:
            ino_before = os.lstat(self.lock_file).st_ino
            out = self._run("acquire", self.profile_dir)
            self.assertEqual(out, {"status": "busy", "holds": "0"})
            # Engine must not unlink or replace the holder's lock file.
            self.assertEqual(os.lstat(self.lock_file).st_ino, ino_before)
            self.assertFalse((self.profile_dir / ".parentlock").exists())
            self.assertFalse((self.profile_dir / "lock").exists())
        finally:
            storage._release(self.profile_dir, fd)

        # Once protection releases cleanly (with no staging), engine succeeds.
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "acquired", "holds": "1"})

    def test_rename_between_launch_look_and_engine_start_never_recreates_or_opens_profile(self):
        """#1037: rename P -> P.plaintext-migrating lands between launch path look and engine start."""
        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        try:
            os.rename(self.profile_dir, self.staging)
            # Direct --profile P EnsureDirExists check must refuse to recreate P.
            self.assertEqual(self._run("can-create", self.profile_dir), {"status": "busy"})
            self.assertFalse(self.profile_dir.exists())
            # Locking P while protection holds the lock refuses as busy.
            self.assertEqual(self._run("acquire", self.profile_dir), {"status": "busy", "holds": "0"})
        finally:
            storage._release(self.profile_dir, fd)

        # Even if protection died (lock released) leaving P.plaintext-migrating behind,
        # engine refuses both recreating P and locking P.
        self.assertEqual(self._run("can-create", self.profile_dir), {"status": "staged"})
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.assertFalse(self.profile_dir.exists())
        self.assertFalse(self.lock_file.exists())

    def test_engine_wins_first_and_blocks_protection_until_profile_locks_owned(self):
        """#1037 ordering 2: engine takes _migration_lock first; launcher waits and then sees running_pid(strict=True)."""
        proc = self.enterContext(
            subprocess.Popen(
                [str(self.binary), "hold-then-lock", str(self.profile_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertTrue(line.startswith("MIGRATION_HELD "), line)
            engine_pid = int(re.search(r"pid=(\d+)", line).group(1))
            self.assertIn("holds=1", line)
            # Lock file mode is 0600 (I9).
            self.assertEqual(stat.S_IMODE(os.lstat(self.lock_file).st_mode), 0o600)
            # Non-blocking launcher attempt sees the lock is held.
            self.assertIsNone(storage._migration_lock(self.profile_dir, wait=False))

            # Start a blocking launcher _migration_lock(wait=True) in a background thread:
            # it MUST stay blocked until the engine finishes acquiring .parentlock + lock symlink.
            entering = threading.Event()
            acquired = threading.Event()
            seen_pid: list[int | None] = []
            launcher_fd: list[int | None] = []

            def launcher_waiter():
                entering.set()
                fd = storage._migration_lock(self.profile_dir, wait=True)
                launcher_fd.append(fd)
                try:
                    seen_pid.append(prof_mod.Profile(name="work", path=self.profile_dir).running_pid(strict=True))
                finally:
                    acquired.set()

            t = threading.Thread(target=launcher_waiter)
            t.start()
            self.assertTrue(entering.wait(timeout=5))
            self.assertFalse(acquired.is_set(), "launcher must block while engine holds .migrating.lock")

            # Let engine acquire .parentlock + lock symlink and release .migrating.lock.
            proc.stdin.write("go\n")
            proc.stdin.flush()
            locked_line = proc.stdout.readline().strip()
            self.assertEqual(locked_line, f"PROFILE_LOCKED pid={engine_pid}")

            t.join(timeout=5.0)
            self.assertTrue(acquired.is_set())
            self.assertEqual(seen_pid, [engine_pid])
            storage._release(self.profile_dir, launcher_fd[0])

            proc.stdin.write("done\n")
            proc.stdin.flush()
            self.assertEqual(proc.wait(timeout=5.0), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_engine_holds_migration_lock_across_fcntl_to_symlink_interval(self):
        """#1037 comment 3: .migrating.lock stays held between LockWithFcntl(.parentlock) and LockWithSymlink(lock)."""
        proc = self.enterContext(
            subprocess.Popen(
                [str(self.binary), "hold-between-fcntl-and-symlink", str(self.profile_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertTrue(line.startswith("MIGRATION_HELD "), line)
            engine_pid = int(re.search(r"pid=(\d+)", line).group(1))

            proc.stdin.write("go\n")
            proc.stdin.flush()
            fcntl_line = proc.stdout.readline().strip()
            self.assertEqual(fcntl_line, f"FCNTL_HELD pid={engine_pid}")

            # At this exact point .parentlock is held and P/lock does NOT exist yet:
            # .migrating.lock must STILL be held so recover_interrupted / encrypt_existing cannot race here.
            self.assertTrue((self.profile_dir / ".parentlock").exists())
            self.assertFalse((self.profile_dir / "lock").exists())
            self.assertIsNone(storage._migration_lock(self.profile_dir, wait=False))

            proc.stdin.write("go\n")
            proc.stdin.flush()
            locked_line = proc.stdout.readline().strip()
            self.assertEqual(locked_line, f"PROFILE_LOCKED pid={engine_pid}")

            # Now .migrating.lock is released and BOTH .parentlock and lock symlink exist.
            self.assertFalse(self.lock_file.exists())
            self.assertTrue((self.profile_dir / "lock").is_symlink())
            self.assertEqual(prof_mod.Profile(name="work", path=self.profile_dir).running_pid(strict=True), engine_pid)

            proc.stdin.write("done\n")
            proc.stdin.flush()
            self.assertEqual(proc.wait(timeout=5.0), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_staged_profile_refused_after_previous_engine_crashed(self):
        """#1037 comment 2 bullet 2: chooser saw a live engine that then crashed before launch; engine refuses."""
        self.staging.mkdir(mode=0o700)
        # Stale lock symlink from crashed engine (dead PID).
        (self.profile_dir / "lock").symlink_to("127.0.0.1:+999999")
        out = self._run("acquire", self.profile_dir)
        self.assertEqual(out, {"status": "staged", "holds": "0"})
        self.assertFalse((self.profile_dir / ".parentlock").exists())
        self.assertTrue(self.staging.is_dir())
        self.assertFalse(self.lock_file.exists())

    def test_all_staging_entry_kinds_refused(self):
        # 1. Directory
        self.staging.mkdir()
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.staging.rmdir()

        # 2. Regular file
        self.staging.write_text("x", encoding="utf-8")
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.staging.unlink()

        # 3. Symlink to existing target
        target = self.tmp / "other"
        target.mkdir()
        self.staging.symlink_to(target)
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.staging.unlink()

        # 4. Dangling symlink (lstat sees it; stat would miss it)
        self.staging.symlink_to(self.tmp / "does-not-exist")
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.staging.unlink()

    def test_unsafe_migration_lock_entries_refused_and_untouched(self):
        # 1. Symlink at P.migrating.lock -> O_NOFOLLOW refuses without following or unlinking
        victim = self.tmp / "victim"
        victim.write_text("keep", encoding="utf-8")
        self.lock_file.symlink_to(victim)
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "failed", "holds": "0"})
        self.assertTrue(self.lock_file.is_symlink())
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.lock_file.unlink()

        # 2. Directory at P.migrating.lock -> EISDIR refused without removing
        self.lock_file.mkdir()
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "failed", "holds": "0"})
        self.assertTrue(self.lock_file.is_dir())
        self.lock_file.rmdir()

        # 3. FIFO at P.migrating.lock -> O_NONBLOCK avoids hang and !S_ISREG refuses without unlinking
        os.mkfifo(self.lock_file, 0o600)
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "failed", "holds": "0"})
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.lock_file).st_mode))
        self.lock_file.unlink()

    @unittest.skipIf(os.geteuid() == 0, "root writes every folder")
    def test_non_writable_parent_allows_clean_profile_but_refuses_staging_or_preexisting_lock(self):
        # Case 1: clean writable profile inside 0500 parent -> allowed (no lock file created).
        os.chmod(self.tmp, 0o500)
        try:
            self.assertEqual(self._run("acquire", self.profile_dir), {"status": "acquired", "holds": "0"})
        finally:
            os.chmod(self.tmp, 0o700)

        # Case 2: 0500 parent WITH P.plaintext-migrating present -> MUST refuse as staged!
        self.staging.mkdir()
        os.chmod(self.tmp, 0o500)
        try:
            self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        finally:
            os.chmod(self.tmp, 0o700)
        self.staging.rmdir()

        # Case 3: 0500 parent WITH pre-existing P.migrating.lock (e.g. mode 0000) -> MUST refuse!
        self.lock_file.write_bytes(b"")
        os.chmod(self.lock_file, 0o000)
        os.chmod(self.tmp, 0o500)
        try:
            self.assertEqual(self._run("acquire", self.profile_dir), {"status": "failed", "holds": "0"})
        finally:
            os.chmod(self.tmp, 0o700)
            os.chmod(self.lock_file, 0o600)
        self.lock_file.unlink()

        # Case 4: writable parent with locked 0500 profile dir -> acquires and cleans up .migrating.lock.
        os.chmod(self.profile_dir, 0o500)
        try:
            self.assertEqual(self._run("acquire", self.profile_dir), {"status": "acquired", "holds": "1"})
            self.assertFalse(self.lock_file.exists())
        finally:
            os.chmod(self.profile_dir, 0o700)

    def test_symlink_profile_path_and_symlink_loop(self):
        link = self.tmp / "alias"
        link.symlink_to(self.profile_dir)

        # Holding realP.migrating.lock blocks opening via symlink alias too.
        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        try:
            self.assertEqual(self._run("acquire", link), {"status": "busy", "holds": "0"})
        finally:
            storage._release(self.profile_dir, fd)

        # Staging beside the raw symlink alias is also refused.
        alias_staging = self.tmp / "alias.plaintext-migrating"
        alias_staging.mkdir()
        self.assertEqual(self._run("acquire", link), {"status": "staged", "holds": "0"})
        alias_staging.rmdir()

        # Symlink loop fails closed.
        loop_a = self.tmp / "loop_a"
        loop_b = self.tmp / "loop_b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        self.assertEqual(self._run("acquire", loop_a), {"status": "failed", "holds": "0"})

    def test_can_create_profile_dir_allows_new_nested_tree_and_refuses_active_lock(self):
        # Brand new nested profile path whose parent does not exist yet: allowed.
        self.assertEqual(self._run("can-create", self.tmp / "new-parent" / "fresh"), {"status": "acquired"})

        # Absent profile with an active P.migrating.lock: refused as busy.
        absent = self.tmp / "moved"
        fd = storage._migration_lock(absent, wait=False)
        self.assertIsNotNone(fd)
        try:
            self.assertEqual(self._run("can-create", absent), {"status": "busy"})
        finally:
            storage._release(absent, fd)

    def test_a_missing_profile_path_is_refused_with_its_migration_state(self):
        """realpath() fails for a --profile folder that is not there before EnsureDirExists runs (#1037): the check
        that SelectStartupProfile makes then gives the reason, as CanCreateProfileDir would, and leaves anything else
        to upstream's error."""
        # There, or not there with nothing beside it: nothing to refuse here.
        self.assertEqual(self._run("missing", self.profile_dir), {"status": "acquired"})
        absent = self.tmp / "absent"
        self.assertEqual(self._run("missing", absent), {"status": "acquired"})
        self.assertEqual(self._run("missing", self.tmp / "no-parent" / "fresh"), {"status": "acquired"})
        dangling = self.tmp / "dangling"
        dangling.symlink_to(self.tmp / "nowhere")
        self.assertEqual(self._run("missing", dangling), {"status": "acquired"})

        # Renamed away by a protection that still holds the lock: busy, before and above the staged folder.
        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        try:
            os.rename(self.profile_dir, self.staging)
            self.assertEqual(self._run("missing", self.profile_dir), {"status": "busy"})
            self.assertEqual(self._run("missing", str(self.profile_dir) + "/"), {"status": "busy"})
        finally:
            storage._release(self.profile_dir, fd)
        # The protection stopped there: staged.
        self.assertEqual(self._run("missing", self.profile_dir), {"status": "staged"})
        self.assertFalse(self.profile_dir.exists())
        self.assertFalse(self.lock_file.exists())
        # An unsafe lock entry beside a missing folder refuses too, and is left as it is.
        self.staging.rmdir()
        self.lock_file.symlink_to(self.tmp / "victim")
        self.assertEqual(self._run("missing", self.profile_dir), {"status": "failed"})
        self.assertTrue(self.lock_file.is_symlink())

    def test_removing_waits_for_a_migration_but_not_for_a_staged_folder(self):
        """RemoveProfileFiles deletes the profile's own files, never the staged folder: it locks with
        MigrationLockPurpose::Remove, which a running protection or undo still refuses, and a staged folder does not."""
        self.staging.mkdir(mode=0o700)
        (self.staging / "kept").write_text("keep", encoding="utf-8")
        self.assertEqual(self._run("acquire", self.profile_dir), {"status": "staged", "holds": "0"})
        self.assertEqual(self._run("acquire-to-remove", self.profile_dir), {"status": "acquired", "holds": "1"})
        self.assertEqual((self.staging / "kept").read_text(encoding="utf-8"), "keep")
        self.assertFalse(self.lock_file.exists())

        fd = storage._migration_lock(self.profile_dir, wait=False)
        self.assertIsNotNone(fd)
        try:
            ino = os.lstat(self.lock_file).st_ino
            self.assertEqual(self._run("acquire-to-remove", self.profile_dir), {"status": "busy", "holds": "0"})
            self.assertEqual(os.lstat(self.lock_file).st_ino, ino)
        finally:
            storage._release(self.profile_dir, fd)

        self.lock_file.symlink_to(self.tmp / "victim")
        self.assertEqual(self._run("acquire-to-remove", self.profile_dir), {"status": "failed", "holds": "0"})
        self.assertTrue(self.lock_file.is_symlink())
        self.lock_file.unlink()

        if os.geteuid() != 0:
            os.chmod(self.tmp, 0o500)
            try:
                self.assertEqual(self._run("acquire-to-remove", self.profile_dir), {"status": "acquired", "holds": "0"})
            finally:
                os.chmod(self.tmp, 0o700)

    def test_concurrent_startup_already_in_progress_serializes_cleanly(self):
        """Two engines starting on the same profile serialize on .migrating.lock, then the second sees .parentlock."""
        proc = self.enterContext(
            subprocess.Popen(
                [str(self.binary), "hold-then-lock", str(self.profile_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertTrue(line.startswith("MIGRATION_HELD "), line)
            engine1_pid = int(re.search(r"pid=(\d+)", line).group(1))
            ino1 = os.lstat(self.lock_file).st_ino

            # Engine 2 arrives while Engine 1 is mid-startup (holds .migrating.lock).
            self.assertEqual(self._run("try-full-lock", self.profile_dir), {"status": "busy", "profile": "skipped"})
            self.assertEqual(os.lstat(self.lock_file).st_ino, ino1)

            # Engine 1 takes .parentlock + lock symlink and releases .migrating.lock.
            proc.stdin.write("go\n")
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), f"PROFILE_LOCKED pid={engine1_pid}")

            # Engine 2 retries: gets .migrating.lock, is denied on .parentlock, releases .migrating.lock cleanly.
            self.assertEqual(self._run("try-full-lock", self.profile_dir), {"status": "acquired", "profile": "denied"})
            self.assertFalse(self.lock_file.exists())
            # Engine 1 still owns .parentlock and lock symlink untouched.
            self.assertEqual(prof_mod.Profile(name="work", path=self.profile_dir).running_pid(strict=True), engine1_pid)

            proc.stdin.write("done\n")
            proc.stdin.flush()
            self.assertEqual(proc.wait(timeout=5.0), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_recover_interrupted_coordinates_with_engine_holding_migration_and_profile_locks(self):
        """recover_interrupted sees MigrationRunning while engine holds .migrating.lock, then EngineOnProfile after."""
        proc = self.enterContext(
            subprocess.Popen(
                [str(self.binary), "hold-then-lock", str(self.profile_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertTrue(line.startswith("MIGRATION_HELD "), line)
            engine_pid = int(re.search(r"pid=(\d+)", line).group(1))

            # If a staging folder appears while engine holds .migrating.lock, recover_interrupted sees MigrationRunning.
            self.staging.mkdir(mode=0o700)
            with self.assertRaises(storage.MigrationRunning):
                storage.recover_interrupted(self.profile_dir, wait=0.0)

            # Engine acquires .parentlock + lock symlink and releases .migrating.lock.
            proc.stdin.write("go\n")
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), f"PROFILE_LOCKED pid={engine_pid}")

            # Now recover_interrupted acquires .migrating.lock and sees the engine via running_pid(strict=True).
            with self.assertRaises(storage.EngineOnProfile) as ctx:
                storage.recover_interrupted(self.profile_dir, wait=0.0)
            self.assertEqual(ctx.exception.code, "in-use")

            proc.stdin.write("done\n")
            proc.stdin.flush()
            self.assertEqual(proc.wait(timeout=5.0), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_inode_churn_never_unlinks_active_launcher_lock(self):
        """Concurrent acquire/release churn between launcher and C++ helper preserves mutual exclusion."""
        stop = threading.Event()
        errors: list[str] = []

        def cpp_worker():
            while not stop.is_set():
                try:
                    res = self._run("acquire", self.profile_dir)
                except Exception as exc:  # pragma: no cover - surfaced in assertion
                    errors.append(f"exec error: {exc}")
                    return
                if res["status"] not in ("acquired", "busy"):
                    errors.append(f"unexpected status: {res}")
                    return

        t = threading.Thread(target=cpp_worker)
        t.start()
        try:
            for _ in range(30):
                fd = storage._migration_lock(self.profile_dir, wait=True)
                self.assertIsNotNone(fd)
                try:
                    held = os.fstat(fd)
                    named = os.lstat(self.lock_file)
                    self.assertEqual((named.st_dev, named.st_ino), (held.st_dev, held.st_ino))
                    time.sleep(0.002)
                    # Still the exact same inode right before release (never unlinked by C++ helper).
                    named_after = os.lstat(self.lock_file)
                    self.assertEqual((named_after.st_dev, named_after.st_ino), (held.st_dev, held.st_ino))
                finally:
                    storage._release(self.profile_dir, fd)
        finally:
            stop.set()
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertFalse(self.lock_file.exists())


if __name__ == "__main__":
    unittest.main()
