"""A C unit (#19): compiled to a shared library, its functions read from its source, each call
made through `ctypes` at the C types' exact widths.

v1 accepts what a port can be checked on (the decision on #18-#21):

- a scalar: the fixed-width ints (`int8_t` ... `uint64_t`), `char`, `short`, `int`, `long`,
  `long long` and their unsigned forms, `size_t`, `ssize_t`, `bool`, `float`, `double`;
- `const char *`: a NUL-terminated string, a `bytes` without NUL (a result may be NULL: None);
- a byte buffer and its length, `(uint8_t *buf, size_t len)` (or `char`, `unsigned char`,
  `void`; the length a `size_t` right after it named like one): `bytes` when `const`, else a
  `bytearray` whose content after the call is recorded;
- an out-pointer to one non-byte scalar (`int32_t *out`, not followed by a length): its value
  before (recorded as passed) and after the call;
- a struct of scalars passed or returned by value, laid out as ctypes lays it (checked against
  the compiler): a dict of its fields.

Everything else (other pointers, arrays, unions, function pointers, varargs, nested structs) is
refused with the reason. The declarations are read with pycparser from the source preprocessed
against `c_headers/` (the libc names it needs, not the system's headers, which pycparser cannot
read); the library is compiled with the system compiler and headers (`CC`, `CFLAGS`).
"""


from __future__ import annotations

import ctypes
import hashlib
import mmap
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

HEADERS = Path(__file__).resolve().parent / "c_headers"
COMPILE_TIMEOUT = 300.0

# The C scalar types, by the name a signature records: (ctypes type, kind, bits, signed). `char`
# is set from the compiler (`configure_char`): its signedness is the target's, and -funsigned-char.
SCALARS: dict[str, tuple] = {
    "int8_t": (ctypes.c_int8, "int", 8, True), "uint8_t": (ctypes.c_uint8, "int", 8, False),
    "int16_t": (ctypes.c_int16, "int", 16, True), "uint16_t": (ctypes.c_uint16, "int", 16, False),
    "int32_t": (ctypes.c_int32, "int", 32, True), "uint32_t": (ctypes.c_uint32, "int", 32, False),
    "int64_t": (ctypes.c_int64, "int", 64, True), "uint64_t": (ctypes.c_uint64, "int", 64, False),
    "char": (ctypes.c_byte, "int", 8, True),
    "signed char": (ctypes.c_byte, "int", 8, True), "unsigned char": (ctypes.c_ubyte, "int", 8, False),
    "short": (ctypes.c_short, "int", 8 * ctypes.sizeof(ctypes.c_short), True),
    "unsigned short": (ctypes.c_ushort, "int", 8 * ctypes.sizeof(ctypes.c_ushort), False),
    "int": (ctypes.c_int, "int", 8 * ctypes.sizeof(ctypes.c_int), True),
    "unsigned int": (ctypes.c_uint, "int", 8 * ctypes.sizeof(ctypes.c_uint), False),
    "long": (ctypes.c_long, "int", 8 * ctypes.sizeof(ctypes.c_long), True),
    "unsigned long": (ctypes.c_ulong, "int", 8 * ctypes.sizeof(ctypes.c_ulong), False),
    "long long": (ctypes.c_longlong, "int", 8 * ctypes.sizeof(ctypes.c_longlong), True),
    "unsigned long long": (ctypes.c_ulonglong, "int", 8 * ctypes.sizeof(ctypes.c_ulonglong), False),
    "size_t": (ctypes.c_size_t, "int", 8 * ctypes.sizeof(ctypes.c_size_t), False),
    "ssize_t": (ctypes.c_ssize_t, "int", 8 * ctypes.sizeof(ctypes.c_ssize_t), True),
    "bool": (ctypes.c_bool, "bool", 8, False),
    "float": (ctypes.c_float, "float", 32, True),
    "double": (ctypes.c_double, "float", 64, True),
}
BYTE_TYPES = ("uint8_t", "int8_t", "char", "signed char", "unsigned char", "void")
# A `size_t` right after a byte pointer is its length only when named like one.
# A bound (`maxlen`, `limit`, `cap`) is not one: the call passes it apart.
LENGTH_NAME = re.compile(r"(n|nb|sz|cnt|num|count|len|length|size|nbytes?|nchars?|n_\w+|\w+_(len|length|size|count|cnt|bytes|sz|n)|\w*len|\w*size)", re.IGNORECASE)


class CUnitError(Exception):
    """The unit cannot be compiled, read or called; the message says why."""


_BOUNDS = ("maximum", "max", "limit", "lim", "capacity", "cap")
_UNITS = ("", "len", "length", "size", "sz", "n", "count", "bytes")


def is_length_name(name: str) -> bool:
    """A name a buffer's length goes by (`len`, `n`, `caption_len`), not a bound: a word of it
    is `max`, `limit`, `cap`... alone or joined to a unit (`maxlen`, `capn`)."""
    for word in name.lower().split("_"):
        if any(word.startswith(b) and word[len(b):] in _UNITS for b in _BOUNDS):
            return False
    return LENGTH_NAME.fullmatch(name) is not None


def configure_char(signed: bool) -> None:
    SCALARS["char"] = (ctypes.c_byte, "int", 8, True) if signed else (ctypes.c_ubyte, "int", 8, False)


# ---------------------------------------------------------------------------------------------
# Compiling
# ---------------------------------------------------------------------------------------------


def compiler() -> list[str]:
    return shlex.split(os.environ.get("CC") or "cc")


def cflags() -> list[str]:
    return shlex.split(os.environ.get("CFLAGS", "-O2"))


def _run(cmd: list[str], what: str, **kw) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=COMPILE_TIMEOUT, **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CUnitError(f"cannot run {what} ({' '.join(compiler())}): {e}") from None


def compile_library(source: Path, out: Path) -> Path:
    """The unit compiled as a shared library at `out`, with the project's CFLAGS; headers next
    to it are found first (`-iquote`), before libc's."""
    source = Path(source).resolve()
    run = _run([*compiler(), *cflags(), "-shared", "-fPIC", "-iquote", str(source.parent), str(source), "-o", str(out), "-lm"], "the C compiler")
    if run.returncode != 0:
        raise CUnitError(f"{source.name} does not compile:\n{(run.stdout + run.stderr).strip()[:2000]}")
    return out


def undefined_symbols(source: Path) -> set[str]:
    """The functions the unit calls that neither it nor the C library (libc, libm) defines: the
    shared library linked with every symbol required (`-z defs`), each one it lacks named, and
    its undefined weak symbols (a weak `hook` a caller tests for NULL), which no library defines."""
    source = Path(source).resolve()
    with tempfile.TemporaryDirectory(prefix="mojo-anything-link-") as scratch:
        link = "-Wl,-undefined,error" if sys.platform == "darwin" else "-Wl,-z,defs"
        run = _run([*compiler(), *cflags(), "-shared", "-fPIC", "-iquote", str(source.parent), str(source), "-o",
                    str(Path(scratch) / "lib.so"), "-lm", link], "the C compiler")
        weak = set()
        if run.returncode == 0 and shutil.which("nm"):  # `-z defs` lets an undefined weak symbol through: nothing defines it either
            nm = _run(["nm", "-u", str(Path(scratch) / "lib.so")], "nm")
            weak = {parts[-1].split("@")[0] for parts in (line.split() for line in nm.stdout.splitlines())
                    if len(parts) >= 2 and parts[-2] in ("w", "v")}
    if run.returncode == 0:
        return weak
    text = run.stdout + run.stderr
    # GNU ld: undefined reference to `foo'; lld and Apple's ld: undefined symbol: foo / "_foo"
    found = set(re.findall(r"undefined reference to [`']([\w$]+)'", text)) | set(re.findall(r"undefined symbol: _?([\w$]+)", text))
    found |= {m.lstrip("_") for m in re.findall(r'"(_\w+)", referenced from', text)}
    if not found:
        raise CUnitError(f"{source.name} does not link:\n{text.strip()[:2000]}")
    return found


def char_is_signed() -> bool:
    """Whether `char` is signed for this compiler, target and CFLAGS (`-funsigned-char`)."""
    run = _run([*compiler(), *cflags(), "-dM", "-E", "-x", "c", os.devnull], "the C preprocessor")
    if run.returncode != 0:
        raise CUnitError(f"cannot ask the C compiler for its macros:\n{run.stderr.strip()[:2000]}")
    return "__CHAR_UNSIGNED__" not in run.stdout


def _make_deps(text: str) -> list[str]:
    """The prerequisites of a `cc -MM` rule: whitespace splits them unless escaped (`\\ `)."""
    body = text.replace("\\\n", " ")
    body = body.split(":", 1)[1] if ":" in body else ""
    names = []
    for raw in re.split(r"(?<!\\)\s+", body.strip()):
        if raw:
            names.append(re.sub(r"\\([ #])", r"\1", raw).replace("$$", "$"))
    return names


def fingerprint(source: Path) -> dict:
    """What the recorded behaviour depends on: the unit's files (the source and the headers of
    its own it includes), the compiler and its flags, the platform; the locale is pinned to C."""
    source = Path(source).resolve()
    deps = _run([*compiler(), *cflags(), "-MM", "-iquote", str(source.parent), str(source)], "the C compiler", cwd=source.parent)
    if deps.returncode != 0:
        raise CUnitError(f"cannot list {source.name}'s headers (cc -MM):\n{deps.stderr.strip()[:2000]}")
    version = _run([*compiler(), "--version"], "the C compiler").stdout
    files = {}
    for name in _make_deps(deps.stdout):
        path = (source.parent / name).resolve()
        if path.is_file():
            files[os.path.relpath(path, source.parent)] = hashlib.sha256(path.read_bytes()).hexdigest()
    if source.name not in files:
        raise CUnitError(f"cc -MM did not list {source.name} itself: cannot fingerprint the unit")
    facts = {
        "files": dict(sorted(files.items())),
        "compiler": (version.splitlines() or ["?"])[0].strip(),
        # shlex.join: the words as given (the same string as a plain join when none needs quoting)
        "cflags": shlex.join(cflags()),
        "platform": f"{sys.platform}-{platform.machine()}",
        "locale": "C",
    }
    if compiler()[1:]:  # CC's own flags (CC="cc -ffast-math"): written only when there are some
        facts["cc_args"] = shlex.join(compiler()[1:])
    return facts


def exported_functions(library: Path) -> set[str] | None:
    """The functions the library defines and exports, from `nm`; None without `nm`."""
    nm = shutil.which("nm")
    if nm is None:
        return None
    darwin = sys.platform == "darwin"
    try:
        run = subprocess.run([nm, "-gU", str(library)] if darwin else [nm, "-D", "--defined-only", str(library)],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    names = set()
    for line in run.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[-2] == "T":
            name = parts[-1]
            names.add(name[1:] if darwin and name.startswith("_") else name)
    return names


# ---------------------------------------------------------------------------------------------
# Reading the declarations
# ---------------------------------------------------------------------------------------------


@dataclass
class Function:
    name: str
    params: list[dict]  # each: {"name", "kind": scalar|string|buffer|out|struct, ...}
    returns: dict  # {"kind": void|scalar|string|struct, ...}
    line: int = 0
    # A struct's spelling: (its tag, `point` in `typedef struct point {...} point`, or None; the
    # struct's identity in this reading, the same for every spelling of one struct).
    tags: dict = field(default_factory=dict)

    def describe(self) -> dict:
        return {"params": self.params, "returns": self.returns}

    def python_params(self) -> list[dict]:
        """The parameters a case passes: a buffer's length is its `bytes`' length, not passed."""
        lengths = {p["len"] for p in self.params if p["kind"] == "buffer"}
        return [p for p in self.params if p["name"] not in lengths]

    def structs(self) -> list[dict]:
        return [p for p in [*self.params, self.returns] if p["kind"] == "struct"]


@dataclass
class Unit:
    source: Path
    functions: dict[str, Function] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)  # function: why
    char_signed: bool = True

    def describe(self) -> dict:
        return {"language": "c", "source": self.source.name, "char": "signed" if self.char_signed else "unsigned",
                "functions": {n: f.describe() for n, f in self.functions.items()}}


_ARG_FLAGS = ("-I", "-D", "-U", "-include", "-imacros", "-iquote", "-isystem", "-idirafter")


def _preprocessor_flags(flags: list[str]) -> list[str]:
    """The CFLAGS that change what the preprocessor sees, with a separate argument kept."""
    out, i = [], 0
    while i < len(flags):
        f = flags[i]
        if f in _ARG_FLAGS and i + 1 < len(flags):
            out += [f, flags[i + 1]]
            i += 2
            continue
        if f.startswith(_ARG_FLAGS) or f.startswith("-std") or f in ("-ansi",):
            out.append(f)
        i += 1
    return out


def preprocess(source: Path) -> str:
    source = Path(source).resolve()
    # Line markers kept: pycparser reads them, so a declaration's line is its line in its own file.
    cmd = [*compiler(), "-E", "-nostdinc", "-I", str(HEADERS), "-iquote", str(source.parent), *_preprocessor_flags(cflags()), str(source)]
    run = _run(cmd, "the C preprocessor")
    if run.returncode != 0:
        raise CUnitError(f"{source.name} cannot be preprocessed to read its declarations (a system header or macro"
                         f" mojo_anything/c_headers lacks?):\n{run.stderr.strip()[:2000]}")
    return run.stdout


def read_unit(source: Path) -> Unit:
    """The unit's functions with external linkage defined in its source file, each mapped to
    the v1 types or refused with why. Struct layouts are checked against the real compiler."""
    from pycparser import c_ast, c_parser

    source = Path(source).resolve()
    signed = char_is_signed()
    configure_char(signed)
    text = preprocess(source)
    try:
        tree = c_parser.CParser().parse(text, filename=str(source))
    except Exception as e:  # pycparser's ParseError, and its lexer's errors
        raise CUnitError(f"{source.name} cannot be read by pycparser: {e}") from None
    typedefs: dict[str, object] = {}
    structs: dict[str, object] = {}
    unit = Unit(source=source, char_signed=signed)
    for node in tree.ext:
        if isinstance(node, c_ast.Typedef):
            typedefs[node.name] = node.type
            _collect_struct(node.type, structs)
        elif isinstance(node, c_ast.Decl):
            _collect_struct(node.type, structs)
        elif isinstance(node, c_ast.FuncDef):
            decl = node.decl
            storage, spec = decl.storage or [], decl.funcspec or []
            if "static" in storage or ("inline" in spec and "extern" not in storage):
                continue
            try:
                unit.functions[decl.name] = _function(decl, node, typedefs, structs)
            except CUnitError as e:
                unit.refused[decl.name] = str(e)
            except Exception as e:  # a declaration this reader does not expect: refused, not a traceback
                unit.refused[decl.name] = f"{decl.name}: its declaration cannot be read ({type(e).__name__}: {e})"
    _check_layouts(source, unit)
    return unit


def _collect_struct(t, structs: dict) -> None:
    from pycparser import c_ast

    while isinstance(t, (c_ast.TypeDecl, c_ast.PtrDecl, c_ast.ArrayDecl)):
        t = t.type
    if isinstance(t, c_ast.Struct) and t.name and t.decls is not None:
        structs[t.name] = t


class Ty(NamedTuple):
    kind: str  # scalar | struct | ptr | void | other
    detail: object  # scalar name | Struct node | pointee Ty | why
    const: bool = False  # the object itself is const (through typedefs too)
    spelling: str | None = None  # how C names a struct type: `point`, `struct point`


def _resolve(t, typedefs: dict, structs: dict, depth: int = 0) -> Ty:
    from pycparser import c_ast

    if depth > 20:
        return Ty("other", "a typedef chain too deep")
    if isinstance(t, c_ast.PtrDecl):
        return Ty("ptr", _resolve(t.type, typedefs, structs, depth + 1))
    if isinstance(t, c_ast.ArrayDecl):
        return Ty("other", "an array")
    if isinstance(t, c_ast.FuncDecl):
        return Ty("other", "a function pointer")
    if isinstance(t, c_ast.TypeDecl):
        const = "const" in (t.quals or [])
        inner = t.type
        if isinstance(inner, c_ast.IdentifierType):
            name = _scalar_name(inner.names)
            if name in SCALARS:
                return Ty("scalar", name, const)
            if name == "void":
                return Ty("void", None, const)
            if len(inner.names) == 1 and inner.names[0] in typedefs:
                r = _resolve(typedefs[inner.names[0]], typedefs, structs, depth + 1)
                return r._replace(const=r.const or const, spelling=inner.names[0] if r.kind == "struct" else r.spelling)
            return Ty("other", f"the type `{' '.join(inner.names)}`")
        if isinstance(inner, c_ast.Struct):
            body = inner if inner.decls is not None else structs.get(inner.name)
            if body is None:
                return Ty("other", f"an incomplete struct `{inner.name}`")
            return Ty("struct", body, const, f"struct {inner.name}" if inner.name else None)
        if isinstance(inner, c_ast.Union):
            return Ty("other", "a union")
        if isinstance(inner, c_ast.Enum):
            return Ty("other", "an enum")
    return Ty("other", "this type")


def _scalar_name(names: list[str]) -> str:
    words = [w for w in names if w not in ("const", "volatile")]
    if words == ["_Bool"]:
        return "bool"
    if len(words) == 1 and words[0] in SCALARS:
        return words[0]
    unsigned = "unsigned" in words
    signed = "signed" in words
    rest = [w for w in words if w not in ("unsigned", "signed", "int")]
    base = {(): "int", ("short",): "short", ("long",): "long", ("long", "long"): "long long", ("char",): "char"}.get(tuple(rest))
    if base is None:
        return " ".join(words)
    if base == "char":
        return "unsigned char" if unsigned else "signed char" if signed else "char"
    return f"unsigned {base}" if unsigned else base


def _struct(ty: Ty, typedefs, structs, where: str) -> dict:
    body = ty.detail
    label = ty.spelling or "an anonymous struct"
    if ty.spelling is None:
        raise CUnitError(f"{where}: {label} declared in place has no name the layout check can use")
    fields = []
    for d in body.decls or []:
        if d.bitsize is not None:
            raise CUnitError(f"{where}: {label} has a bit field ({d.name})")
        r = _resolve(d.type, typedefs, structs)
        if r.kind != "scalar":
            raise CUnitError(f"{where}: {label}'s field {d.name} is not a scalar")
        fields.append([d.name, r.detail])
    if not fields:
        raise CUnitError(f"{where}: {label} has no fields")
    return {"kind": "struct", "struct": ty.spelling, "fields": fields}


def _function(decl, node, typedefs, structs) -> Function:
    from pycparser import c_ast

    fdecl = decl.type
    where = f"{decl.name} (line {decl.coord.line})" if decl.coord else decl.name
    if node.param_decls:
        raise CUnitError(f"{where}: a K&R definition (parameter types after the list)")
    args = list(fdecl.args.params) if fdecl.args else []
    if any(isinstance(a, c_ast.EllipsisParam) for a in args):
        raise CUnitError(f"{where}: takes varargs (`...`)")
    if any(not isinstance(a, (c_ast.Decl, c_ast.Typename)) for a in args):
        raise CUnitError(f"{where}: a K&R definition (parameters without types)")
    # `f(void)` takes nothing.
    if len(args) == 1 and isinstance(args[0], c_ast.Typename) and _resolve(args[0].type, typedefs, structs).kind == "void":
        args = []
    resolved = [(getattr(a, "name", None) or f"arg{i}", _resolve(a.type, typedefs, structs)) for i, a in enumerate(args)]

    def length_after(i: int) -> bool:
        if i + 1 >= len(resolved):
            return False
        name, ty = resolved[i + 1]
        return ty.kind == "scalar" and ty.detail == "size_t" and is_length_name(name)

    def length_beside(i: int) -> bool:
        """A length-like integer right before or after: the pointer is to several scalars."""
        for j in (i - 1, i + 1):
            if 0 <= j < len(resolved):
                name, ty = resolved[j]
                if ty.kind == "scalar" and SCALARS[ty.detail][1] == "int" and (ty.detail == "size_t" or is_length_name(name)):
                    return True
        return False

    params, i, tags = [], 0, {}
    while i < len(resolved):
        name, ty = resolved[i]
        if ty.kind == "scalar":
            params.append({"name": name, "kind": "scalar", "type": ty.detail})
        elif ty.kind == "struct":
            params.append({"name": name, **_struct(ty, typedefs, structs, where)})
            tags[ty.spelling] = (ty.detail.name, id(ty.detail))
        elif ty.kind == "ptr":
            pointee: Ty = ty.detail
            target = pointee.detail if pointee.kind == "scalar" else "void" if pointee.kind == "void" else None
            if target in BYTE_TYPES and length_after(i):
                length = resolved[i + 1][0]
                params.append({"name": name, "kind": "buffer", "type": target, "const": pointee.const, "len": length})
                params.append({"name": length, "kind": "scalar", "type": "size_t"})
                i += 2
                continue
            if pointee.kind == "other":
                raise CUnitError(f"{where}: parameter `{name}` is {'a function pointer' if pointee.detail == 'a function pointer' else 'a pointer to ' + str(pointee.detail)}")
            if target == "char" and pointee.const:
                params.append({"name": name, "kind": "string"})
            elif target in BYTE_TYPES:
                raise CUnitError(f"{where}: parameter `{name}` is a {'' if pointee.const else 'mutable '}byte pointer without its length"
                                 " (v1 takes `const char *` as a string, or a byte buffer followed by a `size_t` named like a length:"
                                 " len, n, size, count...)")
            elif pointee.kind == "scalar" and not pointee.const and not length_beside(i):
                params.append({"name": name, "kind": "out", "type": target})
            else:
                raise CUnitError(f"{where}: parameter `{name}` is a pointer v1 cannot check (an array of {target}s with its length?"
                                 " It takes `const char *`, a byte buffer followed by its `size_t` length, or an out-pointer to one scalar)")
        else:
            raise CUnitError(f"{where}: parameter `{name}` is {ty.detail if ty.kind == 'other' else 'void'}")
        i += 1
    r = _resolve(fdecl.type, typedefs, structs)
    if r.kind == "void":
        returns = {"kind": "void"}
    elif r.kind == "scalar":
        returns = {"kind": "scalar", "type": r.detail}
    elif r.kind == "struct":
        returns = _struct(r, typedefs, structs, where)
        tags[r.spelling] = (r.detail.name, id(r.detail))
    elif r.kind == "ptr" and r.detail.kind == "scalar" and r.detail.detail == "char" and r.detail.const:
        returns = {"kind": "string"}
    else:
        raise CUnitError(f"{where}: its result is {r.detail if r.kind == 'other' else 'a pointer'}, which v1 cannot check"
                         " (it returns a scalar, `const char *`, a struct of scalars or nothing)")
    return Function(decl.name, params, returns, decl.coord.line if decl.coord else 0, tags)


def _check_layouts(source: Path, unit: Unit) -> None:
    """Each struct a function passes or returns laid out by the compiler (with CFLAGS: packed,
    aligned, #pragma pack) as ctypes lays it out; a function using one that differs is refused."""
    spellings: dict[str, list[list[str]]] = {}
    for fn in unit.functions.values():
        for s in fn.structs():
            spellings[s["struct"]] = s["fields"]
    if not spellings:
        return
    cache: dict = {}
    bad: dict[str, str] = {}

    def holds(spelling: str, checks: list[str], scratch: str) -> subprocess.CompletedProcess:
        # C89-safe: a negative array size where a check fails (no _Static_assert, no _Alignof).
        probe = Path(scratch) / "probe.c"
        probe.write_text(f'#include "{source}"\n' + "".join(f"typedef char mojo_anything_layout_{i}[({c}) ? 1 : -1];\n" for i, c in enumerate(checks)))
        return _run([*compiler(), *cflags(), "-fsyntax-only", "-iquote", str(source.parent), str(probe)], "the C compiler")

    with tempfile.TemporaryDirectory(prefix="mojo-anything-layout-") as scratch:
        for spelling, fields in spellings.items():
            st = struct_ctype(fields, cache)
            baseline = holds(spelling, [f"sizeof({spelling}) > 0", f"__alignof__({spelling}) > 0"]
                             + [f"__builtin_offsetof({spelling}, {f}) >= 0" for f, _ in fields], scratch)
            if baseline.returncode != 0:
                bad[spelling] = f"the layout of {spelling} could not be checked:\n{baseline.stderr.strip()[:1000]}"
                continue
            checks = [f"sizeof({spelling}) == {ctypes.sizeof(st)}", f"__alignof__({spelling}) == {ctypes.alignment(st)}"]
            checks += [f"__builtin_offsetof({spelling}, {f}) == {getattr(st, f).offset}" for f, _ in fields]
            if holds(spelling, checks, scratch).returncode != 0:
                bad[spelling] = (f"{spelling} is laid out differently from its fields in order with natural alignment"
                                 " (packed, aligned or #pragma pack?): v1 cannot pass it")
    for name in [n for n, fn in unit.functions.items() if any(s["struct"] in bad for s in fn.structs())]:
        fn = unit.functions.pop(name)
        unit.refused[name] = f"{name}: " + next(bad[s["struct"]] for s in fn.structs() if s["struct"] in bad)


# ---------------------------------------------------------------------------------------------
# Calling through ctypes
# ---------------------------------------------------------------------------------------------


def scalar_ctype(name: str):
    return SCALARS[name][0]


def struct_ctype(fields: list[list[str]], cache: dict) -> type:
    key = tuple(map(tuple, fields))
    if key not in cache:
        cache[key] = type("CStruct", (ctypes.Structure,), {"_fields_": [(n, scalar_ctype(t)) for n, t in fields]})
    return cache[key]


def check_scalar(value, type_name: str, where: str):
    """The value as the type holds it exactly; CUnitError when it does not fit (ctypes would
    silently wrap it)."""
    _, kind, bits, signed = SCALARS[type_name]
    if kind == "bool":
        if type(value) is not bool:
            raise CUnitError(f"{where}: a {type_name} is true or false, got {value!r}")
        return value
    if kind == "int":
        if type(value) is not int:
            raise CUnitError(f"{where}: a {type_name} is an int, got {value!r}")
        lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        if not lo <= value <= hi:
            raise CUnitError(f"{where}: {value} does not fit in a {type_name} ({lo} to {hi})")
        return value
    if type(value) is not float:
        raise CUnitError(f"{where}: a {type_name} is a float, got {value!r}")
    if bits == 32 and value == value and ctypes.c_float(value).value != value and abs(value) != float("inf"):
        raise CUnitError(f"{where}: {value!r} is not exactly a float (32 bits)")
    return value


def _from_scalar(raw, type_name: str):
    kind = SCALARS[type_name][1]
    if kind == "bool":
        return bool(raw)
    if kind == "float":
        return float(raw)
    return int(raw)


WROTE_OUTSIDE = "wrote outside a buffer"  # a crash's name: bytes next to a buffer changed


class WroteOutside(Exception):
    """The call wrote next to a buffer or an out-cell, inside its pages (before it, or in the
    alignment gap after it): undefined behaviour no signal shows."""


class _Guarded:
    """Memory for a buffer or an out-cell between two inaccessible pages, ending where the second
    starts, so the original reading or writing past it crashes (a recorded SIGSEGV) instead of
    reading whatever is there. The rest of its pages holds a canary: `intact()` says whether the
    call left it alone (a write just before the buffer hits no inaccessible page)."""

    def __init__(self) -> None:
        self._maps: list = []
        self._spans: list[tuple[int, int, int, int, bytes]] = []  # (pages' start, their size, buffer's start, its length, the canary)
        libc = ctypes.CDLL(None, use_errno=True)
        self._mprotect = libc.mprotect
        self._mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]

    def place(self, data: bytes, align: int = 1, read_only: bool = False) -> int:
        page = mmap.PAGESIZE
        pages = max(1, -(-len(data) // page))
        m = mmap.mmap(-1, (pages + 2) * page)
        front = ctypes.addressof(ctypes.c_char.from_buffer(m))
        base = front + page
        if self._mprotect(base + pages * page, page, 0) != 0 or self._mprotect(front, page, 0) != 0:
            raise OSError(ctypes.get_errno(), "mprotect failed")
        start = (base + pages * page - len(data)) & ~(align - 1)
        canary = os.urandom(pages * page)  # random: a call cannot write back what it does not know
        ctypes.memmove(base, canary, pages * page)
        ctypes.memmove(start, data, len(data))
        self._spans.append((base, pages * page, start, len(data), canary))
        if read_only and self._mprotect(base, pages * page, 1) != 0:  # PROT_READ: a const buffer written is a crash
            raise OSError(ctypes.get_errno(), "mprotect failed")
        self._maps.append(m)
        return start

    def intact(self) -> bool:
        """Whether every byte around the buffers, in their pages, still holds the canary."""
        for base, size, start, n, canary in self._spans:
            before, after = start - base, start + n - base
            if ctypes.string_at(base, before) != canary[:before] or ctypes.string_at(start + n, size - after) != canary[after:]:
                return False
        return True


def call(library, fn: Function, args: list, cache: dict) -> tuple[object, list]:
    """Call `fn` in `library` (a `ctypes.CDLL` loaded with `use_errno=True`) with the case's
    arguments: (result, arguments after the call). Raises CUnitError for an argument the C type
    cannot hold. Buffers and out-cells end at an inaccessible page."""
    py_params = fn.python_params()
    if len(args) != len(py_params):
        raise CUnitError(f"{fn.name} takes {len(py_params)} arguments, got {len(args)}")
    given = dict(zip((p["name"] for p in py_params), args))
    guarded = _Guarded()
    c_args, argtypes, where_at, after = [], [], {}, {}
    lengths = {p["len"]: p["name"] for p in fn.params if p["kind"] == "buffer"}
    for p in fn.params:
        name, kind, where = p["name"], p["kind"], f"{fn.name}({p['name']})"
        if kind == "scalar":
            value = len(given[lengths[name]]) if name in lengths else check_scalar(given[name], p["type"], where)
            argtypes.append(scalar_ctype(p["type"]))
            c_args.append(value)
        elif kind == "string":
            value = given[name]
            if type(value) is not bytes or b"\0" in value:
                raise CUnitError(f"{where}: a `const char *` is a bytes without NUL, got {value!r}")
            argtypes.append(ctypes.c_void_p)
            c_args.append(guarded.place(value + b"\0", read_only=True))
        elif kind == "buffer":
            value = given[name]
            want = bytes if p["const"] else bytearray
            if type(value) is not want:
                raise CUnitError(f"{where}: a {'const ' if p['const'] else ''}buffer is a {want.__name__}, got {value!r}")
            where_at[name] = guarded.place(bytes(value), read_only=p["const"])
            argtypes.append(ctypes.c_void_p)
            c_args.append(where_at[name])
        elif kind == "out":
            ctype = scalar_ctype(p["type"])
            cell = ctype(check_scalar(given[name], p["type"], where))
            where_at[name] = guarded.place(bytes(cell), ctypes.alignment(ctype))
            argtypes.append(ctypes.c_void_p)
            c_args.append(where_at[name])
        elif kind == "struct":
            st = struct_ctype(p["fields"], cache)
            value = given[name]
            if type(value) is not dict or list(value) != [f for f, _ in p["fields"]]:
                raise CUnitError(f"{where}: a struct is a dict of its fields {[f for f, _ in p['fields']]}, got {value!r}")
            argtypes.append(st)
            c_args.append(st(*(check_scalar(value[f], t, f"{where}.{f}") for f, t in p["fields"])))
    cfn = getattr(library, fn.name)
    cfn.argtypes = argtypes
    r = fn.returns
    cfn.restype = (None if r["kind"] == "void" else scalar_ctype(r["type"]) if r["kind"] == "scalar"
                   else ctypes.c_char_p if r["kind"] == "string" else struct_ctype(r["fields"], cache))
    raw = cfn(*c_args)
    if not guarded.intact():
        raise WroteOutside(WROTE_OUTSIDE)
    if r["kind"] == "void":
        result = None
    elif r["kind"] == "scalar":
        result = _from_scalar(raw, r["type"])
    elif r["kind"] == "string":
        result = raw  # bytes, or None for NULL
    else:
        result = {f: _from_scalar(getattr(raw, f), t) for f, t in r["fields"]}
    for p in py_params:
        name = p["name"]
        if p["kind"] == "buffer" and not p["const"]:
            after[name] = bytearray(ctypes.string_at(where_at[name], len(given[name])))
        elif p["kind"] == "out":
            after[name] = _from_scalar(scalar_ctype(p["type"]).from_address(where_at[name]).value, p["type"])
        else:
            after[name] = given[name]
    return result, [after[p["name"]] for p in py_params]
