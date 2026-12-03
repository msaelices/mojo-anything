"""Runs inside the child process that executes the original. Never imported by the parent's logic.

The child has its own interpreter, stdin from /dev/null, and talks to the parent over a pipe.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import inspect
import io
import locale
import os
import platform
import sys
import time
from pathlib import Path

from mojo_anything import generate
from mojo_anything.cases import UnencodableValue, decode_value, encode_value, exception_type_name


def load(target: str):
    """Import the unit: a path to a .py file (imported by its stem, its folder on sys.path), or a
    module name."""
    path = Path(target)
    if path.suffix == ".py" and path.is_file():
        path = path.resolve()
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[path.stem] = module
        spec.loader.exec_module(module)
        return module
    return importlib.import_module(target)


def _sha256_file(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fingerprint(module, before: set[str]) -> dict:
    """The unit's file and every module it imported that is not part of Python itself."""
    stdlib = Path(sys.base_prefix).resolve()
    unit_file = Path(module.__file__).resolve()
    files = {str(unit_file): _sha256_file(unit_file)}
    for name, mod in list(sys.modules.items()):
        if name in before or mod is module:
            continue
        file = getattr(mod, "__file__", None)
        if not file or not file.endswith(".py"):
            continue
        resolved = Path(file).resolve()
        # Python's own standard library is covered by the Python version; everything else (the
        # project's helpers, site-packages) is fingerprinted by content.
        if resolved.is_relative_to(stdlib) and "site-packages" not in resolved.parts:
            continue
        files[str(resolved)] = _sha256_file(resolved)
    root = unit_file.parent
    rel = {}
    for path, digest in sorted(files.items()):
        p = Path(path)
        rel[str(p.relative_to(root)) if p.is_relative_to(root) else path] = digest
    return {
        "files": rel,
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": f"{sys.platform}-{platform.machine()}",
        "tz": os.environ.get("TZ") or "/".join(time.tzname),
        "locale": locale.setlocale(locale.LC_ALL, None),
    }


def plan(target: str, only: list[str] | None, count: int, seed: int) -> dict:
    """Import the unit, decide which functions can be recorded, and generate their calls."""
    before = set(sys.modules)
    module = load(target)
    functions, skipped = {}, {}
    for name, fn in vars(module).items():
        if name.startswith("_") or not inspect.isfunction(fn) or fn.__module__ != module.__name__:
            continue
        if only and name not in only:
            continue
        try:
            generate.check_recordable(fn, module)
            calls = generate.calls_for(fn, count, seed)
            functions[name] = [[[encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}] for args, kwargs in calls]
        except generate.Unrecordable as e:
            skipped[name] = str(e)
    missing = sorted(set(only or []) - set(functions) - set(skipped))
    for name in missing:
        skipped[name] = "is not an exported function of the unit"
    return {"module": module.__name__, "functions": functions, "skipped": skipped, "fingerprint": fingerprint(module, before)}


def call(module, fn_name: str, args_enc: list, kwargs_enc: dict) -> dict:
    """Run one call and describe it as a case line (without `src`)."""
    # Decoding gives fresh objects: the call cannot mutate the recorded input.
    args = [decode_value(a) for a in args_enc]
    kwargs = {k: decode_value(v) for k, v in kwargs_enc.items()}
    out = io.StringIO()
    line = {"fn": fn_name, "args": args_enc, "kwargs": kwargs_enc}
    try:
        with contextlib.redirect_stdout(out):
            result = getattr(module, fn_name)(*args, **kwargs)
    except BaseException as e:  # noqa: BLE001 - SystemExit is behavior too
        line["err"] = {"type": exception_type_name(e), "message": str(e)}
    else:
        try:
            line["ok"] = encode_value(result)
        except UnencodableValue as e:
            return {"dropped": f"returned a value record cannot hold: {e}"}
    try:
        line["stdout"] = out.getvalue()
        line["args_after"] = [encode_value(a) for a in args]
        line["kwargs_after"] = {k: encode_value(v) for k, v in kwargs.items()}
    except UnencodableValue as e:
        return {"dropped": f"left an argument record cannot hold: {e}"}
    return line


def main(conn, target: str) -> None:
    sys.stdin = open(os.devnull)  # the original must not read the recorder's input
    module = None
    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        kind = request[0]
        if kind == "plan":
            _, only, count, seed = request
            try:
                conn.send(("ok", plan(target, only, count, seed)))
            except BaseException as e:  # noqa: BLE001
                conn.send(("error", f"{exception_type_name(e)}: {e}"))
        elif kind == "call":
            _, fn_name, args_enc, kwargs_enc = request
            if module is None:
                module = load(target)
            conn.send(("ok", call(module, fn_name, args_enc, kwargs_enc)))
        else:
            return
