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
   started by a profile's name (`-P`), reads so too: `-P` is not looked for, as any program's `-p` would match it.

   The other profile's folder is looked at only on local file systems and with no link on the way (#1086): the
   Shell's looks run on the main thread, and one on a network mount that no longer answers would not return. One
   elsewhere is not looked at, and the process is kept for the engine; the launcher looks at it in a thread of its
   own, bounded in time, so it still tells such an engine apart when its server answers. The same goes for the engine
   program itself (#1448): its path is read from /proc/<pid>/exe's text alone (`linkText`), and a fork server's child's
   title, which starts with that path, is looked up only as that folder is (`engineChild`).

   Reading /proc/<pid>/cmdline can also wait on a process stuck faulting on a hung mount (#1463): the kernel takes the
   target process's mmap lock (`mmap_read_lock_killable`) to read its memory. IOUtils runs every task (`read`,
   `exists`, and the rest of the browser's parent-process I/O) on one global serial task queue (`IOUtils::EventQueue`),
   so a hung `IOUtils.read` would stall all of `IOUtils`, including the error fallback `IOUtils.exists("/proc/<pid>")`.
   `commandLine` therefore reads through `nsIFileInputStream` (`DEFER_OPEN`) and `nsIAsyncStreamCopier` on Gecko's
   `StreamTrans` thread pool (25 threads, off `IOUtils`), bounded to `CMDLINE_TIMEOUT_MS` (2 s), with at most one
   in-flight or abandoned read at a time. A slow or skipped read throws and falls through to `IOUtils.exists`, keeping
   any live process for the engine. Limit: if a `StreamTrans` thread is still stuck in the kernel when the browser
   exits, `nsStreamTransportService` joins its pool at `xpcom-shutdown-threads` until the mount answers or Gecko's
   shutdown watchdog terminates the process. */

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
const CMDLINE_CHUNK_BYTES = 4096;
/* How long a read of /proc/<pid>/cmdline may wait (#1463): the same 2 s bound as the launcher's LOOK_SECONDS. */
const CMDLINE_TIMEOUT_MS = 2000;
/* PF_FORKNOEXEC (include/linux/sched.h), in the flags of /proc/<pid>/stat: forked, and no exec since. */
const FORKED_NO_EXEC = 0x40;

/* One bounded /proc/<pid>/cmdline read at a time (#1463): concurrent callers wait for an in-flight read within their
   own 2 s budget, and while a timed-out read has not yet left StreamTrans (`onStopRequest`), no new copy is started. */
let activeCommandLine = null;
let abandonedCommandLine = false;

function monotonicNow() {
  return typeof ChromeUtils?.now === "function" ? ChromeUtils.now() : Date.now();
}

/** Wait for `promise` to settle for at most `ms`. Returns true if it settled first, false on timeout. */
function waitWithin(promise, ms) {
  return new Promise(resolve => {
    let done = false;
    const timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
    const finish = settled => {
      if (done) {
        return;
      }
      done = true;
      try {
        timer.cancel();
      } catch {}
      resolve(settled);
    };
    timer.initWithCallback(() => finish(false), ms, Ci.nsITimer.TYPE_ONE_SHOT);
    promise.then(
      () => finish(true),
      () => finish(true)
    );
  });
}

/** Read up to `CMDLINE_BYTES` from `path` on Gecko's StreamTrans pool (off IOUtils' serial queue), bounded to
    `timeoutMs` (#1463). Uses DEFER_OPEN so open() never runs on the main thread, drains the bounded non-blocking pipe
    as data arrives so a >64 KiB command line cancels at once without stalling, and relies on nsIAsyncStreamCopier's
    `onStopRequest` (which fires only after the StreamTrans thread has left the read and closed both streams) to clear
    `abandonedCommandLine` if the read timed out. */
function startCommandLineRead(path, pid, timeoutMs) {
  let releaseActive;
  const inFlight = new Promise(resolve => {
    releaseActive = resolve;
  });
  activeCommandLine = inFlight;

  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let tooLong = false;
    let settled = false;
    let timedOut = false;
    let started = false;
    let pipe = null;
    let binary = null;
    let copier = null;
    let timer = null;

    const release = () => {
      if (activeCommandLine === inFlight) {
        activeCommandLine = null;
        releaseActive();
      }
    };

    const closePipe = () => {
      if (!pipe) {
        return;
      }
      try {
        pipe.inputStream.asyncWait(null, 0, 0, null);
      } catch {}
      try {
        pipe.inputStream.close();
      } catch {}
    };

    const finish = (error, bytes = null) => {
      if (settled) {
        return;
      }
      settled = true;
      try {
        timer?.cancel();
      } catch {}
      closePipe();
      release();
      if (error) {
        reject(error);
      } else {
        resolve(bytes);
      }
    };

    const drain = () => {
      if (!binary || tooLong) {
        return false;
      }
      for (;;) {
        let available;
        try {
          available = pipe.inputStream.available();
        } catch {
          return false; // closed (EOF or error)
        }
        if (available === 0) {
          return true; // still open; wait for more
        }
        const want = Math.min(available, CMDLINE_BYTES - total);
        if (want > 0) {
          const part = binary.readByteArray(want);
          if (part.length > 0) {
            chunks.push(part);
            total += part.length;
          }
        }
        if (total >= CMDLINE_BYTES) {
          tooLong = true;
          closePipe();
          try {
            copier?.cancel(Cr.NS_BINDING_ABORTED);
          } catch {}
          return false;
        }
      }
    };

    const armWait = () => {
      if (settled || tooLong || !pipe) {
        return;
      }
      pipe.inputStream.asyncWait(
        {
          onInputStreamReady() {
            if (settled || tooLong) {
              return;
            }
            try {
              if (drain()) {
                armWait();
              }
            } catch {
              closePipe();
              try {
                copier?.cancel(Cr.NS_BINDING_ABORTED);
              } catch {}
            }
          },
        },
        0,
        0,
        Services.tm.currentThread
      );
    };

    const observer = {
      onStartRequest() {},
      onStopRequest(_request, status) {
        if (timedOut) {
          // The abandoned copy has left StreamTrans; later reads may start again.
          abandonedCommandLine = false;
          return;
        }
        if (settled) {
          return;
        }
        if (!tooLong && status === 0) {
          try {
            drain();
          } catch (e) {
            finish(e);
            return;
          }
        }
        if (tooLong) {
          finish(new Error(`the command line of ${pid} is longer than read`));
          return;
        }
        if (status !== 0) {
          finish(new Error(`the command line of ${pid} could not be read (${status})`));
          return;
        }
        const bytes = new Uint8Array(total);
        let offset = 0;
        for (const part of chunks) {
          bytes.set(part, offset);
          offset += part.length;
        }
        finish(null, bytes);
      },
    };

    try {
      const source = Cc["@mozilla.org/network/file-input-stream;1"].createInstance(Ci.nsIFileInputStream);
      source.init(file(path), -1, -1, Ci.nsIFileInputStream.DEFER_OPEN | Ci.nsIFileInputStream.CLOSE_ON_EOF);
      pipe = Cc["@mozilla.org/pipe;1"].createInstance(Ci.nsIPipe);
      pipe.init(true, true, CMDLINE_CHUNK_BYTES, CMDLINE_BYTES / CMDLINE_CHUNK_BYTES);
      binary = Cc["@mozilla.org/binaryinputstream;1"].createInstance(Ci.nsIBinaryInputStream);
      binary.setInputStream(pipe.inputStream);
      copier = Cc["@mozilla.org/network/async-stream-copier;1"].createInstance(Ci.nsIAsyncStreamCopier);
      copier.init(source, pipe.outputStream, null, false, true, CMDLINE_CHUNK_BYTES, true, true);
      copier.asyncCopy(observer, null);
      started = true;
      timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
      timer.initWithCallback(
        () => {
          if (settled) {
            return;
          }
          timedOut = true;
          abandonedCommandLine = true;
          try {
            copier.cancel(Cr.NS_BINDING_ABORTED);
          } catch {}
          finish(new Error(`the command line of ${pid} could not be read in time`));
        },
        timeoutMs,
        Ci.nsITimer.TYPE_ONE_SHOT
      );
      armWait();
    } catch (e) {
      if (started) {
        timedOut = true;
        abandonedCommandLine = true;
        try {
          copier?.cancel(Cr.NS_BINDING_ABORTED);
        } catch {}
      } else {
        try {
          pipe?.outputStream.close();
        } catch {}
      }
      finish(e);
    }
  });
}

async function readCommandLineBytes(pid) {
  if (abandonedCommandLine) {
    throw new Error(`the command line of ${pid} was not read while an earlier read is pending`);
  }
  const deadline = monotonicNow() + CMDLINE_TIMEOUT_MS;
  while (activeCommandLine) {
    const remaining = deadline - monotonicNow();
    if (remaining <= 0 || !(await waitWithin(activeCommandLine, remaining))) {
      throw new Error(`the command line of ${pid} could not be read in time`);
    }
    if (abandonedCommandLine) {
      throw new Error(`the command line of ${pid} was not read while an earlier read is pending`);
    }
  }
  const remaining = deadline - monotonicNow();
  if (remaining <= 0) {
    throw new Error(`the command line of ${pid} could not be read in time`);
  }
  return startCommandLineRead(`/proc/${pid}/cmdline`, pid, remaining);
}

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
    the bound may have been cut, and throws: what cannot be read (or is not read in time, #1463) keeps the process for
    the engine. */
async function commandLine(pid) {
  const bytes = await readCommandLineBytes(pid);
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
    field 9 of /proc/<pid>/stat); an engine that holds a lock ran one (#1074 review, round 3).

    That the title is no file is looked up as `walk` looks (#1448): it starts with the executable's path, so the look
    goes through the executable's folder, which may be on a network mount that no longer answers. Looked up only on
    local file systems with no link on the way (`mounts`, the mount table), it is no file when an entry on the way is
    not there, or is a name too long to be one (a whole title has one); anything else (a link, a mount elsewhere, a
    table that cannot be read) is not a child, and the process stays the engine. */
function engineChild(argv, exe, flags, mounts) {
  if (argv.length > 1 && argv[1] === "-contentproc") {
    return true;
  }
  const title = argv[0];
  return (
    typeof title === "string" &&
    `${title} `.startsWith(`${exe} -contentproc `) &&
    argv.slice(1).every(arg => arg === "") &&
    (Number(flags) & FORKED_NO_EXEC) !== 0 && // not a number: 0, and the process stays the engine
    mounts !== null &&
    walk(title, mounts, 0, NOT_THERE) === NOT_THERE
  );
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

/* The file systems on which the Shell looks at a folder that another process's command line names (#1086). Its
   looks (nsIFile) are synchronous, on the main thread: on a network file system whose server no longer answers (NFS
   mounted `hard`, SMB, SSHFS and other FUSE file systems) they do not return, nor on an automount point (autofs) that
   would mount one, and the window would stop responding. A folder on any other type, or under one, is not looked at.
   A gocryptfs volume (a protected profile) is looked at when its encrypted folder could be (`walk`). */
const LOCAL_FILE_SYSTEMS = new Set([
  "btrfs",
  "bcachefs",
  "erofs",
  "exfat",
  "ext2",
  "ext3",
  "ext4",
  "f2fs",
  "hfsplus",
  "jfs",
  "nilfs2",
  "ntfs3",
  "overlay",
  "ramfs",
  "reiserfs",
  "rootfs",
  "squashfs",
  "tmpfs",
  "vfat",
  "xfs",
  "zfs",
]);
const VOLUME = "fuse.gocryptfs";
/* A mount table line is about 100 bytes, a container's overlay a few thousand: room for thousands of mounts. */
const MOUNT_TABLE_BYTES = 4 * 1024 * 1024;
/* The mount table's names are compared byte for byte, as the chooser's (`mounted`): windows-1252 gives each of the 256
   bytes its own character. BYTE_OF turns such a string back into its bytes. */
const BYTEWISE = new TextDecoder("windows-1252");
const BYTE_OF = new Map(Array.from({ length: 256 }, (_, b) => [BYTEWISE.decode(Uint8Array.of(b)), b]));
const bytewise = path => BYTEWISE.decode(new TextEncoder().encode(path));

/** The mounts of /proc/self/mountinfo: each one's mount point, type and source, names byte-wise and unescaped (the
    kernel writes a space, tab, newline or backslash as \ooo). Null when the table cannot be read whole. */
async function mountTable() {
  let table;
  try {
    table = await IOUtils.read("/proc/self/mountinfo", { maxBytes: MOUNT_TABLE_BYTES });
  } catch {
    return null;
  }
  if (table.length >= MOUNT_TABLE_BYTES) {
    return null; // it may have been cut short
  }
  const unescape = field => field.replace(/\\([0-7]{3})/g, (_m, octal) => String.fromCharCode(parseInt(octal, 8)));
  const mounts = [];
  for (const line of BYTEWISE.decode(table).split("\n")) {
    const separator = line.indexOf(" - ");
    const fields = line.slice(0, separator).split(" ");
    if (separator < 0 || fields.length < 5) {
      continue;
    }
    const [kind, source = ""] = line.slice(separator + 3).split(" ");
    mounts.push({ point: unescape(fields[4]), kind, source: unescape(source) });
  }
  return mounts;
}

/** Whether `path` (absolute, with no "." or ".." left) is on local file systems only: a mount holds it, and every
    mount that holds it (its mount point is `path` or above it, hidden or not) is of a type above, or is a gocryptfs
    volume whose encrypted folder is on them (`depth`: volumes looked through). */
function onLocalFileSystems(path, mounts, depth) {
  const at = bytewise(path);
  const holding = mounts.filter(({ point }) => point === "/" || at === point || at.startsWith(`${point}/`));
  return (
    holding.length > 0 &&
    holding.every(({ kind, source }) => {
      if (kind !== VOLUME) {
        return LOCAL_FILE_SYSTEMS.has(kind);
      }
      let folder;
      try {
        folder = new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(source, c => BYTE_OF.get(c)));
      } catch {
        return false;
      }
      return depth < 2 && walk(folder, mounts, depth + 1) !== null;
    })
  );
}

/** What `walk` gives, when asked to, for a path an entry on the way to which is not there (#1448). */
const NOT_THERE = Symbol("not there");

/** `path` (absolute) with "." and ".." taken out, when it can be looked at on the main thread (#1086): each folder on
    the way to it, and itself, is on local file systems (`onLocalFileSystems`), is there, and is not a link; null
    otherwise. Each is checked before it is looked at, from the root down, so no look reaches another file system. A
    link is not followed: nsIFile reads where one leads only by looking there (`target`), and `normalize` follows every
    link on the way. `missing` is what an entry on the way that is not there gives (null unless asked, #1448): one
    checked as the others were, so nothing below it is either. A name too long for its file system (ENAMETOOLONG,
    over 255 bytes on most) is not there either: a fork server's child's title has one, from the executable's name to
    the next "/" in its arguments. */
function walk(path, mounts, depth = 0, missing = null) {
  if (!path.startsWith("/")) {
    return null;
  }
  let walked = "";
  try {
    for (const part of path.split("/")) {
      if (part === "" || part === ".") {
        continue;
      }
      if (part === "..") {
        walked = walked.slice(0, walked.lastIndexOf("/")); // not a link: its parent is the one above it
        continue;
      }
      walked = `${walked}/${part}`;
      if (!onLocalFileSystems(walked, mounts, depth) || file(walked).isSymlink()) {
        return null;
      }
    }
  } catch (e) {
    const absent = e?.result === Cr.NS_ERROR_FILE_NOT_FOUND || e?.result === Cr.NS_ERROR_FILE_NAME_TOO_LONG;
    return absent && e.result !== undefined ? missing : null; // not there, or it cannot be looked up
  }
  return walked || "/";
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
    not give it). Anything less certain, and a time that cannot be read, is not.

    That folder is looked at only when it can be on the main thread (`walk`, #1086): on local file systems, as the
    mount table says, and with no link on the way. One elsewhere (a network mount, which may not answer) or through a
    link is not, and the process is kept for the engine, as for anything that cannot be read. */
function anotherProfilesEngine(argv, path, pid, started, mounts) {
  const named = profileArgument(argv);
  if (!named?.startsWith("/")) {
    return false;
  }
  const walked = mounts && walk(named, mounts);
  if (!walked) {
    return false;
  }
  const there = real(walked);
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

/* The longest link text read (PATH_MAX): a longer one may have been cut, and is not read. */
const LINK_BYTES = 4096;
let libcReadlink = null;

/** The text of the symbolic link at `path` (readlink(2)), looking nowhere else (#1448). nsIFile's `target` also looks
    at the path the link leads to (GetNativeTarget's lstat), and for /proc/<pid>/exe that is the executable's own file:
    for a program installed on a network mount that no longer answers, that look would not return, on the main thread.
    The kernel gives /proc/<pid>/exe's text from what it keeps of the process, without that file system. Through the C
    library, opened as the engine's own Subprocess opens it ("a.out"). Text that is not UTF-8, that may have been cut,
    or that cannot be read throws: the process is kept for the engine. */
function linkText(path) {
  if (!libcReadlink) {
    const { ctypes } = ChromeUtils.importESModule("resource://gre/modules/ctypes.sys.mjs");
    const libc = ctypes.open("a.out");
    const { default_abi, ssize_t, char, size_t } = ctypes;
    libcReadlink = libc.declare("readlink", default_abi, ssize_t, char.ptr, char.ptr, size_t); // path, buffer, its size
  }
  const buffer = new ArrayBuffer(LINK_BYTES);
  const length = Number(String(libcReadlink(path, buffer, LINK_BYTES))); // ssize_t comes back as a ctypes.Int64
  if (!(length >= 0 && length < LINK_BYTES)) {
    throw new Error(`the link ${path} could not be read whole`);
  }
  return new TextDecoder("utf-8", { fatal: true }).decode(new Uint8Array(buffer, 0, length));
}

/** Whether a process that started after the lock was made (at `started`, in ms) is a later one: not this profile's
    engine. `fields`: its /proc/<pid>/stat (statFields). Any other executable is a later one only on positive evidence
    that it is not this profile's engine: every argument decoded, and none names a profile. One that names this folder
    (an argument of its own, its first `--profile=`), names it another way (`P/.`, a link to it), names another
    profile, or has an argument that is not UTF-8 stays the engine, as any live process did on main (#1074 review,
    round 4). The launcher's `_reused_pid` still compares the folder literally, as on main (#1083). */
async function laterProcess(pid, path, started, fields) {
  const exe = executablePath(linkText(`/proc/${pid}/exe`));
  const argv = await commandLine(pid);
  if (ENGINE_NAMES.has(PathUtils.filename(exe))) {
    // Both looks beyond /proc go only where the mount table says it is safe (`walk`, #1086, #1448).
    const mounts = await mountTable();
    return engineChild(argv, exe, fields[6], mounts) || anotherProfilesEngine(argv, path, pid, started, mounts);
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
