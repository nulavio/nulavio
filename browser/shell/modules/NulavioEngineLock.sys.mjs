/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

/* Is an engine using a profile now? (#1052)

   The engine's lock in the profile's folder, a symbolic link "<ip>:+<pid>" on Linux, names the process that made
   it, and outlives an engine that crashed. The Shell's two readers of that lock, the chooser's (chooser.mjs) and the
   profile menus' (NulavioProfiles), both ask this module, so they cannot read it apart. It reads it as the launcher
   does (launcher/nulavio_launcher/profile.py: Profile.running_pid, _exited, _reused_pid), from /proc:

   - no lock, a lock that cannot be read, or one naming a process that is not there: no engine;
   - a process that exited and was not reaped yet (a zombie, state Z) is gone, unless it is a thread-group leader
     whose other threads still run (its thread count says so);
   - a process that started after the lock was made (by the wall clock, with 2 s of slack) is a later one that got
     the engine's PID, unless it may be this profile's engine: an engine executable that is not a child process
     (`-contentproc`) and does not name another existing profile folder in its command line (an absolute path, the
     first `-profile` or `--profile`, as the engine reads it), or any other executable that names this profile's
     folder. The start time alone is not enough: a step of the wall clock moves it.

   Whatever cannot be read about a live process keeps it for the engine, as the launcher does: a live engine is
   never taken for gone. An engine started without its profile in its command line (the engine's start-up chooser,
   its default profile) cannot be told apart from one of another profile, so either stays this profile's engine. */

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

/** A /proc file's bytes, up to `maxBytes`, as text: what is not UTF-8 (a process's own name) does not stop the read. */
async function procText(path, maxBytes) {
  return new TextDecoder().decode(await IOUtils.read(path, { maxBytes }));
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

/** Whether the process started after the lock was made (`made`, in ms since the epoch); false when unknown. */
async function startedAfter(fields, made) {
  const ticks = Number(fields[19]); // field 22, starttime, in clock ticks after boot
  const uptime = Number((await procText("/proc/uptime", UPTIME_BYTES)).trim().split(/\s+/)[0]);
  const started = Date.now() - uptime * 1000 + (ticks * 1000) / CLOCK_TICKS;
  return started > made + SLACK_MS; // NaN (a field that is not a number) is never after
}

/** A command line, one string per argument, as /proc/<pid>/cmdline holds it (NUL after each). */
async function commandLine(pid) {
  const argv = (await procText(`/proc/${pid}/cmdline`, CMDLINE_BYTES)).split("\0");
  if (argv.length > 1 && argv.at(-1) === "") {
    argv.pop();
  }
  return argv;
}

/** A child process of the engine (content, the fork server's): started as `<executable> -contentproc ...`, or
    retitled to that line as one string (the fork server's SetProcessTitle). It never holds a profile's lock. */
function engineChild(argv) {
  return (argv.length > 1 && argv[1] === "-contentproc") || `${argv[0]} `.includes(" -contentproc ");
}

/** The folder an engine's command line opens, as the engine reads it (CheckArg): the first `-profile` or
    `--profile` in any case, its value in the next argument or after `=`; null without one. */
function profileArgument(argv) {
  for (let i = 1; i < argv.length; i++) {
    const arg = argv[i];
    if (!arg.startsWith("-")) {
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
    return next && !next.startsWith("-") ? next : null;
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

/** Whether an engine's command line opens another existing profile folder than `path` (an absolute path whose
    folder, links followed, is not this one's). Anything less certain is not. */
function namesAnotherProfile(argv, path) {
  const named = profileArgument(argv);
  if (!named?.startsWith("/")) {
    return false;
  }
  const there = real(named);
  const mine = real(path);
  return Boolean(there && mine) && there !== mine;
}

/** Whether a process that started after the lock was made is a later one: not this profile's engine. */
async function laterProcess(pid, path) {
  // " (deleted)": the executable was replaced (a package update) while the process ran.
  const exe = file(`/proc/${pid}/exe`).target.replace(/ \(deleted\)$/, "");
  const argv = await commandLine(pid);
  if (ENGINE_NAMES.has(PathUtils.filename(exe))) {
    return engineChild(argv) || namesAnotherProfile(argv, path);
  }
  return !argv.includes(path);
}

/**
 * Whether an engine has the profile at `path` open now, from its lock (see above). False when there is no lock, it
 * cannot be read, or it names a process that is gone, exited, or a later one that got its PID.
 */
export async function engineOnProfile(path) {
  let pid;
  let made;
  try {
    const lock = file(PathUtils.join(path, "lock"));
    if (!lock.isSymlink()) {
      return false;
    }
    pid = Number(/:\+(\d+)$/.exec(lock.target)?.[1]);
    if (!Number.isSafeInteger(pid) || pid <= 0) {
      return false; // no PID, or one no process can have: a damaged lock, as the launcher reads it (#675)
    }
    if (!(await IOUtils.exists(`/proc/${pid}`))) {
      return false; // left by a crash
    }
    made = lock.lastModifiedTimeOfLink;
  } catch {
    return false;
  }
  // A live process from here on: what cannot be read about it keeps it for the engine.
  try {
    const fields = await statFields(pid);
    if (fields[0] === "Z" && Number(fields[17]) <= 1) {
      return false; // exited, not reaped yet; a leader whose other threads run (field 20, num_threads) is not gone
    }
    if (!(await startedAfter(fields, made))) {
      return true;
    }
    return !(await laterProcess(pid, path));
  } catch {
    return true;
  }
}
