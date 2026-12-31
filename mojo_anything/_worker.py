"""Runs inside the child process that executes the original. Never imported by the parent's logic.

The child has its own interpreter, file descriptor 0 on /dev/null, and talks to the parent over
a pipe. Requests: ("load",), ("plan", only, count, seed, inputs), ("call", fn, args, kwargs),
("fingerprint",), ("describe", only), ("recheck", keys). Every answer is ("ok", payload) or ("error", message): a failure of the
recorder itself is never reported as behavior of the original.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.machinery
import importlib.util
import inspect
import io
import locale
import os
import platform
import sys
import time
import traceback
from pathlib import Path

from mojo_anything import _classes_worker as cw
from mojo_anything import describe, generate
from mojo_anything.cases import RecordingError, UnencodableValue, copy_value, decode_value, encode_value, exception_type_name

EXTENSION_SUFFIXES = tuple(importlib.machinery.EXTENSION_SUFFIXES)
ABSENT = "absent"  # the fingerprint value of a module that could not be imported


def load(target: str):
    """Import the unit: a path to a .py file (imported by its stem, its folder on sys.path), or a
    module name."""
    path = Path(target)
    if path.suffix == ".py" and path.is_file():
        path = path.resolve()
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[path.stem] = module
        spec.loader.exec_module(module)
        return module
    return importlib.import_module(target)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _portable(path: Path, root: Path) -> str:
    """A path that does not reveal the machine: relative to the unit's folder, or to the Python
    environment for installed packages."""
    prefix = Path(sys.prefix).resolve()
    if path.is_relative_to(prefix):
        return "{python}/" + str(path.relative_to(prefix))
    if path.is_relative_to(root):
        return str(path.relative_to(root))
    # Elsewhere on the import path: name it by its import location, never by where it is.
    entries = sorted((Path(e or ".").resolve() for e in sys.path), key=lambda e: len(e.parts), reverse=True)
    for entry in entries:
        if path.is_relative_to(entry):
            return "{import}/" + str(path.relative_to(entry))
    return "{elsewhere}/" + path.name


def fingerprint(module, before: set[str]) -> dict:
    """The unit's file and every module it imported that is not part of Python itself, including
    compiled extensions."""
    stdlib = Path(sys.base_prefix).resolve()
    unit_file = Path(module.__file__).resolve()
    root = unit_file.parent
    files = {_portable(unit_file, root): _sha256_file(unit_file)}
    for name, mod in list(sys.modules.items()):
        if name in before or mod is module:
            continue
        file = getattr(mod, "__file__", None)
        if not file or not (file.endswith(".py") or file.endswith(EXTENSION_SUFFIXES)):
            continue
        resolved = Path(file).resolve()
        if not resolved.is_file():
            continue
        # Python's own standard library is covered by the Python version; everything else (the
        # project's helpers, installed packages) is fingerprinted by content.
        if resolved.is_relative_to(stdlib) and "site-packages" not in resolved.parts:
            continue
        files[_portable(resolved, root)] = _sha256_file(resolved)
    return {
        "files": dict(sorted(files.items())),
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": f"{sys.platform}-{platform.machine()}",
        "tz": os.environ.get("TZ") or "/".join(time.tzname),
        "locale": locale.setlocale(locale.LC_ALL, None),
    }


def _hash_key(key: str, root: Path) -> str | None:
    """The hash of a recorded fingerprint entry as it is now, or None when it is gone or cannot
    be found from here (`{elsewhere}/...`)."""
    if key.startswith("?"):  # a module the calls tried to import and could not
        try:
            found = importlib.util.find_spec(key[1:]) is not None
        except (ImportError, ValueError):
            found = False
        return "present" if found else ABSENT
    if key.startswith("{elsewhere}/"):
        return None
    if key.startswith("{python}/"):
        candidates = [Path(sys.prefix).resolve() / key[len("{python}/"):]]
    elif key.startswith("{import}/"):
        candidates = [Path(e or ".").resolve() / key[len("{import}/"):] for e in sys.path]
    else:
        candidates = [root / key]
    for path in candidates:
        if key.endswith("/") and path.is_dir():
            listing = "\n".join(sorted(e.name for e in path.iterdir()))
            return hashlib.sha256(listing.encode()).hexdigest()
        if not key.endswith("/") and path.is_file():
            return _sha256_file(path)
    return None


def recheck(module, before: set[str], keys: list[str]) -> dict:
    """The fingerprint as it is now, and the current hash of each recorded entry: modules the
    calls imported lazily and data files they read are not imported again by loading the unit."""
    fresh = fingerprint(module, before)
    root = Path(module.__file__).resolve().parent
    hashes = {key: fresh["files"][key] if key in fresh["files"] else _hash_key(key, root) for key in keys}
    return {"fresh": fresh, "hashes": hashes, "module": module.__name__, "file": str(Path(module.__file__).resolve())}


def _check_inputs(module, functions: dict, inputs: list[dict]) -> list[str]:
    """Refuse `--inputs` lines that name an unrecorded function or do not fit its signature."""
    problems = []
    for number, call in enumerate(inputs, start=1):
        name = call["fn"]
        if name not in functions:
            continue  # reported by the parent with the reason it was left out
        try:
            args = [decode_value(a) for a in call["args"]]
            kwargs = {k: decode_value(v) for k, v in call["kwargs"].items()}
        except RecordingError as e:
            problems.append(f"line {number}: {e}")
            continue
        try:
            inspect.signature(getattr(module, name)).bind(*args, **kwargs)
        except TypeError as e:
            problems.append(f"line {number}: {name}: {e}")
    return problems


def _shape_json(shape):
    """A shape as JSON: tuples become lists, a literal's values are encoded."""
    if isinstance(shape, tuple):
        if shape[0] == "literal":
            return ["literal", [encode_value(v) for v in shape[1]]]
        return [_shape_json(s) for s in shape]
    return shape


class _Overtime(BaseException):
    pass


def _items(value, budget: list | None = None) -> int:
    """Items a value carries across the bridge one by one: those of lists, tuples, sets and
    dicts, nested ones included (a 6 x 6 list is 42), counting at most 100000."""
    budget = [100_000] if budget is None else budget
    if not isinstance(value, (list, tuple, set, frozenset, dict)) or budget[0] <= 0:
        return 0
    budget[0] -= len(value)
    inner = value.values() if isinstance(value, dict) else value
    return len(value) + sum(_items(v, budget) for v in inner if isinstance(v, (list, tuple, set, frozenset, dict)))


def _cap_memory(extra: int = 4 << 30) -> None:
    """Cap the address space at what the process already has plus `extra`: a generated call
    building a huge list fails with MemoryError, not the machine."""
    import resource

    try:
        size = 0
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmSize:"):
                    size = int(line.split()[1]) * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        cap = size + extra
        if soft == resource.RLIM_INFINITY or soft > cap:
            resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    except (ValueError, OSError, AttributeError):
        pass


def speed(module, name: str, calls, count: int, seed: int, min_time: float, call_limit: float, budget: float, enough_ns) -> dict:
    """For analyze: about how long `name` takes per call (bench's timing, unpinned and short: an
    estimate), and how many list items cross the bridge per call. On `calls` (encoded, from
    --inputs) or generated ones; only calls that return are timed. Everything the function
    writes goes to /dev/null, in a scratch folder (relative paths land there). A call that runs
    over `call_limit` seconds, a first pass over `budget` seconds, or a first pass whose mean is
    over `enough_ns(items)` ends the estimate: that is work enough. At most 50 of `calls` run."""
    import signal
    import tempfile
    import time

    from mojo_anything import _timing

    fn = getattr(module, name, None)
    if not inspect.isfunction(fn):
        return {"error": "not a function of the unit"}
    _cap_memory()
    if calls and len(calls) > 50:  # a sample, spread over all of them
        calls = [calls[i * len(calls) // 50] for i in range(50)]
    decoded = [([decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}) for args, kwargs in calls] if calls else generate.calls_for(fn, count, seed)
    saved = os.dup(1), os.dup(2)
    sink = os.open(os.devnull, os.O_WRONLY)
    here = os.getcwd()

    def overtime(signum, frame):
        raise _Overtime

    previous = signal.signal(signal.SIGALRM, overtime)
    try:
        os.dup2(sink, 1)
        os.dup2(sink, 2)
        with tempfile.TemporaryDirectory(prefix="mojo-anything-speed-") as scratch:
            os.chdir(scratch)
            ok, items, spent = [], [], []
            for args, kwargs in decoded:
                if sum(spent) / 1e9 > budget:  # time inside the function only, not copying its arguments
                    return {"enough": budget}
                try:
                    encoded = [[encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}]
                    copies = copy_value((args, kwargs))
                    signal.setitimer(signal.ITIMER_REAL, call_limit)
                    t = time.perf_counter_ns()
                    try:
                        result = fn(*copies[0], **copies[1])
                    finally:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                    spent.append(time.perf_counter_ns() - t)
                except _Overtime:
                    return {"enough": call_limit}
                except BaseException:  # noqa: BLE001 - a call that raises is not timed
                    continue
                ok.append(encoded)
                items.append(sum(_items(a) for a in args) + sum(_items(v) for v in kwargs.values()) + _items(result))
            if not ok:
                return {"ns": None, "calls": len(decoded)}
            mean_items = sum(items) / len(items)
            if sum(spent) / len(spent) > enough_ns(mean_items):  # plenty already: no need to time finely
                return {"enough": "first pass"}
            timed = _timing.time_calls(fn, ok, min_time=min_time, samples=3, cpu=None)
            return {"ns": sorted(timed["per_call_ns"])[1], "items": mean_items, "calls": len(ok)}
    finally:
        os.chdir(here)
        signal.signal(signal.SIGALRM, previous)
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, sink):
            os.close(fd)


def _exported(name: str, fn, module, only) -> bool:
    """A function of the unit to record, describe or bridge: one defined in it, public unless
    named (`--fn _crc32` asks for a private one), and among `only` when given."""
    if not inspect.isfunction(fn) or fn.__module__ != module.__name__:
        return False
    if only:
        return name in only
    return not name.startswith("_")


class State:
    module = None
    before: set[str] = set()
    classes = None  # _classes_worker.Classes, once a class is recorded


def handle(state: State, target: str, request) -> object:
    kind = request[0]
    if kind == "load":
        state.before = set(sys.modules)
        state.module = load(target)
        return None
    if state.module is None:
        raise RuntimeError("the unit is not loaded")
    if kind == "plan":
        # `real`: the calls given (--inputs) and the tests' (--from-tests), whose arrays give each
        # array.array parameter its typecode.
        _, only, count, seed, inputs, *rest = request
        real = rest[0] if rest else inputs
        module, functions, skipped, arrays, bad_arrays = state.module, {}, {}, {}, []
        for name, fn in vars(module).items():
            if not _exported(name, fn, module, only):
                continue
            try:
                generate.check_recordable(fn, module)
                given = []
                for number, real_call in enumerate(real, start=1):
                    if real_call.get("fn") == name:
                        try:
                            given.append(([decode_value(a) for a in real_call["args"]], {k: decode_value(v) for k, v in real_call["kwargs"].items()}))
                        except RecordingError as e:  # named here: the function may be left out before _check_inputs sees it
                            if number <= len(inputs):
                                bad_arrays.append(f"line {number}: {e}")
                typecodes = generate.array_typecodes(fn, given)
                calls = generate.calls_for(fn, count, seed, typecodes=typecodes)
                functions[name] = [[[encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}] for args, kwargs in calls]
                if typecodes:
                    arrays[name] = typecodes
            except generate.Unrecordable as e:
                skipped[name] = str(e)
        for name in sorted(set(only or []) - set(functions) - set(skipped)):
            skipped[name] = "is not an exported function of the unit"
        return {
            "module": module.__name__,
            "functions": functions,
            "skipped": skipped,
            "arrays": arrays,
            "input_problems": bad_arrays + [p for p in _check_inputs(module, functions, inputs) if p not in bad_arrays],
        }
    if kind == "plan_classes":
        # Classes (docs/classes.md): sequences of calls for each, or why it cannot be recorded.
        _, only, count, seed = request
        module, planned, skipped = state.module, {}, {}
        mine = {n: o for n, o in vars(module).items() if inspect.isclass(o) and o.__module__ == module.__name__ and o.__name__ == n}

        # A hierarchy is recorded or refused whole (docs/hierarchies.md): the classes linked through
        # bases of the unit (several bases included, so a class refused for them takes the rest
        # along), and naming one class names it all.
        linked = {n: {b.__name__ for b in o.__bases__ if mine.get(b.__name__) is b} for n, o in mine.items()}
        groups: dict[str, str] = {}
        for start in mine:
            if start in groups or not (linked[start] or any(start in bs for bs in linked.values())):
                continue
            todo = [start]
            while todo:
                c = todo.pop()
                if c not in groups:
                    groups[c] = start  # the component, named by its first class
                    todo += [*linked[c], *(n for n, bs in linked.items() if c in bs)]
        chosen = [n for n in mine if (n in only if only else not n.startswith("_"))]
        chosen = [n for n in mine if n in chosen or n in groups and any(groups.get(c) == groups[n] for c in chosen)]
        for name in chosen:
            obj = mine[name]
            try:
                cw.recordable_class(obj, module)
                kinds = cw.field_kinds(obj, module)  # its fields can be judged: refused here, with the reason, if not
                planned[name] = cw.plan(obj, count, seed)
                nodes = [f for f, kind in kinds.items() if kind == "instance"]  # fields holding instances (recording@4)
                if nodes:
                    planned[name]["nodes"] = nodes
                if name in groups:
                    base = cw.unit_base(obj)
                    planned[name]["base"] = base.__name__ if base is not None else None
            except (cw.NotRecordable, generate.Unrecordable) as e:
                skipped[name] = str(e)
        for name in list(planned):
            if name in groups:
                refused = next((c for c in skipped if groups.get(c) == groups[name]), None)
                if refused is not None:
                    del planned[name]
                    skipped[name] = f"refused with its hierarchy: {refused} {skipped[refused]}"
        return {"module": module.__name__, "classes": planned, "skipped": skipped}
    if kind in ("run_seq", "rerun_step", "register_classes") and state.classes is None:
        state.classes = cw.Classes(state.module)
    if kind == "register_classes":
        for name in request[1]:
            state.classes.register(getattr(state.module, name))
        return None
    if kind == "rerun_step":
        _, cls_name, method, state_enc, args, kwargs, *numbering = request  # whether the encodings are numbered
        try:
            return {"line": cw.rerun(state.module, state.classes, cls_name, method, state_enc, args, kwargs, *numbering)}
        except cw.NotRecordable as e:
            return {"refused": str(e), **({"shares": True} if isinstance(e, cw.Unmatchable) else {})}
    if kind == "run_seq":
        _, seq = request
        try:
            lines = cw.run(state.module, state.classes, seq)
        except cw.NotRecordable as e:  # `fn`: the call that broke the rule, when known
            return {"refused": str(e), **({"fn": e.fn} if getattr(e, "fn", None) else {}),
                    **({"shares": True} if isinstance(e, cw.Unmatchable) else {})}
        fields = {cls.__name__: names for cls, names in state.classes.fields.items() if names is not None}
        return {"lines": lines, "fields": fields, "qualnames": {cls.__name__: state.classes.qualname(cls) for cls in state.classes.fields},
                "numbered": state.classes.numbered if seq.get("numbered") is None else seq["numbered"]}
    if kind == "bench":
        from mojo_anything import _timing

        _, fn_name, cases, min_time, samples, cpu, fresh, loops, _share, *numbering = request  # numbering: recording@4
        numbering = bool(numbering and numbering[0])
        cls_name, _, method = fn_name.rpartition(".")
        if not cls_name:
            return _timing.time_calls(getattr(state.module, fn_name), cases, min_time=min_time, samples=samples, cpu=cpu, fresh=fresh, loops=loops)
        # A constructor or a method (docs/bench.md): each call on an instance rebuilt from its
        # recorded state, as diff replays it, built before the clock starts.
        if state.classes is None:
            state.classes = cw.Classes(state.module)
        classes, cls = state.classes, getattr(state.module, cls_name)
        classes.register(cls)

        def prepare(args, kwargs, self_state=None):
            classes.begin()  # a recorded value is never another call's instance (docs/hierarchies.md, part 2)
            obj = None
            if method != "__init__":
                obj = classes.rebuild(cls, {k: classes.from_value(v) for k, v in self_state.items()} if numbering else self_state)
                classes.me = obj if numbering else None
            args, kwargs = [classes.from_value(a) for a in args], {k: classes.from_value(v) for k, v in kwargs.items()}
            if method == "__init__":
                return cls, args, kwargs
            return getattr(obj, method), args, kwargs

        return _timing.time_calls(None, cases, min_time=min_time, samples=samples, cpu=cpu, fresh=True, loops=loops, prepare=prepare,
                                  numbering=numbering)
    if kind == "speed":
        _, name, calls, count, seed, min_time, call_limit, budget, (bridge_ns, per_item_ns, crossings) = request
        return speed(state.module, name, calls, count, seed, min_time, call_limit, budget,
                     lambda items: crossings * (bridge_ns + per_item_ns * items) * 10)
    if kind == "call":
        _, fn_name, args_enc, kwargs_enc = request
        return call(state.module, fn_name, args_enc, kwargs_enc)
    if kind == "describe":
        _, only = request
        module, functions, skipped = state.module, {}, {}
        mine = {n: o for n, o in vars(module).items() if inspect.isclass(o) and o.__module__ == module.__name__ and o.__name__ == n}
        # Graph classes (docs/hierarchies.md, part 2): their instances are typed indices into the
        # arena, one id type per hierarchy, named after its root.
        graph = cw.graph_names(module)
        ids = {o: f"{describe.mojo_name(_root(o).__name__ if cw.in_hierarchy(o) else n)}Id" for n, o in mine.items() if n in graph}
        arena_reasons: set[str] = set()  # left out for the arena's reasons, not record's (docs/hierarchies.md, part 2)
        for name, fn in vars(module).items():
            if not _exported(name, fn, module, only):
                continue
            try:
                functions[name] = describe.describe(fn, module, ids=ids)
            except generate.Unrecordable as e:
                skipped[name] = str(e)
                if isinstance(e, describe.NoIndexType):
                    arena_reasons.add(name)
        # Classes (docs/classes.md): each method gets the rule a function gets.
        classes, skipped_classes = {}, {}
        named = {n for n in mine if (n in (only or []) if only else not n.startswith("_"))}
        for n in list(named):  # naming one class of a hierarchy names it all (docs/hierarchies.md)
            if cw.in_hierarchy(mine[n]):
                named |= {c.__name__ for c in cw.family(_root(mine[n])) if c.__name__ in mine}
        for name, obj in vars(module).items():
            if not (inspect.isclass(obj) and obj.__module__ == module.__name__ and name in named):
                continue
            reason = None
            for member_name, member in vars(obj).items():
                fn = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
                if inspect.isfunction(fn):
                    try:
                        generate.check_recordable(fn, module)
                    except generate.Unrecordable as e:
                        reason = f"{member_name} {e}"
                        break
            if reason:
                skipped_classes[name] = reason
            else:
                classes[name] = obj
        for name, obj in list(classes.items()):
            if (cw.bases(obj) or obj.__bases__ != (object,) and not cw.in_hierarchy(obj)) and cw.unit_base(obj) is None:  # exceptions, enums, mixins: not ported as structs
                del classes[name]
                skipped_classes[name] = f"has bases {[c.__name__ for c in obj.__bases__]}: only classes without a base become structs"
        # A hierarchy (docs/hierarchies.md) becomes a Mojo union: ported whole, or left out whole.
        roots = {name: _root(obj).__name__ for name, obj in mine.items() if cw.in_hierarchy(obj)}
        flats: dict[str, object] = {}
        for root in dict.fromkeys(roots.values()):
            group = [c.__name__ for c in cw.family(mine[root])]
            why = next((f"{n} {skipped_classes[n]}" for n in group if n in skipped_classes), None)
            if why is None and any(mine.get(n) is not c for n, c in zip(group, cw.family(mine[root]))):
                why = f"{root} is subclassed outside the unit ({', '.join(n for n, c in zip(group, cw.family(mine[root])) if mine.get(n) is not c)}): a union is closed"
            if why is None and any(n not in classes for n in group):
                continue  # not asked for
            if why is None:
                why, flats = _flatten(module, group, flats)
            if why is not None:
                for n in group:
                    if n in classes:  # one left out for its own reason keeps it
                        del classes[n]
                        skipped_classes[n] = f"refused with its hierarchy: {why}"
        structs = {obj: describe.mojo_name(roots.get(name, name)) for name, obj in classes.items()}  # a hierarchy's classes: its union
        structs.update({obj: i for obj, i in ids.items() if obj in structs.keys()})  # a graph class's: its id
        for name, obj in list(classes.items()):
            try:
                if name in roots:
                    classes[name] = describe.describe_hierarchy_class(obj, module, structs, flats[name], ids)
                else:
                    classes[name] = describe.describe_class(obj, module, structs, ids)
            except Exception as e:  # noqa: BLE001 - a class that cannot be described is left out, with why
                del classes[name]
                skipped_classes[name] = str(e) if isinstance(e, generate.Unrecordable) else f"cannot be described: {type(e).__name__}: {e}"
                if isinstance(e, describe.NoIndexType):
                    arena_reasons.add(name)
        while True:
            # One class left out leaves its hierarchy out; then whatever holds that hierarchy's ids
            # is left out too (_arena_parameters), which may leave out another class: to a fixpoint.
            for name in list(classes):
                gone = next((n for n in skipped_classes if name in roots and roots.get(n) == roots[name]), None)
                if gone is not None:
                    del classes[name]
                    skipped_classes[name] = f"refused with its hierarchy: {gone} {skipped_classes[gone]}"
            left = len(skipped) + len(skipped_classes)
            _arena_parameters(module, graph, ids, functions, skipped, classes, skipped_classes, arena_reasons)
            if len(skipped) + len(skipped_classes) == left:
                break
        for name in sorted(set(only or []) - set(functions) - set(skipped) - set(classes) - set(skipped_classes)):
            skipped[name] = "is not an exported function of the unit"
        return {"module": module.__name__, "functions": functions, "skipped": skipped, "classes": classes, "skipped_classes": skipped_classes,
                **({"arena_reasons": sorted(arena_reasons)} if arena_reasons else {})}
    if kind == "params":
        # For fuzz: each function's parameters and the shape of their values (generate.shape_of).
        _, names = request
        out = {}
        for name in names:
            fn = getattr(state.module, name, None)
            if not inspect.isfunction(fn):
                continue
            out[name] = [{"name": p.name, "kind": p.kind, "shape": _shape_json(p.shape), "has_default": p.has_default}
                         for p in generate.params_of(fn)]
        return out
    if kind == "fingerprint":
        return fingerprint(state.module, state.before)
    if kind == "recheck":
        return recheck(state.module, state.before, request[1])
    raise RuntimeError(f"unknown request {kind!r}")


def _arena_parameters(module, graph: set[str], ids: dict, functions: dict, skipped: dict, classes: dict, skipped_classes: dict,
                      arena_reasons: set[str]) -> None:
    """For a unit with graph classes (docs/hierarchies.md, part 2): each graph class's id type
    (`node`); each method of one, and each function or method whose signature holds an id, how it
    takes the arena (`arena`: "mut" when it builds a node, `graphs.builders`); a graph class's
    method that returns `self` returns its id instead. A function or class whose signature names
    an id no bridged class gives, or a parameter the arena's take, is left out, with why (its name
    in `arena_reasons`: the reason is the arena's, not record's)."""
    import ast
    import re

    from mojo_anything import graphs

    if not ids:
        return
    try:
        building = graphs.builders(graph, ast.parse(inspect.getsource(module)))
    except (OSError, TypeError, SyntaxError):
        building = None  # every one takes `mut arena`
    given = {ids[getattr(module, n)] for n in classes if getattr(module, n, None) in ids}
    names = {ids[o]: (_root(o) if cw.in_hierarchy(o) else o).__name__ for o in ids}  # each id's root

    def held(fn: dict) -> set[str]:
        return {t for p in [*fn["params"], {"mojo": fn["returns"]}] for t in re.findall(r"\b\w+Id\b", p["mojo"]) if t in names}

    def how(owner: str | None, name: str) -> str:
        return "mut" if building is None or (owner, name) in building else "read"

    def missing(fns: list[dict], methods: list[dict] = ()) -> str | None:
        """`methods`: a graph class's, which take `me` too."""
        gone = sorted({names[t] for fn in fns for t in held(fn)} - {names[t] for t in given})
        if gone:
            return (f"holds an instance of {', '.join(gone)}, whose classes are not bridged: name {', '.join(gone)} too "
                    "(with --fn), or see why it is left out")
        clash = next((p["name"] for fn in fns for p in fn["params"] if p.get("name") == "arena"), None) \
            or next((p["name"] for fn in methods for p in fn["params"] if p.get("name") == "me"), None)
        return f"has a parameter named {clash}, which the port's arena parameters take (docs/hierarchies.md, part 2): rename it" if clash else None

    for name, fn in list(functions.items()):
        why = missing([fn]) if held(fn) else None
        if why:
            del functions[name]
            skipped[name] = why
            arena_reasons.add(name)
        elif held(fn):
            fn["arena"] = how(None, name)
    for name, info in list(classes.items()):
        obj = getattr(module, name)
        fns = [info["init"], *info["methods"].values(), *info.get("copies", {}).values()]
        fields = {"params": [{"mojo": t} for _, t in info["fields"]], "returns": ""}
        methods = [*info["methods"].values(), *info.get("copies", {}).values()] if obj in ids else []
        why = missing(fns + [fields], methods) if obj in ids or any(held(fn) for fn in fns + [fields]) else None
        if why:
            del classes[name]
            skipped_classes[name] = why
            arena_reasons.add(name)
            continue
        node = ids.get(obj)
        if node is not None:
            info["node"] = node
            for m in info["returns_self"]:  # every case of a union has one signature: the id
                info["methods"][m]["returns"] = node
            info["returns_self"] = []
        chain = [c.__name__ for c in cw.lineage(obj)]
        init_owner = next((c for c in chain if (c, "__init__") in (building or set())), None)
        if node is not None or held(info["init"]):
            info["init"]["arena"] = "mut" if building is None or init_owner else "read"
        for m, fn in info["methods"].items():
            if node is not None or held(fn):
                fn["arena"] = how(info.get("defined_in", {}).get(m, name), m)
        for fn in info.get("copies", {}).values():
            if node is not None or held(fn):
                fn["arena"] = how(fn["owner"], fn["method"])
    # A method of a hierarchy has one signature in every case of its union: `mut arena` when any
    # class's builds.
    building_methods: dict[str, set[str]] = {}
    for info in classes.values():
        if "node" in info:
            building_methods.setdefault(info["node"], set()).update(m for m, fn in info["methods"].items() if fn.get("arena") == "mut")
    for info in classes.values():
        for m, fn in info["methods"].items():
            if m in building_methods.get(info.get("node"), ()):
                fn["arena"] = "mut"


def _root(cls: type) -> type:
    while cw.unit_base(cls) is not None:
        cls = cw.unit_base(cls)
    return cls


def _flatten(module, group: list[str], flats: dict) -> tuple[str | None, dict]:
    """Each class of a hierarchy as one class (hierarchies.flatten, as analyze reads it), or the
    first reason it cannot be."""
    import ast

    from mojo_anything import hierarchies

    try:
        tree = ast.parse(inspect.getsource(module))
    except (OSError, TypeError, SyntaxError) as e:
        return f"its source cannot be read: {e}", flats
    unit = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    for n in group:
        if n not in unit:
            return f"{n} is not a class at the top level of the unit's source", flats
        flat, blocks = hierarchies.flatten(n, unit)
        if blocks:
            line, what, why = blocks[0]
            return f"{n} at line {line} ({what}): {why}", flats
        flats[n] = flat
    return None, flats


class Opened:
    """Files opened and folders listed while a call runs, seen through an audit hook (imports
    excluded)."""

    active = False
    paths: set[str] = set()
    imports: set[str] = set()  # modules the call tried to import that were not loaded yet

    @classmethod
    def hook(cls, event: str, args: tuple) -> None:
        if cls.active and event == "import" and args and isinstance(args[0], str):
            cls.imports.add(args[0])
        # Listing a folder is reading it too: a file added later changes the result.
        if cls.active and event in ("open", "os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
            # The import system lists the folders on sys.path to find a module imported inside
            # a call: that is not the call reading the folder.
            if event != "open" and sys._getframe(1).f_code.co_filename.startswith("<frozen importlib"):
                return
            path = os.fsdecode(args[0])
            if not path.endswith((".py", ".pyc")):
                cls.paths.add(os.path.realpath(path))


cw._OPENED = Opened  # class calls track files and imports as function calls do


def call(module, fn_name: str, args_enc: list, kwargs_enc: dict) -> dict:
    """Run one call and describe it as a case line (without `src`), plus `_opened`: the files it
    opened."""
    # Decoding gives fresh objects: the call cannot mutate the recorded input.
    args = [decode_value(a) for a in args_enc]
    kwargs = {k: decode_value(v) for k, v in kwargs_enc.items()}
    out = io.StringIO()
    line = {"fn": fn_name, "args": args_enc, "kwargs": kwargs_enc}
    Opened.paths, Opened.imports = set(), set()
    try:
        with contextlib.redirect_stdout(out):
            Opened.active = True
            try:
                result = getattr(module, fn_name)(*args, **kwargs)
            finally:
                Opened.active = False
    except BaseException as e:  # noqa: BLE001 - SystemExit and KeyboardInterrupt are behavior too
        line["err"] = {"type": exception_type_name(e), "message": str(e)}
    else:
        try:
            line["ok"] = encode_value(result)
        except UnencodableValue as e:
            return {"dropped": f"returned a value record cannot hold: {e}"}
        fn = getattr(module, fn_name)
        shared = cw.shared_rows(result, cw.copied_args(fn, args, kwargs))
        if shared:
            return {"dropped": shared, "shares": True}
    try:
        line["stdout"] = out.getvalue()
        line["args_after"] = [encode_value(a) for a in args]
        line["kwargs_after"] = {k: encode_value(v) for k, v in kwargs.items()}
    except UnencodableValue as e:
        return {"dropped": f"left an argument record cannot hold: {e}"}
    written = written_views(args_enc, kwargs_enc, line["args_after"], line["kwargs_after"])
    if written:  # the port reads a memoryview in place and cannot write into it
        return {"dropped": f"wrote into its memoryview or NumPy array argument {written}: the port reads it only (`Span[E, _]`)", "shares": True}
    line["_opened"] = sorted(Opened.paths)
    # An import that failed is behavior too: adding that module later changes the result.
    line["_absent"] = sorted(name for name in Opened.imports if name not in sys.modules)
    return line


def written_views(args: list, kwargs: dict, args_after: list, kwargs_after: dict) -> str | None:
    """The first memoryview argument (as encoded) whose items changed during the call: its
    position or keyword, or None."""
    for where, before, after in [*((f"#{i}", a, b) for i, (a, b) in enumerate(zip(args, args_after))),
                                 *((k, v, kwargs_after.get(k)) for k, v in kwargs.items())]:
        if isinstance(before, dict) and ("$memoryview" in before or "$ndarray" in before) and before != after:
            return where
    return None


def main(conn, target: str) -> None:
    from mojo_anything.isolate import no_core_dumps

    no_core_dumps()
    # The original must not read the recorder's input: replace file descriptor 0 itself, not
    # only sys.stdin.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(0, closefd=False)
    # Leave the original's folders as they were: no __pycache__ next to its files.
    sys.dont_write_bytecode = True
    sys.addaudithook(Opened.hook)
    state = State()
    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        try:
            answer = ("ok", handle(state, target, request))
        except BaseException as e:  # noqa: BLE001 - report every recorder failure to the parent
            answer = ("error", f"{exception_type_name(e)}: {e}\n{traceback.format_exc(limit=5)}")
        try:
            conn.send(answer)
        except BaseException as e:  # noqa: BLE001 - e.g. a result that cannot be pickled
            conn.send(("error", f"could not send the answer: {exception_type_name(e)}: {e}"))
