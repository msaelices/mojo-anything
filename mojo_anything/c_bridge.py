"""`bridge` for a C unit (#18): the port's stubs, and the library and header a C host links.

A C unit's port is `port.mojo` with one `@export("name") def name(...) abi("C")` per function.
`new` writes it, typed from the original's declarations (the v1 types, `c_unit`), each stub
aborting with "is not ported yet". `build` compiles it with `mojo build --emit shared-lib` into a
folder outside the port's (which holds only `.mojo` files: `c_port.check_folder`) and writes the C
header Mojo does not emit, generated from the original's declarations of the functions the
library exports; the C compiler checks each prototype against the original's.

No `initialize_runtime()` in the stubs: a C host runs no Mojo `main()`, so Mojo's runtime is not
started, and a function that needs it (its thread pool, async tasks) calls it first. Most ports
need none.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mojo_anything import c_unit

PORT_FILE = "port.mojo"
STUB_MARK = "is not ported yet"  # gate's mark of a stub

# The Mojo spelling of each v1 C scalar, at the target's widths (`std.ffi` follows the target).
MOJO_SCALARS = {
    "int8_t": "Int8", "uint8_t": "UInt8", "int16_t": "Int16", "uint16_t": "UInt16",
    "int32_t": "Int32", "uint32_t": "UInt32", "int64_t": "Int64", "uint64_t": "UInt64",
    "char": "c_char", "signed char": "Int8", "unsigned char": "c_uchar",
    "short": "c_short", "unsigned short": "c_ushort", "int": "c_int", "unsigned int": "c_uint",
    "long": "c_long", "unsigned long": "c_ulong", "long long": "c_long_long", "unsigned long long": "c_ulong_long",
    "size_t": "c_size_t", "ssize_t": "c_ssize_t", "bool": "Bool", "float": "c_float", "double": "c_double",
}
FFI_NAMES = {t for t in MOJO_SCALARS.values() if t.startswith("c_")}
# Words Mojo 1.3 refuses as an argument, field, struct or function name (checked with the
# compiler): such a C name gets a trailing `_` in Mojo, which is not part of the C ABI (the symbol
# comes from `@export`, a field's place from its order).
MOJO_RESERVED = {
    "and", "as", "assert", "async", "await", "break", "case", "class", "comptime", "continue", "def", "deinit", "del",
    "elif", "else", "except", "False", "finally", "fn", "for", "from", "global", "if", "imm", "import", "in", "is",
    "lambda", "match", "mut", "None", "nonlocal", "not", "or", "out", "pass", "raise", "read", "ref", "return",
    "Self", "struct", "trait", "True", "try", "var", "while", "with", "yield", "_",
}
# Names port.mojo itself uses at file scope: a function or struct so named gets a `_` too.
TAKEN = {"abort"}
IMM = "ImmUnsafeUntrackedOrigin"
MUT = "MutUnsafeUntrackedOrigin"


class CBridgeFailed(Exception):
    pass


def _mojo_name(name: str, taken: set[str] = frozenset()) -> str:
    """The C name as Mojo can spell it: `_` appended while it is a keyword or already taken."""
    while name in MOJO_RESERVED or name in taken:
        name += "_"
    return name


def _element(type_name: str) -> str:
    return "UInt8" if type_name == "void" else MOJO_SCALARS[type_name]


class Structs:
    """The structs the functions pass or return, one per struct whatever its spellings (`struct
    point`, `point_t`, a typedef of a typedef), in first use order, with its Mojo name."""

    def __init__(self, functions: dict[str, c_unit.Function]):
        self.by_key: dict[int, dict] = {}  # key: {"spellings": [...], "tag", "fields"}
        self.key_of: dict[str, int] = {}
        for fn in functions.values():
            for s in fn.structs():
                tag, key = fn.tags[s["struct"]]
                entry = self.by_key.setdefault(key, {"spellings": [], "tag": tag, "fields": s["fields"]})
                if s["struct"] not in entry["spellings"]:
                    entry["spellings"].append(s["struct"])
                self.key_of[s["struct"]] = key
        taken = set(functions) | FFI_NAMES | TAKEN
        self.mojo: dict[int, str] = {}
        for key, entry in self.by_key.items():
            first = entry["spellings"][0].removeprefix("struct ").strip()
            self.mojo[key] = _mojo_name(first, taken | set(self.mojo.values()))

    def name(self, spelling: str) -> str:
        return self.mojo[self.key_of[spelling]]

    def c_definitions(self) -> str:
        """Each struct defined once, its other spellings typedefs of it: as the original names it."""
        out = []
        for entry in self.by_key.values():
            fields = "".join(f"    {t} {name};\n" for name, t in entry["fields"])
            spellings = entry["spellings"]
            tagged = [sp for sp in spellings if sp.startswith("struct ")]
            names = [sp for sp in spellings if not sp.startswith("struct ")]
            if tagged or entry["tag"]:
                tag = tagged[0] if tagged else f"struct {entry['tag']}"
                text = f"{tag} {{\n{fields}}};\n" + "".join(f"typedef {tag} {n};\n" for n in names)
            else:
                text = f"typedef struct {{\n{fields}}} {names[0]};\n" + "".join(f"typedef {names[0]} {n};\n" for n in names[1:])
            out.append("\n" + text)
        return "".join(out)


def mojo_param(p: dict, structs: Structs) -> str:
    kind = p["kind"]
    if kind == "scalar":
        return MOJO_SCALARS[p["type"]]
    if kind == "string":
        return f"ImmPointer[c_char, {IMM}]"
    if kind == "buffer":
        return f"ImmPointer[{_element(p['type'])}, {IMM}]" if p["const"] else f"MutPointer[{_element(p['type'])}, {MUT}]"
    if kind == "out":
        return f"MutPointer[{MOJO_SCALARS[p['type']]}, {MUT}]"
    if kind == "struct":
        return structs.name(p["struct"])
    raise CBridgeFailed(f"no Mojo type for a parameter of kind {kind}")


def mojo_result(r: dict, structs: Structs) -> str | None:
    kind = r["kind"]
    if kind == "void":
        return None
    if kind == "scalar":
        return MOJO_SCALARS[r["type"]]
    if kind == "string":  # NULL is None
        return f"Optional[ImmPointer[c_char, {IMM}]]"
    if kind == "struct":
        return structs.name(r["struct"])
    raise CBridgeFailed(f"no Mojo type for a result of kind {kind}")


# The types a stub's signature may spell: a parameter so named would hide one from the rest of it.
SIGNATURE_TYPES = {"Optional", "ImmPointer", "MutPointer", "c_char", "UInt8"} | set(MOJO_SCALARS.values())


def stub(fn: c_unit.Function, structs: Structs, name: str) -> str:
    seen: set[str] = TAKEN | FFI_NAMES | SIGNATURE_TYPES | set(structs.mojo.values())
    params = []
    for p in fn.params:
        arg = _mojo_name(p["name"], seen)
        seen.add(arg)
        params.append(f"{arg}: {mojo_param(p, structs)}")
    result = mojo_result(fn.returns, structs)
    head = f'@export("{fn.name}")\ndef {name}({", ".join(params)}) abi("C")' + (f" -> {result}" if result else "") + ":\n"
    return head + f'    abort("NotImplementedError: {fn.name} {STUB_MARK}")\n'


def port_template(source_name: str, functions: dict[str, c_unit.Function]) -> str:
    """`port.mojo`: the imports, a Mojo struct per C struct (fields in C order), a stub per function."""
    structs = Structs(functions)
    names: dict[str, str] = {}
    for fn in functions:  # a keyword, or `abort`: renamed in Mojo, exported under the C name all the same
        names[fn] = _mojo_name(fn, TAKEN | FFI_NAMES | set(structs.mojo.values()) | set(names.values()) | (set(functions) - {fn}))
    used = set()
    for fn in functions.values():
        used.update(mojo_param(p, structs) for p in fn.params)
        used.add(mojo_result(fn.returns, structs) or "")
        for entry in structs.by_key.values():
            used.update(MOJO_SCALARS[t] for _, t in entry["fields"])
    text = " ".join(used)
    ffi = sorted(n for n in FFI_NAMES | {"c_char"} if re.search(rf"\b{n}\b", text))
    out = [f"# A port of {source_name}: each function is exported under the original's C name, with the C\n"
           "# calling convention. A C host runs no Mojo main(), so Mojo's runtime is not started: a function\n"
           "# that needs it (its thread pool, async tasks) calls `initialize_runtime()` (std.runtime) first.\n"
           "# An `abi(\"C\")` function cannot raise: report errors as the original does (a return code, errno).\n"]
    if ffi:
        out.append(f"from std.ffi import {', '.join(ffi)}\n")
    out.append("from std.os import abort\n")
    for key, entry in structs.by_key.items():
        seen: set[str] = set()
        fields = ""
        for fname, t in entry["fields"]:
            f = _mojo_name(fname, seen)
            seen.add(f)
            fields += f"    var {f}: {MOJO_SCALARS[t]}\n"
        spelled = ", ".join(f"`{sp}`" for sp in entry["spellings"])
        out.append(f"\n\n# C's {spelled}: the same fields in the same order.\n@fieldwise_init\n"
                   f"struct {structs.mojo[key]}(TrivialRegisterPassable):\n{fields}")
    for name, fn in functions.items():
        out.append("\n\n" + stub(fn, structs, names[name]))
    return "".join(out)


def select(source: Path, functions: list[str] | None) -> tuple[c_unit.Unit, dict[str, c_unit.Function], dict[str, str]]:
    """The unit, the functions to bridge, and the ones left out with why (refused by v1, or by
    `analyze`). A unit `analyze` blocks is refused whole."""
    from mojo_anything import analyze

    try:
        unit = c_unit.read_unit(source)
    except c_unit.CUnitError as e:
        raise CBridgeFailed(str(e)) from None
    try:
        report = analyze.analyze_unit(str(source), functions, matrix={})
    except analyze.AnalyzeFailed as e:
        raise CBridgeFailed(f"analyze could not judge {source}: {e}") from None
    if report["verdict"] == analyze.BLOCKED:
        raise CBridgeFailed(f"analyze: {source} is not portable today:\n" + "\n".join(analyze.render(report).splitlines()[1:]))
    wanted = list(functions) if functions else list(unit.functions) + list(unit.refused)
    left_out = {n: why for n, why in report["left_out"].items() if n in wanted}
    unknown = [n for n in wanted if n not in unit.functions and n not in unit.refused]
    if unknown:
        raise CBridgeFailed(f"{source.name} defines no exported function {', '.join(unknown)}")
    if "main" in wanted and "main" in unit.functions:  # a program's entry point: a library exports no main
        left_out["main"] = "the program's entry point: a library exports no main"
    chosen = {n: unit.functions[n] for n in wanted if n in unit.functions and n not in left_out}
    if functions:
        lost = {n: left_out.get(n) or unit.refused.get(n) for n in functions if n not in chosen}
        if lost:
            raise CBridgeFailed("cannot bridge the functions asked for: " + "; ".join(f"{n}: {why}" for n, why in lost.items()))
    if not chosen:
        raise CBridgeFailed(f"nothing to bridge in {source.name}: " + ("; ".join(f"{n}: {w}" for n, w in {**unit.refused, **left_out}.items())
                                                                      or "it defines no function with external linkage"))
    return unit, chosen, {**{n: w for n, w in unit.refused.items() if n in wanted}, **left_out}


def new(target: str, out: Path, *, functions: list[str] | None = None) -> dict:
    """Write `out/port.mojo`'s stubs, unless it exists (never overwritten)."""
    source = Path(target).resolve()
    if not source.is_file():
        raise CBridgeFailed(f"{target} is not a file")
    _, chosen, skipped = select(source, functions)
    out = Path(out)
    port = out / PORT_FILE
    kept = port.exists()
    if not kept:
        out.mkdir(parents=True, exist_ok=True)
        port.write_text(port_template(source.name, chosen))
    return {"kept_port": kept, "functions": list(chosen), "skipped": skipped}


# ---------------------------------------------------------------------------------------------
# The header
# ---------------------------------------------------------------------------------------------


def _c_param(p: dict) -> str:
    kind, name = p["kind"], p["name"]
    if kind == "scalar":
        return f"{p['type']} {name}"
    if kind == "string":
        return f"const char *{name}"
    if kind == "buffer":
        return f"{'const ' if p['const'] else ''}{p['type']} *{name}"
    if kind == "out":
        return f"{p['type']} *{name}"
    return f"{p['struct']} {name}"


def _c_result(r: dict) -> str:
    return {"void": "void", "string": "const char *"}.get(r["kind"]) or r.get("type") or r["struct"]


def prototype(fn: c_unit.Function) -> str:
    result = _c_result(fn.returns)
    params = ", ".join(_c_param(p) for p in fn.params) or "void"
    return f"{result}{'' if result.endswith('*') else ' '}{fn.name}({params});"


def _includes(functions: dict[str, c_unit.Function]) -> list[str]:
    types = {p.get("type") for fn in functions.values() for p in [*fn.params, fn.returns]}
    types |= {t for fn in functions.values() for s in fn.structs() for _, t in s["fields"]}
    out = ["<stdbool.h>", "<stddef.h>", "<stdint.h>"]
    if "ssize_t" in types:
        out.append("<sys/types.h>")
    return [f"#include {h}" for h in out]


HEADER_MARK = "/* Generated by mojo-anything's bridge"


def header(source_name: str, functions: dict[str, c_unit.Function]) -> tuple[str, str]:
    """The header, and its prototypes alone (what `check_header` compares with the original's)."""
    guard = "MOJO_ANYTHING_" + re.sub(r"\W", "_", Path(source_name).stem).upper() + "_H"
    protos = "\n".join(prototype(fn) for fn in functions.values()) + "\n"
    structs = Structs(functions).c_definitions()
    text = (f"{HEADER_MARK} from {source_name}'s declarations: the functions the\n"
            f"   Mojo port exports. Regenerated by each build; do not edit. Only these: the original's\n"
            f"   globals, macros and enums are not part of a port. */\n"
            f"#ifndef {guard}\n#define {guard}\n\n" + "\n".join(_includes(functions)) + "\n\n"
            "#ifdef __cplusplus\nextern \"C\" {\n#endif\n" + structs + "\n" + protos
            + "\n#ifdef __cplusplus\n}\n#endif\n\n#endif\n")
    return text, protos


def check_header(source: Path, text: str, protos: str, functions: dict[str, c_unit.Function]) -> None:
    """The header compiles on its own, and its prototypes are the original's: with the original's
    source (its own declarations and structs) in the same translation unit, a prototype that
    differs is a conflicting declaration (the source first: a feature-test macro it defines comes
    before any system header). Alone, it is compiled with CFLAGS and as C99 too: a host's
    standard need not be the unit's."""
    with tempfile.TemporaryDirectory(prefix="mojo-anything-header-") as scratch:
        alone = Path(scratch) / "alone.c"
        alone.write_text(f'#include "{Path(scratch) / "port.h"}"\n')
        (Path(scratch) / "port.h").write_text(text)
        both = Path(scratch) / "both.c"
        both.write_text(f'#include "{source}"\n' + "\n".join(_includes(functions)) + "\n" + protos)
        for unit, extra, what in ((alone, [], "the generated header does not compile on its own"),
                                  (alone, ["-std=c99"], "the generated header does not compile as C99"),
                                  (both, [], f"the generated header's prototypes differ from {source.name}'s declarations")):
            run = subprocess.run([*c_unit.compiler(), *c_unit.cflags(), *extra, "-fsyntax-only", "-iquote", str(source.parent), str(unit)],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=c_unit.COMPILE_TIMEOUT)
            if run.returncode != 0:
                raise CBridgeFailed(f"{what}:\n{(run.stdout + run.stderr).strip()[:3000]}")


def library_name(stem: str) -> str:
    return f"lib{stem}.dylib" if sys.platform == "darwin" else f"lib{stem}.so"


def build(port_dir: Path, target: str, into: Path, *, mojo: str | None = None) -> dict:
    """Build the port into `into`: `lib<unit>.so` and `<unit>.h` for the functions it exports."""
    from mojo_anything import c_port
    from mojo_anything.diff import DiffFailed

    port_dir, into, source = Path(port_dir).resolve(), Path(into).resolve(), Path(target).resolve()
    if not source.is_file() or source.suffix.lower() != ".c":
        raise CBridgeFailed(f"--target {target} is not a C source file (the unit the port replaces)")
    if into == port_dir or port_dir in into.parents:
        raise CBridgeFailed(f"--into {into} is inside the port folder, which holds only .mojo files (diff and gate refuse anything else)")
    if into == source.parent:
        raise CBridgeFailed(f"--into {into} is the unit's own folder: the generated {source.stem}.h would replace the original's header")
    header_path = into / f"{source.stem}.h"
    if header_path.exists() and not header_path.read_text(errors="replace").startswith(HEADER_MARK):
        raise CBridgeFailed(f"{header_path} exists and is not a header bridge generated: build into another folder")
    try:
        unit = c_unit.read_unit(source)
        c_port.check_folder(port_dir)
        with tempfile.TemporaryDirectory(prefix="mojo-anything-cbuild-") as scratch:
            built, warnings = c_port.build(port_dir, Path(scratch), mojo=mojo)
            exports = c_unit.exported_functions(built)
            if exports is None:
                raise CBridgeFailed("no `nm` to list what the library exports (the header names only those)")
            ported = {n: fn for n, fn in unit.functions.items() if n in exports}
            if not ported:
                raise CBridgeFailed(f"{PORT_FILE} exports none of {source.name}'s functions ({', '.join(unit.functions) or 'none'})")
            text, protos = header(source.name, ported)
            check_header(source, text, protos, ported)
            into.mkdir(parents=True, exist_ok=True)
            library = into / library_name(source.stem)
            tmp = library.with_name(library.name + ".tmp")
            shutil.copyfile(built, tmp)
            if sys.platform == "darwin":
                _darwin_install_name(tmp, library.name)
            header_tmp = header_path.with_name(header_path.name + ".tmp")
            header_tmp.write_text(text)
            os.replace(tmp, library)  # both written first: the library and header change together
            os.replace(header_tmp, header_path)
    except (c_unit.CUnitError, DiffFailed) as e:
        raise CBridgeFailed(str(e)) from None
    refused = sorted(n for n in exports if n in unit.refused)
    warnings = list(warnings) + [f"{n}: exported, but left out of the header: {unit.refused[n]}" for n in refused]
    return {"library": library, "header": header_path, "functions": sorted(ported),
            "not_ported": sorted(n for n in unit.functions if n not in ported and n != "main"), "warnings": warnings}


def _darwin_install_name(library: Path, name: str) -> None:
    """The dylib's install name `@rpath/<name>`, not the scratch path it was built at, and its
    ad-hoc signature redone (changing a load command invalidates it on arm64)."""
    for cmd in (["install_name_tool", "-id", f"@rpath/{name}", str(library)], ["codesign", "--force", "-s", "-", str(library)]):
        if shutil.which(cmd[0]) is None:
            raise CBridgeFailed(f"no `{cmd[0]}` to set the library's install name (Xcode's command line tools)")
        run = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if run.returncode != 0:
            raise CBridgeFailed(f"{cmd[0]} failed on the library:\n{(run.stdout + run.stderr).strip()[:2000]}")
