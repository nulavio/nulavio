// Drive browser/shell/modules/NulavioEngineLock.sys.mjs under Node for #1463 (bounded /proc/<pid>/cmdline reads).
//
// Models two Gecko behaviours from the local source:
// - IOUtils runs every call (read, exists) on one global serial task queue (IOUtils::EventQueue): a hung IOUtils.read
//   blocks every later IOUtils call behind it, including the catch-block fallback IOUtils.exists("/proc/<pid>").
// - nsIFileInputStream (DEFER_OPEN) + nsIAsyncStreamCopier (target null -> StreamTrans thread pool) + nsIPipe runs off
//   IOUtils. Cancelling a copier whose background read is stuck in the kernel does not fire onStopRequest until that
//   background read actually returns.
//
// Usage:
//   node tests/lib/engine_lock_driver.mjs <NulavioEngineLock.sys.mjs>

import { pathToFileURL } from "node:url";

const PROFILE_A = "/profiles/a";
const PROFILE_B = "/profiles/b";
const FIXTURE_NOW = 1_800_000_000_000;
const BOOT_AGE = 1e7;
const LOCK_AGE = 6e5;
const NS_OK = 0;
const NS_BASE_STREAM_CLOSED = 0x80470002;
const NS_BINDING_ABORTED = 0x804b0002;
const NS_ERROR_FILE_ACCESS_DENIED = 0x80520015;
const NS_ERROR_FILE_NOT_FOUND = 0x80520012;
const NS_ERROR_FILE_NAME_TOO_LONG = 0x80520011;

const clock = { now: 0, next: 1, timers: new Map() };

async function drainMicrotasks() {
  for (let i = 0; i < 25; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

async function tick(ms) {
  const end = clock.now + ms;
  for (;;) {
    await drainMicrotasks();
    let due = null;
    for (const [id, timer] of clock.timers) {
      if (timer.at <= end && (!due || timer.at < due.at)) {
        due = { id, ...timer };
      }
    }
    if (!due) {
      break;
    }
    clock.timers.delete(due.id);
    clock.now = Math.max(clock.now, due.at);
    due.callback();
  }
  clock.now = Math.max(clock.now, end);
  await drainMicrotasks();
}

function scheduleTimer(callback, ms) {
  const id = clock.next++;
  clock.timers.set(id, { at: clock.now + ms, callback });
  return id;
}

const state = {
  files: new Map(),
  targets: new Map(),
  processes: new Map(),
  ioQueue: Promise.resolve(),
  ioCmdlineReads: [],
  ioExistsCalls: [],
  existsFails: new Set(),
  copiesStarted: 0,
  copiesActive: 0,
  maxConcurrentCopies: 0,
  canceledCopies: 0,
  deferOpenChecked: 0,
  pendingCopies: [],
};

function reset() {
  clock.now = 0;
  clock.timers.clear();
  state.files = new Map();
  state.targets = new Map();
  state.processes = new Map();
  state.ioQueue = Promise.resolve();
  state.ioCmdlineReads = [];
  state.ioExistsCalls = [];
  state.existsFails = new Set();
  state.copiesStarted = 0;
  state.copiesActive = 0;
  state.maxConcurrentCopies = 0;
  state.canceledCopies = 0;
  state.deferOpenChecked = 0;
  state.pendingCopies = [];
}

function addProfile(profilePath, pid) {
  state.files.set(profilePath, "folder");
  const lock = `${profilePath}/lock`;
  state.files.set(lock, "link");
  state.targets.set(lock, `127.0.0.1:+${pid}`);
}

function addProcess(pid, spec) {
  state.files.set(`/proc/${pid}`, "folder");
  state.processes.set(pid, {
    comm: "sleep",
    state: "S",
    threads: 1,
    flags: 0,
    age: LOCK_AGE - 10_000, // started after the lock
    exe: "/usr/bin/sleep",
    argv: ["/usr/bin/sleep", "999"],
    cmdlineBytes: null,
    cmdlineDelayMs: 0,
    cmdlineHung: false,
    cmdlineError: null,
    reapOnCmdline: false,
    ...spec,
  });
}

function proc(path) {
  const [, pid, what] = /^\/proc\/(\d+)\/(\w+)$/.exec(path) ?? [];
  const held = state.processes.get(Number(pid));
  if (!held) {
    throw Object.assign(new Error(`no such file: ${path}`), { result: NS_ERROR_FILE_NOT_FOUND });
  }
  return { pid: Number(pid), held, what };
}

function rawCmdline(held) {
  if (held.cmdlineBytes) {
    return held.cmdlineBytes;
  }
  return new TextEncoder().encode(held.argv.map(arg => `${arg}\0`).join(""));
}

// Serial global queue matching Gecko's IOUtils::EventQueue.
function enqueueIO(fn) {
  const next = state.ioQueue.then(fn, fn);
  state.ioQueue = next.then(
    () => {},
    () => {}
  );
  return next;
}

const ctypes = {
  default_abi: "default_abi",
  ssize_t: "ssize_t",
  size_t: "size_t",
  char: { ptr: "char.ptr" },
  open(name) {
    if (name !== "a.out") {
      throw new Error(`unexpected library: ${name}`);
    }
    return {
      declare(symbol, ...types) {
        if (symbol !== "readlink" || types.join() !== "default_abi,ssize_t,char.ptr,char.ptr,size_t") {
          throw new Error(`unexpected symbol: ${symbol}(${types})`);
        }
        return (path, buffer, size) => {
          const text = new TextEncoder().encode(proc(path).held.exe);
          new Uint8Array(buffer).set(text.subarray(0, size));
          return { toString: () => String(Math.min(text.length, size)) };
        };
      },
    };
  },
};

globalThis.ChromeUtils = {
  now: () => clock.now,
  importESModule(url) {
    if (url !== "resource://gre/modules/ctypes.sys.mjs") {
      throw new Error(`no stand-in for ${url}`);
    }
    return { ctypes };
  },
};

globalThis.PathUtils = {
  join: (...parts) => parts.join("/"),
  filename: path => path.split("/").pop(),
};

const currentThread = { name: "main" };
globalThis.Services = {
  tm: { currentThread, mainThread: currentThread },
};

globalThis.Cr = {
  NS_OK,
  NS_BASE_STREAM_CLOSED,
  NS_BINDING_ABORTED,
  NS_ERROR_FILE_ACCESS_DENIED,
  NS_ERROR_FILE_NOT_FOUND,
  NS_ERROR_FILE_NAME_TOO_LONG,
};

globalThis.Ci = {
  nsIFile: {},
  nsIFileInputStream: { CLOSE_ON_EOF: 1 << 2, DEFER_OPEN: 1 << 4 },
  nsIPipe: {},
  nsIBinaryInputStream: {},
  nsIAsyncStreamCopier: {},
  nsITimer: { TYPE_ONE_SHOT: 0 },
};

globalThis.IOUtils = {
  exists: path =>
    enqueueIO(async () => {
      state.ioExistsCalls.push(path);
      if (state.existsFails.has(path)) {
        throw new Error(`IOUtils.exists failed for ${path}`);
      }
      return state.files.has(path);
    }),
  read: (path, { maxBytes } = {}) =>
    enqueueIO(async () => {
      if (path === "/proc/self/mountinfo") {
        return new TextEncoder().encode("22 1 8:2 / / rw - ext4 /dev/sda2 rw\n").slice(0, maxBytes ?? 0);
      }
      if (path === "/proc/uptime") {
        return new TextEncoder().encode(`${BOOT_AGE / 1000} 1234.5\n`).slice(0, maxBytes ?? 0);
      }
      const { held, what } = proc(path);
      if (what === "stat") {
        const ticks = Math.round((BOOT_AGE - held.age) / 10);
        const after = Array.from({ length: 16 }, () => "0");
        after[5] = String(held.flags ?? 0);
        const text = `${proc(path).pid} (${held.comm}) ${held.state} ${after.join(" ")} ${held.threads} 0 ${ticks} 0 0\n`;
        return new TextEncoder().encode(text).slice(0, maxBytes ?? 0);
      }
      if (what === "cmdline") {
        state.ioCmdlineReads.push(path);
        if (held.cmdlineHung) {
          // Simulates blocking Gecko's global serial IOUtils::EventQueue indefinitely.
          await new Promise(() => {});
        }
        if (held.reapOnCmdline) {
          state.files.delete(`/proc/${proc(path).pid}`);
          state.processes.delete(proc(path).pid);
          throw Object.assign(new Error("not found"), { result: NS_ERROR_FILE_NOT_FOUND });
        }
        if (held.cmdlineError) {
          throw Object.assign(new Error("unreadable"), { result: held.cmdlineError });
        }
        return rawCmdline(held).slice(0, maxBytes ?? 0);
      }
      throw new Error(`no stand-in for ${path}`);
    }),
};

// Bounded non-blocking pipe matching nsPipe3.cpp semantics: available() returns buffered bytes until empty, then throws
// NS_BASE_STREAM_CLOSED; closing inputStream wakes a stalled writer.
class FakePipe {
  init(nonBlockingInput, nonBlockingOutput, segmentSize, segmentCount) {
    if (!nonBlockingInput || !nonBlockingOutput) {
      throw new Error("pipe must be non-blocking on both ends");
    }
    this.capacity = segmentSize * segmentCount;
    this.chunks = [];
    this.buffered = 0;
    this.inputClosed = false;
    this.outputClosed = false;
    this.inputWaiter = null;
    this.outputWaiter = null;
    this.inputStream = {
      available: () => {
        if (this.buffered === 0 && (this.inputClosed || this.outputClosed)) {
          throw Object.assign(new Error("NS_BASE_STREAM_CLOSED"), { result: NS_BASE_STREAM_CLOSED });
        }
        return this.buffered;
      },
      asyncWait: (callback, _flags, _count, target) => {
        if (callback && target !== currentThread) {
          throw new Error("pipe asyncWait must target the main thread");
        }
        this.inputWaiter = callback;
        if (callback && (this.buffered > 0 || this.inputClosed || this.outputClosed)) {
          this.#notifyInput();
        }
      },
      close: () => {
        this.inputClosed = true;
        this.chunks = [];
        this.buffered = 0;
        this.#notifyOutput();
      },
      _pipe: this,
    };
    this.outputStream = {
      close: () => {
        this.outputClosed = true;
        this.#notifyInput();
      },
      _pipe: this,
    };
  }

  write(bytes) {
    if (this.inputClosed || this.outputClosed) {
      return -1;
    }
    const space = this.capacity - this.buffered;
    if (space <= 0) {
      return 0;
    }
    const take = bytes.subarray(0, space);
    this.chunks.push(take);
    this.buffered += take.length;
    this.#notifyInput();
    return take.length;
  }

  read(count) {
    if (count > this.buffered) {
      throw new Error("short read from pipe");
    }
    const out = new Array(count);
    let written = 0;
    while (written < count) {
      const head = this.chunks[0];
      const need = count - written;
      if (head.length <= need) {
        for (let i = 0; i < head.length; i++) {
          out[written++] = head[i];
        }
        this.chunks.shift();
      } else {
        for (let i = 0; i < need; i++) {
          out[written++] = head[i];
        }
        this.chunks[0] = head.subarray(need);
      }
    }
    this.buffered -= count;
    if (this.buffered < this.capacity) {
      this.#notifyOutput();
    }
    return out;
  }

  waitWritable(fn) {
    this.outputWaiter = fn;
    if (this.inputClosed || this.outputClosed || this.buffered < this.capacity) {
      this.#notifyOutput();
    }
  }

  #notifyInput() {
    const cb = this.inputWaiter;
    if (!cb) {
      return;
    }
    this.inputWaiter = null;
    queueMicrotask(() => cb.onInputStreamReady(this.inputStream));
  }

  #notifyOutput() {
    const fn = this.outputWaiter;
    if (!fn) {
      return;
    }
    this.outputWaiter = null;
    queueMicrotask(fn);
  }
}

class FakeAsyncStreamCopier {
  init(source, sink, target, sourceBuffered, sinkBuffered, chunkSize, closeSource, closeSink) {
    if (target !== null) {
      throw new Error("copier must use default StreamTransportService (target = null)");
    }
    if (sourceBuffered !== false || sinkBuffered !== true || !closeSource || !closeSink) {
      throw new Error("unexpected copier buffering/close flags");
    }
    this.source = source;
    this.pipe = sink._pipe;
    this.chunkSize = chunkSize;
    this.canceled = false;
    this.cancelStatus = NS_OK;
    this.done = false;
  }

  cancel(status) {
    if (!this.canceled) {
      this.canceled = true;
      this.cancelStatus = status;
      state.canceledCopies += 1;
    }
  }

  asyncCopy(observer, _ctx) {
    state.copiesStarted += 1;
    state.copiesActive += 1;
    state.maxConcurrentCopies = Math.max(state.maxConcurrentCopies, state.copiesActive);

    const complete = status => {
      if (this.done) {
        return;
      }
      this.done = true;
      state.copiesActive -= 1;
      this.pipe.outputStream.close();
      queueMicrotask(() => observer.onStopRequest(this, status));
    };

    const runCopy = () => {
      let info;
      try {
        info = proc(this.source.file.path);
      } catch (e) {
        complete(e.result ?? NS_ERROR_FILE_NOT_FOUND);
        return;
      }
      const { pid, held } = info;
      if (held.reapOnCmdline) {
        state.files.delete(`/proc/${pid}`);
        state.processes.delete(pid);
        complete(NS_ERROR_FILE_NOT_FOUND);
        return;
      }
      if (held.cmdlineError) {
        complete(held.cmdlineError);
        return;
      }
      const data = rawCmdline(held);
      let offset = 0;
      const pump = () => {
        if (this.canceled) {
          complete(this.cancelStatus);
          return;
        }
        while (offset < data.length) {
          if (this.canceled) {
            complete(this.cancelStatus);
            return;
          }
          const slice = data.subarray(offset, offset + this.chunkSize);
          const n = this.pipe.write(slice);
          if (n < 0) {
            complete(this.canceled ? this.cancelStatus : NS_BASE_STREAM_CLOSED);
            return;
          }
          if (n === 0) {
            this.pipe.waitWritable(pump);
            return;
          }
          offset += n;
          held.copied = offset;
          // Let the reader run between writes, as it can when StreamTrans and the main thread race.
          if (held.yieldAfterWrite && offset === this.chunkSize && offset < data.length) {
            queueMicrotask(pump);
            return;
          }
        }
        complete(NS_OK);
      };
      pump();
    };

    let held = null;
    try {
      held = proc(this.source.file.path).held;
    } catch {
      queueMicrotask(runCopy);
      return;
    }

    if (held.cmdlineHung) {
      // Blocked in kernel read(): cancel() does not complete it until the test explicitly releases the hung mount.
      state.pendingCopies.push({
        release: () => {
          if (this.canceled) {
            complete(this.cancelStatus);
          } else {
            runCopy();
          }
        },
      });
      return;
    }

    if (held.cmdlineDelayMs > 0) {
      scheduleTimer(() => {
        if (this.canceled) {
          complete(this.cancelStatus);
        } else {
          runCopy();
        }
      }, held.cmdlineDelayMs);
      return;
    }

    queueMicrotask(runCopy);
  }
}

globalThis.Cc = {
  "@mozilla.org/file/local;1": {
    createInstance: () => ({
      initWithPath(path) {
        this.path = path;
      },
      exists() {
        return state.files.has(this.path);
      },
      isSymlink() {
        if (!state.files.has(this.path)) {
          throw Object.assign(new Error("NS_ERROR_FILE_NOT_FOUND"), { result: NS_ERROR_FILE_NOT_FOUND });
        }
        return state.files.get(this.path) === "link";
      },
      isDirectory() {
        return state.files.get(this.path) === "folder";
      },
      normalize() {},
      get target() {
        return state.targets.get(this.path) ?? "";
      },
      get lastModifiedTimeOfLink() {
        return Date.now() - LOCK_AGE;
      },
    }),
  },
  "@mozilla.org/network/file-input-stream;1": {
    createInstance: () => ({
      init(fileObj, _ioFlags, _perm, behaviorFlags) {
        if ((behaviorFlags & Ci.nsIFileInputStream.DEFER_OPEN) === 0) {
          throw new Error("nsIFileInputStream must use DEFER_OPEN so open() stays off the main thread");
        }
        state.deferOpenChecked += 1;
        this.file = fileObj;
      },
    }),
  },
  "@mozilla.org/pipe;1": {
    createInstance: () => new FakePipe(),
  },
  "@mozilla.org/binaryinputstream;1": {
    createInstance: () => ({
      setInputStream(stream) {
        this.pipe = stream._pipe;
      },
      readByteArray(count) {
        return this.pipe.read(count);
      },
    }),
  },
  "@mozilla.org/network/async-stream-copier;1": {
    createInstance: () => new FakeAsyncStreamCopier(),
  },
  "@mozilla.org/timer;1": {
    createInstance: () => ({
      id: null,
      initWithCallback(cb, ms, _type) {
        const fn = typeof cb === "function" ? cb : () => cb.notify(this);
        this.id = scheduleTimer(fn, ms);
      },
      cancel() {
        if (this.id !== null) {
          clock.timers.delete(this.id);
          this.id = null;
        }
      },
    }),
  },
};

const { engineOnProfile } = await import(pathToFileURL(process.argv[2]).href);

// Run an engineOnProfile call while driving the synthetic clock up to `maxMs`; reports whether it settled.
async function probe(profilePath, maxMs) {
  const start = clock.now;
  let settled = false;
  let value = null;
  let error = null;
  engineOnProfile(profilePath).then(
    v => {
      settled = true;
      value = v;
    },
    e => {
      settled = true;
      error = String(e);
    }
  );
  await tick(maxMs);
  return { settled, value, error, elapsed: clock.now - start };
}

const cases = {
  async hung_cmdline_keeps_process_and_leaves_ioutils_free() {
    reset();
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { cmdlineHung: true });

    let result = null;
    let settledAt = null;
    engineOnProfile(PROFILE_A).then(v => {
      result = v;
      settledAt = clock.now;
    });
    await tick(1999);
    const beforeBound = result;
    await tick(1); // t = 2000

    // Verify IOUtils global serial queue is still responsive right after the timed-out cmdline read.
    let ioAlive = null;
    IOUtils.exists("/proc/4242").then(v => {
      ioAlive = v;
    });
    await tick(0);

    // Release the hung copy so later cases start with a clean module state.
    for (const pending of state.pendingCopies.splice(0)) {
      pending.release();
    }
    await tick(0);

    return {
      beforeBound,
      result,
      settledAt,
      ioAlive,
      ioCmdlineReads: [...state.ioCmdlineReads],
      ioExistsCount: state.ioExistsCalls.filter(p => p === "/proc/4242").length,
      copiesStarted: state.copiesStarted,
      canceledCopies: state.canceledCopies,
      deferOpenChecked: state.deferOpenChecked,
    };
  },

  async abandoned_read_skips_later_reads_until_it_finishes_then_recovers() {
    reset();
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { cmdlineHung: true });
    addProfile(PROFILE_B, 4243);
    addProcess(4243, { argv: ["/usr/bin/sleep", "999"] });

    // 1. First read hangs and hits the 2 s bound.
    let first = null;
    engineOnProfile(PROFILE_A).then(v => (first = v));
    await tick(2000);
    const copiesAfterFirst = state.copiesStarted;

    // 2. While the abandoned read is still stuck in StreamTrans, a second call must skip starting another copy and
    // return immediately (0 ms) keeping the live process for the engine.
    const t2 = clock.now;
    let second = null;
    let secondAt = null;
    engineOnProfile(PROFILE_B).then(v => {
      second = v;
      secondAt = clock.now - t2;
    });
    await tick(0);
    const copiesAfterSecond = state.copiesStarted;

    // 3. A process whose /proc/<pid> disappears while the earlier read is abandoned is still checked by the fallback
    // IOUtils.exists (gone meanwhile -> false) with no new copy started.
    const thirdProfile = "/profiles/c";
    addProfile(thirdProfile, 4244);
    addProcess(4244, { argv: ["/usr/bin/sleep", "1"] });
    const origRead = globalThis.IOUtils.read;
    globalThis.IOUtils.read = (path, opts) => {
      const p = origRead(path, opts);
      if (path === "/proc/4244/stat") {
        // Reaped right after stat succeeds, before commandLine is skipped and fallback IOUtils.exists runs.
        state.files.delete("/proc/4244");
      }
      return p;
    };
    let third = null;
    engineOnProfile(thirdProfile).then(v => (third = v));
    await tick(0);
    globalThis.IOUtils.read = origRead;
    const copiesAfterThird = state.copiesStarted;

    // 4. Release the abandoned copy (mount answers): onStopRequest clears the abandoned slot.
    for (const pending of state.pendingCopies.splice(0)) {
      pending.release();
    }
    await tick(0);

    // 5. Now normal reading resumes: PROFILE_B's non-engine process is told apart (-> false).
    let recovered = null;
    engineOnProfile(PROFILE_B).then(v => (recovered = v));
    await tick(0);

    return {
      first,
      copiesAfterFirst,
      second,
      secondAt,
      copiesAfterSecond,
      third,
      copiesAfterThird,
      recovered,
      copiesAfterRecovery: state.copiesStarted,
      ioCmdlineReads: [...state.ioCmdlineReads],
    };
  },

  async concurrent_fast_reads_serialize_and_both_resolve() {
    reset();
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { cmdlineDelayMs: 50 });
    addProfile(PROFILE_B, 4243);
    addProcess(4243, { cmdlineDelayMs: 50 });

    let answers = null;
    let doneAt = null;
    Promise.all([engineOnProfile(PROFILE_A), engineOnProfile(PROFILE_B)]).then(v => {
      answers = v;
      doneAt = clock.now;
    });
    await tick(500);

    return {
      answers,
      doneAt,
      copiesStarted: state.copiesStarted,
      maxConcurrentCopies: state.maxConcurrentCopies,
    };
  },

  async concurrent_reads_when_first_hangs_share_bound_and_skip_second_copy() {
    reset();
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { cmdlineHung: true });
    addProfile(PROFILE_B, 4243);
    addProcess(4243, { argv: ["/usr/bin/sleep", "999"] });

    let answers = null;
    let doneAt = null;
    Promise.all([engineOnProfile(PROFILE_A), engineOnProfile(PROFILE_B)]).then(v => {
      answers = v;
      doneAt = clock.now;
    });
    await tick(2000);

    for (const pending of state.pendingCopies.splice(0)) {
      pending.release();
    }
    await tick(0);

    return {
      answers,
      doneAt,
      copiesStarted: state.copiesStarted,
      maxConcurrentCopies: state.maxConcurrentCopies,
    };
  },

  async slow_cmdline_within_bound_still_resolves() {
    reset();
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { cmdlineDelayMs: 500 });
    const res = await probe(PROFILE_A, 1000);
    return {
      ...res,
      copiesStarted: state.copiesStarted,
      ioCmdlineReads: [...state.ioCmdlineReads],
    };
  },

  async long_cmdline_over_bound_keeps_process_and_frees_slot() {
    reset();
    addProfile(PROFILE_A, 4242);
    // A 70 KiB source. No more than 64 KiB should enter the pipe, even if the reader runs early.
    const big = new Uint8Array(70 * 1024);
    big.fill(65); // 'A'
    addProcess(4242, { cmdlineBytes: big, yieldAfterWrite: true });
    addProfile(PROFILE_B, 4243);
    addProcess(4243, { argv: ["/usr/bin/sleep", "999"] });

    let longAnswer = null;
    engineOnProfile(PROFILE_A).then(v => (longAnswer = v));
    await tick(0);

    // Next read must run normally (slot was freed, not marked abandoned).
    let nextAnswer = null;
    engineOnProfile(PROFILE_B).then(v => (nextAnswer = v));
    await tick(0);

    return {
      longAnswer,
      bytesCopied: state.processes.get(4242).copied,
      nextAnswer,
      copiesStarted: state.copiesStarted,
      canceledCopies: state.canceledCopies,
    };
  },

  async errors_and_exists_fallback() {
    reset();
    // 1. Reaped while cmdline is read -> onStopRequest(NS_ERROR_FILE_NOT_FOUND) + /proc/<pid> gone -> false.
    addProfile(PROFILE_A, 4242);
    addProcess(4242, { reapOnCmdline: true });
    let reaped = null;
    engineOnProfile(PROFILE_A).then(v => (reaped = v));
    await tick(0);

    // 2. Unreadable cmdline (EACCES) while process is still alive -> true.
    addProfile(PROFILE_B, 4243);
    addProcess(4243, { cmdlineError: NS_ERROR_FILE_ACCESS_DENIED });
    let unreadable = null;
    engineOnProfile(PROFILE_B).then(v => (unreadable = v));
    await tick(0);

    // 3. Unreadable cmdline AND fallback IOUtils.exists fails -> true (fail-safe).
    const profileC = "/profiles/c";
    addProfile(profileC, 4244);
    addProcess(4244, { cmdlineError: NS_ERROR_FILE_ACCESS_DENIED });
    const origExists = globalThis.IOUtils.exists;
    let firstExists4244 = true;
    globalThis.IOUtils.exists = path => {
      if (path === "/proc/4244") {
        if (firstExists4244) {
          firstExists4244 = false;
          return origExists(path);
        }
        state.existsFails.add(path);
      }
      return origExists(path);
    };
    let existsFailed = null;
    engineOnProfile(profileC).then(v => (existsFailed = v));
    await tick(0);
    globalThis.IOUtils.exists = origExists;

    // 4. Subsequent normal read still works (none of the errors leaked the slot).
    const profileD = "/profiles/d";
    addProfile(profileD, 4245);
    addProcess(4245, { argv: ["/usr/bin/sleep", "999"] });
    let afterErrors = null;
    engineOnProfile(profileD).then(v => (afterErrors = v));
    await tick(0);

    return {
      reaped,
      unreadable,
      existsFailed,
      afterErrors,
      copiesStarted: state.copiesStarted,
    };
  },
};

const results = {};
const wallClock = Date.now;
Date.now = () => FIXTURE_NOW;
try {
  for (const [name, run] of Object.entries(cases)) {
    results[name] = await run();
  }
} finally {
  Date.now = wallClock;
}
process.stdout.write(JSON.stringify(results));
