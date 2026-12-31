"""`analyze`: say, before any port, whether the installed Mojo can port a unit, and why not.

    python -m mojo_anything.analyze <unit.py | module | folder> ... [--fn NAME ...] [--json]

One verdict per unit (DECISIONS.md F1):

- `portable`: every function to port has a Mojo form, packages included;
- `portable with calls into Python`: it needs calls back into Python, each listed (S3);
- `not portable today`: a blocker, named at `file:line`.

The unit is the functions to port: those named with `--fn`, else every exported function, where a
function that cannot be ported is left out (with why) as `bridge` leaves it out. The rule that
decides is shared with `bridge` (F3): `record`'s rule for what it can observe (run in the worker,
next to the original), then a scan of each function's code, and of the project code it reaches,
against the capability matrix for the installed Mojo (F2). `bridge new` runs it and refuses a
unit judged not portable.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import ast
import builtins
import importlib.util
import json
import os
import re
import sys
import sysconfig
from pathlib import Path

from mojo_anything import capabilities, graphs, hierarchies, sources
from mojo_anything.cases import RecordingError, decode_value

PORTABLE, PYTHON, BLOCKED = "portable", "portable with calls into Python", "not portable today"
VERDICTS = (PORTABLE, PYTHON, BLOCKED)  # best first
# What a finding does to a verdict: `blocks` makes it not portable, `python` needs a declared
# call back into Python, `package` needs a community package, `risk` is a trap to port carefully,
# `speed` says a port of the function alone is unlikely to be faster (the verdict is unchanged).
KINDS = ("blocks", "python", "package", "risk", "speed")
# Crossing the bridge (arguments in, result out, through the shim) costs about BRIDGE_NS per
# call with scalars (bench: 360 to 830 ns for colorsys's and bridgekit's ports), and about
# PER_ITEM_NS more for each list, tuple, set or dict item converted at the boundary.
BRIDGE_NS = 400
PER_ITEM_NS = 200
# A function whose original takes less than this many crossings per call is unlikely to be much
# faster ported alone, however fast its Mojo.
CROSSINGS = 3
SPEED_CALLS = 50  # generated calls per function
CALL_LIMIT = 0.1  # seconds: a call that runs longer has work enough
SPEED_BUDGET = 2.0  # seconds for the first pass over a function's calls
SPEED_TIMEOUT = 30.0  # per function: past it, the function has work enough
# Languages a unit may be written in that `analyze` refuses, by file suffix (S1).
OTHER_LANGUAGES = {
    ".js": "JavaScript", ".mjs": "JavaScript", ".ts": "TypeScript", ".rb": "Ruby", ".go": "Go", ".java": "Java",
    ".rs": "Rust", ".cpp": "C++", ".cc": "C++", ".cxx": "C++", ".hpp": "C++", ".cs": "C#", ".php": "PHP",
    ".swift": "Swift", ".kt": "Kotlin", ".scala": "Scala", ".lua": "Lua", ".pl": "Perl", ".r": "R", ".jl": "Julia",
    ".pyx": "Cython", ".mojo": "Mojo",
}
C_SUFFIXES = (".c", ".h")
EXCEPTION_BASES = {name for name in dir(builtins) if name.endswith(("Error", "Exception", "Warning"))}
ENUM_BASES = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"}
CASE_METHODS = {"upper", "lower", "casefold", "title", "capitalize", "swapcase"}
STDLIB_DIRS = {Path(sysconfig.get_paths()[key]).resolve() for key in ("stdlib", "platstdlib")}
# Installed packages live under the stdlib folder (site-packages) but are project code to scan.
PACKAGE_DIRS = {Path(sysconfig.get_paths()[key]).resolve() for key in ("purelib", "platlib")}
FORMAT_SPEC = re.compile(r"\{[^{}]*:[^{}]*\}")
MAX_LINES_SHOWN = 5


class AnalyzeFailed(Exception):
    """Nothing to judge: the matrix or the targets are missing."""


# ---------------------------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------------------------


def load_matrix(version: str | None = None) -> tuple[dict, str | None]:
    """The matrix for the installed Mojo; for a version without one (a nightly), the newest older
    matrix, with a note saying so."""
    version = version or capabilities.installed_compiler()
    if version is None:
        raise AnalyzeFailed("no Mojo compiler found: run inside the pixi environment (pixi run ...)")
    try:
        return capabilities.load(version), None
    except capabilities.CapabilityError:
        pass
    wanted = _minor_key(capabilities.minor_of(version))
    known = sorted((_minor_key(p.stem.removeprefix("mojo-")), p) for p in capabilities.MATRIX_DIR.glob("mojo-*.json"))
    older = [(key, p) for key, p in known if key <= wanted]
    if not older:
        raise AnalyzeFailed(f"no capability matrix for Mojo {version} or an older version")
    matrix = json.loads(older[-1][1].read_text("utf-8"))
    # Its source builds are for its compiler only (`capabilities source` refuses another one).
    matrix.pop("sources", None)
    return matrix, f"Mojo {version} has no capability matrix yet: judged with Mojo {matrix['mojo']}'s"


def _minor_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:2])


# ---------------------------------------------------------------------------------------------
# Reading a unit's source
# ---------------------------------------------------------------------------------------------


class Source:
    """One Python file: the functions, classes and other names it defines at module level (in
    `if` and `try` blocks too), and what its imports bind."""

    def __init__(self, path: Path, tree: ast.Module, root: Path | None = None):
        self.path, self.tree = path, tree
        top = list(_module_level(tree))
        self.functions = {n.name: n for n in top if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.classes = {n.name: n for n in top if isinstance(n, ast.ClassDef)}
        # Every definition of a name (`if ...: def f` / `else: def f`): each is judged.
        self.defs: dict[str, list[ast.AST]] = {}
        for n in top:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.defs.setdefault(n.name, []).append(n)
        self.assigned: dict[str, list[ast.AST]] = {}
        for n in top:
            targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AnnAssign, ast.AugAssign)) else []
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and getattr(n, "value", None) is not None:
                        self.assigned.setdefault(name.id, []).append(n.value)
        self.imports = imports_in(top)
        self.stars = stars_in(top)
        self.optional = optional_imports(tree)
        self.label = os.path.relpath(path, root) if root else path.name


def _module_level(tree: ast.Module):
    """Every node outside function and class bodies."""
    todo = list(tree.body)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            todo.extend(ast.iter_child_nodes(node))


def imports_in(nodes) -> dict[str, str]:
    """Each name an import binds, and the dotted name it stands for (`.mod` for a relative one)."""
    out = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                out[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name != "*":
                    out[alias.asname or alias.name] = f"{base}.{alias.name}" if base and not base.endswith(".") else base + alias.name
    return out


# Handlers that make an import optional. `except Exception` and a bare `except` catch more than a
# failed import, but they can only make analyze say "a call", never hide one: the module is
# judged optional only when it is also not installed.
IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def optional_imports(tree: ast.Module) -> set[str]:
    """Top-level modules imported in a `try` whose handlers catch ImportError (or a bare
    except): an optional accelerator, used only when it is there."""
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        caught = set()
        for handler in node.handlers:
            if handler.type is None:
                caught.add("BaseException")
            else:
                caught |= {n.id if isinstance(n, ast.Name) else n.attr for n in ast.walk(handler.type) if isinstance(n, (ast.Name, ast.Attribute))}
        if not caught & IMPORT_ERRORS:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Import):
                out |= {alias.name.split(".")[0] for alias in stmt.names}
            elif isinstance(stmt, ast.ImportFrom) and stmt.module and not stmt.level:
                out.add(stmt.module.split(".")[0])
    return out


def _installed(module: str, folder: Path) -> bool:
    """Whether the original, which runs with its own folder first on the path, can import it."""
    import importlib.machinery

    try:
        return importlib.machinery.PathFinder.find_spec(module, [str(folder), *sys.path]) is not None or module in sys.builtin_module_names
    except (ImportError, ValueError):
        return False


def stars_in(nodes) -> list[tuple[str, int]]:
    """The modules `from x import *` reads, with the line."""
    return [("." * n.level + (n.module or ""), n.lineno) for n in nodes
            if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)]


def read_source(path: Path, root: Path | None = None) -> Source:
    """Parse a file (in the encoding it declares); `Blocked` when it cannot be read or parsed
    (refused, never skipped)."""
    try:
        data = path.read_bytes()
    except OSError as e:
        raise Blocked(path, 0, "unreadable", f"cannot be read: {e}") from None
    try:
        return Source(path, ast.parse(data, filename=str(path)), root)
    except (SyntaxError, ValueError) as e:
        raise Blocked(path, getattr(e, "lineno", None) or 0, "syntax", f"does not parse: {getattr(e, 'msg', e)}") from None


class Blocked(Exception):
    def __init__(self, path: Path, line: int, what: str, why: str):
        super().__init__(why)
        self.path, self.line, self.what, self.why = path, line, what, why


def resolve_target(target: str) -> Path:
    """The file of a unit given as a path or as an importable module name."""
    path = Path(target)
    if path.exists() or path.suffix.lower() in (".py", *C_SUFFIXES, *OTHER_LANGUAGES):
        return path
    try:
        spec = importlib.util.find_spec(target)
    except (ImportError, ValueError):
        spec = None
    if spec is None or not spec.origin or not spec.origin.endswith(".py"):
        raise AnalyzeFailed(f"{target} is neither a file nor an importable Python module with a source")
    return Path(spec.origin)


# ---------------------------------------------------------------------------------------------
# Scanning a function against the matrix
# ---------------------------------------------------------------------------------------------


def _nodes(node: ast.AST):
    """`node` and its descendants, without annotations (types are the boundary's business)."""
    todo = [node]
    while todo:
        node = todo.pop()
        yield node
        for field, value in ast.iter_fields(node):
            if field in ("annotation", "returns", "type_comment", "type_params"):
                continue
            if isinstance(value, ast.AST):
                todo.append(value)
            elif isinstance(value, list):
                todo.extend(v for v in value if isinstance(v, ast.AST))


# Valid Python names that Mojo refuses wherever a name is bound (`match` and `case` are soft
# keywords in Python; `enum`, `union` and `guard` are keywords since 1.3), and those it refuses as
# a parameter name only: the port renames them.
MOJO_KEYWORDS = {"match", "case", "ref", "var", "struct", "trait", "comptime", "fn", "Self", "enum", "union", "guard"}
MOJO_PARAM_KEYWORDS = {"out", "mut", "deinit", "imm", "read"}


def _keyword_name(node: ast.AST) -> str | None:
    """The Mojo keyword a node binds as a name (a variable, parameter, function, class, field,
    exception or import alias, match capture), if any."""
    if isinstance(node, ast.arg):
        return node.arg if node.arg in MOJO_KEYWORDS | MOJO_PARAM_KEYWORDS else None
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        name = node.id
    elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and isinstance(node.value, ast.Name) and node.value.id == "self":
        name = node.attr  # a field, should the class become a struct
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        name = node.name
    elif isinstance(node, ast.alias):
        name = node.asname
    else:
        return None
    return name if name in MOJO_KEYWORDS else None


# Arguments of `sum` that are ints whatever the function's inputs: no float-sum risk.
INT_VALUED = {"range", "len", "ord", "int"}


def _int_valued(node: ast.AST) -> bool:
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        node = node.elt
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in INT_VALUED


def _float_sum(node: ast.Call, names: dict[str, str]) -> bool:
    """A call to the built-in `sum` (on what may be floats) or to `math.fsum`, by any name."""
    func = node.func
    if isinstance(func, ast.Name):
        target = names.get(func.id, "builtins." + func.id)
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        target = names.get(func.value.id, func.value.id) + "." + func.attr
    else:
        return False
    if target == "math.fsum":
        return True
    return target == "builtins.sum" and not (node.args and _int_valued(node.args[0]))


def _power(exponent: ast.AST) -> list[str]:
    """The risks of `**` (or `pow`) with this exponent: none for a non-negative int constant; a
    float one may round otherwise; any other may be negative, which aborts on an `Int`."""
    value = exponent.operand if isinstance(exponent, ast.UnaryOp) and isinstance(exponent.op, (ast.USub, ast.UAdd)) else exponent
    if isinstance(value, ast.Constant) and type(value.value) is int and not (isinstance(exponent, ast.UnaryOp) and isinstance(exponent.op, ast.USub)):
        return []
    if isinstance(value, ast.Constant) and type(value.value) is float:
        return ["float-pow"]
    return ["float-pow", "int-negative-power"]


def _constructs(node: ast.AST, string_params: set[str], names: dict[str, str] | None = None) -> list[str]:
    """The matrix's language ids a node is an instance of (`names`: what the imports bind)."""
    found = []
    if isinstance(node, (ast.Yield, ast.YieldFrom)):
        found.append("generators")
    elif isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.AsyncFunctionDef)):
        found.append("async")
    elif isinstance(node, ast.Lambda):
        found.append("lambda")
    elif isinstance(node, ast.GeneratorExp):
        found.append("generator-expressions")
    elif isinstance(node, ast.JoinedStr):
        found.append("f-strings")
        if any(isinstance(v, ast.FormattedValue) and v.format_spec is not None for v in node.values):
            found.append("format-spec")
    elif isinstance(node, ast.Global):
        found.append("global-variables")
    elif isinstance(node, ast.NamedExpr):
        found.append("walrus")
    elif isinstance(node, ast.Assert):
        found.append("assert")
    elif isinstance(node, ast.Delete):
        found.append("del")
    elif isinstance(node, ast.For) and node.orelse:
        found.append("for-else")
    elif isinstance(node, ast.Match):
        found.append("match")
    elif isinstance(node, ast.MatchMapping):
        found.append("match-mapping")
    elif isinstance(node, ast.MatchClass) and (node.patterns or not node.kwd_patterns):
        found.append("match-class-pattern")  # positional arguments, or a type test like `case str()`
    elif isinstance(node, ast.ClassDef):
        bases = {b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in node.bases} - {"object"}
        if bases & EXCEPTION_BASES:
            found.append("custom-exceptions")
        elif bases & ENUM_BASES:
            found.append("enums")
        else:
            found.append("inheritance" if bases else "class")
    elif isinstance(node, ast.List) and isinstance(node.ctx, ast.Load):
        found.append("list-literal")
    elif isinstance(node, (ast.Set, ast.SetComp)):
        found.append("sets")
    elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        found.append("bytes")
    elif isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Div):
            found.append("int-division")
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and not (isinstance(node.right, ast.Constant) and node.right.value):
            found.append("zero-division")
        if isinstance(node.op, ast.Pow):
            found += _power(node.right)
    elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Pow):
        found += _power(node.value)
    elif isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        if any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops) and not any(isinstance(o, ast.Constant) and o.value is None for o in operands):
            found.append("identity")
    elif isinstance(node, ast.Subscript):
        index = node.slice
        if isinstance(index, ast.Slice):
            found.append("slices")
        elif isinstance(index, ast.UnaryOp) and isinstance(index.op, ast.USub):
            found.append("negative-index")
        if isinstance(node.value, ast.Name) and node.value.id in string_params:
            found.append("str-index")
    elif isinstance(node, ast.ExceptHandler) and node.type is not None:
        caught = {n.id for n in ast.walk(node.type) if isinstance(n, ast.Name)}
        found += [{"IndexError": "index-error", "KeyError": "dict-missing-key", "ZeroDivisionError": "zero-division"}[c]
                  for c in sorted(caught & {"IndexError", "KeyError", "ZeroDivisionError"})]
    elif isinstance(node, ast.Call):
        func = node.func
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            found.append("star-call")
        if _float_sum(node, names or {}):
            found.append("float-sum")
        if isinstance(func, ast.Name):
            found += {"round": ["round"], "sorted": ["sort"], "set": ["sets"], "frozenset": ["sets"], "bytes": ["bytes"],
                      "bytearray": ["bytes"], "open": ["files"], "repr": ["str-repr"]}.get(func.id, [])
            if func.id == "pow" and len(node.args) == 2 and (names or {}).get("pow", "builtins.pow") == "builtins.pow":
                found += _power(node.args[1])
            elif func.id == "pow" and (names or {}).get("pow") == "math.pow":
                found.append("float-pow")  # `from math import pow`: always a float power
            if func.id == "len" and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in string_params:
                found.append("str-len")
        elif isinstance(func, ast.Attribute):
            if func.attr == "pow" and isinstance(func.value, ast.Name) and (names or {}).get(func.value.id, func.value.id) == "math":
                found.append("float-pow")  # math.pow is always a float power
            if func.attr == "sort":
                found.append("sort")
            elif func.attr in CASE_METHODS:
                found.append("str-case")
            elif func.attr in ("find", "rfind"):
                found.append("str-find")
            elif func.attr == "format" and isinstance(func.value, ast.Constant) and isinstance(func.value.value, str) and FORMAT_SPEC.search(func.value.value):
                found.append("format-spec")
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and node.args.kwarg is not None:
        found.append("kwargs")
    return found


def _own_chain(source: Source, cls: ast.ClassDef) -> bool:
    """Whether every base from `cls` up to its root is a class of the unit itself (single
    inheritance): the hierarchies tools port (docs/hierarchies.md)."""
    seen = set()
    while cls.bases:
        if len(cls.bases) != 1 or not isinstance(cls.bases[0], ast.Name):
            return False
        name = cls.bases[0].id
        if name == "object":
            return True
        if name in seen or not isinstance(source.classes.get(name), ast.ClassDef):
            return False
        seen.add(name)
        cls = source.classes[name]
    return True


class Scan:
    """The findings for one function: its body and the project code it reaches."""

    def __init__(self, analysis: Analysis, source: Source, name: str, string_params: set[str], nodes: list[ast.AST] | None = None):
        self.analysis, self.findings, self.seen = analysis, [], set()
        self.string_params = string_params
        self.function = name
        self.enum_body = False  # inside the body of a class whose base is enum's
        for node in nodes if nodes is not None else source.defs[name]:  # a method's node, for a ported class
            self.follow(source, node, None)

    def add(self, kind: str, what: str, why: str, source: Source, line: int, via: str | None) -> None:
        self.findings.append({"kind": kind, "what": what, "why": why + (f" (through {via})" if via else ""),
                              "path": source.label, "line": line, "function": self.function})

    def construct(self, what: str, source: Source, line: int, via: str | None, detail: str = "") -> None:
        entry = self.analysis.language.get(what)
        if entry is None:  # a renamed id must not quietly switch a check off
            raise AnalyzeFailed(f"the capability matrix for Mojo {self.analysis.matrix['mojo']} has no language entry {what!r}")
        label = what + (f" ({detail})" if detail else "")
        if what == "files":  # works in Mojo, but gate counts a port reading files as a call to declare
            self.add("python", label, entry["note"], source, line, via)
        elif entry["status"] == "trap":
            self.add("risk", label, entry["note"], source, line, via)
        elif entry["status"] == "unsupported":
            kind = {"rewrite": "risk", "python": "python", "none": "blocks"}[entry["fallback"]]
            self.add(kind, label, ("no Mojo form: " if kind != "risk" else "rewrite: ") + entry["note"], source, line, via)

    def follow(self, source: Source, node: ast.AST, via: str | None) -> None:
        key = (source.path, id(node))
        if key in self.seen:
            return
        self.seen.add(key)
        imports = [n for n in _nodes(node) if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {**source.imports, **imports_in(imports)}
        for base, line in source.stars + stars_in(imports):
            names = {**self.star(source, base, line, via), **names}
        # Names the function binds itself (parameters, assignments) shadow the module's.
        shadow: set[str] = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            shadow = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if a is not None}
            shadow |= {n.id for n in _nodes(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            shadow -= {name for n in _nodes(node) if isinstance(n, ast.Global) for name in n.names}
        parents = {child: parent for parent in _nodes(node) for child in ast.iter_child_nodes(parent)}
        # An Enum or exception base of a class is judged by its trap (enums, custom-exceptions),
        # not as a use of its module.
        judged = set()
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if _trap_base(base, names, source):
                    judged |= {id(n) for n in ast.walk(base)}
        for n in _nodes(node):
            line = getattr(n, "lineno", getattr(node, "lineno", 0))
            if n is node and isinstance(node, ast.ClassDef):
                continue  # a class followed from its use: judged by uses_class
            if id(n) in judged:
                continue
            for what in _constructs(n, self.string_params if via is None else set(), names):
                self.construct(what, source, line, via)
            if keyword_name := _keyword_name(n):
                self.construct("mojo-keywords", source, line, via, keyword_name)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for deco in n.decorator_list:
                    target = deco.func if isinstance(deco, ast.Call) else deco
                    name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else ""
                    if name == "property":
                        self.construct("property", source, deco.lineno, via)
                    elif name not in ("staticmethod", "classmethod"):
                        self.construct("decorators", source, deco.lineno, via, f"@{name}" if name else "")
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in shadow:
                if n.id in names:
                    dotted = names[n.id]
                    up = n
                    while isinstance(parents.get(up), ast.Attribute) and parents[up].value is up:
                        up = parents[up]
                        dotted += "." + up.attr
                    self.module(dotted, source, line, via)
                elif n.id in source.functions:
                    for helper in source.defs[n.id]:
                        if helper is not node and not isinstance(helper, ast.ClassDef):
                            self.follow(source, helper, via or n.id)
                elif n.id in source.classes:
                    self.uses_class(source, n.id, line, via)
                elif n.id in source.assigned:  # a module-level value: `WORD = re.compile(...)`, a table of functions
                    for value in source.assigned[n.id]:
                        self.follow(source, value, via or n.id)

    def star(self, source: Source, base: str, line: int, via: str | None) -> dict[str, str]:
        """What `from base import *` binds: a project module's public names, judged as used;
        any other module is judged as used as a whole."""
        sibling = self.analysis.sibling(source, base)
        if sibling is None:
            self.module(base, source, line, via)
            return {}
        other = sibling[0]
        public = [n for n in [*other.functions, *other.classes, *other.assigned] if not n.startswith("_")]
        return {n: f"{base}.{n}" for n in public}

    def uses_class(self, source: Source, name: str, line: int, via: str | None) -> None:
        for cls in source.defs[name]:
            if isinstance(cls, ast.ClassDef):
                self.class_def(source, cls, name, via)

    def class_def(self, source: Source, cls: ast.ClassDef, name: str, via: str | None) -> None:
        if (source.path, id(cls)) in self.seen:
            return
        bases = [b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "" for b in cls.bases]
        subclasses = [c.name for c in source.classes.values() if any(isinstance(b, ast.Name) and b.id == name for b in c.bases)]
        if any(_trap_base(b, source.imports, source) and ast.unparse(b).split(".")[-1] in EXCEPTION_BASES for b in cls.bases) \
                or any(b in source.classes and _is_exception(source, b) for b in bases):
            self.construct("custom-exceptions", source, cls.lineno, via, f"class {name}")
        elif any(_trap_base(b, source.imports, source) and ast.unparse(b).split(".")[-1] in ENUM_BASES for b in cls.bases):
            self.construct("enums", source, cls.lineno, via, f"class {name}")
        elif [b for b in bases if b not in ("object", "")] or subclasses:
            hierarchy = f"class {name}({', '.join(ast.unparse(b) for b in cls.bases)})" if bases else f"class {name}, subclassed by {', '.join(subclasses)}"
            if self.analysis.unit is not None and source.path.resolve() == self.analysis.unit and _own_chain(source, cls):
                # A hierarchy of the unit itself: ported as its classes (docs/hierarchies.md); a
                # function using its instances is not yet, unlike one using a class on its own.
                self.add("blocks", f"hierarchy instances ({hierarchy})",
                         "a function that builds or reads instances of a class hierarchy is not ported yet (the hierarchy itself is: "
                         "docs/hierarchies.md); keep the function in Python, or move its work into a method", source, cls.lineno, via)
            else:
                self.construct("inheritance", source, cls.lineno, via, hierarchy)
        else:
            self.construct("class", source, cls.lineno, via, f"class {name}")
        enum_class = any(_trap_base(b, source.imports, source) and ast.unparse(b).split(".")[-1] in ENUM_BASES for b in cls.bases)
        outer, self.enum_body = self.enum_body, enum_class
        try:
            self.follow(source, cls, via or name)
        finally:
            self.enum_body = outer
        for base in bases:
            if base in source.classes:
                self.uses_class(source, base, cls.lineno, via or name)
        for sub in subclasses:
            self.uses_class(source, sub, cls.lineno, via or name)

    def module(self, dotted: str, source: Source, line: int, via: str | None) -> None:
        """A name from an import: the standard library against the matrix, project code followed,
        anything else a call back into Python."""
        top = dotted.lstrip(".").split(".")[0]
        sibling = self.analysis.sibling(source, dotted)
        if sibling is not None:
            other, rest = sibling
            through = via or f"{other.path.stem}.{rest[0]}" if rest else via
            if rest and rest[0] in other.functions:
                for helper in other.defs[rest[0]]:
                    if not isinstance(helper, ast.ClassDef):
                        self.follow(other, helper, through)
            if rest and rest[0] in other.classes:
                self.uses_class(other, rest[0], line, through)
            if rest and rest[0] in other.assigned:  # `from patterns import WORD`
                for value in other.assigned[rest[0]]:
                    self.follow(other, value, through)
            return
        if dotted.startswith("."):
            self.add("risk", dotted, "project code analyze could not find: check it by hand", source, line, via)
            return
        if top in ("__future__", "typing", "builtins"):
            return
        if top in source.optional and not _installed(top, source.path.resolve().parent):
            self.add("risk", top, f"`{top}` is imported only if it can be (try/except ImportError), and it is not installed where "
                     "the original runs: the original takes the path without it, and so must the port", source, line, via)
            return
        if top not in sys.stdlib_module_names:
            self.add("python", top, f"`{top}` is not part of Python's standard library: the port calls it through Python", source, line, via)
            return
        entry = self.analysis.stdlib_entry(dotted)
        if entry is None:
            self.add("python", top, f"`{top}` is not in the capability matrix, so it is taken to have no Mojo form: the port calls it through Python", source, line, via)
            return
        name = entry["python"]
        if entry["status"] == "partial":
            self.add("risk", name, f"partly in Mojo ({', '.join(entry['mojo'])}): {entry['note']}", source, line, via)
            return
        enum_helper = dotted.split(".")[-1] in ("auto", "unique", "verify") and dotted.split(".")[0] == "enum"
        if entry.get("fallback") == "rewrite" and (name != "enum" or (self.enum_body and enum_helper)):
            # enum's rewrite holds for auto() in an enum class body (its bases are judged by the
            # enums trap); Enum("E", names) or isinstance(x, Enum) elsewhere have none.
            self.add("risk", name, f"no Mojo stdlib module; rewrite: {entry['note']}", source, line, via)
            return
        packages = self.analysis.packages
        ready = [c for c in entry["community"] if packages.get(c, {}).get("status") == "imports"]
        if ready:
            self.add("package", name, f"no Mojo stdlib module; community package {', '.join(ready)} imports with Mojo {self.analysis.compiler}"
                     f"{self.analysis.as_of(ready)}", source, line, via)
            return
        built = [c for c in entry["community"] if c in self.analysis.source_builds]
        if built:
            # The channel's build lags, but the source builds with this compiler (#66): the user decides.
            src = self.analysis.source_builds[built[0]]
            self.add("package", name, f"no Mojo stdlib module; community package {built[0]} lags on the channel but builds from its source"
                     f" ({src['repo']} at {src['commit'][:12]}, {src['license']}, checked {src['checked']}): with the user's yes, "
                     f"`capabilities source {built[0]} --yes`, then the port imports `{sources.module(src)}`. Its own code, not Python's:"
                     f" diff and fuzz show where it differs", source, line, via)
            return
        why = "; ".join(f"{c} {packages[c]['status'] if c in packages else 'is not in the channel'}"
                        + (f" ({packages[c]['why']})" if c in packages and packages[c].get("why") else "") for c in entry["community"])
        self.add("python", name, "no Mojo stdlib module" + (f", and no community package imports: {why}{self.analysis.as_of(entry['community'])}" if why else " nor community package")
                 + (f". {entry['note']}" if entry.get("note") else ""), source, line, via)


def _in_stdlib(path: Path) -> bool:
    path = path.resolve()
    return any(path.is_relative_to(d) for d in STDLIB_DIRS) and not any(path.is_relative_to(d) for d in PACKAGE_DIRS)


def _trap_base(base: ast.expr, names: dict[str, str], source: Source) -> bool:
    """Whether a class base is judged by a trap, not as a use of its module: `enum`'s Enum and
    friends (imported from `enum`), or a builtin exception nothing in the file shadows."""
    dotted = ast.unparse(base)
    head = dotted.split(".")[0]
    resolved = names.get(head, "") + dotted[len(head):] if head in names else dotted
    if resolved.split(".")[0] == "enum" and resolved.split(".")[-1] in ENUM_BASES:
        return True
    return isinstance(base, ast.Name) and base.id in EXCEPTION_BASES and base.id not in names \
        and base.id not in source.classes and base.id not in source.assigned


def _is_exception(source: Source, name: str, depth: int = 0) -> bool:
    cls = source.classes.get(name)
    if cls is None or depth > 20:
        return False
    for b in cls.bases:
        base = b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else ""
        if base in EXCEPTION_BASES or _is_exception(source, base, depth + 1):
            return True
    return False


# ---------------------------------------------------------------------------------------------
# A unit's verdict
# ---------------------------------------------------------------------------------------------


class Analysis:
    def __init__(self, matrix: dict):
        self.matrix = matrix
        self.language = {e["id"]: e for e in matrix["language"]}
        self.stdlib = {e["python"]: e for e in matrix["stdlib"]}
        self.packages = {e["name"]: e for e in matrix["packages"].get("entries", [])}
        self.source_builds = sources.by_name(matrix)
        self.compiler = matrix["packages"].get("compiler", matrix["compiler"])
        self.live = set(matrix["packages"].get("live", []))  # checked on the channels now (--live-packages)
        self.sources: dict[Path, Source | None] = {}
        self.root: Path | None = None  # the unit's folder: findings name files relative to it
        self.unit: Path | None = None  # the unit's own file

    def as_of(self, names) -> str:
        """`; checked on the channel now` for packages `--live-packages` checked; nothing for
        those from the snapshot, whose date and age the report says once (`snapshot_line`)."""
        return "; checked on the channel now" if names and set(names) <= self.live else ""

    def stdlib_entry(self, dotted: str) -> dict | None:
        parts = dotted.split(".")
        for n in range(len(parts), 0, -1):
            entry = self.stdlib.get(".".join(parts[:n]))
            if entry is not None:
                return entry
        return None

    def sibling(self, source: Source, dotted: str) -> tuple[Source, list[str]] | None:
        """The project file a dotted import name points into (a sibling module or package of the
        unit), and the rest of the name."""
        level = len(dotted) - len(dotted.lstrip("."))
        parts = dotted.lstrip(".").split(".")
        base = source.path.resolve().parent
        for _ in range(max(level - 1, 0)):
            base = base.parent
        for n in range(len(parts), 0, -1):
            for candidate in (base.joinpath(*parts[:n]).with_suffix(".py"), base.joinpath(*parts[:n], "__init__.py")):
                if (candidate.is_file() and candidate.resolve() != source.path.resolve()
                        and not _in_stdlib(candidate)):  # the stdlib goes by the matrix
                    other = self.load(candidate)
                    if other is not None:
                        return other, parts[n:]
        return None

    def load(self, path: Path) -> Source | None:
        path = path.resolve()
        if path not in self.sources:
            try:
                self.sources[path] = read_source(path, self.root)
            except Blocked:
                self.sources[path] = None
        return self.sources[path]


def _verdict(findings: list[dict]) -> str:
    kinds = {f["kind"] for f in findings}
    return BLOCKED if "blocks" in kinds else PYTHON if "python" in kinds else PORTABLE


def analyze_unit(target: str, functions: list[str] | None = None, *, matrix: dict, described: dict | None = None,
                 load_timeout: float = 60.0, speed: bool = False, inputs: dict[str, list] | None = None) -> dict:
    """The verdict for one unit. `described` is `bridge`'s description of it (from the worker),
    when the caller already has one. With `speed`, each function to port is also run on
    generated calls and timed, to say whether a port of it alone could be faster."""
    report = {"unit": target, "verdict": BLOCKED, "functions": {}, "left_out": {}, "findings": [], "ported": [], "classes": {}, "ported_classes": []}

    def refuse(path: Path, line: int, what: str, why: str) -> dict:
        report["findings"].append({"kind": "blocks", "what": what, "why": why, "path": path.name, "line": line, "lines": [line], "functions": []})
        return report

    path = resolve_target(target)
    report["unit"] = str(path)
    suffix = path.suffix.lower()
    if suffix == ".h":
        return refuse(path, 0, "language", "a C header: the unit is the .c file that defines the functions (analyze that)")
    if suffix in C_SUFFIXES:  # #20: no fallback to C inside a port, so portable or not, never "with calls"
        from mojo_anything.c_analyze import analyze_c

        if inputs:
            raise AnalyzeFailed("--inputs with --speed times a Python unit's calls; a C unit is not timed")
        return analyze_c(path, functions, report)
    if suffix != ".py":
        language = OTHER_LANGUAGES.get(suffix)
        if language:
            return refuse(path, 0, "language", f"a {language} unit: Mojo has no verified bridge to {language}, so only Python and C units are ported (DECISIONS.md S1)")
        return refuse(path, 0, "language", "not a Python file (.py): only Python and C units are ported (DECISIONS.md S1)")
    if not path.is_file():
        raise AnalyzeFailed(f"{path} does not exist")
    analysis = Analysis(matrix)
    analysis.root = path.resolve().parent
    try:
        source = read_source(path, analysis.root)
    except Blocked as e:
        return refuse(path, e.line, e.what, e.why)
    analysis.sources[path.resolve()] = source
    analysis.unit = path.resolve()

    # Classes are judged by their source (docs/classes.md); `--fn` may name them.
    class_names = [n for n in (functions or []) if n in source.classes]
    if class_names:  # a hierarchy is ported or refused whole (docs/hierarchies.md)
        from mojo_anything import hierarchies

        class_names = list(dict.fromkeys(m for n in class_names for m in (hierarchies.members(n, source.classes) or [n])))
    requested = functions
    functions = [n for n in functions if n not in source.classes] if functions else functions
    # What `record` can observe: the rule bridge applies, run next to the original (methods too).
    if described is None:
        from mojo_anything.bridge import BridgeFailed, describe_unit

        try:
            described = describe_unit(target, requested, load_timeout)  # as given: a module name keeps its package
        except BridgeFailed as e:
            return refuse(path, 0, "import", f"cannot be imported, so nothing can be recorded: {e}")
    # A reason the arena gives (docs/hierarchies.md, part 2) is not record's: it says so.
    arena_reasons = set(described.get("arena_reasons", ()))
    unfit = {name: {"kind": "blocks", "what": "fields holding instances" if name in arena_reasons else "record", "path": path.name,
                    "why": "no such exported function or class in the unit" if why == "is not an exported function of the unit"
                    else f"it {why}" if name in arena_reasons else f"record cannot observe it: it {why}",
                    "line": source.functions[name].lineno if name in source.functions else 0, "function": name}
             for name, why in described["skipped"].items()}

    per_function: dict[str, list[dict]] = {}
    for name, fn in described["functions"].items():
        node = source.functions.get(name)
        if node is None:  # defined in the module some other way: nothing to scan
            per_function[name] = [{"kind": "blocks", "what": "source", "why": "not defined by a `def` analyze can read, so nothing shows it can be ported",
                                   "path": path.name, "line": 0, "function": name}]
            continue
        strings = {p["name"] for p in fn["params"] if p["mojo"] == "String"}
        findings = Scan(analysis, source, name, strings).findings
        findings += _boundary(name, fn, node, path.name)
        if fn.get("arena"):  # it takes or returns instances of a graph class (docs/hierarchies.md, part 2)
            # Its port takes the arena and ids: part 1's rule for a function using a
            # hierarchy's instances is not its.
            findings = [f for f in findings if not f["what"].startswith("hierarchy instances (")]
        per_function[name] = findings
    for name, finding in unfit.items():
        per_function[name] = [finding]

    per_class, plans = _judge_classes(analysis, source, path, class_names, explicit=bool(functions or class_names))
    for name, why in described.get("skipped_classes", {}).items():
        # A hierarchy's class: its plan says why, but not the arena's reasons (a signature no index type takes).
        if name in per_class and (not plans[name].hierarchy or name in arena_reasons):
            arena = name in arena_reasons
            per_class[name].insert(0, {"kind": "blocks", "what": "fields holding instances" if arena else "record", "path": path.name,
                                       "line": plans[name].line, "function": name, "why": f"it {why}" if arena else f"record cannot observe it: {why}"})
            if arena and plans[name].hierarchy:  # a hierarchy is ported or refused whole (docs/hierarchies.md)
                for other in plans[name].hierarchy:
                    if other != name and other in per_class:
                        per_class[other].append({"kind": "blocks", "what": "hierarchy", "path": path.name, "line": plans[other].line, "function": other,
                                                 "why": f"refused with its hierarchy: {name} is refused at line {plans[name].line} (fields holding instances)"})
    for name, info in described.get("classes", {}).items():
        # A class that is not a graph class but takes or returns their instances: its port would
        # take the arena, which bridge does not bind for it (docs/hierarchies.md, part 2).
        fns = [info["init"], *info["methods"].values(), *info.get("copies", {}).values()]
        if name in per_class and "node" not in info and any(fn.get("arena") for fn in fns):
            per_class[name].append({"kind": "blocks", "what": "fields holding instances", "path": path.name, "line": plans[name].line,
                                    "function": name, "why": graphs.NO_ARENA_METHODS})
    chosen_classes = set(class_names) if (functions or class_names) else set(per_class)
    for name in sorted(per_class):
        verdict = _verdict(per_class[name])
        if not class_names and verdict == BLOCKED:
            first = next(f for f in per_class[name] if f["kind"] == "blocks")
            report["left_out"][name] = f"{first['path']}:{first['line']}: {first['what']}: {first['why']}"
            chosen_classes.discard(name)
        report["classes"][name] = {"verdict": verdict, "line": plans[name].line, "fields": plans[name].fields,
                                   "kinds": plans[name].kinds, "methods": plans[name].methods, "base": plans[name].base}

    chosen = set(functions) if functions else (set() if class_names else set(per_function))
    for name in sorted(per_function):
        verdict = _verdict(per_function[name])
        if not functions and not class_names and verdict == BLOCKED:
            first = next(f for f in per_function[name] if f["kind"] == "blocks")
            report["left_out"][name] = f"{first['path']}:{first['line']}: {first['what']}: {first['why']}"
            chosen.discard(name)
        line = source.functions[name].lineno if name in source.functions else 0
        report["functions"][name] = {"verdict": verdict, "line": line}
    if chosen or chosen_classes:
        report["findings"] = _merge([f for name in sorted(chosen) for f in per_function[name]]
                                    + [f for name in sorted(chosen_classes) for f in per_class[name]])
        report["verdict"] = _verdict(report["findings"])
    else:  # nothing portable: every blocker counts
        report["findings"] = _merge([f for name in sorted(per_function) for f in per_function[name]]
                                    + [f for name in sorted(per_class) for f in per_class[name]])
        report["left_out"] = {}
        if not report["findings"]:
            private = sorted(n for n in source.functions if n.startswith("_") and not n.startswith("__"))
            refuse(path, 0, "functions", "has no exported function to port" + (
                f"; its functions are private ({', '.join(private[:6])}): name them with --fn to port them" if private else ""))
        report["verdict"] = BLOCKED
    report["ported"] = sorted(chosen)
    report["ported_classes"] = sorted(chosen_classes) if (chosen or chosen_classes) else []
    unknown = sorted(set(inputs or {}) - set(source.functions))
    if unknown:
        raise AnalyzeFailed(f"--inputs names functions {path.name} does not define: {', '.join(unknown)}")
    if speed and report["verdict"] != BLOCKED and report["ported"]:
        report["findings"] = _merge(report["findings"] + _speed(target, report["ported"], source, path.name, load_timeout, inputs))
    return report


def _judge_classes(analysis: Analysis, source: Source, path: Path, named: list[str], *, explicit: bool) -> tuple[dict, dict]:
    """The findings for each class to judge: the public ones, or those `--fn` names. Structure by
    `classes.plan_class`, each method's body by `Scan`, as a function's."""
    from mojo_anything.classes import plan_class

    from mojo_anything import hierarchies

    if explicit:
        names = named or []
    else:
        names = [n for n in source.classes if not n.startswith("_")]
    # A hierarchy is ported or refused whole (docs/hierarchies.md): naming one class names it all.
    names = list(dict.fromkeys(m for n in names for m in (hierarchies.members(n, source.classes) or [n])))
    per_class, plans, siblings = {}, {}, {}
    graph = graphs.graph_classes(source.classes)  # docs/hierarchies.md, part 2
    for name in names:
        cls = source.classes[name]
        plan = plans[name] = plan_class(cls, source.classes, source.tree, source.assigned, source.functions, siblings=siblings)
        findings = [{"kind": "blocks", "what": what, "why": why, "path": path.name, "line": line, "function": name} for line, what, why in plan.blocks]
        findings += [{"kind": "risk", "what": what, "why": why, "path": path.name, "line": line, "function": name} for line, what, why in plan.risks]
        if not [b for b in plan.blocks if b[1] != "hierarchy"]:  # its own reasons: its hierarchy's are said there
            # The class itself, and the rest of its hierarchy, are judged above: not again as
            # classes a method uses.
            judged = plan.hierarchy or [name]
            if name in graph:  # a node: the instances of the graph its methods use are the arena's
                judged = [*judged, *sorted(graph)]
            abstract = hierarchies.abstract_methods(name, source.classes) if plan.hierarchy else set()
            for stmt in cls.body:
                # An abstract method is no method of the class (docs/hierarchies.md): its body is not scanned.
                if isinstance(stmt, ast.FunctionDef) and not (stmt.name in abstract or plan.hierarchy and hierarchies.abstract_root(name, source.classes)
                                                              and hierarchies.abstract_decorated(stmt, source.classes)):
                    findings += [f for f in Scan(analysis, source, f"{name}.{stmt.name}", set(), [stmt]).findings
                                 if not any(f["what"] in (f"class (class {c})",) or f["what"].startswith(tuple(f"{k} (class {c}{e}" for k in ("inheritance", "hierarchy instances") for e in "(,"))
                                            or f["why"].endswith(f"(through {c})") for c in judged)]
        per_class[name] = findings
    return per_class, plans


def _speed(target: str, names: list[str], source: Source, label: str, load_timeout: float, inputs: dict[str, list] | None) -> list[dict]:
    """A `speed` finding for each entry point (a function no other ported one calls) whose
    original does less work per call than CROSSINGS crossings of the bridge; an informational
    one for a function that could not be timed. Each function is timed by its own request, so a
    call that hangs or crashes loses only that function."""
    from mojo_anything.record import Original, RecordFailed

    calls_of = {}
    for name in names:
        node = source.functions.get(name)
        calls_of[name] = {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)} - {name} if node else set()
    def reaches(start: str, goal: str) -> bool:
        seen, todo = set(), [start]
        while todo:
            name = todo.pop()
            if name == goal:
                return True
            if name not in seen:
                seen.add(name)
                todo.extend(calls_of.get(name, ()))
        return False

    # Not entry points: functions another ported one calls, unless they reach it back (mutual
    # recursion, over any cycle: all of it is judged).
    called = {callee for caller, callees in calls_of.items() for callee in callees
              if callee in calls_of and not reaches(callee, caller)}
    out = []
    for name in names:
        if name in called:
            continue
        line = source.functions[name].lineno if name in source.functions else 0
        calls = (inputs or {}).get(name)
        where = (f"the {len(calls)} calls in --inputs" if calls else
                 "small generated inputs (a few items per list, short strings; pass real calls with --inputs)")
        original = Original(target, SPEED_TIMEOUT, load_timeout)
        try:
            status, answer = original.request(("speed", name, calls, SPEED_CALLS, 0, 0.05, CALL_LIMIT, SPEED_BUDGET,
                                               (BRIDGE_NS, PER_ITEM_NS, CROSSINGS)), SPEED_TIMEOUT)
        except RecordFailed as e:
            status, answer = "error", str(e)
        finally:
            original.close()
        if status == "timeout":
            continue  # calls that ran past the deadline (in C code the limit cannot stop): work enough
        if status != "ok" or answer.get("error"):
            why = f"took longer than {SPEED_TIMEOUT:g}s" if status == "timeout" else f"{status}: {answer if status != 'ok' else answer['error']}"
            out.append({"kind": "speed", "what": "not timed", "path": label, "line": line, "function": name,
                        "why": f"the work per call was not estimated ({why})"})
        elif "enough" in answer:
            continue  # a call ran over the limit: work enough per call
        elif answer["ns"] is None:
            out.append({"kind": "speed", "what": "not timed", "path": label, "line": line, "function": name,
                        "why": f"none of the {answer['calls']} calls on {where} returned, so the work per call was not estimated"})
        else:
            crossing = BRIDGE_NS + PER_ITEM_NS * answer["items"]
            if answer["ns"] < CROSSINGS * crossing:
                out.append({"kind": "speed", "what": "little work per call", "path": label, "line": line, "function": name,
                            "why": f"the original takes about {answer['ns']:.0f} ns per call on {where}, and crossing the "
                                   f"bridge costs about {crossing:.0f} ns ({BRIDGE_NS} ns, plus about {PER_ITEM_NS} ns per list "
                                   f"item at the boundary): ported alone it is unlikely to be much faster. Port it together "
                                   "with the loop that calls it, or check with real input sizes"})
    return out


def _boundary(name: str, fn: dict, node: ast.FunctionDef, label: str) -> list[dict]:
    """What crosses the boundary: a hinted type with no Mojo counterpart stays a PythonObject (a
    call back into Python); a missing hint is the port's to choose; an `Int` may overflow."""
    out = []
    hinted = {a.arg: a.annotation for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs] if a.annotation is not None}
    untyped = []
    arrays = [p["name"] for p in fn["params"] if p.get("array")]
    if arrays:
        out.append({"kind": "risk", "what": "array-items", "path": label, "line": node.lineno, "function": name,
                    "why": f"{', '.join(arrays)}: an array.array is `mut List[E]` in the port, E its typecode's element type (docs/bridge.md); "
                           "E wraps where the original raises OverflowError (`array('i')[0] = 2**31`): check and raise it. "
                           "record needs real calls with arrays (--inputs or --from-tests) to learn the typecode"})
    ndarrays = [p["name"] for p in fn["params"] if p.get("ndarray")]
    if ndarrays:
        out.append({"kind": "risk", "what": "ndarray-span", "path": label, "line": node.lineno, "function": name,
                    "why": f"{', '.join(ndarrays)}: a NumPy array is `Span[E, _]` in the port, E its dtype's element type (docs/bridge.md), "
                           "read in place and never written: only a 1-D C-contiguous, aligned array of native fixed-width ints, float32 or float64 "
                           "is taken. record learns the dtype from an `NDArray[...]` hint or from real calls with arrays (--inputs or --from-tests)"})
    views = [p["name"] for p in fn["params"] if p.get("view")]
    if views:
        out.append({"kind": "risk", "what": "memoryview-span", "path": label, "line": node.lineno, "function": name,
                    "why": f"{', '.join(views)}: a memoryview is `Span[E, _]` in the port, E its format's element type (docs/bridge.md), "
                           "read in place and never written: only a 1-D C-contiguous view of numbers is taken. "
                           "record needs real calls with memoryviews (--inputs or --from-tests) to learn the format"})
    for p in fn["params"]:
        if p.get("array") or p.get("view") or p.get("ndarray"):
            continue
        if p["mojo"] == "PythonObject" and p["name"] in hinted:
            out.append({"kind": "python", "what": f"parameter {p['name']}", "path": label, "line": node.lineno, "function": name,
                        "why": f"its type ({ast.unparse(hinted[p['name']])}) has no Mojo form at the boundary: it crosses as a PythonObject"})
        elif p["mojo"] == "PythonObject":
            untyped.append(p["name"])
    if untyped:
        out.append({"kind": "risk", "what": "untyped " + ", ".join(untyped), "path": label, "line": node.lineno, "function": name,
                    "why": "no type hint, and the body does not show one: the stub declares PythonObject until the port gives a Mojo type"})
    if fn["returns"] == "PythonObject" and node.returns is not None:
        out.append({"kind": "python", "what": "return", "path": label, "line": node.lineno, "function": name,
                    "why": f"its type ({ast.unparse(node.returns)}) has no Mojo form at the boundary: it crosses as a PythonObject"})
    types = [p["mojo"] for p in fn["params"]] + [fn["returns"]]
    if any(re.search(r"\bInt\b", t) for t in types):
        out.append({"kind": "risk", "what": "int-overflow", "path": label, "line": node.lineno, "function": name,
                    "why": "an `Int` at the boundary is 64 bits; Python ints beyond that are refused by the bindings, and arithmetic inside wraps"})
    if "List[UInt8]" in types:
        out.append({"kind": "risk", "what": "bytes-items", "path": label, "line": node.lineno, "function": name,
                    "why": "a bytes or bytearray is a `List[UInt8]` in the port: its items are `UInt8`, whose arithmetic wraps at 256 (`200 + 100` is 44), "
                           "where Python's are ints; widen with `Int(b)` before adding, multiplying or shifting"})
    return out


def _merge(findings: list[dict]) -> list[dict]:
    """One finding per (kind, what, why, file): every function and line it occurs in."""
    merged: dict[tuple, dict] = {}
    for f in findings:
        key = (f["kind"], f["what"], f["why"], f["path"])
        entry = merged.setdefault(key, {k: v for k, v in f.items() if k not in ("function", "functions", "lines")} | {"lines": [], "functions": []})
        for line in f.get("lines", [f["line"]]):
            if line not in entry["lines"]:
                entry["lines"].append(line)
        for name in f.get("functions", [f["function"]] if f.get("function") else []):
            if name not in entry["functions"]:
                entry["functions"].append(name)
    out = list(merged.values())
    for f in out:
        f["lines"].sort()
        f["functions"].sort()
        f["line"] = f["lines"][0]
    return sorted(out, key=lambda f: (KINDS.index(f["kind"]), f["path"], f["line"], f["what"]))


def rank(reports: list[dict]) -> list[dict]:
    """Best first ports first: by verdict, then fewest blockers, calls into Python, functions
    with too little work per call to gain, packages and risks."""
    def key(r):
        count = {k: sum(1 for f in r["findings"] if f["kind"] == k) for k in KINDS}
        slow = sum(1 for f in r["findings"] if f["kind"] == "speed" and f["what"] == "little work per call")
        return (VERDICTS.index(r["verdict"]), count["blocks"], count["python"], slow, count["package"], count["risk"], r["unit"])
    return sorted(reports, key=key)


def read_inputs(path: Path) -> dict[str, list]:
    """Calls from a file in record's --inputs format, by function: [args, kwargs] encoded."""
    out: dict[str, list] = {}
    try:
        lines = path.read_text("utf-8").splitlines()
    except OSError as e:
        raise AnalyzeFailed(f"cannot read {path}: {e}") from None
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            call = json.loads(line)
            args, kwargs = call.get("args", []), call.get("kwargs", {})
            [decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}  # noqa: B018 - values it can read
            out.setdefault(call["fn"], []).append([args, kwargs])
        except RecordingError as e:
            raise AnalyzeFailed(f"{path}:{number}: {e}") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AnalyzeFailed(f"{path}:{number}: not a call ({{\"fn\": ..., \"args\": [...], \"kwargs\": {{...}}}})") from None
    return out


def expand(targets: list[str]) -> list[str]:
    """Folders become the Python files in them (hidden folders, caches and environments skipped)."""
    out = []
    for target in targets:
        path = Path(target)
        if path.is_dir():
            files = sorted(p for p in path.rglob("*.py")
                           if not any(part.startswith(".") or part in ("__pycache__", "site-packages", "node_modules") for part in p.relative_to(path).parts[:-1]))
            if not files:
                raise AnalyzeFailed(f"{path} holds no Python file")
            out += [str(p) for p in files]
        else:
            out.append(target)
    return out


# ---------------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------------


def render(report: dict) -> str:
    head = f"{report['unit']}: {report['verdict']}"
    if report["verdict"] != BLOCKED:
        classes = report.get("ported_classes", [])
        parts = [f"{len(report['ported'])} function{'s' * (len(report['ported']) != 1)} ({', '.join(report['ported'])})"] if report["ported"] or not classes else []
        if classes:
            parts.append(f"{len(classes)} class{'es' * (len(classes) != 1)} ({', '.join(classes)})")
        head += ": " + ", ".join(parts)
    lines = [head]
    for f in report["findings"]:
        where = f["path"] + (f":{f['line']}" if f["line"] else "") + (f" {', '.join(f['functions'])}" if f["functions"] else "")
        also = f" (also lines {', '.join(map(str, f['lines'][1:MAX_LINES_SHOWN]))}{', ...' if len(f['lines']) > MAX_LINES_SHOWN else ''})" if len(f["lines"]) > 1 else ""
        lines.append(f"  {f['kind']:8} {where}: {f['what']}: {f['why']}{also}")
    for name, why in sorted(report["left_out"].items()):
        lines.append(f"  left out {name}: {why}")
    return "\n".join(lines)


def packages_known(matrix: dict) -> dict:
    """When the community packages' statuses were known: the snapshot's date and age in days, and
    those checked on the channels now (`--live-packages`)."""
    return {"fetched": matrix["packages"].get("fetched"), "age_days": capabilities.snapshot_age(matrix),
            "live": matrix["packages"].get("live", [])}


def snapshot_line(known: dict) -> str:
    """The report header's note on the package snapshot."""
    if known["live"]:
        return f"community packages checked on the channels now ({len(known['live'])})"
    if not known["fetched"]:
        return "no package snapshot: `capabilities packages --write`, or `--live-packages`"
    age = known["age_days"]
    # The weekly job commits a snapshot only when a status changed: an old date can be a recent check.
    return (f"package snapshot of {known['fetched']}, {'today' if age == 0 else f'{age} day' + ('s' if age != 1 else '') + ' old'} "
            "(the date of its last change); `--live-packages` checks now")


def _names_packages(report: dict) -> bool:
    return any(f["kind"] == "package" or "no community package imports" in f["why"] for f in report["findings"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("analyze"), description=__doc__.split("\n\n")[0])
    parser.add_argument("targets", nargs="+", help="units: .py or .c files, importable module names, or folders of them")
    parser.add_argument("--fn", action="append", dest="functions", help="judge only this function (repeatable; one unit)")
    parser.add_argument("--json", action="store_true", help="the reports as JSON, best first")
    parser.add_argument("--version", help="judge for this Mojo version (default: the installed one)")
    parser.add_argument("--load-timeout", type=float, default=60.0)
    parser.add_argument("--speed", action="store_true",
                        help="also run each function to port, to estimate its work per call: it runs the original's code, as record does")
    parser.add_argument("--inputs", type=Path, help="with --speed: time these calls (record's --inputs format) instead of generated ones")
    parser.add_argument("--live-packages", action="store_true",
                        help="check the community packages that may cover a Python module on the channels now, not in the stored snapshot (downloads)")
    args = parser.parse_args(argv)
    try:
        matrix, note = load_matrix(args.version)
        if args.live_packages:
            matrix = capabilities.live_packages(matrix, {c for e in matrix["stdlib"] for c in e.get("community", [])})
        known = packages_known(matrix)  # a snapshot date that is not one fails here, before any work
        targets = expand(args.targets)
        if args.functions and len(targets) != 1:
            raise AnalyzeFailed("--fn names functions of one unit: give one file or module")
        if args.inputs and not args.speed:
            raise AnalyzeFailed("--inputs gives the calls --speed times: pass --speed too")
        if args.inputs and len(targets) != 1:
            raise AnalyzeFailed("--inputs gives calls of one unit: give one file or module")
        inputs = read_inputs(args.inputs) if args.inputs else None
    except (AnalyzeFailed, capabilities.CapabilityError) as e:
        print(f"analyze failed: {e}", file=sys.stderr)
        return 2
    reports, failed = [], []
    for target in targets:  # one target that cannot be judged does not lose the others' verdicts
        try:
            reports.append(analyze_unit(target, args.functions, matrix=matrix, load_timeout=args.load_timeout, speed=args.speed, inputs=inputs))
        except AnalyzeFailed as e:
            failed.append(f"{target}: {e}")
    reports = rank(reports)
    if args.json:
        print(json.dumps({"mojo": matrix["mojo"], "compiler": matrix["compiler"], "note": note, "packages": known, "units": reports, "failed": failed}, indent=2))
    else:
        notes = [n for n in (note, snapshot_line(known) if any(_names_packages(r) for r in reports) else None) if n]
        print(f"analyze: against the capability matrix for Mojo {matrix['mojo']}" + (f" ({'; '.join(notes)})" if notes else ""))
        for report in reports:
            print(render(report))
    for problem in failed:
        print(f"analyze failed: {problem}", file=sys.stderr)
    return 2 if failed else 1 if any(r["verdict"] == BLOCKED for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
