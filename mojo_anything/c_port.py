"""A C unit's port (#19): its `port.mojo` built as a shared library, and diff against the recording.

The port folder holds `port.mojo` (and any `.mojo` files it imports), with one
`@export("name") def name(...) abi("C") -> T` per C function, of the same C types. diff builds it
fresh (`mojo build --emit shared-lib`, in a scratch folder: never an old library), loads it in
the same worker that recorded the original (`_c_worker`), restricted so it cannot read the
original, and calls it on every recorded case, each in a forked child: a crash, including a
write past a buffer (it ends at an inaccessible page), is an outcome that never matches a return.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import os
import shutil
import sys
import subprocess
import tempfile
import uuid
from pathlib import Path

from mojo_anything import c_unit, isolate
from mojo_anything.bridge import BUILD_TIMEOUT, FP_MODE
from mojo_anything.c_record import CLibrary, CRecordFailed
from mojo_anything.cases import SIDECAR_FILE, case_line
from mojo_anything.verify import Verified

PORT_FILE = "port.mojo"
# Built originals a port could load instead of porting: denied anywhere under the unit's folder.
BUILT = ("*.so", "*.so.*", "*.dylib", "*.a", "*.o")
# ...and any file that starts as one does, whatever its name: ELF, an archive, Mach-O.
MAGIC = (b"\x7fELF", b"!<arch>", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def _binary(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(8).startswith(MAGIC)
    except OSError:
        return False


def check_folder(port_dir: Path) -> None:
    """A C unit's port folder holds `.mojo` files only (in subfolders too): no link, and no
    library or other file the port could load in place of porting."""
    from mojo_anything.diff import DiffFailed

    port_dir = Path(port_dir)
    for path in sorted(port_dir.rglob("*")):
        if path.is_symlink():
            raise DiffFailed(f"{port_dir} holds a link ({path.relative_to(port_dir)}): keep the port's own files in its folder")
        if path.is_file() and path.suffix != ".mojo":
            raise DiffFailed(f"{port_dir} holds {path.relative_to(port_dir)}: a C unit's port folder holds only .mojo files"
                             " (a library there could be loaded in place of porting)")


def build(port_dir: Path, scratch: Path, *, mojo: str | None = None, timeout: float = BUILD_TIMEOUT) -> tuple[Path, list[str]]:
    """Build `port_dir/port.mojo` as a shared library in `scratch`; return it and the compiler's
    warnings. Raises `DiffFailed` when it does not build."""
    from mojo_anything.diff import DiffFailed

    source = Path(port_dir) / PORT_FILE
    if not source.is_file():
        raise DiffFailed(f"{port_dir} has no {PORT_FILE}: a C unit's port is a {PORT_FILE} with one `@export(\"name\") def name(...) abi(\"C\")` per function")
    mojo = mojo or shutil.which("mojo")
    if mojo is None:
        raise DiffFailed("no `mojo` on PATH to build the port (run diff through pixi)")
    library = Path(scratch) / "libport.so"
    try:
        run = subprocess.run([mojo, "build", *FP_MODE, "-I", str(Path(port_dir).resolve()), str(source.resolve()), "--emit", "shared-lib", "-o", str(library)],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, cwd=scratch)
    except subprocess.TimeoutExpired:
        raise DiffFailed(f"mojo build took longer than {timeout}s") from None
    if run.returncode != 0 or not library.is_file():
        raise DiffFailed(f"the port does not build (mojo build {PORT_FILE} --emit shared-lib):\n{(run.stdout + run.stderr).strip()[:4000]}")
    return library, [line.strip() for line in (run.stdout + run.stderr).splitlines() if "warning:" in line]


def denied_paths(source: Path, fingerprint: dict, recording_dir: Path, port_dir: Path, scratch: Path) -> list[str]:
    """What the port's library may not read: the unit's files (its source and the headers of its
    own the recording fingerprinted), built libraries and objects anywhere under the source's
    folder, by name or by their first bytes (a build of the original; the Python and Mojo installs
    excepted: the port runs on them), the version-control folders above it, the recording, and the
    port folder (its library is built elsewhere: a file there is loaded, whatever its name), and
    other runs' scratch folders (record's, fuzz's: a build of the original left by a run that was
    killed), all but this run's `scratch`."""
    root = source.parent
    paths = {source, Path(recording_dir).resolve(), Path(port_dir).resolve()}
    paths.update((root / key).resolve() for key in fingerprint["files"])
    runtimes = {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix)}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git" and os.path.realpath(os.path.join(folder, d)) not in runtimes]
        paths.update(Path(folder, f).resolve() for f in files
                     if any(fnmatch.fnmatch(f, p) for p in BUILT) or _binary(os.path.join(folder, f)))
    paths.update(Path(v) for v in isolate.version_control(str(root)))
    paths.update(p.resolve() for p in Path(tempfile.gettempdir()).glob("mojo-anything-c*") if p.resolve() != Path(scratch).resolve())
    return sorted(str(p) for p in paths if p.exists())


def diff_c(verified: Verified, recording_dir: Path, port_dir: Path, *, known_diffs: Path | None, timeout: float | None,
           load_timeout: float, isolation: bool, nonce: str | None):
    """diff for a C unit: the same `Result` as a Python unit's, its cases compared by `compare`."""
    from mojo_anything import diff as d
    from mojo_anything.record import DEFAULT_TIMEOUT

    rec = verified.recording
    source = Path(verified.file)
    known_path = known_diffs if known_diffs is not None else recording_dir / d.KNOWN_DIFFS_FILE
    if known_diffs is not None and not known_diffs.is_file():
        raise d.DiffFailed(f"{known_diffs} does not exist")
    sidecar = json.loads((recording_dir / SIDECAR_FILE).read_text("utf-8"))
    recorded_timeout = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    per_call = timeout if timeout is not None else recorded_timeout
    check_folder(port_dir)
    with tempfile.TemporaryDirectory(prefix="mojo-anything-c-port-") as scratch:
        library, warnings = build(port_dir, Path(scratch))
        result = d.Result(total=len(rec.cases), settings=dict(rec.settings), known_name=known_path.name,
                          timeout=timeout if timeout is not None and timeout != recorded_timeout else None, isolated=isolation, notes=list(verified.notes), c_unit=True,
                          run={"nonce": nonce if nonce is not None else uuid.uuid4().hex, "cases_sha256": sidecar["cases"]["sha256"],
                               "appended_sha256": sidecar["appended"]["sha256"], "extension_sha256": hashlib.sha256(library.read_bytes()).hexdigest()})
        result.known = d.read_known_diffs(known_path, {c.fn for c in rec.cases})
        result.warnings += [f"mojo build: {w}" for w in warnings]
        result.build_warnings = list(warnings)
        exports = c_unit.exported_functions(library)  # what bridge build puts in the header (c_bridge.build)
        if exports is None:
            result.exported_unrecorded = None
        else:
            ours = set(c_unit.read_unit(source).functions)
            result.exported_unrecorded = sorted((exports & ours) - set(rec.unit.get("functions", {})))
        description = {**rec.unit, "allow_missing": True}
        if isolation:
            description["isolate"] = {"denied": denied_paths(source, rec.fingerprint, recording_dir, port_dir, Path(scratch)), "writable": [scratch]}
        try:
            with CLibrary(library, description, load_timeout, what="the port") as port:
                for case in rec.cases:
                    if case.crash is not None:  # undefined behaviour of the original: nothing to match
                        result.undefined += 1
                        continue
                    expected = json.loads(case_line(case))
                    if case.fn in port.missing:
                        got, found = {"missing": True}, (f"not in the port: {PORT_FILE} exports no `{case.fn}`", "", "")
                    else:
                        got = {**port.call(case.fn, case.args, per_call), "kwargs_after": {}}
                        found = d.compare(expected, got, compare_messages=rec.settings["compare_messages"], tolerance=rec.settings["float_tolerance"])
                    _count(result, case, expected, got, found)
            unchecked = sorted(port.missing - {c.fn for c in rec.cases if c.crash is None})
        except CRecordFailed as e:
            raise d.DiffFailed(f"the port cannot be run: {e}") from None
        for fn in unchecked:  # every recorded case of it a crash: no case says so
            result.warnings.append(f"{PORT_FILE} exports no `{fn}` (its recorded cases are all crashes of the original, not compared)")
    compared = result.total - result.undefined
    if result.matched + result.accepted + result.differ != compared:
        raise d.DiffFailed(f"compared {result.matched + result.accepted + result.differ} of {compared} cases; the verdict does not add up")
    if compared == 0:
        raise d.DiffFailed("no case could be compared: every recorded case is a crash of the original")
    if result.accepted > d.KNOWN_DIFFS_CAP * compared:
        raise d.DiffFailed(f"known differences cover {result.accepted} of {compared} cases, above the cap of {d.KNOWN_DIFFS_CAP:.0%}: "
                           "the port does not do what the original does; fix it rather than accepting more")
    for k in result.known:
        if not k.used:
            result.warnings.append(f"{known_path.name}:{k.line} ({k.fn}) accepts nothing now: remove it")
    return result


def _count(result, case, expected: dict, got: dict, found) -> None:
    from mojo_anything import diff as d

    if found is None:
        result.matched += 1
        return
    entry = d._accepted_by(result.known, case, got)
    if entry is not None:
        entry.used += 1
        result.accepted += 1
        result.accepted_fns.add(case.fn)
        return
    channel, where, how = found
    result.differ += 1
    group = result.groups[(case.fn, channel)]
    call = d._call_text(case)
    if any(item["call"] == call for item in group):
        group.append({"call": call, "repeat": True})
        return
    group.append({"call": call, "args": expected["args"], "kwargs": expected["kwargs"], "where": where, "how": how})


def rerun(rec, source: Path, load_timeout: float) -> tuple[list[str], int]:
    """gate's `recording-rerun` for a C unit: the original compiled again and called on every
    recorded case, in one worker: the calls whose outcome differs from the recorded one (a crash
    must be the same crash, a timeout a timeout), and how many were compared."""
    from mojo_anything import c_unit
    from mojo_anything.c_record import case_of
    from mojo_anything.cases import case_line
    from mojo_anything.diff import _call_text
    from mojo_anything.record import DEFAULT_TIMEOUT

    per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    mismatched = []
    with tempfile.TemporaryDirectory(prefix="mojo-anything-c-rerun-") as scratch:
        library = c_unit.compile_library(Path(source), Path(scratch) / f"lib{Path(source).stem}.so")
        with CLibrary(library, rec.unit, load_timeout) as original:
            for case in rec.cases:
                again = case_of(case.fn, case.args, original.call(case.fn, case.args, per_call), case.src)
                if again is None or case_line(again) != case_line(case):
                    mismatched.append(_call_text(case))
    return mismatched, len(rec.cases)


C_NUMBER = re.compile(r"""(?<![\w.])(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[0-7]+|\d+\.\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|\d+(?:[eE][+-]?\d+)?)[uUlLfF]*(?![\w.])""")
C_CHAR = re.compile(r"'(\\.|[^'\\])'")
ESCAPES = {"n": 10, "t": 9, "r": 13, "0": 0, "\\": 92, "'": 39, '"': 34, "a": 7, "b": 8, "f": 12, "v": 11}


def c_numbers(text: str) -> set:
    """The magnitudes of the numbers a C source spells: hex, octal, binary and decimal integers
    with their suffixes (`0xFFFFu`, `0777`, `10UL`), floats (`1.5f`), and character constants
    (`'x'`, `'\\n'`)."""
    out: set = set()
    for m in C_NUMBER.finditer(text):
        spelled = m.group(0).rstrip("uUlLfF") if not m.group(0).lower().startswith("0x") else m.group(0).rstrip("uUlL")
        try:
            if spelled.lower().startswith(("0x", "0b")):
                out.add(int(spelled, 0))
            elif len(spelled) > 1 and spelled.startswith("0") and spelled.isdigit():
                out.add(int(spelled, 8))
            elif any(c in spelled for c in ".eE"):
                out.add(abs(float(spelled)))
            else:
                out.add(int(spelled))
        except ValueError:
            continue
    for m in C_CHAR.finditer(text):
        ch = m.group(1)
        out.add(ord(ch) if len(ch) == 1 else ESCAPES.get(ch[1], ord(ch[1])))
    return out
