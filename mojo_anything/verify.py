"""The checks every step that trusts a recording runs first: `diff`, `fuzz`, `bench`, `gate`.

`verify(recording_dir, target)` reads the recording (schema, hashes, settings: see
`cases.read_recording`) and checks that it still describes the original: the same unit, every
recorded file with the same hash, no new module imported, and the same Python, platform, time
zone and locale. A check that cannot run (a recorded file that cannot be found) fails.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from mojo_anything.cases import RECORD_AGAIN, Recording, RecordingError, read_recording

ENV_FACTS = ("python", "implementation", "platform", "tz", "locale")


class Stale(Exception):
    """The recording is not of the original as it is now, or cannot be checked."""


@dataclass
class Verified:
    recording: Recording
    module: str  # the unit's module name
    file: str  # the unit's file, resolved: the port may not read it


def verify(recording_dir: Path, target: str, *, load_timeout: float = 60.0) -> Verified:
    from mojo_anything.record import Original, RecordFailed  # the worker that runs the original

    try:
        rec = read_recording(Path(recording_dir))
    except RecordingError as e:
        raise Stale(str(e)) from None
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
    for key, recorded in sorted(rec.fingerprint["files"].items()):
        now = answer["hashes"].get(key)
        if now is None:
            problems.append(f"{key} cannot be found to check it")
        elif now != recorded:
            problems.append(f"{key} changed")
    for key in sorted(set(answer["fresh"]["files"]) - set(rec.fingerprint["files"])):
        problems.append(f"{key} is imported now and was not when recorded")
    if problems:
        raise Stale(f"the recording no longer describes {target}: " + "; ".join(problems) + f": {RECORD_AGAIN}")
    return Verified(rec, answer["module"], answer["file"])
