"""A C unit (#19): compiled to a shared library, its functions read from its source, each call
made through `ctypes` at the C types' exact widths.

v1 accepts what a port can be checked on (the decision on #18-#21):

- a scalar: the fixed-width ints (`int8_t` ... `uint64_t`), `char`, `short`, `int`, `long`,
  `long long` and their unsigned forms, `size_t`, `ssize_t`, `bool`, `float`, `double`;
- `const char *`: a NUL-terminated string, a `bytes` without NUL (a result may be NULL: None);
- a byte buffer and its length, `(uint8_t *buf, size_t len)` (or `char`, `unsigned char`,
  `void`; the length a `size_t` right after it): `bytes` when `const`, else a `bytearray` whose
  content after the call is recorded;
- an out-pointer to one scalar (`int32_t *out`, not followed by a length): its value before
  (recorded as passed) and after the call;
- a struct of scalars passed or returned by value: a dict of its fields.

Everything else (other pointers, arrays, unions, function pointers, varargs, nested structs) is
refused with the reason. The declarations are read with pycparser from the source preprocessed
against `c_headers/` (the libc names it needs, not the system's headers, which pycparser cannot
read); the library is compiled with the system compiler and headers (`CC`, `CFLAGS`).
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

HEADERS = Path(__file__).resolve().parent / "c_headers"
COMPILE_TIMEOUT = 300.0

# The C scalar types, by the name a signature records: (ctypes type, kind, bits, signed).
_CHAR_SIGNED = platform.machine().lower() in ("x86_64", "amd64", "i386", "i686")
SCALARS: dict[str, tuple] = {
    "int8_t": (ctypes.c_int8, "int", 8, True), "uint8_t": (ctypes.c_uint8, "int", 8, False),
    "int16_t": (ctypes.c_int16, "int", 16, True), "uint16_t": (ctypes.c_uint16, "int", 16, False),
    "int32_t": (ctypes.c_int32, "int", 32, True), "uint32_t": (ctypes.c_uint32, "int", 32, False),
    "int64_t": (ctypes.c_int64, "int", 64, True), "uint64_t": (ctypes.c_uint64, "int", 64, False),
    "char": (ctypes.c_byte, "int", 8, True) if _CHAR_SIGNED else (ctypes.c_ubyte, "int", 8, False),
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
LENGTH_TYPES = ("size_t",)


class CUnitError(Exception):
    """The unit cannot be compiled, read or called; the message says why."""


# ---------------------------------------------------------------------------------------------
# Compiling
# ---------------------------------------------------------------------------------------------


def compiler() -> list[str]:
    return shlex.split(os.environ.get("CC") or "cc")


def cflags() -> list[str]:
    return shlex.split(os.environ.get("CFLAGS", "-O2"))


def compile_library(source: Path, out: Path) -> Path:
    """The unit compiled as a shared library at `out`, with the project's CFLAGS; headers next
    to it are found first (`-iquote`), before libc's."""
    source = Path(source).resolve()
    cmd = [*compiler(), *cflags(), "-shared", "-fPIC", "-iquote", str(source.parent), str(source), "-o", str(out), "-lm"]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=COMPILE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CUnitError(f"cannot run the C compiler ({' '.join(compiler())}): {e}") from None
    if run.returncode != 0:
        raise CUnitError(f"{source.name} does not compile:\n{(run.stdout + run.stderr).strip()[:2000]}")
    return out


def fingerprint(source: Path) -> dict:
    """What the recorded behaviour depends on: the unit's files (the source and the headers of
    its own it includes), the compiler and its flags, the platform; the locale is pinned to C."""
    source = Path(source).resolve()
    try:
        deps = subprocess.run([*compiler(), *cflags(), "-MM", "-iquote", str(source.parent), str(source)],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=COMPILE_TIMEOUT)
        version = subprocess.run([*compiler(), "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CUnitError(f"cannot run the C compiler: {e}") from None
    names = deps.stdout.replace("\\\n", " ").split(":", 1)[-1].split() if deps.returncode == 0 else [str(source)]
    files = {}
    for name in names:
        path = Path(name) if os.path.isabs(name) else (Path.cwd() / name)
        path = path.resolve()
        if path.is_file():
            rel = os.path.relpath(path, source.parent)
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "files": dict(sorted(files.items())),
        "compiler": (version.splitlines() or ["?"])[0].strip(),
        "cflags": " ".join(cflags()),
        "platform": f"{sys.platform}-{platform.machine()}",
        "locale": "C",
    }


# ---------------------------------------------------------------------------------------------
# Reading the declarations
# ---------------------------------------------------------------------------------------------


@dataclass
class Function:
    name: str
    params: list[dict]  # each: {"name", "kind": scalar|string|buffer|out|struct, ...}
    returns: dict  # {"kind": void|scalar|string|struct, ...}
    line: int = 0

    def describe(self) -> dict:
        return {"params": self.params, "returns": self.returns}

    def python_params(self) -> list[dict]:
        """The parameters a case passes: a buffer's length is its `bytes`' length, not passed."""
        lengths = {p["len"] for p in self.params if p["kind"] == "buffer"}
        return [p for p in self.params if p["name"] not in lengths]


@dataclass
class Unit:
    source: Path
    functions: dict[str, Function] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)  # function: why

    def describe(self) -> dict:
        return {"language": "c", "source": self.source.name, "functions": {n: f.describe() for n, f in self.functions.items()}}


def preprocess(source: Path) -> str:
    source = Path(source).resolve()
    cmd = [*compiler(), "-E", "-P", "-nostdinc", "-I", str(HEADERS), "-iquote", str(source.parent),
           *[f for f in cflags() if f.startswith(("-D", "-U", "-I", "-std"))], str(source)]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=COMPILE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CUnitError(f"cannot run the C preprocessor: {e}") from None
    if run.returncode != 0:
        raise CUnitError(f"{source.name} cannot be preprocessed to read its declarations (a system header this tool does not know?):\n"
                         f"{run.stderr.strip()[:2000]}")
    return run.stdout


def read_unit(source: Path) -> Unit:
    """The unit's functions with external linkage defined in its source file, each mapped to
    the v1 types or refused with why."""
    from pycparser import c_ast, c_parser

    source = Path(source).resolve()
    text = preprocess(source)
    try:
        tree = c_parser.CParser().parse(text, filename=str(source))
    except Exception as e:  # pycparser's ParseError, and its lexer's errors
        raise CUnitError(f"{source.name} cannot be read by pycparser: {e}") from None
    typedefs: dict[str, object] = {}
    structs: dict[str, object] = {}
    unit = Unit(source=source)
    for node in tree.ext:
        if isinstance(node, c_ast.Typedef):
            typedefs[node.name] = node.type
            _collect_struct(node.type, structs)
        elif isinstance(node, c_ast.Decl):
            _collect_struct(node.type, structs)
        elif isinstance(node, c_ast.FuncDef):
            decl = node.decl
            if "static" in (decl.storage or []) or "inline" in (decl.funcspec or []) and "extern" not in (decl.storage or []):
                continue
            try:
                unit.functions[decl.name] = _function(decl, typedefs, structs)
            except CUnitError as e:
                unit.refused[decl.name] = str(e)
    return unit


def _collect_struct(t, structs: dict) -> None:
    from pycparser import c_ast

    while isinstance(t, (c_ast.TypeDecl, c_ast.PtrDecl, c_ast.ArrayDecl)):
        t = t.type
    if isinstance(t, c_ast.Struct) and t.name and t.decls is not None:
        structs[t.name] = t


def _resolve(t, typedefs: dict, structs: dict, depth: int = 0):
    """(kind, detail) for a type: ("scalar", name) | ("struct", Struct) | ("ptr", (inner, const))
    | ("void", None) | ("other", why)."""
    from pycparser import c_ast

    if depth > 20:
        return ("other", "a typedef chain too deep")
    if isinstance(t, c_ast.PtrDecl):
        inner = t.type
        const = "const" in getattr(inner, "quals", [])
        return ("ptr", (_resolve(inner, typedefs, structs, depth + 1), const))
    if isinstance(t, c_ast.ArrayDecl):
        return ("other", "an array")
    if isinstance(t, c_ast.FuncDecl):
        return ("other", "a function pointer")
    if isinstance(t, c_ast.TypeDecl):
        inner = t.type
        if isinstance(inner, c_ast.IdentifierType):
            name = _scalar_name(inner.names)
            if name in SCALARS:
                return ("scalar", name)
            if name == "void":
                return ("void", None)
            if len(inner.names) == 1 and inner.names[0] in typedefs:
                # A typedef to a scalar keeps the name a port would use, when it is one of ours.
                return _resolve(typedefs[inner.names[0]], typedefs, structs, depth + 1)
            return ("other", f"the type `{' '.join(inner.names)}`")
        if isinstance(inner, c_ast.Struct):
            body = inner if inner.decls is not None else structs.get(inner.name)
            if body is None:
                return ("other", f"an incomplete struct `{inner.name}`")
            return ("struct", body)
        if isinstance(inner, c_ast.Union):
            return ("other", "a union")
        if isinstance(inner, c_ast.Enum):
            return ("other", "an enum")
    return ("other", "this type")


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


def _struct_fields(body, typedefs, structs) -> list[list[str]]:
    from pycparser import c_ast

    fields = []
    for d in body.decls or []:
        if d.bitsize is not None:
            raise CUnitError(f"struct {body.name or '(anonymous)'} has a bit field ({d.name})")
        kind, detail = _resolve(d.type, typedefs, structs)
        if kind != "scalar":
            raise CUnitError(f"struct {body.name or '(anonymous)'}'s field {d.name} is not a scalar")
        fields.append([d.name, detail])
    if not fields:
        raise CUnitError(f"struct {body.name or '(anonymous)'} has no fields")
    return fields


def _function(decl, typedefs, structs) -> Function:
    from pycparser import c_ast

    fdecl = decl.type
    where = f"{decl.name} (line {decl.coord.line})" if decl.coord else decl.name
    args = list(fdecl.args.params) if fdecl.args else []
    if any(isinstance(a, c_ast.EllipsisParam) for a in args):
        raise CUnitError(f"{where}: takes varargs (`...`)")
    # `f(void)` takes nothing.
    if len(args) == 1 and isinstance(args[0], c_ast.Typename) and _resolve(args[0].type, typedefs, structs)[0] == "void":
        args = []
    resolved = []
    for i, a in enumerate(args):
        name = getattr(a, "name", None) or f"arg{i}"
        resolved.append((name, _resolve(a.type, typedefs, structs)))
    params, i = [], 0
    while i < len(resolved):
        name, (kind, detail) = resolved[i]
        if kind == "scalar":
            params.append({"name": name, "kind": "scalar", "type": detail})
        elif kind == "struct":
            params.append({"name": name, "kind": "struct", "struct": detail.name or "", "fields": _struct_fields(detail, typedefs, structs)})
        elif kind == "ptr":
            (ikind, idetail), const = detail
            target = idetail if ikind == "scalar" else "void" if ikind == "void" else None
            following = resolved[i + 1] if i + 1 < len(resolved) else None
            has_length = following is not None and following[1] == ("scalar", "size_t")
            if target in BYTE_TYPES and has_length:
                params.append({"name": name, "kind": "buffer", "type": target, "const": const, "len": following[0]})
                params.append({"name": following[0], "kind": "scalar", "type": "size_t"})
                i += 2
                continue
            if ikind == "other":
                raise CUnitError(f"{where}: parameter `{name}` is {'a function pointer' if idetail == 'a function pointer' else 'a pointer to ' + idetail}")
            if target == "char" and const:
                params.append({"name": name, "kind": "string"})
            elif ikind == "scalar" and not const:
                params.append({"name": name, "kind": "out", "type": idetail})
            else:
                raise CUnitError(f"{where}: parameter `{name}` is a pointer v1 cannot check"
                                 " (it takes `const char *`, a byte buffer followed by its `size_t` length, or an out-pointer to one scalar)")
        else:
            raise CUnitError(f"{where}: parameter `{name}` is {detail if kind == 'other' else 'void'}")
        i += 1
    rkind, rdetail = _resolve(fdecl.type, typedefs, structs)
    if rkind == "void":
        returns = {"kind": "void"}
    elif rkind == "scalar":
        returns = {"kind": "scalar", "type": rdetail}
    elif rkind == "struct":
        returns = {"kind": "struct", "struct": rdetail.name or "", "fields": _struct_fields(rdetail, typedefs, structs)}
    elif rkind == "ptr" and rdetail[0] == ("scalar", "char") and rdetail[1]:
        returns = {"kind": "string"}
    else:
        raise CUnitError(f"{where}: its result is {rdetail if rkind == 'other' else 'a pointer'}, which v1 cannot check"
                         " (it returns a scalar, `const char *`, a struct of scalars or nothing)")
    return Function(decl.name, params, returns, decl.coord.line if decl.coord else 0)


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


def call(library, fn: Function, args: list, cache: dict) -> tuple[object, list]:
    """Call `fn` in `library` (a `ctypes.CDLL` loaded with `use_errno=True`) with the case's
    arguments: (result, arguments after the call). Raises CUnitError for an argument the C type
    cannot hold."""
    py_params = fn.python_params()
    if len(args) != len(py_params):
        raise CUnitError(f"{fn.name} takes {len(py_params)} arguments, got {len(args)}")
    given = dict(zip((p["name"] for p in py_params), args))
    c_args, argtypes, keep, after = [], [], {}, {}
    for p in fn.params:
        name, kind, where = p["name"], p["kind"], f"{fn.name}({p['name']})"
        if kind == "scalar":
            if any(q["kind"] == "buffer" and q["len"] == name for q in fn.params):
                buffer = next(q for q in fn.params if q["kind"] == "buffer" and q["len"] == name)
                value = len(given[buffer["name"]])
            else:
                value = check_scalar(given[name], p["type"], where)
            argtypes.append(scalar_ctype(p["type"]))
            c_args.append(value)
        elif kind == "string":
            value = given[name]
            if type(value) is not bytes or b"\0" in value:
                raise CUnitError(f"{where}: a `const char *` is a bytes without NUL, got {value!r}")
            argtypes.append(ctypes.c_char_p)
            c_args.append(value)
        elif kind == "buffer":
            value = given[name]
            want = bytes if p["const"] else bytearray
            if type(value) is not want:
                raise CUnitError(f"{where}: a {'const ' if p['const'] else ''}buffer is a {want.__name__}, got {value!r}")
            buf = (ctypes.c_ubyte * max(len(value), 1)).from_buffer_copy(bytes(value) or b"\0")
            keep[name] = buf
            argtypes.append(ctypes.c_void_p)
            c_args.append(ctypes.addressof(buf))  # an empty buffer still points somewhere valid
        elif kind == "out":
            cell = scalar_ctype(p["type"])(check_scalar(given[name], p["type"], where))
            keep[name] = cell
            argtypes.append(ctypes.c_void_p)
            c_args.append(ctypes.addressof(cell))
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
            after[name] = bytearray(bytes(keep[name])[:len(given[name])])
        elif p["kind"] == "out":
            after[name] = _from_scalar(keep[name].value, p["type"])
        else:
            after[name] = given[name]
    return result, [after[p["name"]] for p in py_params]
