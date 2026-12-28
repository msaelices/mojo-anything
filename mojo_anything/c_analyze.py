"""`analyze` on a C unit (#20): can each exported function of a `.c` file be ported, and what
to port with care.

There is no fallback to C inside a port, as there is to Python for a Python unit (DECISIONS.md
S3): the verdict is `portable` or `not portable today`. A function is refused, at its line, when:

- `record` cannot call it: the types `c_unit` refuses (varargs, arrays, unions, callbacks, a
  pointer result, a buffer without its length, a struct whose layout is not its fields in order);
- it keeps state between calls: it writes a file-scope variable or one declared `static` inside it
  (a recording calls each function from the state at load, so a port that forgets that state
  between calls matches it), or calls a function of the unit that does;
- it jumps with `setjmp`/`longjmp`, or the unit holds inline assembly;
- it calls a function neither the unit nor the C library defines: the port has no C to call, so
  it must port that code too;
- its definition comes from a macro (no line of the source defines it).

A function-like macro in a header of the unit's own is API a port cannot export (only functions
cross): it blocks the unit. The rest are risks, each with what to watch: `%` and `/` (C truncates;
Mojo's `%` on ints floors), shifts, reading a file-scope variable, and C library calls whose edge
cases a port must copy (`strtol`, `toupper`, `printf`, ...). The traps are in
skills/mojo-anything/languages/c.md.
"""

from __future__ import annotations

import re
from pathlib import Path

from mojo_anything import c_unit

SETJMP = {"setjmp", "longjmp", "_setjmp", "_longjmp", "sigsetjmp", "siglongjmp", "__builtin_setjmp", "__builtin_longjmp"}
# C library calls whose edges a port must copy: each with what to watch.
LIBC_EDGES = {
    **{f: "parses as C does: leading space, a sign alone (`\"-\"`), base 0 (`0x`, `0` octal), overflow to the type's limit with errno ERANGE"
       for f in ("strtol", "strtoul", "strtoll", "strtoull", "strtoimax", "strtoumax")},
    **{f: "parses as C does: leading space, a sign, digits up to the first other byte; out of range is undefined in C"
       for f in ("atoi", "atol", "atoll")},
    **{f: "parses as C does: `inf`, `nan`, hex floats, a sign alone (`\"-\"`), rounding to the nearest double, errno ERANGE"
       for f in ("strtod", "strtof", "atof")},
    **{f: "takes an int: a negative `char` (above 127, where char is signed) is undefined in C, and only the C locale is recorded"
       for f in ("toupper", "tolower", "isalpha", "isdigit", "isalnum", "isspace", "isupper", "islower", "ispunct",
                 "isprint", "isxdigit", "iscntrl", "isgraph")},
    **{f: "formats as C does: `%g`, `%e`, padding and precision; Mojo's own formatting of floats differs"
       for f in ("printf", "sprintf", "snprintf", "fprintf", "puts", "putchar", "fputs")},
    "memcpy": "overlapping source and destination are undefined: `memmove` is the defined one",
    "rand": "the C library's sequence: a recording of it is unstable, and record leaves such a function out",
}


def _defined_here(coord, source: Path) -> bool:
    return coord is not None and Path(coord.file).resolve() == source


def _libc_header(coord) -> bool:
    return coord is not None and Path(coord.file).resolve().is_relative_to(c_unit.HEADERS.resolve())


def _own_headers(source: Path) -> list[Path]:
    """The headers of the unit's own it includes (the fingerprint's files but the source)."""
    files = c_unit.fingerprint(source)["files"]
    return [(source.parent / name).resolve() for name in files if (source.parent / name).resolve() != source]


def _target(node):
    """The variable an assignment, `++`/`--` or `&` reaches: `x`, `x[i]`, `x.f`, `x->f`'s `x`."""
    from pycparser import c_ast

    while isinstance(node, (c_ast.ArrayRef, c_ast.StructRef)):
        node = node.name
    return node.name if isinstance(node, c_ast.ID) else None


class _Body:
    """What a function's body does: calls, writes, reads, static locals, operators."""

    def __init__(self, node):
        from pycparser import c_ast

        self.calls: list[tuple[str, int]] = []
        self.writes: list[tuple[str, int]] = []
        self.reads: list[tuple[str, int]] = []
        self.statics: list[tuple[str, int]] = []
        self.ops: list[tuple[str, int]] = []
        locals_: set[str] = {p.name for p in ((node.decl.type.args.params if node.decl.type.args else []) or []) if getattr(p, "name", None)}
        self._locals = locals_

        def line(n) -> int:
            return n.coord.line if n.coord else 0

        def visit(n) -> None:
            if isinstance(n, c_ast.Decl) and n.name:
                if "static" in (n.storage or []) and not isinstance(n.type, c_ast.FuncDecl):
                    self.statics.append((n.name, line(n)))
                locals_.add(n.name)
            elif isinstance(n, c_ast.FuncCall) and isinstance(n.name, c_ast.ID):
                self.calls.append((n.name.name, line(n)))
                for a in (n.args.exprs if n.args else []):
                    visit(a)
                return
            elif isinstance(n, c_ast.Assignment):
                target = _target(n.lvalue)
                if target:
                    self.writes.append((target, line(n)))
            elif isinstance(n, c_ast.UnaryOp) and n.op in ("++", "--", "p++", "p--", "&"):
                target = _target(n.expr)
                if target:
                    self.writes.append((target, line(n)))
            elif isinstance(n, c_ast.BinaryOp) and n.op in ("%", "/", "<<", ">>"):
                self.ops.append((n.op, line(n)))
            elif isinstance(n, c_ast.ID):
                self.reads.append((n.name, line(n)))
            for _, child in n.children():
                visit(child)

        visit(node.body)


def analyze_c(path: Path, functions: list[str] | None, report: dict) -> dict:
    """Fill `report` (analyze's shape) for the C unit at `path`."""
    from pycparser import c_ast, c_parser

    from mojo_anything.analyze import BLOCKED, _merge, _verdict

    source = path.resolve()
    name = path.name

    def finding(kind: str, what: str, why: str, line: int, function: str | None = None, file: str | None = None) -> dict:
        return {"kind": kind, "what": what, "why": why, "path": file or name, "line": line, "function": function}

    def refuse(line: int, what: str, why: str) -> dict:
        report["findings"].append(finding("blocks", what, why, line) | {"lines": [line], "functions": []})
        report["verdict"] = BLOCKED
        return report

    if not source.is_file():
        from mojo_anything.analyze import AnalyzeFailed

        raise AnalyzeFailed(f"{path} does not exist")
    text = source.read_text(errors="replace")
    for i, line in enumerate(text.splitlines(), 1):
        if re.search(r"\b(__asm__|__asm|asm)\b\s*(volatile\b|__volatile__\b)?\s*(\(|\{)", line):
            return refuse(i, "asm", "inline assembly: code for one target, with no Mojo form a check can verify")
    try:
        unit = c_unit.read_unit(source)
        headers = _own_headers(source)
        missing = c_unit.undefined_symbols(source)  # what the linker finds in neither the unit nor libc and libm
        tree = c_parser.CParser().parse(c_unit.preprocess(source), filename=str(source))
    except c_unit.CUnitError as e:
        return refuse(0, "read", str(e))

    unit_level: list[dict] = []
    for header in headers:
        for i, line in enumerate(header.read_text(errors="replace").splitlines(), 1):
            m = re.match(r"\s*#\s*define\s+(\w+)\(", line)
            if m:
                unit_level.append(finding("blocks", "macro", f"`{m.group(1)}` is a function-like macro in the unit's header: callers use it as"
                                          " API, and a port exports functions only (port its callers' use, or make it a function)",
                                          i, file=str(header.relative_to(source.parent))))

    globals_: dict[str, tuple[bool, int]] = {}  # file-scope variables: (const, line)
    defs: dict[str, object] = {}  # every function defined in the source, static ones too
    for node in tree.ext:
        if isinstance(node, c_ast.Decl) and node.name and not isinstance(node.type, c_ast.FuncDecl):
            if _defined_here(node.coord, source) or not _libc_header(node.coord):
                t = node.type
                while isinstance(t, c_ast.ArrayDecl):  # an array's constness is its elements'
                    t = t.type
                const = "const" in (getattr(t, "quals", None) or []) and not isinstance(t, c_ast.PtrDecl)
                globals_[node.name] = (const, node.coord.line if node.coord else 0)
        elif isinstance(node, c_ast.FuncDef) and _defined_here(node.decl.coord, source):
            defs[node.decl.name] = node
    lines = text.splitlines()
    bodies = {n: _Body(node) for n, node in defs.items()}

    def keeps_state(fn: str, seen: set[str]) -> tuple[str, int] | None:
        """The first write to a file-scope variable or static local, in `fn` or what it calls."""
        if fn in seen or fn not in bodies:
            return None
        seen.add(fn)
        body = bodies[fn]
        if body.statics:
            return f"`{body.statics[0][0]}`, declared static inside {fn}", body.statics[0][1]
        for var, line in body.writes:
            if var in globals_ and var not in body._locals:
                return f"`{var}`, a file-scope variable", line
        for callee, at in body.calls:
            got = keeps_state(callee, seen)
            if got:
                return f"{got[0]} (through `{callee}`)", at
        return None

    per_function: dict[str, list[dict]] = {}
    exported = [n for n, node in defs.items() if "static" not in (node.decl.storage or [])
                and not ("inline" in (node.decl.funcspec or []) and "extern" not in (node.decl.storage or []))]
    for fn in exported:
        node = defs[fn]
        line = node.decl.coord.line if node.decl.coord else 0
        out: list[dict] = []
        if fn in unit.refused:
            why = re.sub(rf"^{re.escape(fn)}( \(line \d+\))?: ", "", unit.refused[fn])
            out.append(finding("blocks", "signature", f"record cannot call it: {why}", line, fn))
        if not (0 < line <= len(lines)) or not re.search(rf"\b{re.escape(fn)}\s*\(", lines[line - 1]):
            out.append(finding("blocks", "macro", "defined by a macro: no line of the source spells its definition", line, fn))
        state = keeps_state(fn, set())
        if state:
            out.append(finding("blocks", "state", f"writes {state[0]}: it keeps state between calls, which a recording (each call"
                               " from the state at load) does not show", state[1], fn))
        body = bodies[fn]
        for callee, at in body.calls:
            if callee in SETJMP:
                out.append(finding("blocks", "setjmp", f"`{callee}`: a jump across calls Mojo has no form of", at, fn))
            elif callee in body._locals:  # a parameter (a function pointer): the signature says so
                continue
            elif callee in missing:
                out.append(finding("blocks", "dependency", f"calls `{callee}`, defined outside the unit and the C library: a port has no C"
                                   " to fall back to, so that code is ported too (or the unit grows to hold it)", at, fn))
            elif callee in LIBC_EDGES and callee not in defs:
                out.append(finding("risk", "libc", f"`{callee}` {LIBC_EDGES[callee]}", at, fn))
        for var, at in body.reads:
            if var in globals_ and var not in body._locals and not globals_[var][0] and not state:
                out.append(finding("risk", "global", f"reads `{var}`, a file-scope variable nothing writes: port it as a constant", at, fn))
        for op, at in body.ops:
            why = {"%": "C's `%` truncates toward zero (`-7 % 2` is -1); Mojo's `%` on ints floors (1); its `/` on sized ints truncates, so C's is `a - (a / b) * b`",
                   "/": "on integers, a division by zero, or INT_MIN / -1, is undefined in C: the recording holds what the compiler made of it",
                   "<<": "a shift by the width or more is undefined in C and in Mojo (an arbitrary value), and of a negative value in C",
                   ">>": "a right shift of a negative value is implementation-defined in C (arithmetic with gcc and clang)"}[op]
            out.append(finding("risk", op, why, at, fn))
        per_function[fn] = out

    wanted = functions or None
    if wanted:
        unknown = [n for n in wanted if n not in per_function]
        if unknown:
            for n in unknown:
                why = "static: not exported, so nothing calls it from outside" if n in defs else f"no function with external linkage named {n} in {name}"
                refuse(0, "functions", why)
            return report
    chosen = set(wanted or per_function)
    for fn in sorted(per_function):
        verdict = _verdict(per_function[fn])
        line = defs[fn].decl.coord.line if defs[fn].decl.coord else 0
        report["functions"][fn] = {"verdict": verdict, "line": line}
        if not wanted and verdict == BLOCKED:
            first = next(f for f in per_function[fn] if f["kind"] == "blocks")
            report["left_out"][fn] = f"{first['path']}:{first['line']}: {first['what']}: {first['why']}"
            chosen.discard(fn)
    if chosen:
        report["findings"] = _merge(unit_level + [f for fn in sorted(chosen) for f in per_function[fn]])
    else:
        report["findings"] = _merge(unit_level + [f for fn in sorted(per_function) for f in per_function[fn]])
        report["left_out"] = {}
        if not report["findings"]:
            report["findings"] = _merge([finding("blocks", "functions", f"{name} defines no function with external linkage to port", 0)])
    report["verdict"] = _verdict(report["findings"]) if chosen else BLOCKED
    report["ported"] = sorted(chosen)
    return report
