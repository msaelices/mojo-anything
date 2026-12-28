"""Calls a C unit's functions, each in a forked child, so a crash is a recorded outcome (#19).

Run as `python -m mojo_anything._c_worker LIBRARY`, in its own process (no threads, so forking
is safe). It reads JSON lines on stdin: first the unit's description (`Unit.describe()`), then
one call per line, `{"fn": name, "args": [encoded...], "timeout": seconds}`. For each call it
writes one JSON line: `{"ok": value, "args_after": [...], "errno": n, "stdout": text}`, or
`{"crash": "SIGSEGV", "stdout": text}` (a signal, or `exit N` for a call that ended the
process), `{"timeout": true, "stdout": text}`, or `{"invalid": why}` for arguments the C types
cannot hold, or `{"internal": why}` when this tool failed in the child. The locale is C; the
library is loaded once, before the forks, so each call starts from its state at load.

The description may also hold `"isolate": {"denied": [...], "writable": [...]}`: the process is
then restricted (`isolate.restrict`) before the library loads, so a port's library cannot read
the original (diff, #19); and `"allow_missing": true`: a function the library does not export is
listed in the first line (`{"ready": true, "missing": [...]}`) instead of failing the load.

The protocol has its own descriptor: fd 1 is /dev/null while the library loads (a constructor
that prints cannot corrupt it) and each child's stdout pipe during a call. A child reads
/dev/null on stdin, writes C's stdout line-buffered (output before a crash is kept to its last newline), and only the
child itself reports: a process the C code forks leaves without writing.
"""

from __future__ import annotations

import ctypes
import json
import locale
import os
import select
import signal
import sys
import time

from mojo_anything import c_unit, isolate
from mojo_anything.cases import decode_value, encode_value


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


_STDOUT_BUFFER = None


def _line_buffer_stdout(libc) -> None:
    """C's stdout line-buffered in the child, so what it printed before a crash is kept up to
    its last newline (unbuffered would make a printing call slow enough to time out)."""
    for symbol in ("stdout", "__stdoutp"):  # glibc and musl; macOS
        try:
            stream = ctypes.c_void_p.in_dll(libc, symbol)
        except ValueError:
            continue
        libc.setvbuf.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_size_t]
        global _STDOUT_BUFFER
        _STDOUT_BUFFER = ctypes.create_string_buffer(1 << 16)  # given: without one, glibc kept a pipe fully buffered here
        libc.setvbuf(stream, _STDOUT_BUFFER, 1, len(_STDOUT_BUFFER))  # _IOLBF
        return


def run_one(library, libc, fn: c_unit.Function, args: list, timeout: float, cache: dict) -> dict:
    result_r, result_w = os.pipe()
    out_r, out_w = os.pipe()
    pid = os.fork()
    if pid == 0:  # the child: call once, report, leave without running any Python cleanup
        try:
            me = os.getpid()
            os.close(sys.stdout.fileno())  # the protocol: the C code cannot reach it
            os.close(result_r)
            os.close(out_r)
            os.dup2(out_w, 1)
            os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
            os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
            _line_buffer_stdout(libc)
            try:
                ctypes.set_errno(0)
                value, after = c_unit.call(library, fn, args, cache)
                errno = ctypes.get_errno()
                payload = {"ok": encode_value(value), "args_after": [encode_value(a) for a in after], "errno": errno}
            except c_unit.CUnitError as e:
                payload = {"invalid": str(e)}
            except c_unit.WroteOutside:
                payload = {"crash": c_unit.WROTE_OUTSIDE}
            except Exception as e:  # this tool's failure, not the original's
                payload = {"internal": f"{type(e).__name__}: {e}"}
            libc.fflush(None)
            if os.getpid() == me:  # a process the C code forked does not report
                _write_all(result_w, json.dumps(payload).encode())
        finally:
            os._exit(0)
    os.close(result_w)
    os.close(out_w)
    chunks = {result_r: [], out_r: []}
    open_fds = [result_r, out_r]
    deadline = time.monotonic() + timeout
    timed_out = False
    while open_fds:
        left = deadline - time.monotonic()
        if left <= 0:
            timed_out = True
            break
        ready, _, _ = select.select(open_fds, [], [], left)
        for fd in ready:
            data = os.read(fd, 65536)
            if data:
                chunks[fd].append(data)
            else:
                open_fds.remove(fd)
    if timed_out:
        os.kill(pid, signal.SIGKILL)
    _, status = os.waitpid(pid, 0)
    for fd in (result_r, out_r):
        os.close(fd)
    stdout = b"".join(chunks[out_r]).decode("utf-8", "surrogateescape")
    if timed_out:  # what it printed before being killed depends on how far it got: not kept
        return {"timeout": True, "stdout": ""}
    if os.WIFSIGNALED(status):
        try:
            name = signal.Signals(os.WTERMSIG(status)).name
        except ValueError:
            name = f"signal {os.WTERMSIG(status)}"
        return {"crash": name, "stdout": stdout}
    raw = b"".join(chunks[result_r])
    if not raw:
        return {"crash": f"exit {os.WEXITSTATUS(status)}", "stdout": stdout}
    payload = json.loads(raw)
    payload["stdout"] = stdout
    return payload


class _DlInfo(ctypes.Structure):
    _fields_ = [("dli_fname", ctypes.c_char_p), ("dli_fbase", ctypes.c_void_p), ("dli_sname", ctypes.c_char_p), ("dli_saddr", ctypes.c_void_p)]


def _defined_in(library, name: str, path: str) -> bool:
    """Whether `library` itself defines `name`: a lookup on its handle also finds its
    dependencies' symbols (libc's `abs` for a port that exports no `abs`)."""
    try:
        address = ctypes.cast(getattr(library, name), ctypes.c_void_p).value
    except AttributeError:
        return False
    info = _DlInfo()
    dladdr = ctypes.CDLL(None).dladdr
    dladdr.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DlInfo)]
    if not dladdr(address, ctypes.byref(info)) or not info.dli_fname:
        return False
    return os.path.realpath(os.fsdecode(info.dli_fname)) == os.path.realpath(path)


def main(argv: list[str]) -> int:
    isolate.no_core_dumps()
    os.environ["LC_ALL"] = "C"
    protocol = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    sys.stdout = protocol
    description = json.loads(sys.stdin.readline())
    c_unit.configure_char(description.get("char", "signed") == "signed")
    locale.setlocale(locale.LC_ALL, "C")  # the C library's own setlocale
    rules = description.get("isolate")
    if rules is not None:  # before the library's code runs: its constructors too
        try:
            if len(os.listdir("/proc/self/task")) != 1:
                raise RuntimeError("its process already runs other threads")
            isolate.restrict(rules["denied"], rules["writable"])
        except (RuntimeError, OSError) as e:
            print(json.dumps({"refused": f"cannot isolate the library: {e}"}), flush=True)
            return 1
    library = ctypes.CDLL(os.path.abspath(argv[0]), use_errno=True)
    libc = ctypes.CDLL(None)
    libc.fflush.argtypes = [ctypes.c_void_p]
    libc.fflush(None)  # what a constructor printed goes to /dev/null now, not into a call's stdout
    functions = {name: c_unit.Function(name, d["params"], d["returns"]) for name, d in description["functions"].items()}
    missing = [name for name in functions if not _defined_in(library, name, os.path.abspath(argv[0]))]
    if missing and not description.get("allow_missing"):
        print(json.dumps({"missing": missing}), flush=True)
        return 1
    for name in missing:
        del functions[name]
    print(json.dumps({"ready": True, "missing": missing}), flush=True)
    cache: dict = {}
    for line in sys.stdin:
        call = json.loads(line)
        args = [decode_value(a) for a in call["args"]]
        out = run_one(library, libc, functions[call["fn"]], args, float(call.get("timeout", 10.0)), cache)
        print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
