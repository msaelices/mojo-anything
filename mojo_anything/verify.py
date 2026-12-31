"""The checks every step that trusts a recording runs first: `diff`, `fuzz`, `bench`, `gate`.

`verify(recording_dir, target)` reads the recording (schema, hashes, settings: see
`cases.read_recording`) and checks that it still describes the original: the same unit, every
recorded file with the same hash, no new module imported, and the same Python and platform (for a
C unit, `_verify_c`: its source and headers, the compiler, CFLAGS and platform). A
check that cannot run (a recorded file that cannot be found) fails.

For a C unit, a different compiler version or `-O` level alone (`C_SOFT_FACTS`, #152) is taken
only by diff (`c_rerun=True`): the original, built here, is run again on every recorded call, and
the recording is trusted only if every outcome is the same; otherwise the original itself behaves
differently here, and it must be recorded again here. gate, fuzz and bench keep the recording's
own machine: gate is the definition of done, fuzz appends what the original does here to a
recording made elsewhere, and bench times the original built here against the recording's.

A different time zone or locale alone does not make a recording stale: the original is run again
on every recorded call, here, and the recording is trusted only if every outcome is the same (the
unit does not observe them on these calls; analyze refuses one that reads the environment). The
verdict says so (`Verified.notes`). Otherwise the recording is stale, as before.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from mojo_anything.cases import RECORD_AGAIN, Recording, RecordingError, read_recording

ENV_FACTS = ("python", "implementation", "platform")
# Facts a recording may differ in when the original, run again here, gives every recorded outcome.
SOFT_FACTS = ("tz", "locale")


class Stale(Exception):
    """The recording is not of the original as it is now, or cannot be checked."""


@dataclass
class Verified:
    recording: Recording
    module: str  # the unit's module name
    file: str  # the unit's file, resolved: the port may not read it
    notes: list[str] = field(default_factory=list)  # for the verdict's first line


def _changed(fact: str, was, now) -> str:
    """`tz was 'CET/CEST', is 'UTC'`; for a locale, only the categories that differ."""
    if fact == "locale" and isinstance(was, str) and isinstance(now, str) and ("=" in was or "=" in now):
        def parts(text: str, keys) -> dict:  # a single name ("C") holds for every category
            return dict(p.split("=", 1) for p in text.split(";") if "=" in p) if "=" in text else dict.fromkeys(keys, text)
        names = [p.split("=", 1)[0] for p in f"{was};{now}".split(";") if "=" in p]
        before, after = parts(was, names), parts(now, names)
        keys = [k for k in dict.fromkeys([*before, *after]) if before.get(k) != after.get(k)]
        if keys:
            was = ";".join(f"{k}={before.get(k)}" for k in keys)
            now = ";".join(f"{k}={after.get(k)}" for k in keys)
    return f"{fact} was {was!r}, is {now!r}"


# Reruns already done in this process, by target and recording: gate verifies the recording in
# diff, fuzz and its near check, and reruns it itself; one pass is enough.
_RERUNS: dict[tuple, tuple[list[str], int]] = {}


def rerun_mismatches(rec: Recording, target: str, load_timeout: float) -> tuple[list[str], int]:
    """Run the original again, in a fresh process, on every recorded call: the calls whose outcome
    differs from the recorded one, and how many were compared. Done once per process for the same
    target, recording and fingerprint."""
    import hashlib

    from mojo_anything.cases import case_line

    key = (str(Path(target).resolve()), json.dumps(rec.fingerprint, sort_keys=True),
           hashlib.sha256("".join(case_line(c) for c in rec.cases).encode()).hexdigest())
    if key not in _RERUNS:
        _RERUNS[key] = _rerun(rec, target, load_timeout)
    mismatched, compared = _RERUNS[key]
    return list(mismatched), compared


def _rerun(rec: Recording, target: str, load_timeout: float) -> tuple[list[str], int]:
    from mojo_anything.cases import case_line
    from mojo_anything.diff import _call_text
    from mojo_anything.record import DEFAULT_TIMEOUT, Original, _comparable, call_original

    per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    original = Original(target, per_call, load_timeout)
    mismatched, compared, registered = [], 0, set()
    try:
        for case in rec.cases:
            expected = json.loads(case_line(case))
            status, line = call_original(original, case.fn, expected["args"], expected["kwargs"], expected.get("self"), registered, case.numbered)
            if status == "ok":
                line = {k: v for k, v in line.items() if not k.startswith("_")}
            compared += 1
            if case.timeout:
                if status != "timeout":
                    mismatched.append(f"{_call_text(case)} (recorded as a timeout)")
                continue
            if status != "ok" or _comparable(line, rec.settings["compare_messages"]) != _comparable(
                    {k: v for k, v in expected.items() if k != "src"}, rec.settings["compare_messages"]):
                mismatched.append(_call_text(case))
    finally:
        original.close()
    return mismatched, compared


# The `-O` levels that only change how the original is optimized, not what C says it computes
# (#152); `-Ofast` turns on `-ffast-math`, so it is not one.
_O_LEVEL = re.compile(r"-O[0-3sgz]?")
# Options whose argument is the next word: an `-O` word after one is that option's, not a level.
_TAKES_NEXT = frozenset({"-Xpreprocessor", "-Xlinker", "-Xassembler", "-Xclang", "-mllvm", "-D", "-U", "-I", "-include",
                         "-imacros", "-isystem", "-iquote", "-idirafter", "-o", "-x", "-MF", "-MT", "-MQ"})
# A compiler's `--version` line, its version numbers (and build date) aside: `cc (GCC) 16.2.1 20260810`.
_VERSION = re.compile(r"\d+(?:[.\-]\d+)*")


def _compiler_shape(line: str) -> list[str]:
    """A `--version` line without what changes from one version to the next: a build tag in
    parentheses (`(1ubuntu1)`), a packager's version (`(Ubuntu 13.2.0-23ubuntu4)` is `(Ubuntu)`),
    the command's own name before it (`cc (GCC)`, `gcc (GCC)`) and every number."""
    line = re.sub(r"\(\s*\d[^)]*\)", "", line)
    line = re.sub(r"\(([^\s)]+)[^)]*\)", r"(\1)", line)
    words = line.split()
    if len(words) > 1 and words[1].startswith("("):
        words = words[1:]
    return ["#" if w[0].isdigit() else _VERSION.sub("#", w) for w in words]  # `14.0.0-1ubuntu1.1` is one version


def _without_o_level(cflags) -> list | None:
    """CFLAGS's words (as `shlex` splits them) but its `-O` levels, or None when they are not a
    string or do not split. The words keep their order: the same flags in another order differ."""
    if not isinstance(cflags, str):
        return None
    try:
        words = shlex.split(cflags)
    except ValueError:
        return None
    kept = []
    for i, w in enumerate(words):
        if _O_LEVEL.fullmatch(w) and not (i and (words[i - 1] in _TAKES_NEXT or words[i - 1].startswith("-X"))):
            continue
        kept.append(w)
    return kept


def _c_soft(fact: str, was, now) -> bool:
    """Whether a C fingerprint's fact differs only softly (#152): the compiler's version (the
    same `--version` line but its numbers), or CFLAGS in their `-O` level alone. A missing fact,
    another compiler, the platform, the locale, CC's own words, any other flag stay hard."""
    if not isinstance(was, str) or not isinstance(now, str):
        return False
    if fact == "compiler":
        return _compiler_shape(was) == _compiler_shape(now)
    return fact == "cflags" and _without_o_level(was) is not None and _without_o_level(was) == _without_o_level(now)


def _verify_c(rec: Recording, target: str, *, c_rerun: bool = False, load_timeout: float = 60.0) -> Verified:
    """A C unit's recording (#19): the same source, every recorded file (the source and the
    headers of its own it includes) with the same hash and no other included, and the same
    compiler, CFLAGS and platform. The locale is pinned to C when recording and calling.
    `c_rerun` (diff's, #152): a compiler version or `-O` level alone that differs is taken when
    the original, built here, gives every recorded outcome."""
    from mojo_anything import c_unit

    source = Path(target).resolve()
    if source.name != rec.unit.get("source"):
        raise Stale(f"the recording is of {rec.unit.get('source')!r}, not {Path(target).name!r}")
    if not source.is_file():
        raise Stale(f"{target} does not exist")
    try:
        fresh = c_unit.fingerprint(source)
    except c_unit.CUnitError as e:
        raise Stale(f"could not check {target} against the recording: {e}") from None
    if rec.fingerprint.get("cflags") == " ".join(c_unit.cflags()):  # written before #152 quoted its words: the same flags
        fresh["cflags"] = rec.fingerprint["cflags"]
    differing = [fact for fact in ("compiler", "cflags", "cc_args", "platform", "locale") if rec.fingerprint.get(fact) != fresh.get(fact)]
    soft = [f"{fact} was {rec.fingerprint.get(fact)!r}, is {fresh.get(fact)!r}" for fact in differing
            if _c_soft(fact, rec.fingerprint.get(fact), fresh.get(fact))]
    problems = [f"{fact} was {rec.fingerprint.get(fact)!r}, is {fresh.get(fact)!r}" for fact in differing
                if not _c_soft(fact, rec.fingerprint.get(fact), fresh.get(fact))]
    for key, recorded in sorted(rec.fingerprint["files"].items()):
        now = fresh["files"].get(key)
        if now is None:
            problems.append(f"{key} cannot be found to check it")
        elif now != recorded:  # selftest removes the Python unit's own line: this one stays apart
            problems.append(key + " changed")
    problems += [f"{key} is included now and was not when recorded" for key in sorted(set(fresh["files"]) - set(rec.fingerprint["files"]))]
    if problems or (soft and not c_rerun):
        only_soft = "" if problems else (" (diff takes another compiler version or -O level once the original, run again here, gives "
                                         "every recorded result; gate, fuzz and bench want the recording's own machine)")
        raise Stale(f"the recording no longer describes {target}: " + "; ".join(problems + soft) + f": {RECORD_AGAIN}{only_soft}")
    notes = []
    if soft:
        from mojo_anything import c_port
        from mojo_anything.c_record import CRecordFailed

        try:
            mismatched, compared = c_port.rerun(rec, source, load_timeout)
        except (c_unit.CUnitError, CRecordFailed) as e:
            raise Stale(f"the recording was made with another compiler or -O level ({'; '.join(soft)}) and the original "
                        f"could not be built and run again here: {e}") from None
        if mismatched:
            calls = f"{len(mismatched)} of {compared} recorded calls ({'; '.join(mismatched[:5])}{'; ...' if len(mismatched) > 5 else ''})"
            raise Stale(f"the original itself behaves differently here ({'; '.join(soft)}): built here, it gives other results on {calls}, "
                        "from undefined or implementation-defined behaviour or the compiler; this says nothing of the port: "
                        "record again here")
        notes.append(f"recorded with another compiler or -O level ({'; '.join(soft)}): the original, built and run again here, "
                     f"gives all {compared} recorded results")
    return Verified(recording=rec, module=source.stem, file=str(source), notes=notes)


def verify(recording_dir: Path, target: str, *, load_timeout: float = 60.0, c_rerun: bool = False) -> Verified:
    """`c_rerun`: diff's (#152), see the module's docstring."""
    from mojo_anything.record import Original, RecordFailed  # the worker that runs the original

    try:
        rec = read_recording(Path(recording_dir))
    except RecordingError as e:
        raise Stale(str(e)) from None
    if rec.unit.get("language") == "c":
        return _verify_c(rec, target, c_rerun=c_rerun, load_timeout=load_timeout)
    recorded_target = rec.unit.get("target")
    given = Path(target).name if Path(target).suffix == ".py" else target
    if recorded_target != given:
        raise Stale(f"the recording is of {recorded_target!r}, not {given!r}")

    original = Original(target, load_timeout, load_timeout)
    try:
        status, answer = original.request(("recheck", sorted(rec.fingerprint["files"])), load_timeout)
    except RecordFailed as e:
        raise Stale(str(e)) from None
    finally:
        original.close()
    if status != "ok":
        raise Stale(f"could not check {target} against the recording: {status}: {answer}")

    if answer["module"] != rec.unit.get("module"):
        raise Stale(f"the recording is of module {rec.unit.get('module')!r}, {target} is {answer['module']!r}")
    problems = []
    for fact in ENV_FACTS:
        if rec.fingerprint.get(fact) != answer["fresh"].get(fact):
            problems.append(f"{fact} was {rec.fingerprint.get(fact)!r}, is {answer['fresh'].get(fact)!r}")
    soft = [_changed(fact, rec.fingerprint.get(fact), answer["fresh"].get(fact))
            for fact in SOFT_FACTS if rec.fingerprint.get(fact) != answer["fresh"].get(fact)]
    for key, recorded in sorted(rec.fingerprint["files"].items()):
        now = answer["hashes"].get(key)
        if now is None:
            problems.append(f"{key} cannot be found to check it")
        elif now != recorded:
            problems.append(f"{key} changed")
    for key in sorted(set(answer["fresh"]["files"]) - set(rec.fingerprint["files"])):
        problems.append(f"{key} is imported now and was not when recorded")
    if problems:
        raise Stale(f"the recording no longer describes {target}: " + "; ".join(problems + soft) + f": {RECORD_AGAIN}")
    notes = []
    if soft:
        try:
            mismatched, compared = rerun_mismatches(rec, target, load_timeout)
        except RecordFailed as e:
            raise Stale(f"the recording was made elsewhere ({'; '.join(soft)}) and the original could not be run again here: {e}") from None
        if mismatched:
            calls = f"{len(mismatched)} of {compared} recorded calls ({'; '.join(mismatched[:3])})"
            raise Stale(f"the recording no longer describes {target}: {'; '.join(soft)}, and the original gives other results here on {calls}: {RECORD_AGAIN}")
        notes.append(f"recorded elsewhere ({'; '.join(soft)}): the original, run again here, gives all {compared} recorded results")
    return Verified(rec, answer["module"], answer["file"], notes)
