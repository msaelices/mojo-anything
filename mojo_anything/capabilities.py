"""What the installed Mojo can and cannot do, as checked facts (#12).

    python -m mojo_anything.capabilities              # the matrix for the installed Mojo, summarized
    python -m mojo_anything.capabilities check        # run every probe on the installed compiler
    python -m mojo_anything.capabilities packages     # community packages, and which lag the compiler
    python -m mojo_anything.capabilities packages --write   # ... and store them in the matrix

One matrix per Mojo minor version, `capabilities/mojo-<major>.<minor>.json`, in three parts:

- `language`: Python constructs, each `supported`, `trap` (a Mojo form exists but is spelled or
  behaves differently) or `unsupported`;
- `stdlib`: Python modules, each `partial` (with the Mojo modules that cover part of it) or
  `missing` (with community packages that may cover it, by name);
- `packages`: the community channel's packages, each with the compiler versions it is built for
  and whether one of its builds installs with the matrix's compiler.

Every language and stdlib claim carries probes: Mojo programs that must build or be refused (with
a given error), and print a given output or crash. `check` runs them, so the matrix states facts
about a compiler, not memory; a new Mojo version gets its matrix by copying the last one and
fixing what `check` reports.
"""

from __future__ import annotations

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
            if entry.get("status") in ("trap", "unsupported") and not entry.get("note"):
                problems.append(f"{label}: a {entry['status']} entry needs a note saying what to write instead")
            for i, probe in enumerate(entry.get("probes", [])):
                if type(probe.get("code")) is not list or type(probe.get("builds")) is not bool:
                    problems.append(f"{label} probe {i}: needs `code` (lines) and `builds`")
                elif probe["builds"] and "stdout" not in probe and not probe.get("crash"):
                    problems.append(f"{label} probe {i}: a probe that builds states its `stdout`, or that it crashes")
                elif not probe["builds"] and not probe.get("error"):
                    problems.append(f"{label} probe {i}: a probe that is refused states the `error`")
    return problems


# ---------------------------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------------------------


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
        errors = "\n".join(line for line in (build.stdout + build.stderr).splitlines() if "error:" in line)
        if not probe["builds"]:
            if built:
                return "it builds, but the matrix says it is refused"
            if probe["error"] not in build.stdout + build.stderr:
                return f"refused, but not with {probe['error']!r}: {errors[:300]}"
            return None
        if not built:
            return f"refused: {errors[:300]}"
        try:
            run = subprocess.run([str(binary)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, cwd=scratch)
        except subprocess.TimeoutExpired:
            return f"the program took longer than {timeout:g}s"
        if probe.get("crash"):
            return None if run.returncode < 0 or run.returncode > 128 else f"did not crash (exit {run.returncode}): {run.stdout[-200:]}"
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
    if target.endswith(".*"):  # `1.2.0.*`: 1.2.0 and anything below it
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
            ">": version > other, "<": version < other, "~=": version >= other and version.release[:-1] == other.release[:-1]}[op]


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
    """Every package record of a conda channel (noarch and linux-64), by package name."""
    records: dict[str, list[dict]] = {}
    for subdir in SUBDIRS:
        request = urllib.request.Request(f"{channel.rstrip('/')}/{subdir}/repodata.json", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - a fixed https channel
                data = json.loads(response.read())
        except Exception as e:  # noqa: BLE001 - say which channel failed
            raise CapabilityError(f"cannot read {channel} ({subdir}): {e}") from None
        add_records(records, data)
    return records


def add_records(records: dict[str, list[dict]], repodata: dict) -> None:
    for record in {**repodata.get("packages", {}), **repodata.get("packages.conda", {})}.values():
        records.setdefault(record["name"], []).append(record)


def read_index(paths: list[Path]) -> dict[str, list[dict]]:
    """A channel's records from saved repodata.json files (offline, for tests and reruns)."""
    records: dict[str, list[dict]] = {}
    for path in paths:
        add_records(records, json.loads(Path(path).read_text("utf-8")))
    return records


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


def resolve_packages(community: dict[str, list[dict]], modular: dict[str, list[dict]], compiler: str) -> list[dict]:
    """For each community package: its newest version, what that build needs, and its status
    with `compiler`:

    - `installs`: some build's pins (its own, those of the Modular packages it needs, and those of
      the community packages it needs) all admit the compiler; `installs` is the newest such;
    - `lags`: builds pin a compiler, and none admits this one;
    - `unpinned`: no build says which compiler it needs, so nothing tells whether it builds."""
    carriers = carrier_compilers(modular)
    memo: dict[tuple[str, str, str], bool] = {}

    def record_ok(record: dict, seen: frozenset) -> bool:
        key = (record["name"], record["version"], record.get("build", ""))
        if key in memo:
            return memo[key]
        if key in seen or not _pins_compiler(record, community):
            return False
        ok = True
        for dep in record.get("depends", []):
            name, spec = split_dependency(dep)
            if name == COMPILER:
                ok = spec_matches(spec, compiler)
            elif name in COMPILER_CARRIERS:
                versions = [r["version"] for r in modular.get(name, []) if spec_matches(spec, r["version"])]
                ok = any(compiler in carriers.get((name, v), set()) for v in versions)
            elif name in community:
                ok = any(spec_matches(spec, r["version"]) and record_ok(r, seen | {key}) for r in community[name])
            if not ok:
                break
        memo[key] = ok
        return ok

    def newest(records: list[dict]) -> dict:
        return max(records, key=lambda r: (_version(r["version"]) or Version("0"), r.get("build_number", 0), r.get("timestamp", 0)))

    entries = []
    for name, records in sorted(community.items()):
        latest = newest(records)
        installable = [r for r in records if record_ok(r, frozenset())]
        relevant = (COMPILER, *COMPILER_CARRIERS)
        needs = [d for d in latest.get("depends", []) if split_dependency(d)[0] in relevant or split_dependency(d)[0] in community]
        if installable:
            status = "installs"
        elif any(_pins_compiler(r, community) for r in records):
            status = "lags"
        else:
            status = "unpinned"
        entries.append({"name": name, "latest": latest["version"], "latest_needs": needs, "status": status,
                        "installs": newest(installable)["version"] if installable else None})
    return entries


def packages_report(entries: list[dict], compiler: str) -> str:
    by = {status: [e for e in entries if e["status"] == status] for status in ("installs", "lags", "unpinned")}
    out = [f"packages: {len(entries)} in the community channel; with mojo-compiler {compiler}, {len(by['installs'])} install, "
           f"{len(by['lags'])} lag it, {len(by['unpinned'])} pin no compiler version"]
    if by["lags"]:
        out += ["", f"lag mojo-compiler {compiler} (no build installs with it):"]
        out += [f"  {e['name']} {e['latest']}: needs {', '.join(e['latest_needs'])}" for e in by["lags"]]
    behind = [e for e in by["installs"] if e["installs"] != e["latest"]]
    if behind:
        out += ["", "install, but not their newest version:"]
        out += [f"  {e['name']} {e['installs']} (newest {e['latest']} needs {', '.join(e['latest_needs']) or 'no compiler version'})" for e in behind]
    if by["unpinned"]:
        out += ["", "pin no compiler version, so nothing tells whether they build: " + ", ".join(e["name"] for e in by["unpinned"])]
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
                line += f" (community: {', '.join(e['community'])})"
            out.append(line + (f": {e['note']}" if e["note"] else ""))
        out.append("")
    packages = matrix["packages"]
    if packages.get("entries"):
        lagging = sum(1 for e in packages["entries"] if e["status"] == "lags")
        out.append(f"community packages ({packages['fetched']}): {len(packages['entries'])}, {lagging} lag mojo-compiler {packages['compiler']}")
    else:
        out.append("community packages: not fetched yet (`capabilities packages --write`)")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mojo_anything.capabilities", description=__doc__.split("\n\n")[0])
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
    args = parser.parse_args(argv)
    try:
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
        if args.command == "packages":
            target = compiler if args.version is None else matrix["compiler"]
            if target is None:
                raise CapabilityError("no Mojo compiler found: run inside the pixi environment, or pass --version")
            community = read_index(args.community_index) if args.community_index else fetch_index(COMMUNITY_CHANNEL)
            modular = read_index(args.modular_index) if args.modular_index else fetch_index(MODULAR_CHANNEL)
            entries = resolve_packages(community, modular, target)
            if args.write:
                write_packages(matrix_path(matrix["mojo"], args.matrix_dir), entries, target)
            print(json.dumps(entries, indent=2) if args.json else packages_report(entries, target))
            return 0
        print(json.dumps(matrix, indent=2, ensure_ascii=False) if getattr(args, "json", False) else summary(matrix))
        return 0
    except CapabilityError as e:
        print(f"capabilities: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
