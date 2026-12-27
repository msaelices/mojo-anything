"""Calls a C unit's functions, each in a forked child, so a crash is a recorded outcome (#19).

Run as `python -m mojo_anything._c_worker LIBRARY`, in its own process (no threads, so forking
is safe). It reads JSON lines on stdin: first the unit's description (`Unit.describe()`), then
one call per line, `{"fn": name, "args": [encoded...], "timeout": seconds}`. For each call it
writes one JSON line: `{"ok": value, "args_after": [...], "errno": n, "stdout": text}`, or
`{"crash": "SIGSEGV", "stdout": text}` (a signal, or `exit N` for a call that ended the
process), `{"timeout": true, "stdout": text}`, or `{"invalid": why}` for arguments the C types
cannot hold. The locale is C; the library is loaded once, before the forks, so each call starts
from its state at load.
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

from mojo_anything import c_unit
from mojo_anything.cases import decode_value, encode_value


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


def run_one(library, libc, fn: c_unit.Function, args: list, timeout: float, cache: dict) -> dict:
    result_r, result_w = os.pipe()
    out_r, out_w = os.pipe()
    sys.stdout.flush()
    pid = os.fork()
    if pid == 0:  # the child: call once, report, leave without running any Python cleanup
        try:
            os.close(result_r)
            os.close(out_r)
            os.dup2(out_w, 1)
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 2)
            try:
                ctypes.set_errno(0)
                value, after = c_unit.call(library, fn, args, cache)
                errno = ctypes.get_errno()
                payload = {"ok": encode_value(value), "args_after": [encode_value(a) for a in after], "errno": errno}
            except c_unit.CUnitError as e:
                payload = {"invalid": str(e)}
            libc.fflush(None)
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
    if timed_out:
        return {"timeout": True, "stdout": stdout}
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


def main(argv: list[str]) -> int:
    os.environ["LC_ALL"] = "C"
    library = ctypes.CDLL(os.path.abspath(argv[0]), use_errno=True)
    libc = ctypes.CDLL(None)
    libc.fflush.argtypes = [ctypes.c_void_p]
    locale.setlocale(locale.LC_ALL, "C")  # the C library's own setlocale
    description = json.loads(sys.stdin.readline())
    functions = {name: c_unit.Function(name, d["params"], d["returns"]) for name, d in description["functions"].items()}
    missing = [name for name in functions if not hasattr(library, name)]
    if missing:
        print(json.dumps({"missing": missing}), flush=True)
        return 1
    print(json.dumps({"ready": True}), flush=True)
    cache: dict = {}
    for line in sys.stdin:
        call = json.loads(line)
        args = [decode_value(a) for a in call["args"]]
        out = run_one(library, libc, functions[call["fn"]], args, float(call.get("timeout", 10.0)), cache)
        print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
