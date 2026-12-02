"""The recording format: `cases.jsonl` plus its `recording.json` sidecar.

`cases.jsonl` holds one call of the original per line. `recording.json` says which schema the
lines follow, what the original was (fingerprint), the settings the recording was made with, and
how many lines it holds and their hash, so an edited, truncated or stale recording is detected.
See docs/cases-schema.md.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "mojo-anything/recording@1"
CASES_FILE = "cases.jsonl"
SIDECAR_FILE = "recording.json"

# Ints whose magnitude is at most this cross as plain JSON numbers; larger ones as {"$int": ...},
# so tools that read JSON numbers as doubles never round them.
MAX_SAFE_INT = 2**53

OUTCOMES = ("ok", "err", "crash", "timeout")
SOURCES = ("generated", "inputs", "tests", "fuzz")


class UnencodableValue(TypeError):
    """A value the schema cannot hold. `record` must count and report it, never drop it silently."""


class RecordingError(Exception):
    """A recording that cannot be trusted: missing, edited, truncated or of another schema."""


# ---------------------------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------------------------


def encode_value(value: Any) -> Any:
    """Turn a Python value into JSON-compatible data that `decode_value` turns back exactly.

    Exactly means same type and same value: `True`, `1` and `1.0` stay distinct, as do lists and
    tuples, `-0.0` and `0.0`, and NaN survives.
    """
    # bool before int: bool is a subclass of int.
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        value = int(value)
        if -MAX_SAFE_INT <= value <= MAX_SAFE_INT:
            return value
        return {"$int": str(value)}
    if isinstance(value, float):
        value = float(value)  # a float subclass is recorded as its float value
        if math.isnan(value):
            return {"$float": "nan"}
        if math.isinf(value):
            return {"$float": "inf" if value > 0 else "-inf"}
        return value
    if isinstance(value, str):
        value = str(value)
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogates (e.g. from errors="surrogateescape") cannot be written as UTF-8.
            return {"$str": [ord(c) for c in value]}
        return value
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    if isinstance(value, bytearray):
        return {"$bytearray": bytes(value).hex()}
    if isinstance(value, list):
        return [encode_value(v) for v in value]
    if isinstance(value, tuple):
        return {"$tuple": [encode_value(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        # Iteration order of a set comes from hashing; sort so the recording is deterministic.
        items = sorted((encode_value(v) for v in value), key=_canonical)
        return {"$frozenset" if isinstance(value, frozenset) else "$set": items}
    if isinstance(value, dict):
        if all(type(k) is str and not k.startswith("$") for k in value):
            return {k: encode_value(v) for k, v in value.items()}
        # Non-string keys, or keys that would read as markers: keep order as pairs.
        return {"$dict": [[encode_value(k), encode_value(v)] for k, v in value.items()]}
    raise UnencodableValue(f"cannot record a value of type {type(value).__qualname__}")


def decode_value(data: Any) -> Any:
    """Inverse of `encode_value`."""
    if data is None or isinstance(data, (bool, int, float, str)):
        return data
    if isinstance(data, list):
        return [decode_value(v) for v in data]
    if isinstance(data, dict):
        if len(data) == 1:
            ((key, inner),) = data.items()
            if key.startswith("$"):
                return _decode_marker(key, inner)
        if any(k.startswith("$") for k in data):
            raise RecordingError(f"malformed marker object: {sorted(data)}")
        return {k: decode_value(v) for k, v in data.items()}
    raise RecordingError(f"not JSON data: {type(data).__qualname__}")


def _decode_marker(key: str, inner: Any) -> Any:
    if key == "$int":
        return int(inner)
    if key == "$float":
        if inner not in ("nan", "inf", "-inf"):
            raise RecordingError(f"bad $float: {inner!r}")
        return float(inner)
    if key == "$str":
        return "".join(chr(c) for c in inner)
    if key == "$bytes":
        return bytes.fromhex(inner)
    if key == "$bytearray":
        return bytearray.fromhex(inner)
    if key == "$tuple":
        return tuple(decode_value(v) for v in inner)
    if key == "$set":
        return {decode_value(v) for v in inner}
    if key == "$frozenset":
        return frozenset(decode_value(v) for v in inner)
    if key == "$dict":
        return {decode_value(k): decode_value(v) for k, v in inner}
    raise RecordingError(f"unknown marker {key!r}")


def _canonical(encoded: Any) -> str:
    return json.dumps(encoded, sort_keys=True, ensure_ascii=False, allow_nan=False)


# ---------------------------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------------------------


def exception_type_name(exc: BaseException) -> str:
    """`ValueError` for built-ins, `package.module.QualName` for everything else."""
    cls = type(exc)
    if cls.__module__ == "builtins":
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"


@dataclass
class Case:
    """One call of the original and what it did.

    Exactly one of the outcomes is set: `ok` (the return value, `has_ok=True`), `err` (the
    exception), `crash` (a signal name, C only) or `timeout` (the call did not finish).
    """

    fn: str
    args: list[Any]
    kwargs: dict[str, Any] = field(default_factory=dict)
    ok: Any = None
    has_ok: bool = False
    err: dict[str, str] | None = None
    crash: str | None = None
    timeout: bool = False
    stdout: str = ""
    args_after: list[Any] | None = None
    kwargs_after: dict[str, Any] | None = None
    src: str = "generated"

    def outcome(self) -> str:
        set_ = [
            name
            for name, present in (
                ("ok", self.has_ok),
                ("err", self.err is not None),
                ("crash", self.crash is not None),
                ("timeout", self.timeout),
            )
            if present
        ]
        if len(set_) != 1:
            raise RecordingError(f"a case needs exactly one outcome, got {set_ or 'none'}")
        return set_[0]

    @staticmethod
    def returned(fn, args, kwargs, value, **extra) -> Case:
        return Case(fn, list(args), dict(kwargs), ok=value, has_ok=True, **extra)

    @staticmethod
    def raised(fn, args, kwargs, exc: BaseException, **extra) -> Case:
        err = {"type": exception_type_name(exc), "message": str(exc)}
        return Case(fn, list(args), dict(kwargs), err=err, **extra)

    def to_json(self) -> dict[str, Any]:
        if self.src not in SOURCES:
            raise RecordingError(f"unknown case source {self.src!r}")
        out: dict[str, Any] = {
            "fn": self.fn,
            "args": [encode_value(a) for a in self.args],
            "kwargs": {k: encode_value(v) for k, v in self.kwargs.items()},
        }
        kind = self.outcome()
        if kind == "ok":
            out["ok"] = encode_value(self.ok)
        elif kind == "err":
            out["err"] = dict(self.err)
        elif kind == "crash":
            out["crash"] = self.crash
        else:
            out["timeout"] = True
        out["stdout"] = self.stdout
        out["args_after"] = [encode_value(a) for a in (self.args_after if self.args_after is not None else self.args)]
        kw_after = self.kwargs_after if self.kwargs_after is not None else self.kwargs
        out["kwargs_after"] = {k: encode_value(v) for k, v in kw_after.items()}
        out["src"] = self.src
        return out

    @staticmethod
    def from_json(data: dict[str, Any]) -> Case:
        missing = {"fn", "args", "kwargs", "stdout", "args_after", "kwargs_after", "src"} - data.keys()
        if missing:
            raise RecordingError(f"case is missing {sorted(missing)}")
        present = [k for k in OUTCOMES if k in data]
        if len(present) != 1:
            raise RecordingError(f"a case needs exactly one outcome, got {present or 'none'}")
        case = Case(
            fn=data["fn"],
            args=[decode_value(a) for a in data["args"]],
            kwargs={k: decode_value(v) for k, v in data["kwargs"].items()},
            stdout=data["stdout"],
            args_after=[decode_value(a) for a in data["args_after"]],
            kwargs_after={k: decode_value(v) for k, v in data["kwargs_after"].items()},
            src=data["src"],
        )
        kind = present[0]
        if kind == "ok":
            case.ok, case.has_ok = decode_value(data["ok"]), True
        elif kind == "err":
            if not isinstance(data["err"], dict) or "type" not in data["err"]:
                raise RecordingError("`err` needs a `type`")
            case.err = dict(data["err"])
        elif kind == "crash":
            case.crash = data["crash"]
        else:
            case.timeout = True
        return case


def case_line(case: Case) -> str:
    return json.dumps(case.to_json(), ensure_ascii=False, allow_nan=False)


# ---------------------------------------------------------------------------------------------
# Recording on disk
# ---------------------------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class Recording:
    cases: list[Case]
    fingerprint: dict[str, Any]
    settings: dict[str, Any] = field(default_factory=lambda: {"compare_messages": False, "float_tolerance": None})
    unit: dict[str, Any] = field(default_factory=dict)


def write_recording(directory: Path, recording: Recording) -> None:
    """Write `cases.jsonl`, then `recording.json`, each atomically.

    The sidecar goes last, so a crash between the two leaves a sidecar that does not match the
    cases, which `read_recording` refuses.
    """
    directory = Path(directory)
    lines = [case_line(c) for c in recording.cases]
    body = "".join(line + "\n" for line in lines).encode("utf-8")
    sidecar = {
        "schema": SCHEMA,
        "unit": recording.unit,
        "fingerprint": recording.fingerprint,
        "settings": recording.settings,
        "cases": {"count": len(lines), "sha256": _sha256(body)},
    }
    _atomic_write(directory / CASES_FILE, body)
    _atomic_write(directory / SIDECAR_FILE, (json.dumps(sidecar, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def read_recording(directory: Path) -> Recording:
    """Read and verify a recording. Every check that cannot run is an error, never a pass.

    The first `count` lines must hash to the recorded value. Lines after them are allowed only
    when they were appended by `fuzz` (`"src": "fuzz"`).
    """
    directory = Path(directory)
    sidecar_path, cases_path = directory / SIDECAR_FILE, directory / CASES_FILE
    if not sidecar_path.is_file():
        raise RecordingError(f"{sidecar_path} is missing: record again")
    if not cases_path.is_file():
        raise RecordingError(f"{cases_path} is missing: record again")
    try:
        sidecar = json.loads(sidecar_path.read_text("utf-8"))
    except json.JSONDecodeError as e:
        raise RecordingError(f"{sidecar_path} is not valid JSON: {e}") from None
    if sidecar.get("schema") != SCHEMA:
        raise RecordingError(f"{sidecar_path} has schema {sidecar.get('schema')!r}, expected {SCHEMA!r}: record again")
    expected = sidecar.get("cases") or {}
    count, digest = expected.get("count"), expected.get("sha256")
    if not isinstance(count, int) or not isinstance(digest, str):
        raise RecordingError(f"{sidecar_path} does not say how many cases were recorded: record again")
    if count == 0:
        raise RecordingError("the recording holds no cases")

    raw = cases_path.read_bytes()
    lines = raw.splitlines(keepends=True)
    if len(lines) < count:
        raise RecordingError(f"{cases_path} holds {len(lines)} cases, {count} were recorded: record again")
    if _sha256(b"".join(lines[:count])) != digest:
        raise RecordingError(f"{cases_path} was edited after recording: record again; never edit it by hand")

    cases = []
    for number, line in enumerate(lines, start=1):
        try:
            case = Case.from_json(json.loads(line))
        except (json.JSONDecodeError, RecordingError) as e:
            raise RecordingError(f"{cases_path}:{number}: {e}") from None
        if number > count and case.src != "fuzz":
            raise RecordingError(f"{cases_path}:{number}: appended case is not from fuzz: record again")
        cases.append(case)
    return Recording(
        cases=cases,
        fingerprint=sidecar.get("fingerprint") or {},
        settings=sidecar.get("settings") or {},
        unit=sidecar.get("unit") or {},
    )
