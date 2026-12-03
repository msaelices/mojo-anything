"""What `bridge` needs to know about the unit's functions. Runs in the worker, next to the
original, never in the parent.

The rule for which functions can be bridged is `record`'s (`generate.check_recordable`): a
function `record` leaves out has nothing to check a port against, and separate copies of the
rule drift apart (a lesson from rust-anything).
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import typing

from mojo_anything import generate, mojo_types

MAX_PARAMS = 6  # PythonModuleBuilder.def_function takes at most six arguments


def _literal(value) -> str | None:
    """The source of a default value, if it reads back as the same value and type."""
    text = repr(value)
    try:
        back = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return text if type(back) is type(value) and back == value else None


def mutated_params(fn) -> list[str]:
    """Parameters the body mutates in place (`xs.append`, `xs[i] = ...`, `xs.attr = ...`)."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return []
    params = set(inspect.signature(fn).parameters)
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in params and node.func.attr in generate.MUTATING_METHODS):
            found.add(node.func.value.id)
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else []
        if isinstance(node, ast.Delete):
            targets = node.targets
        for target in targets:
            if isinstance(target, (ast.Subscript, ast.Attribute)) and isinstance(target.value, ast.Name) and target.value.id in params:
                found.add(target.value.id)
    return sorted(found)


def describe(fn, module) -> dict:
    """The function's signature and the Mojo types its stub starts with. Raises
    `generate.Unrecordable` with the reason when it cannot be bridged."""
    generate.check_recordable(fn, module)
    sig = inspect.signature(fn)
    if len(sig.parameters) > MAX_PARAMS:
        raise generate.Unrecordable(f"takes {len(sig.parameters)} parameters; a Mojo extension function takes at most {MAX_PARAMS} for now")
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # noqa: BLE001 - unresolvable hints: treated as missing
        hints = {}
    params = []
    for p, shaped in zip(sig.parameters.values(), generate.params_of(fn)):
        entry = {
            "name": p.name,
            "kind": {p.POSITIONAL_ONLY: "positional_only", p.KEYWORD_ONLY: "keyword"}.get(p.kind, "positional"),
            "mojo": mojo_types.from_shape(shaped.shape),
            "default": None,
        }
        if p.default is not inspect.Parameter.empty:
            entry["default"] = _literal(p.default)
            if entry["default"] is None:
                raise generate.Unrecordable(f"has a default for {p.name} that is not a plain literal ({p.default!r})")
        params.append(entry)
    returns = hints.get("return", inspect.Parameter.empty)
    try:
        returns_mojo = mojo_types.from_shape(generate.shape_of(returns), is_return=True) if returns is not inspect.Parameter.empty else "PythonObject"
    except generate.Unrecordable:
        returns_mojo = "PythonObject"
    doc = (inspect.getdoc(fn) or "").strip().splitlines()
    return {
        "params": params,
        "returns": returns_mojo,
        "mutates": mutated_params(fn),
        "doc": doc[0] if doc else "",
        "signature": f"{fn.__name__}{sig}",
    }
