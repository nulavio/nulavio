// Stand-ins for the Gecko stream APIs NulavioEngineLock.sys.mjs uses to read /proc/<pid>/cmdline off IOUtils (#1463):
// nsIFileInputStream (DEFER_OPEN), nsIPipe, nsIBinaryInputStream and nsIAsyncStreamCopier (StreamTrans).

export const NS_OK = 0;
export const NS_BASE_STREAM_CLOSED = 0x80470002;
export const NS_BINDING_ABORTED = 0x804b0002;
export const NS_ERROR_FILE_NOT_FOUND = 0x80520012;

export function makeCmdlineStreamStandIns({ readBytes, mainThread, onCopy = null }) {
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
          if (callback && target !== mainThread) {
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
      if (target !== null || sourceBuffered !== false || sinkBuffered !== true || !closeSource || !closeSink) {
        throw new Error("unexpected nsIAsyncStreamCopier.init arguments");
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
      }
    }

    asyncCopy(observer, _ctx) {
      const complete = status => {
        if (this.done) {
          return;
        }
        this.done = true;
        this.pipe.outputStream.close();
        queueMicrotask(() => observer.onStopRequest(this, status));
      };

      const deliver = () => {
        let data;
        try {
          data = readBytes(this.source.file.path);
        } catch (e) {
          complete(e?.result ?? NS_ERROR_FILE_NOT_FOUND);
          return;
        }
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
          }
          complete(NS_OK);
        };
        pump();
      };

      if (onCopy) {
        const handled = onCopy(this.source.file.path, {
          isCanceled: () => this.canceled,
          cancelStatus: () => this.cancelStatus,
          complete,
          deliver,
        });
        if (handled) {
          return;
        }
      }
      queueMicrotask(deliver);
    }
  }

  return {
    ci: {
      nsIFileInputStream: { CLOSE_ON_EOF: 1 << 2, DEFER_OPEN: 1 << 4 },
      nsIPipe: {},
      nsIBinaryInputStream: {},
      nsIAsyncStreamCopier: {},
      nsITimer: { TYPE_ONE_SHOT: 0 },
    },
    cr: {
      NS_OK,
      NS_BASE_STREAM_CLOSED,
      NS_BINDING_ABORTED,
    },
    cc: {
      "@mozilla.org/network/file-input-stream;1": {
        createInstance: () => ({
          init(fileObj, _ioFlags, _perm, behaviorFlags) {
            if ((behaviorFlags & (1 << 4)) === 0) {
              throw new Error("nsIFileInputStream must use DEFER_OPEN");
            }
            this.file = fileObj;
          },
        }),
      },
      "@mozilla.org/pipe;1": { createInstance: () => new FakePipe() },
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
      "@mozilla.org/network/async-stream-copier;1": { createInstance: () => new FakeAsyncStreamCopier() },
    },
  };
}
