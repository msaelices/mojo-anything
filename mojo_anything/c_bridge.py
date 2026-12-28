"""`bridge` for a C unit (#18): the port's stubs, and the library and header a C host links.

A C unit's port is `port.mojo` with one `@export("name") def name(...) abi("C")` per function.
`new` writes it, typed from the original's declarations (the v1 types, `c_unit`), each stub
aborting with "is not ported yet". `build` compiles it with `mojo build --emit shared-lib` into a
folder outside the port's (which holds only `.mojo` files: `c_port.check_folder`) and writes the C
header Mojo does not emit, generated from the original's declarations of the functions the
library exports; the C compiler checks each prototype against the original's.

No `initialize_runtime()` in the stubs: a C host runs no Mojo `main()`, so a function that uses
the runtime's thread pool (`parallelize`) calls it first; most ports need none, and one that
forgets crashes under `diff`, whose worker is a C host too.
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
# Words a Mojo argument cannot be named: a C parameter so named gets a trailing `_`.
MOJO_RESERVED = {
    "alias", "and", "as", "async", "await", "borrowed", "break", "case", "comptime", "continue", "def", "deinit", "del",
    "elif", "else", "except", "False", "finally", "fn", "for", "from", "global", "if", "imm", "import", "in", "inout",
    "is", "lambda", "let", "match", "mut", "None", "nonlocal", "not", "or", "out", "owned", "pass", "raise", "raises",
    "read", "ref", "return", "Self", "self", "struct", "trait", "True", "try", "var", "while", "with", "yield",
}
IMM = "ImmUnsafeUntrackedOrigin"
MUT = "MutUnsafeUntrackedOrigin"


class CBridgeFailed(Exception):
    pass


def _arg(name: str) -> str:
    return f"{name}_" if name in MOJO_RESERVED else name


def _struct_name(spelling: str) -> str:
    return spelling.removeprefix("struct ").strip()


def _element(type_name: str) -> str:
    return "UInt8" if type_name == "void" else MOJO_SCALARS[type_name]


def mojo_param(p: dict) -> str:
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
        return _struct_name(p["struct"])
    raise CBridgeFailed(f"no Mojo type for a parameter of kind {kind}")


def mojo_result(r: dict) -> str | None:
    kind = r["kind"]
    if kind == "void":
        return None
    if kind == "scalar":
        return MOJO_SCALARS[r["type"]]
    if kind == "string":  # NULL is None
        return f"Optional[ImmPointer[c_char, {IMM}]]"
    if kind == "struct":
        return _struct_name(r["struct"])
    raise CBridgeFailed(f"no Mojo type for a result of kind {kind}")


def _structs(functions: dict[str, c_unit.Function]) -> dict[str, dict]:
    """Every struct the functions pass or return, by its C spelling, in first use order."""
    found: dict[str, dict] = {}
    for fn in functions.values():
        for s in fn.structs():
            found.setdefault(s["struct"], s)
    return found


def stub(fn: c_unit.Function) -> str:
    params = ", ".join(f"{_arg(p['name'])}: {mojo_param(p)}" for p in fn.params)
    result = mojo_result(fn.returns)
    head = f'@export("{fn.name}")\ndef {fn.name}({params}) abi("C")' + (f" -> {result}" if result else "") + ":\n"
    return head + f'    abort("NotImplementedError: {fn.name} {STUB_MARK}")\n'


def port_template(source_name: str, functions: dict[str, c_unit.Function]) -> str:
    """`port.mojo`: the imports, a Mojo struct per C struct (fields in C order), a stub per function."""
    structs = _structs(functions)
    clash = {_struct_name(s) for s in structs} & set(functions)
    if clash:
        raise CBridgeFailed(f"a struct and a function share the name {', '.join(sorted(clash))}: Mojo has one namespace for both")
    used = set()
    for fn in functions.values():
        used.update(mojo_param(p) for p in fn.params)
        used.add(mojo_result(fn.returns) or "")
        for s in fn.structs():
            used.update(MOJO_SCALARS[t] for _, t in s["fields"])
    text = " ".join(used)
    ffi = sorted(n for n in FFI_NAMES | {"c_char"} if re.search(rf"\b{n}\b", text))
    out = [f"# A port of {source_name}: each function is exported under the original's C name, with the C\n"
           "# calling convention. A C host runs no Mojo main(): a function that uses the runtime's thread\n"
           "# pool (parallelize) calls `initialize_runtime()` (std.runtime) first. An `abi(\"C\")` function\n"
           "# cannot raise: report errors as the original does (a return code, errno).\n"]
    if ffi:
        out.append(f"from std.ffi import {', '.join(ffi)}\n")
    out.append("from std.os import abort\n")
    for spelling, s in structs.items():
        fields = "".join(f"    var {_arg(name)}: {MOJO_SCALARS[t]}\n" for name, t in s["fields"])
        out.append(f"\n\n# C's `{spelling}`: the same fields in the same order.\n@fieldwise_init\n"
                   f"struct {_struct_name(spelling)}(TrivialRegisterPassable):\n{fields}")
    for fn in functions.values():
        out.append("\n\n" + stub(fn))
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


def _struct_definition(spelling: str, s: dict, tag: str | None) -> str:
    """As the original spells it: `struct point {...};`, or a typedef, of a tagged struct or not."""
    fields = "".join(f"    {t} {name};\n" for name, t in s["fields"])
    if spelling.startswith("struct "):
        return f"{spelling} {{\n{fields}}};\n"
    return f"typedef struct {tag + ' ' if tag else ''}{{\n{fields}}} {spelling};\n"


def _includes(functions: dict[str, c_unit.Function]) -> list[str]:
    types = {p.get("type") for fn in functions.values() for p in [*fn.params, fn.returns]}
    types |= {t for fn in functions.values() for s in fn.structs() for _, t in s["fields"]}
    out = ["<stdbool.h>", "<stddef.h>", "<stdint.h>"]
    if "ssize_t" in types:
        out.append("<sys/types.h>")
    return [f"#include {h}" for h in out]


def header(source_name: str, functions: dict[str, c_unit.Function]) -> tuple[str, str]:
    """The header, and its prototypes alone (what `check_header` compares with the original's)."""
    guard = "MOJO_ANYTHING_" + re.sub(r"\W", "_", Path(source_name).stem).upper() + "_H"
    protos = "\n".join(prototype(fn) for fn in functions.values()) + "\n"
    tags = {sp: tag for fn in functions.values() for sp, tag in fn.tags.items()}
    structs = "".join("\n" + _struct_definition(sp, s, tags.get(sp)) for sp, s in _structs(functions).items())
    text = (f"/* Generated by mojo-anything's bridge from {source_name}'s declarations: the functions the\n"
            f"   Mojo port exports. Regenerated by each build; do not edit. */\n"
            f"#ifndef {guard}\n#define {guard}\n\n" + "\n".join(_includes(functions)) + "\n\n"
            "#ifdef __cplusplus\nextern \"C\" {\n#endif\n" + structs + "\n" + protos
            + "\n#ifdef __cplusplus\n}\n#endif\n\n#endif\n")
    return text, protos


def check_header(source: Path, text: str, protos: str, functions: dict[str, c_unit.Function]) -> None:
    """The header compiles on its own, and its prototypes are the original's: with the original's
    source (its own declarations and structs) in the same translation unit, a prototype that
    differs is a conflicting declaration."""
    with tempfile.TemporaryDirectory(prefix="mojo-anything-header-") as scratch:
        alone = Path(scratch) / "alone.c"
        alone.write_text(f'#include "{Path(scratch) / "port.h"}"\n')
        (Path(scratch) / "port.h").write_text(text)
        both = Path(scratch) / "both.c"
        both.write_text("\n".join(_includes(functions)) + f'\n#include "{source}"\n' + protos)
        for unit, what in ((alone, "the generated header does not compile on its own"),
                           (both, f"the generated header's prototypes differ from {source.name}'s declarations")):
            run = subprocess.run([*c_unit.compiler(), *c_unit.cflags(), "-fsyntax-only", "-iquote", str(source.parent), str(unit)],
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
            if sys.platform == "darwin" and shutil.which("install_name_tool"):
                subprocess.run(["install_name_tool", "-id", f"@rpath/{library.name}", str(tmp)], check=False, capture_output=True)
            os.replace(tmp, library)
    except (c_unit.CUnitError, DiffFailed) as e:
        raise CBridgeFailed(str(e)) from None
    header_path = into / f"{source.stem}.h"
    header_path.write_text(text)
    refused = sorted(n for n in exports if n in unit.refused)
    warnings = list(warnings) + [f"{n}: exported, but left out of the header: {unit.refused[n]}" for n in refused]
    return {"library": library, "header": header_path, "functions": sorted(ported),
            "not_ported": sorted(n for n in unit.functions if n not in ported), "warnings": warnings}
