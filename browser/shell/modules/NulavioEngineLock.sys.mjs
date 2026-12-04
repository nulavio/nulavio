/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Is an engine using a profile now? (#1052)

   The engine's lock in the profile's folder, a symbolic link "<ip>:+<pid>" on Linux, names the process that made
   it, and outlives an engine that crashed. The Shell's two readers of that lock, the chooser's (chooser.mjs) and the
   profile menus' (NulavioProfiles), both ask this module, so they cannot read it apart. It reads it as the launcher
   does (launcher/nulavio_launcher/profile.py: Profile.running_pid, _exited, _reused_pid), from /proc, except for an
   executable that is not an engine's, which it keeps more often (laterProcess):

   - no lock, a lock that cannot be read, or one naming a process that is not there: no engine;
   - a process that exited and was not reaped yet (a zombie, state Z) is gone, unless it is a thread-group leader
     whose other threads still run (its thread count says so);
   - a process that started after the lock was made (by the wall clock, with 2 s of slack) is a later one that got
     the engine's PID, unless it may be this profile's engine: an engine executable that is not a child process
     (`<executable> -contentproc`, its own executable's path first; retitled so, forked with no exec since) and is not
     the engine of another profile (its
     command line names another existing profile folder, an absolute path, the first `-profile` or `--profile` as the
     engine reads it, and that folder's own lock names this same process and was made after it started), or any other
     executable (a renamed engine, a wrapper) whose command line may open a profile: one that names any profile, this
     one or another, by `-profile` or `--profile` or as this folder's own argument, or that has an argument that is
     not UTF-8 (it cannot be compared). The start time alone is not enough: a step of the wall clock moves it. The
     command line alone is not either: a link it names may lead elsewhere now, and XRE_PROFILE_PATH (a restart)
     overrides it.

   Whatever cannot be read about a live process keeps it for the engine, as the launcher does: a live engine is
   never taken for gone. An engine started without its profile in its command line (the engine's start-up chooser,
   its default profile) cannot be told apart from one of another profile, so either stays this profile's engine.
   Another executable that names no profile, every argument decoded, is the one case dropped on what its command
   line lacks: a program that got the crashed engine's PID (#1052). A renamed engine on its default profile, or one
   started by a profile's name (`-P`), reads so too: `-P` is not looked for, as any program's `-p` would match it. */

/** The executable names of the engine, as the launcher's ENGINE_NAMES. */
const ENGINE_NAMES = new Set(["nulavio", "nulavio-bin", "firefox", "firefox-bin"]);
/* Clock ticks per second of /proc/<pid>/stat's start time (USER_HZ, sysconf(_SC_CLK_TCK)), which chrome code cannot
   ask for: 100 on every architecture Nulavio is built for (x86_64, aarch64), as Linux fixes it for user space. */
const CLOCK_TICKS = 100;
const SLACK_MS = 2000;
/* /proc's files stat as empty, and IOUtils reads a file's size and no more unless it is given `maxBytes`: without it
   every read below would be empty (as NulavioAI's of /proc/<pid>/cmdline). These bound each read. */
const STAT_BYTES = 4096;
const UPTIME_BYTES = 256;
const CMDLINE_BYTES = 65536;
/* PF_FORKNOEXEC (include/linux/sched.h), in the flags of /proc/<pid>/stat: forked, and no exec since. */
const FORKED_NO_EXEC = 0x40;

/** A /proc file's bytes, up to `maxBytes`, as text: what is not UTF-8 (a process's own name) does not stop the read. */
async function procText(path, maxBytes) {
  return new TextDecoder().decode(await IOUtils.read(path, { maxBytes }));
}

/** A lock's PID ("<ip>:+<pid>", as the engine makes it with its fcntl lock), or NaN. */
function lockPid(target) {
  return Number(/:\+(\d+)$/.exec(target)?.[1]);
}

function file(path) {
  const f = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
  f.initWithPath(path);
  return f;
}

/** The fields of /proc/<pid>/stat after the command name: the state (field 3) first. The name is the process's own
    and need not be UTF-8, so the file is not read as UTF-8; what follows the name is ASCII. */
async function statFields(pid) {
  const text = await procText(`/proc/${pid}/stat`, STAT_BYTES);
  return text.slice(text.lastIndexOf(")") + 1).trim().split(/\s+/);
}

/** When the process started, in ms since the epoch by the wall clock now; NaN when a field is not a number. */
async function startTime(fields) {
  const ticks = Number(fields[19]); // field 22, starttime, in clock ticks after boot
  const uptime = Number((await procText("/proc/uptime", UPTIME_BYTES)).trim().split(/\s+/)[0]);
  return Date.now() - uptime * 1000 + (ticks * 1000) / CLOCK_TICKS;
}

/** A command line, one string per argument, as /proc/<pid>/cmdline holds it (NUL after each). An argument that is
    not UTF-8 is null: decoded with a stand-in character, it could read as another path (#1074 review). One that fills
    the bound may have been cut, and throws: what cannot be read keeps the process for the engine. */
async function commandLine(pid) {
  const bytes = await IOUtils.read(`/proc/${pid}/cmdline`, { maxBytes: CMDLINE_BYTES });
  if (bytes.length >= CMDLINE_BYTES) {
    throw new Error(`the command line of ${pid} is longer than read`);
  }
  // ignoreBOM: a leading U+FEFF is part of the argument, as the launcher reads it (#1074 review).
  const strict = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  const argv = [];
  let start = 0;
  while (start <= bytes.length) {
    let end = bytes.indexOf(0, start);
    if (end < 0) {
      end = bytes.length;
    }
    try {
      argv.push(strict.decode(bytes.subarray(start, end)));
    } catch {
      argv.push(null);
    }
    start = end + 1;
  }
  if (argv.length > 1 && argv.at(-1) === "") {
    argv.pop();
  }
  return argv;
}

/** A child process of the engine (content, the fork server's): started as `<executable> -contentproc ...`, or
    retitled to that line as one string with nothing after it (the fork server's SetProcessTitle), which is no file.
    It never holds a profile's lock. The engine starts a child by its own executable's path (GetPathToBinary, from
    /proc/self/exe), so the one string starts with `exe`, the process's executable, and " -contentproc ": an engine
    run by another path (a relative one, one whose folder's name holds " -contentproc ") is none (#1074 review). The
    title alone is not enough: an engine run with no argument by a file of that very name, removed since or a link that
    leads nowhere now, shows the same one string. A fork server's child was forked and ran no exec since (`flags`,
    field 9 of /proc/<pid>/stat); an engine that holds a lock ran one (#1074 review, round 3). */
function engineChild(argv, exe, flags) {
  if (argv.length > 1 && argv[1] === "-contentproc") {
    return true;
  }
  const title = argv[0];
  return (
    typeof title === "string" &&
    `${title} `.startsWith(`${exe} -contentproc `) &&
    argv.slice(1).every(arg => arg === "") &&
    !isFile(title) &&
    (Number(flags) & FORKED_NO_EXEC) !== 0 // not a number: 0, and the process stays the engine
  );
}

/** Whether there is a file at `path`; a path that is not absolute is not looked up, and is none. */
function isFile(path) {
  try {
    return file(path).exists();
  } catch {
    return false;
  }
}

/** The folder an engine's command line opens, as the engine reads it (CheckArg): the first `-profile` or
    `--profile` in any case, its value in the next argument or after `=`; null without one. */
function profileArgument(argv) {
  for (let i = 1; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === null || !arg.startsWith("-")) {
      continue;
    }
    const option = arg.startsWith("--") ? arg.slice(2) : arg.slice(1);
    const eq = option.indexOf("=");
    const name = eq < 0 ? option : option.slice(0, eq);
    if (name.toLowerCase() !== "profile") {
      continue;
    }
    if (eq >= 0) {
      return option.slice(eq + 1);
    }
    const next = argv[i + 1] ?? "";
    return next && !next.startsWith("-") ? next : null; // null: not UTF-8, so not told apart (see commandLine)
  }
  return null;
}

/** The path with links followed, or null when it cannot be (it is not there). */
function real(path) {
  try {
    const f = file(path);
    if (!f.exists() || !f.isDirectory()) {
      return null;
    }
    f.normalize();
    return f.path;
  } catch {
    return null;
  }
}

/** Whether process `pid` is the engine of another profile than `path`: its command line opens an existing profile
    folder (an absolute path) that is not this one, links followed, and that folder's own lock names `pid` and was
    made after it started (`started`, in ms; with the same slack as above). The command line alone is not enough: a
    link it names may lead to another folder now than when the engine started, and an engine restarted with
    XRE_PROFILE_PATH runs that profile whatever its command line says. The PID alone is not either: that folder's lock
    may be a stale one, made by the crashed process that had the PID before (#1074 review). The lock's time is read
    before and after its PID, each time afresh, and must be the same: a lock replaced meanwhile would give the PID of
    the old one and the time of the new one, which neither has alone (the launcher compares the inode too; nsIFile does
    not give it). Anything less certain, and a time that cannot be read, is not. */
function anotherProfilesEngine(argv, path, pid, started) {
  const named = profileArgument(argv);
  if (!named?.startsWith("/")) {
    return false;
  }
  const there = real(named);
  const mine = real(path);
  if (!there || !mine || there === mine) {
    return false;
  }
  try {
    const lockPath = PathUtils.join(there, "lock");
    const lock = file(lockPath);
    if (!lock.isSymlink()) {
      return false;
    }
    const made = lock.lastModifiedTimeOfLink;
    const target = lock.target;
    if (file(lockPath).lastModifiedTimeOfLink !== made) {
      return false; // replaced while it was read (#1074 review)
    }
    return lockPid(target) === pid && started <= made + SLACK_MS;
  } catch {
    return false;
  }
}

const DELETED = " (deleted)";

/** The path of a process's executable, from /proc/<pid>/exe's target. " (deleted)" ends it when the executable was
    replaced (a package update) while the process ran, and is taken off. An executable whose own name ends so reads
    the same, and a file of that name beside a replaced one does not tell them apart: only the files' identity could,
    and the Shell's file APIs do not give it (the launcher compares them). Read as replaced, the process may still be
    an engine, and is kept for one (#1074 review). */
function executablePath(target) {
  return target.endsWith(DELETED) ? target.slice(0, -DELETED.length) : target;
}

/** Whether a process that started after the lock was made (at `started`, in ms) is a later one: not this profile's
    engine. `fields`: its /proc/<pid>/stat (statFields). Any other executable is a later one only on positive evidence
    that it is not this profile's engine: every argument decoded, and none names a profile. One that names this folder
    (an argument of its own, its first `--profile=`), names it another way (`P/.`, a link to it), names another
    profile, or has an argument that is not UTF-8 stays the engine, as any live process did on main (#1074 review,
    round 4). The launcher's `_reused_pid` still compares the folder literally, as on main (#1083). */
async function laterProcess(pid, path, started, fields) {
  const exe = executablePath(file(`/proc/${pid}/exe`).target);
  const argv = await commandLine(pid);
  if (ENGINE_NAMES.has(PathUtils.filename(exe))) {
    return engineChild(argv, exe, fields[6]) || anotherProfilesEngine(argv, path, pid, started);
  }
  return !argv.includes(null) && !argv.includes(path) && profileArgument(argv) === null;
}

/**
 * Whether an engine has the profile at `path` open now, from its lock (see above). False when there is no lock, it
 * cannot be read, or it names a process that is gone, exited, or a later one that got its PID.
 */
export async function engineOnProfile(path) {
  let pid;
  let lock;
  try {
    lock = file(PathUtils.join(path, "lock"));
    if (!lock.isSymlink()) {
      return false;
    }
    pid = lockPid(lock.target);
    if (!Number.isSafeInteger(pid) || pid <= 0) {
      return false; // no PID, or one no process can have: a damaged lock, as the launcher reads it (#675)
    }
    if (!(await IOUtils.exists(`/proc/${pid}`))) {
      return false; // left by a crash
    }
  } catch {
    return false;
  }
  // A live process from here on: what cannot be read about it keeps it for the engine, as long as it is there.
  try {
    const fields = await statFields(pid);
    if (fields[0] === "Z" && Number(fields[17]) <= 1) {
      return false; // exited, not reaped yet; a leader whose other threads run (field 20, num_threads) is not gone
    }
    // Unreadable, it throws: kept for the engine, as the launcher's _started_after keeps it.
    const made = lock.lastModifiedTimeOfLink;
    const started = await startTime(fields);
    if (!(started > made + SLACK_MS)) {
      return true; // NaN (a field that is not a number) is never after
    }
    return !(await laterProcess(pid, path, started, fields));
  } catch {
    // Gone meanwhile (reaped since it was seen, and its /proc files with it): no engine (#1074 review).
    try {
      return await IOUtils.exists(`/proc/${pid}`);
    } catch {
      return true;
    }
  }
}
