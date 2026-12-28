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

import os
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
    "rand": "a port must reproduce this C library's `rand` sequence exactly (seeded by `srand`); unseeded, record leaves the function out",
    "srand": "seeds this C library's `rand`, whose sequence a port must reproduce exactly",
}


def _file(coord, source: Path) -> Path | None:
    """The file a declaration comes from, as the preprocessor's line markers name it (relative
    names, `#line` ones included, against the unit's folder)."""
    if coord is None or not coord.file:
        return None
    return (source.parent / coord.file).resolve()


def _libc_header(coord, source: Path) -> bool:
    f = _file(coord, source)
    return f is not None and f.is_relative_to(c_unit.HEADERS.resolve())


def _strip_comments(text: str) -> str:
    """The source with comments and string and character literals blanked, newlines kept."""
    def blank(m: re.Match) -> str:
        return re.sub(r"[^\n]", " ", m.group(0))

    return re.sub(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', blank, text, flags=re.S)


def _function_macros(header: Path, source: Path) -> list[tuple[str, int]]:
    """The function-like macros a header defines, as the preprocessor sees it (`#if 0`, comments
    and include guards respected), each with its line."""
    run = c_unit._run([*c_unit.compiler(), "-E", "-dM", "-nostdinc", "-I", str(c_unit.HEADERS), "-iquote", str(source.parent),
                       *c_unit._preprocessor_flags(c_unit.cflags()), str(header)], "the C preprocessor")
    live = set(re.findall(r"^#define (\w+)\(", run.stdout, re.M)) if run.returncode == 0 else None
    out = []
    for i, line in enumerate(_strip_comments(header.read_text(errors="replace")).splitlines(), 1):
        m = re.match(r"\s*#\s*define\s+(\w+)\(", line)
        if m and (live is None or m.group(1) in live):
            out.append((m.group(1), i))
    return out


def _own_headers(source: Path) -> list[Path]:
    """The headers of the unit's own it includes (the fingerprint's files but the source)."""
    files = c_unit.fingerprint(source)["files"]
    return [(source.parent / name).resolve() for name in files if (source.parent / name).resolve() != source]


def _names(node) -> list[str]:
    """Every name in an expression: what an assignment through it (`*p`, `x[i]`, `p->f`,
    `*(p + 1)`) may reach. Indexes count too: a write is assumed wherever a name is."""
    from pycparser import c_ast

    found = []

    def walk(n) -> None:
        if isinstance(n, c_ast.ID):
            found.append(n.name)
        for _, child in n.children():
            walk(child)

    walk(node)
    return found


def _const(t) -> bool:
    """Whether a declared object is const: an array's elements, not a pointer's target."""
    from pycparser import c_ast

    while isinstance(t, c_ast.ArrayDecl):
        t = t.type
    return "const" in (getattr(t, "quals", None) or []) and not isinstance(t, c_ast.PtrDecl)


def _through(t) -> bool:
    """Whether a callee handed the object by value can write what it reaches: an array of
    non-const elements (it decays to a pointer), or a pointer to non-const."""
    from pycparser import c_ast

    if isinstance(t, c_ast.ArrayDecl):
        return not _const(t)
    if isinstance(t, c_ast.PtrDecl):
        return "const" not in (getattr(t.type, "quals", None) or [])
    return False


class _Body:
    """What a function's body does to names it does not declare itself (scopes followed: a
    block's own declaration hides a file-scope name only inside that block; a block-scope
    `extern` names the file-scope one): calls, writes, reads, static locals, operators."""

    def __init__(self, node):
        from pycparser import c_ast

        self.calls: list[tuple[str, int]] = []
        self.passed: list[tuple[str, int, bool]] = []  # names in a call's arguments: (name, line, its address taken)
        self.writes: list[tuple[str, int]] = []
        self.reads: list[tuple[str, int]] = []
        self.statics: list[tuple[str, int]] = []
        self.ops: list[tuple[str, int]] = []
        params = {p.name for p in ((node.decl.type.args.params if node.decl.type.args else []) or []) if getattr(p, "name", None)}
        self._locals = params
        scopes: list[set[str]] = [set(params)]

        def line(n) -> int:
            return n.coord.line if n.coord else 0

        def outer(names: list[str]) -> list[str]:
            return [x for x in names if not any(x in sc for sc in scopes)]

        def visit(n, address: bool = False) -> None:
            if isinstance(n, c_ast.Compound):
                scopes.append(set())
                for _, child in n.children():
                    visit(child)
                scopes.pop()
                return
            if isinstance(n, c_ast.Decl) and n.name:
                if "static" in (n.storage or []) and not isinstance(n.type, c_ast.FuncDecl) and not _const(n.type):
                    self.statics.append((n.name, line(n)))
                if n.init is not None:
                    visit(n.init)
                if "extern" not in (n.storage or []):
                    scopes[-1].add(n.name)
                return
            if isinstance(n, c_ast.FuncCall) and isinstance(n.name, c_ast.ID):
                if outer([n.name.name]):
                    self.calls.append((n.name.name, line(n)))
                for a in (n.args.exprs if n.args else []):
                    taken = isinstance(a, c_ast.UnaryOp) and a.op == "&"
                    self.passed += [(x, line(n), taken) for x in outer(_names(a))]
                    visit(a)
                return
            if isinstance(n, c_ast.Assignment):
                self.writes += [(x, line(n)) for x in outer(_names(n.lvalue))]
            elif isinstance(n, c_ast.UnaryOp) and n.op in ("++", "--", "p++", "p--", "&"):
                self.writes += [(x, line(n)) for x in outer(_names(n.expr))]
            elif isinstance(n, c_ast.BinaryOp) and n.op in ("%", "/", "<<", ">>"):
                self.ops.append((n.op, line(n)))
            elif isinstance(n, c_ast.ID) and outer([n.name]):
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
    code = _strip_comments(text)
    asm = re.search(r"\b(__asm__|__asm|asm)\b(\s+(volatile|__volatile__|goto|inline)\b)*\s*[({]", code)
    if asm:
        return refuse(code.count("\n", 0, asm.start()) + 1, "asm", "inline assembly: code for one target, with no Mojo form a check can verify")
    try:
        unit = c_unit.read_unit(source)
        headers = _own_headers(source)
        missing = c_unit.undefined_symbols(source)  # what the linker finds in neither the unit nor libc and libm
        tree = c_parser.CParser().parse(c_unit.preprocess(source), filename=str(source))
    except c_unit.CUnitError as e:
        return refuse(0, "read", str(e))

    header_files = set(headers)
    globals_: dict[str, tuple[bool, int]] = {}  # file-scope variables: (const, line)
    through: set[str] = set()  # those a callee handed them by value can write through
    defs: dict[str, object] = {}  # every function the unit defines, in its source or its own headers, static ones too
    in_source: set[str] = set()  # those its source defines (a `#line` name that is no header counts as the source)
    declared: dict[Path, set[str]] = {}  # the functions each own header declares
    for node in tree.ext:
        if _libc_header(getattr(node, "coord", None) or getattr(getattr(node, "decl", None), "coord", None), source):
            continue
        if isinstance(node, c_ast.Decl) and node.name and not isinstance(node.type, c_ast.FuncDecl):
            globals_[node.name] = (_const(node.type), node.coord.line if node.coord else 0)
            if _through(node.type):
                through.add(node.name)
        elif isinstance(node, c_ast.Decl) and node.name and isinstance(node.type, c_ast.FuncDecl):
            declared.setdefault(_file(node.coord, source), set()).add(node.name)
        elif isinstance(node, c_ast.FuncDef):
            defs[node.decl.name] = node
            if _file(node.decl.coord, source) not in header_files:
                in_source.add(node.decl.name)
    lines = text.splitlines()
    renumbered = bool(re.search(r"^\s*#\s*line\b", code, re.M))  # `#line`: coordinates are not the file's own lines
    bodies = {n: _Body(node) for n, node in defs.items()}
    taken = {x for b in bodies.values() for x, _ in b.writes + [(v, a) for v, a, _ in b.passed] if x in defs}  # functions whose address is taken

    unit_level: list[dict] = []
    for header in headers:
        api = bool(declared.get(header, set()) & in_source)  # the header the unit's callers include
        for macro, i in _function_macros(header, source):
            where = os.path.relpath(header, source.parent)
            if api:  # callers include this header: whatever it defines is theirs to use
                unit_level.append(finding("blocks", "macro", f"`{macro}` is a function-like macro in the header that declares the unit's"
                                          " functions: callers may use it as API, and a port exports functions only (make it a function,"
                                          " or move a helper into the .c file or a private header)", i, file=where))
            else:
                unit_level.append(finding("risk", "macro", f"`{macro}` is a function-like macro: the port spells what it expands to", i, file=where))

    def keeps_state(fn: str, seen: set[str]) -> tuple[str, int] | None:
        """The first write to a file-scope variable or static local, in `fn` or what it calls."""
        if fn in seen or fn not in bodies:
            return None
        seen.add(fn)
        body = bodies[fn]
        if body.statics:
            return f"writes `{body.statics[0][0]}`, declared static inside {fn}", body.statics[0][1]
        handed = [(var, at) for var, at, taken in body.passed if taken or var in through]  # a call may write through these
        for var, line in body.writes + handed:
            if var in globals_ and not globals_[var][0]:
                return f"writes `{var}`, a file-scope variable (or what it points to)", line
        errno_reads = [at for var, at in body.reads if var == "errno"]
        errno_writes = [at for var, at in body.writes if var == "errno"]
        if errno_reads and (not errno_writes or min(errno_reads) < min(errno_writes)):
            return "reads `errno` before setting it: what an earlier call left there", min(errno_reads)
        for callee, at in body.calls:
            if callee in globals_:  # a file-scope function pointer: any function whose address is taken
                return f"calls through `{callee}`, a file-scope function pointer", at
            got = keeps_state(callee, seen)
            if got:
                return f"{got[0]} (through `{callee}`)", at
        if any(callee in globals_ for callee, _ in body.calls):
            for target in taken:
                got = keeps_state(target, seen)
                if got:
                    return got
        return None

    per_function: dict[str, list[dict]] = {}
    exported = [n for n, node in defs.items() if n in in_source and "static" not in (node.decl.storage or [])
                and not ("inline" in (node.decl.funcspec or []) and "extern" not in (node.decl.storage or []))]
    for fn in exported:
        node = defs[fn]
        line = node.decl.coord.line if node.decl.coord else 0
        out: list[dict] = []
        if fn in unit.refused:
            why = re.sub(rf"^{re.escape(fn)}( \(line \d+\))?: ", "", unit.refused[fn])
            out.append(finding("blocks", "signature", f"record cannot call it: {why}", line, fn))
        end = node.body.coord.line if node.body.coord else line
        span = "\n".join(lines[line - 1:end]) if 0 < line <= len(lines) else ""
        if not renumbered and _file(node.decl.coord, source) == source and not re.search(rf"\b{re.escape(fn)}\s*\)?\s*\(", span):  # `f(`, `f\n(`, `(f)(`; a macro's `M(f)` has none
            out.append(finding("blocks", "macro", "defined by a macro: no line of the source spells its definition", line, fn))
        state = keeps_state(fn, set())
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
        if state:  # after setjmp's: a jump buffer is a file-scope variable written too, setjmp says more
            out.append(finding("blocks", "state", f"{state[0]}: it keeps state between calls, which a recording (each call"
                               " from the state at load) does not show", state[1], fn))
        for var, at in body.reads:
            if var in globals_ and not globals_[var][0] and not state and var not in defs:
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
    report["ported"] = sorted(chosen) if report["verdict"] != BLOCKED else []
    return report
