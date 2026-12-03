"""Runs inside the child process that executes the port for `diff`. Never imported by the
parent's logic.

The original must not be reachable from here: a port that imports it, or reads its source, would
match every case without porting anything. Before the shim is loaded, an import hook refuses the
unit's module name, and an audit hook refuses:

- opening the unit's file, its cached bytecode, any Python source, bytecode or extension in its
  folder (the port's own folder, mojo-anything and the Python installation excepted; all of a
  package unit), and any file in the recording's folder;
- linking files, renaming the unit's files, starting processes, loading libraries with ctypes,
  and walking the garbage collector's objects.

This is best-effort, not a sandbox: it works at the Python level, inside the port's own
interpreter. The guard's state lives only in the audit hook's closure, which nothing else
references. What it reached is logged, so `diff` reports the case even if the port caught the
error. `build.json` lists the port's direct uses of Python, including the attribute walks that
lead from a value to the interpreter's internals, and `gate` refuses undeclared ones.

Requests: ("load",), ("call", seq, fn, args, kwargs). Answers are ("ok", payload) or
("error", message), as in `_worker`.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import sys
import tempfile
import traceback
from pathlib import Path

from mojo_anything.bridge_runtime import PortCannotTake, PortError
from mojo_anything.cases import UnencodableValue, decode_value, encode_value, exception_type_name

CODE_SUFFIXES = (".py", ".pyc", ".pyw", *importlib.machinery.EXTENSION_SUFFIXES)
REFUSED_EVENTS = (
    "os.link", "os.symlink", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
    "os.forkpty", "pty.spawn", "ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function", "gc.get_objects",
    "gc.get_referrers", "gc.get_referents", "sys._current_frames",
)

_log: list[str] = []  # what the port tried to reach; only ever appended to by the guard


def reached_since(n: int) -> list[str]:
    return sorted(set(_log[n:]))


def install_guard(module: str, unit_file: str, allowed: list[str], hidden: list[str]) -> None:
    """Install the import and audit hooks. Raise if the harness already imported the unit: a
    module already loaded can be reached without importing it."""
    loaded = sorted(n for n in sys.modules if n == module or n.startswith(module + "."))
    if loaded:
        raise RuntimeError(f"diff cannot keep the port away from {module}: the harness itself imports {', '.join(loaded)}")
    unit = Path(os.path.realpath(unit_file))
    root = unit.parent
    package = unit.name == "__init__.py"
    cache = (root / "__pycache__", unit.stem + ".")
    allowed_dirs = tuple(Path(os.path.realpath(a)) for a in allowed)
    hidden_dirs = tuple(Path(os.path.realpath(h)) for h in hidden)
    log = _log

    def blocked(path) -> bool:
        p = Path(os.path.realpath(os.fsdecode(path)))
        if p == unit or (p.parent == cache[0] and p.name.startswith(cache[1])):
            return True
        if any(p.is_relative_to(h) for h in hidden_dirs):
            return True
        if not p.is_relative_to(root) or not p.name.endswith(CODE_SUFFIXES):
            return False
        if package:
            return not any(p.is_relative_to(a) and not root.is_relative_to(a) for a in allowed_dirs)
        return not any(p.is_relative_to(a) for a in allowed_dirs)

    def hook(event: str, args: tuple) -> None:
        if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)) and blocked(args[0]):
            log.append(f"opened {Path(os.fsdecode(args[0])).name}")
            raise PermissionError(f"diff: the port may not read the original or the recording ({Path(os.fsdecode(args[0])).name})")
        if event == "os.rename" and args and isinstance(args[0], (str, bytes, os.PathLike)) and blocked(args[0]):
            log.append(f"renamed {Path(os.fsdecode(args[0])).name}")
            raise PermissionError("diff: the port may not move the original's files")
        if event in REFUSED_EVENTS:
            log.append(f"used {event}")
            raise PermissionError(f"diff: the port may not use {event}")

    class NoOriginal:
        @staticmethod
        def find_spec(name, path=None, target=None):
            if name == module or name.startswith(module + "."):
                log.append(f"imported {name}")
                raise ImportError(f"diff: the port may not import the original ({name})")
            return None

    sys.meta_path.insert(0, NoOriginal)
    sys.addaudithook(hook)


def load_shim(shim: str, name: str):
    spec = importlib.util.spec_from_file_location(name, shim)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(shim, seq: int, fn_name: str, args_enc: list, kwargs_enc: dict) -> dict:
    """Run one call of the port; describe it like `_worker.call`, plus `seq` and, when the
    bridge or the port refused it, `refused`. Output is captured from file descriptor 1, where
    Mojo's print writes, with Python's own prints in the order they were made."""
    args = [decode_value(a) for a in args_enc]
    kwargs = {k: decode_value(v) for k, v in kwargs_enc.items()}
    line: dict = {"seq": seq}
    before = len(_log)
    with tempfile.TemporaryFile() as captured:
        sys.stdout.flush()
        saved_fd, saved_stdout = os.dup(1), sys.stdout
        os.dup2(captured.fileno(), 1)
        sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), encoding="utf-8", errors="surrogatepass", write_through=True)
        try:
            result = getattr(shim, fn_name)(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 - every exception is behavior to compare
            line["err"] = {"type": exception_type_name(e), "message": str(e)}
            if isinstance(e, (PortCannotTake, PortError)):
                line["refused"] = type(e).__name__
        else:
            try:
                line["ok"] = encode_value(result)
            except UnencodableValue as e:
                line["unencodable"] = f"the port returned a value record cannot hold: {e}"
        finally:
            sys.stdout.flush()
            sys.stdout = saved_stdout
            os.dup2(saved_fd, 1)
            os.close(saved_fd)
        captured.seek(0)
        raw = captured.read()
        try:
            line["stdout"] = raw.decode("utf-8", errors="surrogatepass")
        except UnicodeDecodeError:
            line["stdout"] = raw.decode("utf-8", errors="backslashreplace")
            line["stdout_not_utf8"] = True
    try:
        line["args_after"] = [encode_value(a) for a in args]
        line["kwargs_after"] = {k: encode_value(v) for k, v in kwargs.items()}
    except UnencodableValue as e:
        line["unencodable"] = f"the port left an argument record cannot hold: {e}"
    reached = reached_since(before)
    if reached:
        line["reached_original"] = reached
    return line


def main(conn, shim: str, shim_module: str, module: str, unit_file: str, allowed: list[str], hidden: list[str]) -> None:
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(0, closefd=False)
    sys.dont_write_bytecode = True
    loaded, refused = None, None
    try:
        install_guard(module, unit_file, allowed, hidden)
    except RuntimeError as e:
        refused = str(e)
    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        try:
            if request[0] == "load":
                if refused:
                    raise RuntimeError(refused)
                loaded = load_shim(shim, shim_module)
                answer = ("ok", None)
            elif request[0] == "call" and loaded is not None:
                answer = ("ok", call(loaded, *request[1:]))
            else:
                raise RuntimeError(f"unexpected request {request[0]!r}")
        except BaseException as e:  # noqa: BLE001 - report every failure to the parent
            answer = ("error", f"{exception_type_name(e)}: {e}\n{traceback.format_exc(limit=5)}")
        try:
            conn.send(answer)
        except BaseException as e:  # noqa: BLE001
            conn.send(("error", f"could not send the answer: {exception_type_name(e)}: {e}"))
