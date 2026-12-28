"""What the installed Mojo can and cannot do, as checked facts (#12).

    python -m mojo_anything.capabilities              # the matrix for the installed Mojo, summarized
    python -m mojo_anything.capabilities check        # run every probe on the installed compiler
    python -m mojo_anything.capabilities packages     # community packages, and which lag the compiler
    python -m mojo_anything.capabilities packages --write   # ... and store them in the matrix
    python -m mojo_anything.capabilities source NAME [--yes] # build a lagging package from its pinned source

One matrix per Mojo minor version, `capabilities/mojo-<major>.<minor>.json`, in three parts:

- `language`: Python constructs, each `supported`, `trap` (a Mojo form exists but is spelled or
  behaves differently) or `unsupported`;
- `stdlib`: Python modules, each `partial` (with the Mojo modules that cover part of it) or
  `missing` (with community packages that may cover it, by name);
- `packages`: the community channel's packages, each with what its newest build needs and
  whether one of its builds can be imported with the matrix's compiler (its pins admit it and its
  precompiled Mojo was built by it).

Every language and stdlib claim carries probes: Mojo programs that must build or be refused (with
a given error), and print a given output or crash. `check` runs them, so the matrix states facts
about a compiler, not memory; a new Mojo version gets its matrix by copying the last one and
fixing what `check` reports.
"""

from __future__ import annotations

from mojo_anything import command, sources
from mojo_anything.isolate import no_core_files

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from packaging.version import InvalidVersion, Version

MATRIX_DIR = Path(__file__).resolve().parent / "capabilities"
COMMUNITY_CHANNEL = "https://repo.prefix.dev/modular-community"
MODULAR_CHANNEL = "https://conda.modular.com/max"
SUBDIRS = ("noarch", "linux-64")
COMPILER = "mojo-compiler"
# Modular's packages that stand for a compiler version: their own pins lead to mojo-compiler.
COMPILER_CARRIERS = ("modular", "mojo", "max", "max-core")
LANGUAGE_STATUSES = ("supported", "trap", "unsupported")
STDLIB_STATUSES = ("partial", "missing")
# What a port does about an unsupported construct (analyze): `rewrite` it as the note says, call
# back into `python` for it, or nothing (`none`): the construct blocks the port.
FALLBACKS = ("rewrite", "python", "none")
PROBE_TIMEOUT = 300.0
FETCH_TIMEOUT = 120.0
USER_AGENT = "mojo-anything-capabilities"


class CapabilityError(Exception):
    """The matrix cannot be found, read or refreshed; the message says why and what to do."""


# ---------------------------------------------------------------------------------------------
# The installed compiler and its matrix
# ---------------------------------------------------------------------------------------------


def installed_compiler(prefix: str | None = None) -> str | None:
    """The installed mojo-compiler's version, from the environment's conda metadata (exact, even
    for a nightly), else from `mojo --version`; None when there is no Mojo."""
    meta = Path(prefix or sys.prefix) / "conda-meta"
    for path in sorted(meta.glob(f"{COMPILER}-*.json")):
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("name") == COMPILER:
            return data.get("version")
    try:
        out = subprocess.run(["mojo", "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Mojo\s+(\S+)", out)
    return m.group(1) if m else None


def minor_of(version: str) -> str:
    m = re.match(r"(\d+)\.(\d+)", version)
    if not m:
        raise CapabilityError(f"cannot read a Mojo version from {version!r}")
    return f"{m.group(1)}.{m.group(2)}"


def matrix_path(version: str, directory: Path = MATRIX_DIR) -> Path:
    return Path(directory) / f"mojo-{minor_of(version)}.json"


def load(version: str | None = None, directory: Path = MATRIX_DIR) -> dict:
    """The matrix for `version` (default: the installed compiler)."""
    version = version or installed_compiler()
    if version is None:
        raise CapabilityError("no Mojo compiler found: run inside the pixi environment (pixi run ...)")
    path = matrix_path(version, directory)
    if not path.exists():
        known = ", ".join(sorted(p.stem.removeprefix("mojo-") for p in Path(directory).glob("mojo-*.json"))) or "none"
        raise CapabilityError(f"no capability matrix for Mojo {minor_of(version)} (known: {known}): copy the newest to {path.name}, "
                              "set its versions, and run `capabilities check` to see what changed")
    try:
        return json.loads(path.read_text("utf-8"))
    except json.JSONDecodeError as e:
        raise CapabilityError(f"{path} is not valid JSON: {e}") from None


def schema_problems(matrix: dict) -> list[str]:
    """What is wrong with a matrix's shape: every claim needs a known status and probes."""
    problems = []
    for key in ("mojo", "compiler", "language", "stdlib", "packages"):
        if key not in matrix:
            problems.append(f"no `{key}`")
    if "sources" in matrix:
        problems += sources.schema_problems(matrix["sources"])
    fetched = matrix.get("packages", {}).get("fetched")
    if fetched is not None:
        try:
            date.fromisoformat(fetched)
        except (TypeError, ValueError):
            problems.append(f"packages.fetched {fetched!r} is not a date (YYYY-MM-DD)")
    for part, statuses, name in (("language", LANGUAGE_STATUSES, "id"), ("stdlib", STDLIB_STATUSES, "python")):
        seen = set()
        for entry in matrix.get(part, []):
            label = f"{part} {entry.get(name)!r}"
            if entry.get(name) in seen:
                problems.append(f"{label}: listed twice")
            seen.add(entry.get(name))
            if entry.get("status") not in statuses:
                problems.append(f"{label}: status {entry.get('status')!r}, not one of {', '.join(statuses)}")
            if not entry.get("probes"):
                problems.append(f"{label}: no probes, so nothing shows it is true")
            if part == "stdlib" and "fallback" in entry and (entry["fallback"] not in ("rewrite", "python") or entry.get("status") != "missing"):
                problems.append(f"{label}: a stdlib `fallback` is `rewrite` or `python`, on a missing module")
            if part == "stdlib" and entry.get("fallback") == "rewrite" and not entry.get("note"):
                problems.append(f"{label}: a stdlib entry with `fallback: rewrite` needs a note saying how")
            if part == "language" and entry.get("status") == "unsupported" and entry.get("fallback") not in FALLBACKS:
                problems.append(f"{label}: an unsupported construct states its `fallback`: {', '.join(FALLBACKS)}")
            if entry.get("status") in ("trap", "unsupported") and not entry.get("note"):
                problems.append(f"{label}: a {entry['status']} entry needs a note saying what to write instead")
            for i, probe in enumerate(entry.get("probes", [])):
                if type(probe.get("code")) is not list or type(probe.get("builds")) is not bool:
                    problems.append(f"{label} probe {i}: needs `code` (lines) and `builds`")
                elif probe["builds"] and ("stdout" in probe) == bool(probe.get("crash")):
                    problems.append(f"{label} probe {i}: a probe that builds states either its `stdout` or the message it `crash`es with")
                elif probe["builds"] and probe.get("crash") is not None and type(probe["crash"]) is not str:
                    problems.append(f"{label} probe {i}: `crash` is the message the crash prints")
                elif not probe["builds"] and (not probe.get("error") or type(probe.get("line")) is not int):
                    problems.append(f"{label} probe {i}: a probe that is refused states the `error` and the `line` it is on")
                elif not probe["builds"] and ("stdout" in probe or "crash" in probe):
                    problems.append(f"{label} probe {i}: a refused probe has no output")
    return problems


# ---------------------------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------------------------


def diagnostics(output: str) -> list[tuple[list[str], str]]:
    """Split compiler output into diagnostics: each `error:` line with the lines after it, up to
    the next `error:`. For each, the places it blames (its own `file:line:` prefix, or for a failed
    instantiation those of its `call expansion failed` notes) and its whole text."""
    blocks: list[list[str]] = []
    for line in output.splitlines():
        if ": error:" in line:
            blocks.append([])
        if blocks:
            blocks[-1].append(line)
    out = []
    for block in blocks:
        head = block[0]
        blamed = [head.split(": error:")[0]]
        if "function instantiation failed" in head:
            blamed += [line.split(": note:")[0] for line in block[1:] if ": note: call expansion failed" in line]
        out.append((blamed, "\n".join(block)))
    return out


def run_probe(probe: dict, *, mojo: str = "mojo", timeout: float = PROBE_TIMEOUT) -> str | None:
    """Build (and run, if it builds) one probe; None when it does what it claims, else what
    happened instead."""
    with tempfile.TemporaryDirectory(prefix="mojo-anything-probe-") as scratch:
        source = Path(scratch) / "probe.mojo"
        source.write_text("\n".join(probe["code"]) + "\n", "utf-8")
        binary = Path(scratch) / "probe"
        try:
            build = subprocess.run([mojo, "build", str(source), "-o", str(binary)], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=timeout, cwd=scratch)
        except subprocess.TimeoutExpired:
            return f"the build took longer than {timeout:g}s"
        built = build.returncode == 0
        output = build.stdout + build.stderr
        errors = "\n".join(line for line in output.splitlines() if "error:" in line)
        if not probe["builds"]:
            if built:
                return "it builds, but the matrix says it is refused"
            # The refusal must be the one claimed, on the line claimed: not any slip in the probe.
            # One diagnostic (an error and the notes after it) must name the line and the text.
            where = f"probe.mojo:{probe['line']}:"
            blocks = [text for blamed, text in diagnostics(output) if any(where in place for place in blamed)]
            if not blocks:
                return f"refused, but not on line {probe['line']}: {errors[:300]}"
            if not any(probe["error"] in text for text in blocks):
                return f"refused on line {probe['line']}, but not with {probe['error']!r}: {errors[:300]}"
            return None
        if not built:
            return f"refused: {errors[:300]}"
        try:
            run = subprocess.run([str(binary)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, cwd=scratch,
                                 preexec_fn=no_core_files)  # a probe may crash on purpose
        except subprocess.TimeoutExpired:
            return f"the program took longer than {timeout:g}s"
        if probe.get("crash"):
            if run.returncode >= 0:  # a signal, not an exit code the program chose
                return f"did not crash (exit {run.returncode}): {run.stdout[-200:]}"
            if probe["crash"] not in run.stdout + run.stderr:
                return f"crashed, but without {probe['crash']!r}: {(run.stdout + run.stderr)[:300]}"
            return None
        if run.returncode != 0:
            return f"exit {run.returncode}: {(run.stdout + run.stderr)[-300:]}"
        got = run.stdout.rstrip("\n")
        if got != probe["stdout"]:
            return f"printed {got!r}, the matrix says {probe['stdout']!r}"
        return None


def check(matrix: dict, *, mojo: str = "mojo", jobs: int | None = None, only: set[str] | None = None) -> tuple[int, list[tuple[str, int, str]]]:
    """Run every probe (or those of the entries in `only`); returns how many ran, and (entry,
    probe index, what happened) for each that does not do what the matrix claims."""
    work = []
    for part, key in (("language", "id"), ("stdlib", "python")):
        for entry in matrix[part]:
            name = f"{part}:{entry[key]}"
            if only and entry[key] not in only and name not in only:
                continue
            work += [(name, i, probe) for i, probe in enumerate(entry["probes"])]
    with ThreadPoolExecutor(max_workers=jobs or max(1, min(8, (os.cpu_count() or 2) // 2))) as pool:
        results = list(pool.map(lambda w: (w[0], w[1], run_probe(w[2], mojo=mojo)), work))
    return len(work), [(name, i, why) for name, i, why in results if why is not None]


# ---------------------------------------------------------------------------------------------
# Package pins: conda match specs, the subset the channels use
# ---------------------------------------------------------------------------------------------


def _version(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


def _clause_matches(clause: str, version: Version, raw: str) -> bool:
    clause = clause.strip()
    m = re.match(r"^(==|!=|>=|<=|>|<|~=)?\s*(\S+)$", clause)
    if not m:
        raise CapabilityError(f"cannot read the version constraint {clause!r}")
    op, target = m.group(1), m.group(2)
    if target.endswith(".*") and op in (">=", ">", "<=", "<"):  # conda reads `>=1.2.*` as `>=1.2`
        target = target[:-2]
    elif target.endswith(".*"):  # `1.2.0.*`: 1.2.0 and anything below it
        prefix = target[:-2]
        hit = raw == prefix or raw.startswith(prefix + ".")
        if op in (None, "=="):
            return hit
        if op == "!=":
            return not hit
        raise CapabilityError(f"cannot read the version constraint {clause!r}")
    if target.endswith("*"):  # conda's fuzzy `1.2*`
        return raw.startswith(target[:-1])
    if op is None:  # conda: a bare version is a prefix match (`1.2` matches 1.2.0, 1.2.1)
        return raw == target or raw.startswith(target + ".")
    other = _version(target)
    if other is None:
        raise CapabilityError(f"cannot read the version {target!r} in {clause!r}")
    return {"==": version == other, "!=": version != other, ">=": version >= other, "<=": version <= other,
            ">": version > other, "<": version < other,
            "~=": version >= other and version.release[: len(other.release) - 1] == other.release[:-1]}[op]


def spec_matches(spec: str, version: str) -> bool:
    """Whether a conda version constraint (`>=1.2.0,<1.3.0a0`, `==1.2.0`, `1.2.0.*`, `a|b`, or empty)
    admits `version`."""
    spec = spec.strip()
    if not spec:
        return True
    parsed = _version(version)
    if parsed is None:
        raise CapabilityError(f"cannot read the version {version!r}")
    return any(all(_clause_matches(c, parsed, version) for c in alternative.split(",")) for alternative in spec.split("|"))


def split_dependency(dep: str) -> tuple[str, str]:
    """(name, version constraint) of a conda dependency, without channel prefix or build string."""
    parts = dep.split()
    name = parts[0].split("::")[-1]
    return name, parts[1] if len(parts) > 1 else ""


# ---------------------------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------------------------


def fetch_index(channel: str, *, timeout: float = FETCH_TIMEOUT) -> dict[str, list[dict]]:
    """Every package record of a conda channel (noarch and linux-64), by package name; each
    carries `_url`, where its file is."""
    records: dict[str, list[dict]] = {}
    for subdir in SUBDIRS:
        base = f"{channel.rstrip('/')}/{subdir}"
        request = urllib.request.Request(f"{base}/repodata.json", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - a fixed https channel
                data = json.loads(response.read())
        except Exception as e:  # noqa: BLE001 - say which channel failed
            raise CapabilityError(f"cannot read {channel} ({subdir}): {e}") from None
        add_records(records, data, base)
    return records


def add_records(records: dict[str, list[dict]], repodata: dict, base: str | None = None) -> None:
    for filename, record in {**repodata.get("packages", {}), **repodata.get("packages.conda", {})}.items():
        records.setdefault(record["name"], []).append({**record, "_url": f"{base}/{filename}" if base else None})


def read_index(paths: list[Path]) -> dict[str, list[dict]]:
    """A channel's records from saved repodata.json files (offline, for tests and reruns: no
    build can be downloaded to inspect)."""
    records: dict[str, list[dict]] = {}
    for path in paths:
        add_records(records, json.loads(Path(path).read_text("utf-8")))
    return records


# ---------------------------------------------------------------------------------------------
# What compiler built a package: the header of its precompiled Mojo
# ---------------------------------------------------------------------------------------------

PRECOMPILED = (".mojoc", ".mojopkg")
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "mojo-anything" / "conda"


def precompiled_version(header: bytes) -> str | None:
    """The compiler version a precompiled Mojo file was built by: `MPKG`, format 2, `...`, then
    major, minor and patch bytes, a zero byte, and a suffix for prereleases (`.dev...`)."""
    if len(header) < 12 or header[:4] != b"MPKG" or header[4] != 2:
        return None
    version = f"{header[8]}.{header[9]}.{header[10]}"
    if header[12:13] == b".":
        version += header[12:].split(b"\0")[0].decode("ascii", errors="replace")
    return version


def built_with(record: dict, *, cache_dir: Path = CACHE_DIR, timeout: float = FETCH_TIMEOUT) -> list[str] | None:
    """The compiler versions that built a package's precompiled Mojo files ([] when it ships
    none), read from the package itself; None when the record has no file to fetch."""
    import hashlib
    import io
    import tarfile
    import zipfile

    import zstandard

    url = record.get("_url")
    if not url:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / url.rsplit("/", 1)[1]
    if not path.exists() or (record.get("sha256") and hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - a channel's https URL
                data = response.read()
        except Exception as e:  # noqa: BLE001 - say which package failed
            raise CapabilityError(f"cannot download {url}: {e}") from None
        if record.get("sha256") and hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise CapabilityError(f"{url} does not match the channel's sha256")
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    versions = set()

    def scan(tar: tarfile.TarFile) -> None:
        for member in tar:
            if member.isfile() and member.name.endswith(PRECOMPILED):
                version = precompiled_version(tar.extractfile(member).read(64))
                versions.add(version or "unreadable")

    try:
        if url.endswith(".conda"):
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    if name.startswith("pkg-") and name.endswith(".tar.zst"):
                        with archive.open(name) as raw, zstandard.ZstdDecompressor().stream_reader(raw) as stream:
                            with tarfile.open(fileobj=stream, mode="r|") as tar:
                                scan(tar)
        else:
            with tarfile.open(fileobj=io.BytesIO(path.read_bytes()), mode="r:*") as tar:
                scan(tar)
    except (zipfile.BadZipFile, tarfile.TarError, zstandard.ZstdError, OSError) as e:
        raise CapabilityError(f"cannot read {path} (from {url}): {e}; delete it to download it again") from None
    return sorted(versions)


def carrier_compilers(modular: dict[str, list[dict]]) -> dict[tuple[str, str], set[str]]:
    """For each (package, version) of Modular's that stands for a compiler (modular, mojo, max,
    max-core), the mojo-compiler versions it installs with."""
    out: dict[tuple[str, str], set[str]] = {}

    def resolve(name: str, version: str, seen: frozenset) -> set[str]:
        key = (name, version)
        if key in out:
            return out[key]
        if key in seen:
            return set()
        compilers: set[str] = set()
        for record in modular.get(name, []):
            if record["version"] != version:
                continue
            for dep in record.get("depends", []):
                dep_name, spec = split_dependency(dep)
                if dep_name == COMPILER:
                    compilers |= {r["version"] for r in modular.get(COMPILER, []) if spec_matches(spec, r["version"])}
                elif dep_name in COMPILER_CARRIERS:
                    for r in modular.get(dep_name, []):
                        if spec_matches(spec, r["version"]):
                            compilers |= resolve(dep_name, r["version"], seen | {key})
        out[key] = compilers
        return compilers

    for name in COMPILER_CARRIERS:
        for record in modular.get(name, []):
            resolve(name, record["version"], frozenset())
    return out


def _pins_compiler(record: dict, community: dict) -> bool:
    """Whether a build says which compiler it needs: a versioned pin on mojo-compiler or on a
    Modular package that stands for one, or a community package (whose own pins then decide)."""
    for dep in record.get("depends", []):
        name, spec = split_dependency(dep)
        if (name == COMPILER or name in COMPILER_CARRIERS) and spec:
            return True
        if name in community:
            return True
    return False


def _newest_first(records: list[dict]) -> list[dict]:
    return sorted(records, key=lambda r: (_version(r["version"]) or Version("0"), r.get("build_number", 0), r.get("timestamp", 0)), reverse=True)


def resolve_packages(community: dict[str, list[dict]], modular: dict[str, list[dict]], compiler: str, *, inspect=built_with,
                     only: set[str] | None = None) -> list[dict]:
    """For each community package: its newest version, what that build needs, and whether it
    can be imported with `compiler`:

    - `imports`: a build whose pins (its own, those of the Modular packages it needs, those of the
      community packages it needs) admit the compiler, whose precompiled Mojo was built by that
      compiler (a precompiled file from another version is refused at import), and whose
      community dependencies import too; `imports` names the newest such version;
    - `lags`: no build can: each pins another compiler, was built by another, or needs a package
      that lags;
    - `unknown`: nothing tells (`why` says what is missing): no compiler pinned, no precompiled
      code to read, or the build was not inspected (`inspect` returned None).

    `inspect(record)` gives the compiler versions that built a record's precompiled files. `only`:
    the packages to give entries for (their dependencies are still judged), not the whole channel."""
    carriers = carrier_compilers(modular)
    memo: dict[tuple, tuple[str, str]] = {}

    def evaluate(record: dict, stack: tuple) -> tuple[str, str, bool]:
        """(verdict, why, depends on a cycle)."""
        key = (record["name"], record["version"], record.get("build", ""))
        if key in memo:
            return (*memo[key], False)
        if key in stack:
            return "unknown", f"{record['name']} depends on itself", True
        cyclic = False
        verdict, why = "yes", ""
        if not _pins_compiler(record, community):
            verdict, why = "unknown", "pins no compiler version"
        for dep in record.get("depends", []):
            if verdict == "no":
                break
            name, spec = split_dependency(dep)
            if name == COMPILER and spec and not spec_matches(spec, compiler):
                verdict, why = "no", f"needs mojo-compiler {spec}"
            elif name in COMPILER_CARRIERS and spec:
                versions = [r["version"] for r in modular.get(name, []) if spec_matches(spec, r["version"])]
                if not any(compiler in carriers.get((name, v), set()) for v in versions):
                    verdict, why = "no", f"needs {name} {spec}"
            elif name in community:
                results = []
                for candidate in _newest_first([r for r in community[name] if spec_matches(spec, r["version"])]):
                    got = evaluate(candidate, stack + (key,))
                    cyclic |= got[2]
                    results.append(got)
                    if got[0] == "yes":
                        break
                if not any(r[0] == "yes" for r in results):
                    if any(r[0] == "unknown" for r in results):
                        verdict, why = "unknown", f"needs {name}: " + next(r[1] for r in results if r[0] == "unknown")
                    else:
                        verdict, why = "no", f"needs {name} {spec}: " + (results[0][1] if results else "no such version")
        if verdict == "yes":
            versions = inspect(record)
            if versions is None:
                verdict, why = "unknown", "its pins admit the compiler; the build was not inspected"
            elif not versions:
                verdict, why = "unknown", "its pins admit the compiler, but it ships no precompiled Mojo to tell which compiler built it"
            elif set(versions) - {compiler, "unreadable"}:
                other = [v for v in versions if v not in (compiler, "unreadable")]
                verdict, why = "no", f"precompiled by Mojo {', '.join(other)}, which Mojo {compiler} refuses to import"
            elif "unreadable" in versions:
                verdict, why = "unknown", "its pins admit the compiler, but a precompiled file's header could not be read"
        if not cyclic:
            memo[key] = (verdict, why)
        return verdict, why, cyclic

    entries = []
    for name, records in sorted(community.items()):
        if only is not None and name not in only:
            continue
        ordered = _newest_first(records)
        latest = ordered[0]
        relevant = (COMPILER, *COMPILER_CARRIERS)
        needs = [d for d in latest.get("depends", []) if split_dependency(d)[0] in relevant or split_dependency(d)[0] in community]
        found, first_why, unknown = None, None, None
        for record in ordered:
            verdict, why, _ = evaluate(record, ())
            if first_why is None:
                first_why = why
            if verdict == "yes":
                found = record
                break
            if verdict == "unknown" and unknown is None:
                unknown = why
        if found:
            status, why = "imports", ""
        elif unknown is not None:
            status, why = "unknown", unknown
        else:
            status, why = "lags", first_why
        entries.append({"name": name, "latest": latest["version"], "latest_needs": needs, "status": status,
                        "imports": found["version"] if found else None, "why": why})
    return entries


def packages_report(entries: list[dict], compiler: str) -> str:
    by = {status: [e for e in entries if e["status"] == status] for status in ("imports", "lags", "unknown")}
    out = [f"packages: {len(entries)} in the community channel; with Mojo {compiler}, {len(by['imports'])} import, "
           f"{len(by['lags'])} lag it, {len(by['unknown'])} unknown"]
    if by["lags"]:
        out += ["", f"lag Mojo {compiler} (no build can be imported with it):"]
        out += [f"  {e['name']} {e['latest']}: {e['why']}" for e in by["lags"]]
    behind = [e for e in by["imports"] if e["imports"] != e["latest"]]
    if behind:
        out += ["", "import, but not their newest version:"]
        out += [f"  {e['name']} {e['imports']} (newest {e['latest']})" for e in behind]
    if by["unknown"]:
        out += ["", "unknown:"] + [f"  {e['name']} {e['latest']}: {e['why']}" for e in by["unknown"]]
    return "\n".join(out)


def write_packages(path: Path, entries: list[dict], compiler: str) -> None:
    matrix = json.loads(path.read_text("utf-8"))
    matrix["packages"] = {"channel": COMMUNITY_CHANNEL, "compiler": compiler, "fetched": date.today().isoformat(), "entries": entries}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(matrix, indent=2, ensure_ascii=False) + "\n", "utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------
# Summary and command line
# ---------------------------------------------------------------------------------------------


def summary(matrix: dict) -> str:
    out = [f"Mojo {matrix['mojo']} (checked with {matrix['verified_with']})", ""]
    for status in LANGUAGE_STATUSES:
        entries = [e for e in matrix["language"] if e["status"] == status]
        out.append(f"{status} ({len(entries)}):")
        out += [f"  {e['python']}" + (f": {e['note']}" if e["note"] and status != "supported" else "") for e in entries]
        out.append("")
    for status in STDLIB_STATUSES:
        entries = [e for e in matrix["stdlib"] if e["status"] == status]
        out.append(f"Python modules, {status} ({len(entries)}):")
        for e in entries:
            line = f"  {e['python']}"
            if e["mojo"]:
                line += f" -> {', '.join(e['mojo'])}"
            if e["community"]:
                status = {p["name"]: p["status"] for p in matrix["packages"].get("entries", [])}
                line += f" (community: {', '.join(f'{c} [{status.get(c, "?")}]' for c in e['community'])})"
            out.append(line + (f": {e['note']}" if e["note"] else ""))
        out.append("")
    packages = matrix["packages"]
    if packages.get("entries"):
        count = {status: sum(1 for e in packages["entries"] if e["status"] == status) for status in ("imports", "lags", "unknown")}
        out.append(f"community packages ({packages['fetched']}): {len(packages['entries'])}; with Mojo {packages['compiler']}, "
                   f"{count['imports']} import, {count['lags']} lag it, {count['unknown']} unknown")
    else:
        out.append("community packages: not fetched yet (`capabilities packages --write`)")
    return "\n".join(out)


TABLE_START = "<!-- packages table: generated by `capabilities table --write`; do not edit -->"
TABLE_END = "<!-- end of packages table -->"
DOCS = Path(__file__).resolve().parent.parent / "docs" / "capabilities.md"


def packages_table(matrix: dict) -> str:
    """The community packages that may cover a Python module, as a Markdown table: with each
    one's status for the matrix's compiler, as of the snapshot, and why."""
    packages = matrix["packages"]
    entries = {e["name"]: e for e in packages.get("entries", [])}
    out = [f"Community packages for Python modules with no Mojo stdlib module, with Mojo {packages.get('compiler', matrix['compiler'])}, "
           f"as of {packages.get('fetched', 'never')} (`capabilities packages --write` refreshes the snapshot):", "",
           "| Python module | Package | Status | Why |", "| --- | --- | --- | --- |"]
    for e in sorted(matrix["stdlib"], key=lambda e: e["python"]):
        for name in e.get("community", []):
            entry = entries.get(name)
            status = entry["status"] if entry else "not in the channel"
            if entry and entry["status"] == "imports" and entry.get("imports") != entry.get("latest"):
                status += f" (version {entry['imports']}; newest {entry['latest']} does not)"
            why = (entry or {}).get("why", "").replace("|", "\\|")
            out.append(f"| `{e['python']}` | `{name}` | {status} | {why} |")
    return "\n".join(out)


def write_table(matrix: dict, path: Path = DOCS, *, check_only: bool = False) -> bool:
    """Put the table between its markers in `path`; whether it changed. `check_only`: say whether
    the markers are there (raising if not), writing nothing."""
    text = path.read_text()
    if TABLE_START not in text or TABLE_END not in text:
        raise CapabilityError(f"{path} has no packages table markers")
    if check_only:
        return False
    head, rest = text.split(TABLE_START, 1)
    _, tail = rest.split(TABLE_END, 1)
    new = f"{head}{TABLE_START}\n{packages_table(matrix)}\n{TABLE_END}{tail}"
    if new != text:
        path.write_text(new)
    return new != text


def newest_matrix(directory: Path = MATRIX_DIR) -> dict:
    """The matrix for the newest Mojo version there is: the one the docs' table shows."""
    versions = []
    for path in Path(directory).glob("mojo-*.json"):
        try:
            versions.append((Version(path.stem.removeprefix("mojo-")), path.stem.removeprefix("mojo-")))
        except InvalidVersion:
            continue  # not a matrix: `mojo-notes.json`
    versions = [v for _, v in sorted(versions)]
    if not versions:
        raise CapabilityError(f"no capability matrix in {directory}")
    return load(versions[-1], directory)


def snapshot_age(matrix: dict, today: date | None = None) -> int | None:
    """Days since the package snapshot was fetched, or None if it never was."""
    fetched = matrix["packages"].get("fetched")
    if not fetched:
        return None
    try:
        when = date.fromisoformat(fetched)
    except (TypeError, ValueError):
        raise CapabilityError(f"the Mojo {matrix.get('mojo')} matrix's packages.fetched {fetched!r} is not a date (YYYY-MM-DD)") from None
    return max(0, ((today or date.today()) - when).days)


def live_packages(matrix: dict, names: set[str]) -> dict:
    """The matrix with these packages checked against the live channels now (the rest as stored;
    one asked for that the channel no longer has is dropped, so it reads as not in the channel):
    for `analyze --live-packages`."""
    compiler = matrix["packages"].get("compiler", matrix["compiler"])
    entries = resolve_packages(fetch_index(COMMUNITY_CHANNEL), fetch_index(MODULAR_CHANNEL), compiler, only=names)
    stored = [e for e in matrix["packages"].get("entries", []) if e["name"] not in names]
    packages = {**matrix["packages"], "entries": sorted([*stored, *entries], key=lambda e: e["name"]), "live": sorted(names)}
    return {**matrix, "packages": packages}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("capabilities"), description=__doc__.split("\n\n")[0])
    parser.add_argument("--matrix-dir", type=Path, default=MATRIX_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--version", help="the Mojo version whose matrix to use (default: the installed compiler)")
    sub = parser.add_subparsers(dest="command")
    show = sub.add_parser("show", help="the matrix, summarized (the default)")
    show.add_argument("--json", action="store_true")
    run = sub.add_parser("check", help="run the probes on the installed compiler")
    run.add_argument("--only", action="append", help="an entry's id or Python name (repeatable)")
    run.add_argument("--jobs", type=int)
    pk = sub.add_parser("packages", help="the community packages, and which lag the installed compiler")
    pk.add_argument("--write", action="store_true", help="store them in the matrix")
    pk.add_argument("--json", action="store_true")
    pk.add_argument("--community-index", type=Path, action="append", help="a saved repodata.json of the community channel, instead of fetching")
    pk.add_argument("--modular-index", type=Path, action="append", help="a saved repodata.json of Modular's channel, instead of fetching")
    src = sub.add_parser("source", help="build a community package from its pinned source, for this compiler (asks first)")
    src.add_argument("name", nargs="?", help="the package (none: list the matrix's source builds)")
    src.add_argument("--yes", action="store_true", help="the user said yes: fetch, check the license and build")
    tb = sub.add_parser("table", help="the packages that may cover each Python module, as the Markdown table in docs/capabilities.md")
    tb.add_argument("--write", action="store_true", help="put it in docs/capabilities.md")
    parser.add_argument("--docs", type=Path, help=argparse.SUPPRESS)  # default: the repo's, with the repo's matrices only
    args = parser.parse_args(argv)
    try:
        docs = args.docs or (DOCS if args.matrix_dir == MATRIX_DIR and DOCS.exists() else None)
        if args.command == "table":  # the newest matrix's, whatever compiler is installed
            newest = newest_matrix(args.matrix_dir)
            if not args.write:
                print(packages_table(newest))
            elif docs is None:
                raise CapabilityError("no docs to write the table into: pass --docs (with another --matrix-dir, or where there is no docs/capabilities.md)")
            else:
                print(f"{docs}: {'updated' if write_table(newest, docs) else 'already up to date'}")
            return 0
        compiler = installed_compiler()
        version = args.version or compiler
        matrix = load(version, args.matrix_dir)
        if args.command == "check":
            if compiler is None:
                raise CapabilityError("no Mojo compiler found: run inside the pixi environment")
            if minor_of(compiler) != matrix["mojo"]:
                raise CapabilityError(f"the installed compiler is Mojo {compiler}; this matrix is for Mojo {matrix['mojo']}")
            problems = schema_problems(matrix)
            total, failures = check(matrix, jobs=args.jobs, only=set(args.only) if args.only else None)
            if total == 0:
                raise CapabilityError(f"no entry matches {', '.join(args.only or [])}")
            for p in problems:
                print(f"matrix: {p}")
            for name, i, why in failures:
                print(f"{name} (probe {i}): {why}")
            print(f"capabilities check: {total - len(failures)} of {total} probes hold on mojo-compiler {compiler}"
                  + ("" if not problems else f"; {len(problems)} problems with the matrix"))
            return 1 if failures or problems else 0
        if args.command == "source":
            if not args.name:
                listed = matrix.get("sources", [])
                print("\n".join(f"{e['name']}: {e['repo']} at {e['commit'][:12]} ({e['license']})" for e in listed)
                      or f"no source builds for Mojo {matrix['mojo']}")
                return 0
            if not args.yes:
                print(sources.plan(matrix, args.name))
                print("Ask the user; with their yes, run again with --yes.")
                return 1
            if compiler is None or minor_of(compiler) != matrix["mojo"]:
                raise CapabilityError(f"the installed compiler is {compiler or 'none'}; these source builds are for Mojo {matrix['mojo']}")
            print(sources.fetch(matrix, args.name, compiler))
            return 0
        if args.command == "packages":
            # A full version given is used as is; a minor one means the matrix's compiler.
            target = args.version if args.version and re.fullmatch(r"\d+\.\d+\.\d+\S*", args.version) else (matrix["compiler"] if args.version else compiler)
            if target is None:
                raise CapabilityError("no Mojo compiler found: run inside the pixi environment, or pass --version")
            community = read_index(args.community_index) if args.community_index else fetch_index(COMMUNITY_CHANNEL)
            modular = read_index(args.modular_index) if args.modular_index else fetch_index(MODULAR_CHANNEL)
            entries = resolve_packages(community, modular, target)
            if args.write and (args.community_index or args.modular_index):
                raise CapabilityError("--write needs the live channels: saved indexes cannot download the builds to inspect")
            if args.write:
                if docs:  # none in an installed skill, or with another --matrix-dir and no --docs
                    write_table({}, docs, check_only=True)  # its markers, before anything is written
                write_packages(matrix_path(matrix["mojo"], args.matrix_dir), entries, target)
                if docs:  # the docs' table follows the newest matrix's snapshot
                    write_table(newest_matrix(args.matrix_dir), docs)
            print(json.dumps(entries, indent=2) if args.json else packages_report(entries, target))
            return 0
        print(json.dumps(matrix, indent=2, ensure_ascii=False) if getattr(args, "json", False) else summary(matrix))
        return 0
    except (CapabilityError, sources.SourceError) as e:
        print(f"capabilities: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
