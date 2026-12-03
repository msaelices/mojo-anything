"""Runs inside the child process that executes the port for `diff`. Never imported by the
parent's logic.

The original must not be reachable from here: a port that imports it, or reads its source, would
match every case without porting anything. Before the shim is loaded, the unit's module name is
refused by an import hook, and an audit hook refuses opening the unit's file and any Python
source, bytecode or extension in the unit's folder (the port's own folder, mojo-anything and the
Python installation excepted). Mojo's `Python.import_module` goes through the same import system.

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


class Guard:
    module = ""
    unit_file = ""
    root: Path | None = None
    allowed: list[Path] = []
    refused: list[str] = []  # what the port tried to reach, reported with every answer

    @classmethod
    def blocked(cls, path: str) -> bool:
        p = Path(os.path.realpath(path))
        if str(p) == cls.unit_file:
            return True
        if cls.root is None or not p.is_relative_to(cls.root) or not p.name.endswith(CODE_SUFFIXES):
            return False
        return not any(p.is_relative_to(a) for a in cls.allowed)

    @classmethod
    def hook(cls, event: str, args: tuple) -> None:
        if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.fsdecode(args[0])
            if cls.blocked(path):
                cls.refused.append(f"opened {Path(path).name}")
                raise PermissionError(f"diff: the port may not read the original ({Path(path).name})")


class _NoOriginal:
    """A meta path finder that refuses the original's module and its submodules."""

    @staticmethod
    def find_spec(name, path=None, target=None):
        if name == Guard.module or name.startswith(Guard.module + "."):
            Guard.refused.append(f"imported {name}")
            raise ImportError(f"diff: the port may not import the original ({name})")
        return None


def install_guard(module: str, unit_file: str, allowed: list[str]) -> None:
    Guard.module = module
    Guard.unit_file = os.path.realpath(unit_file)
    Guard.root = Path(Guard.unit_file).parent
    Guard.allowed = [Path(os.path.realpath(a)) for a in allowed]
    sys.modules.pop(module, None)
    sys.meta_path.insert(0, _NoOriginal)
    sys.addaudithook(Guard.hook)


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
    Guard.refused = []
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
        line["stdout"] = captured.read().decode("utf-8", errors="surrogatepass")
    try:
        line["args_after"] = [encode_value(a) for a in args]
        line["kwargs_after"] = {k: encode_value(v) for k, v in kwargs.items()}
    except UnencodableValue as e:
        line["unencodable"] = f"the port left an argument record cannot hold: {e}"
    if Guard.refused:
        line["reached_original"] = sorted(set(Guard.refused))
    return line


def main(conn, shim: str, shim_module: str, module: str, unit_file: str, allowed: list[str]) -> None:
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(0, closefd=False)
    sys.dont_write_bytecode = True
    install_guard(module, unit_file, allowed)
    loaded = None
    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        try:
            if request[0] == "load":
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
