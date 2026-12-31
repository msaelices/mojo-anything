"""Runs inside the child process that executes the port for `diff`. Never imported by the
parent's logic.

The original must not be reachable from here: a port that imports it, or reads its source, would
match every case without porting anything. Two layers, installed before the shim is loaded:

1. **Landlock** (`isolate.restrict`): the kernel refuses this process, and any native code it
   runs, reading the original's code files, their bytecode, the version-control folders above
   them and the recording; starting any program; writing outside a private temporary folder;
   and opening TCP connections. This is the barrier. Without it (`--no-isolation`), only the second layer remains.
2. **Import and audit hooks**: the unit's module name cannot be imported; opening the files
   above, linking files, starting processes, ctypes, garbage-collector walks and tracing are
   refused and logged, so `diff` can report the case as "reached the original" instead of only
   as a difference. These run in the port's own interpreter and can be worked around; they never
   call the port's code (a path object other than str, bytes or pathlib's is refused unread).

Requests: ["load"], ["call", seq, fn, args, kwargs, self, numbering] (the last two optional:
`numbering` for a recording@4 case), ["chain", first_seq, steps, numbering] (`numbering`
optional). Answers are ["ok", payload] or
["error", message]. Both ways they are JSON, never pickle: the parent runs outside the sandbox,
and unpickling what this process sends would run the port's code there. The parent checks every
answer's shape and treats anything else as the port writing to its channel.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import sys
import sysconfig
import tempfile
import threading
import traceback
from pathlib import Path

from mojo_anything import isolate
from mojo_anything.cases import SELF, Obj, UnencodableValue, decode_value, encode_value, exception_type_name, numbered

CODE_SUFFIXES = (".py", ".pyc", ".pyw", *importlib.machinery.EXTENSION_SUFFIXES)
REFUSED_EVENTS = (
    "os.link", "os.symlink", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
    "os.forkpty", "pty.spawn", "ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function", "gc.get_objects",
    "gc.get_referrers", "gc.get_referents", "sys._current_frames", "sys.settrace", "sys.setprofile",
    "sys.monitoring.register_callback",
)
_PATH_TYPES = (str, bytes, pathlib.PurePath)

_log: list[str] = []  # what the port tried to reach; only ever appended to by the guard


def reached_since(n: int) -> list[str]:
    return sorted(set(_log[n:]))


def install_guard(module: str, unit_file: str, allowed: list[str], hidden: list[str]) -> None:
    """Install the import and audit hooks. Raise if the harness already imported the unit: a
    module already loaded can be reached without importing it."""
    loaded = sorted(n for n in sys.modules if n == module or n.startswith(module + "."))
    if loaded:
        raise RuntimeError(f"diff cannot keep the port away from {module}: the harness itself imports {', '.join(loaded)}")
    unit = Path(os.path.realpath(unit_file))
    root = unit.parent
    package = unit.name == "__init__.py"
    cache = (root / "__pycache__", unit.stem + ".")
    allowed_dirs = tuple(Path(os.path.realpath(a)) for a in allowed)
    hidden_dirs = tuple(Path(os.path.realpath(h)) for h in hidden)
    log = _log
    pathlib_types = (pathlib.Path, pathlib.PosixPath, pathlib.PurePath, pathlib.PurePosixPath)

    def blocked(path) -> bool:
        # Only types whose conversion runs no code of the port's: a path object of its own
        # could take over the hook from inside __fspath__.
        if type(path) not in (str, bytes) and type(path) not in pathlib_types:
            return True
        p = Path(os.path.realpath(os.fsdecode(path) if type(path) in (str, bytes) else str(path)))
        if p == unit or (p.parent == cache[0] and p.name.startswith(cache[1])):
            return True
        if any(p.is_relative_to(h) for h in hidden_dirs):
            return True
        if not p.is_relative_to(root) or not p.name.endswith(CODE_SUFFIXES):
            return False
        if package:
            return not any(p.is_relative_to(a) and not root.is_relative_to(a) for a in allowed_dirs)
        return not any(p.is_relative_to(a) for a in allowed_dirs)

    def hook(event: str, args: tuple) -> None:
        if event == "open" and args and not isinstance(args[0], int) and blocked(args[0]):
            name = os.fsdecode(args[0]).rsplit("/", 1)[-1] if type(args[0]) in (str, bytes) else "a path object"
            log.append(f"opened {name}")
            raise PermissionError(f"diff: the port may not read the original or the recording ({name})")
        if event == "os.rename" and args and blocked(args[0]):
            log.append("renamed a file of the original")
            raise PermissionError("diff: the port may not move the original's files")
        if event in REFUSED_EVENTS:
            log.append(f"used {event}")
            raise PermissionError(f"diff: the port may not use {event}")

    class NoOriginal:
        @staticmethod
        def find_spec(name, path=None, target=None):
            if name == module or name.startswith(module + "."):
                log.append(f"imported {name}")
                raise ImportError(f"diff: the port may not import the original ({name})")
            return None

    sys.meta_path.insert(0, NoOriginal)
    sys.addaudithook(hook)


def _refused(shim) -> tuple[type, type]:
    """The port runtime's two refusals, `PortCannotTake` and `PortError`: the shim's own copy."""
    rt = runtime_of(shim)
    return rt.PortCannotTake, rt.PortError


def runtime_of(shim):
    """The runtime the shim runs on: its copy in the port folder (a bare shim, in tests, has none)."""
    from mojo_anything import port_runtime

    return getattr(shim, "_mojo_anything_rt", port_runtime)


def load_shim(shim: str, name: str):
    spec = importlib.util.spec_from_file_location(name, shim)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _libpython() -> str | None:
    """The shared libpython this interpreter runs on, if there is one."""
    libdir = sysconfig.get_config_var("LIBDIR") or ""
    names = [f"libpython{sysconfig.get_config_var('LDVERSION')}.so", sysconfig.get_config_var("INSTSONAME") or "",
             sysconfig.get_config_var("LDLIBRARY") or ""]
    for name in names:
        path = Path(libdir) / name
        if name.endswith((".so", ".so.1.0")) and path.is_file():
            return str(path)
    return None


def close_inherited(keep: set[int]) -> list[int]:
    """Close every file descriptor but `keep` and the standard three: whatever the process
    inherited (multiprocessing's resource tracker, for one) leads to processes outside the
    sandbox. Returns the ones closed."""
    closed = []
    for name in os.listdir("/proc/self/fd") if os.path.isdir("/proc/self/fd") else []:
        fd = int(name)
        if fd > 2 and fd not in keep:
            try:
                os.close(fd)
                closed.append(fd)
            except OSError:
                pass  # the descriptor of the listing itself, already gone
    try:
        from multiprocessing import resource_tracker

        resource_tracker._resource_tracker._fd = None  # never write to a number reused later
    except (ImportError, AttributeError):
        pass
    return closed


class PythonTime:
    """Time the port spends running Python functions it calls back into (PythonObject), for
    bench: a Python frame whose caller is the runtime's `call` (which enters the extension) was
    started by the port's Mojo code; its time, and that of what it calls, counts. Measured with
    sys.monitoring, whose callbacks are registered before the guard (which refuses registering
    them) and switched on only while bench measures. Built-in functions called from Mojo run no
    Python frame and are not seen, and the monitoring's own cost counts: an estimate."""

    tool: int | None = None
    entry = None  # the port runtime's `call` (bound once the shim is loaded)
    kept = None  # its `python_call`
    runtime_file = None
    depth = 0
    started = 0
    total = 0

    @classmethod
    def setup(cls) -> None:
        import time

        m = getattr(sys, "monitoring", None)
        if m is None:
            return
        try:
            m.use_tool_id(m.PROFILER_ID, "mojo-anything bench")
        except ValueError:
            return
        harness = os.path.dirname(os.path.abspath(__file__)) + os.sep

        def start(code, offset):
            if cls.depth:
                cls.depth += 1
                return
            caller = sys._getframe(1).f_back
            # The harness's own helpers, which the generated bindings call, are not the port's;
            # python_call is, with all it calls (a builtin like operator.getitem included).
            if (caller is not None and caller.f_code is cls.entry
                    and (code is cls.kept or not (code.co_filename == cls.runtime_file or code.co_filename.startswith(harness)))):
                cls.depth, cls.started = 1, time.perf_counter_ns()

        def stop(code, offset, value):
            if cls.depth:
                cls.depth -= 1
                if not cls.depth:
                    cls.total += time.perf_counter_ns() - cls.started

        events = m.events
        for event, callback in ((events.PY_START, start), (events.PY_RESUME, start), (events.PY_RETURN, stop),
                                (events.PY_YIELD, stop), (events.PY_UNWIND, stop)):
            m.register_callback(m.PROFILER_ID, event, callback)
        cls.tool = m.PROFILER_ID

    @classmethod
    def bind(cls, runtime) -> None:
        """The port's runtime, once its shim is loaded: the copy in the port folder."""
        cls.entry, cls.kept, cls.runtime_file = runtime.call.__code__, runtime.python_call.__code__, runtime.call.__code__.co_filename

    @classmethod
    def share(cls, fn, cases: list, loops: int, fresh: bool, prepare=None, numbering: bool = False) -> float | None:
        """The share of the calls' time spent in Python functions the port calls, or None if it
        cannot be measured."""
        if cls.tool is None:
            return None
        from mojo_anything import _timing

        events = sys.monitoring.events
        cls.depth, cls.total = 0, 0
        wanted = events.PY_START | events.PY_RESUME | events.PY_RETURN | events.PY_YIELD | events.PY_UNWIND
        # On only while the clock runs: building instances from their state is not the calls' time.
        watch = (lambda: sys.monitoring.set_events(cls.tool, wanted), lambda: sys.monitoring.set_events(cls.tool, 0))
        try:
            elapsed, _, _ = _timing.run_passes(fn, cases, loops, fresh, prepare, watch, numbering)
        finally:
            sys.monitoring.set_events(cls.tool, 0)
        return min(1.0, cls.total / elapsed) if elapsed else None


def bench_target(shim, fn_name: str, numbering: bool = False):
    """What bench times for `fn_name`: (the function, None), or for a constructor or a method of
    a class, (None, prepare): each call on an instance built from its recorded state with the
    shim's `_from_state`, before the clock starts, as diff replays it. `numbering` (recording@4):
    each call is a case of its own, its nodes rebuilt once each, self first (`call` does the same)."""
    cls_name, _, method = fn_name.rpartition(".")
    if not cls_name:
        return getattr(shim, fn_name), None
    classes = ShimClasses(shim)
    cls = classes.by_name[cls_name]

    def prepare(args, kwargs, self_state=None):
        classes.begin()  # the call's own nodes: a recorded value is never another call's
        obj = None
        if method != "__init__":
            obj = cls._from_state({k: classes.from_value(v) for k, v in self_state.items()} if numbering else self_state)
            classes.me = obj if numbering else None
        args, kwargs = [classes.from_value(a) for a in args], {k: classes.from_value(v) for k, v in kwargs.items()}
        if method == "__init__":
            return cls, args, kwargs
        return getattr(obj, method), args, kwargs

    if hasattr(shim, "_mojo_anything_truncate"):  # graph classes: each chunk's nodes dropped after it
        def release(lengths):
            classes.begin()  # the last call's nodes, no longer held here
            shim._mojo_anything_truncate(lengths)

        prepare.mark, prepare.release = shim._mojo_anything_lengths, release
    return None, prepare


_capture_file = None  # made before isolation: new files in expanded folders cannot be read after


class ShimClasses:
    """The shim's classes, by the original's qualified name: instances to values (`Obj`) and back,
    as `_classes_worker.Classes` does for the original (docs/classes.md).

    A graph class's instance (docs/hierarchies.md, part 2) is a node of the port's arena: in one
    case, one node (hierarchy, index) is one `Obj`, so the case's encoding numbers the port's
    sharing as record numbers the original's, and one recorded `Obj` is rebuilt as one node."""

    def __init__(self, shim):
        self.shim = shim
        self.refused = _refused(shim)
        # A shim class: its own slot, or its root's for a class of a hierarchy (docs/hierarchies.md);
        # a graph class's wrapper holds its node's index instead.
        self.by_name = {name: cls for name, cls in vars(shim).items()
                        if isinstance(cls, type) and any({"_mojo_anything_obj", "_mojo_anything_id"} & set(vars(c).get("__slots__", ()))
                                                         for c in cls.__mro__)}
        self.by_qualname = {f"{cls.__module__}.{cls.__qualname__}": cls for cls in self.by_name.values()}
        self.roots = dict(getattr(shim, "_mojo_anything_roots", {}))  # hierarchy -> its root's shim class
        self.begin()

    def begin(self) -> None:
        """A new case: its nodes are met afresh. `me` (set once rebuilt): the node the call is on,
        `SELF` wherever a node may be."""
        self.me = None
        self.built: dict[int, tuple[Obj, object]] = {}  # id(recorded value) -> (value, the node rebuilt from it)
        self.values: dict[tuple[str, int], Obj] = {}  # (hierarchy, index) -> the case's value of that node
        self.walking: set[tuple[str, int]] = set()
        self.lengths: dict[str, int] | None = None  # each hierarchy's length before the call; None while walking those
        # Nodes of the outcome built before the call and not given to it: (hierarchy, index, class).
        self.earlier: list[tuple[str, int, str]] = []

    def kind(self, cls: type) -> str | None:
        """The hierarchy (its id type's name) of a graph class's shim class, or None."""
        return next((k for k, root in self.roots.items() if issubclass(cls, root)), None)

    def node(self, inst) -> Obj:
        """A node as a value: the same `Obj` each time the case meets it. A node the outcome holds
        that the call was not given, built before the call (below its hierarchy's length then), is
        noted: a node an earlier call built (docs/hierarchies.md, part 2). A node the walk of self
        and the arguments met has its value already, so only a node first met after it is checked."""
        cls = type(inst)
        key = (self.kind(cls), inst._mojo_anything_id)
        hit = self.values.get(key)
        if hit is not None:
            return hit
        if key in self.walking:
            raise UnencodableValue(f"a {cls.__name__} of the port reaches itself through its fields: a cycle")
        if self.lengths is not None and key[1] < self.lengths.get(key[0], 0):
            self.earlier.append((key[0], key[1], cls.__name__))
        self.walking.add(key)
        try:
            value = Obj.of(f"{cls.__module__}.{cls.__qualname__}", self.node_fields(inst))
        finally:
            self.walking.discard(key)
        self.values[key] = value
        return value

    def bind(self, recorded: dict, inst) -> None:
        """One node through a sequence (`chain`): each instance self's recorded fields hold is the
        port's node in that place, so an argument the case gives as one of them (a `$ref`) is that
        node, as in the original, where the sequence's instance is the one the case walked first."""
        shim = self.shim
        fields = getattr(shim, "_mojo_anything_fields", {}).get(type(inst).__name__, {})
        if not fields:
            return
        state = self.state(inst)
        for name, (kind, shape) in fields.items():
            mine, theirs = recorded.get(name), state.get(name)
            if shape in ("list", "list_optional"):
                if not isinstance(mine, tuple) or type(theirs) is not tuple or len(mine) != len(theirs):
                    continue
                pairs = list(zip(mine, theirs))
            else:
                pairs = [(mine, theirs)]
            for value, pair in pairs:
                if not isinstance(value, Obj) or id(value) in self.built or type(pair) is not tuple or len(pair) != 2 \
                        or pair[0] != kind or type(pair[1]) is not int:
                    continue
                node = shim._mojo_anything_node(kind, pair[1])
                if f"{type(node).__module__}.{type(node).__qualname__}" != value.qualname:
                    continue  # another class there: the walk of self shows the difference
                self.built[id(value)] = (value, node)
                self.bind(value.state(), node)

    def node_fields(self, inst) -> dict:
        """A node's fields as values: each node a field holds (a (hierarchy, index) pair in its
        `_state`) as that node's value."""
        state = self.state(inst)
        shim = self.shim
        for name, (kind, shape) in getattr(shim, "_mojo_anything_fields", {}).get(type(inst).__name__, {}).items():
            if name not in state:
                raise UnencodableValue(f"the port's {type(inst).__name__} gave a state without its field {name}")

            def one(pair, kind=kind):
                if pair is None:
                    return None
                if type(pair) is not tuple or len(pair) != 2 or pair[0] != kind or type(pair[1]) is not int:
                    raise UnencodableValue(f"the port's {type(inst).__name__} gave {name} as {pair!r}, not a node of {kind}")
                return self.to_value(shim._mojo_anything_node(kind, pair[1]), self.me, False)

            value = state[name]
            if shape in ("list", "list_optional"):
                if type(value) is not tuple:
                    raise UnencodableValue(f"the port's {type(inst).__name__} gave {name} as {type(value).__name__}, not a tuple of nodes")
                state[name] = tuple(one(v) for v in value)
            else:
                state[name] = one(value)
        return state

    def to_value(self, value, me=None, top=True):
        cls = type(value)
        if me is not None and value is me:
            if top or self.kind(cls) is not None:  # a graph class's own node is `$self` anywhere
                return SELF
            raise UnencodableValue("the port hands its instance out inside another value")
        if cls in self.by_name.values():
            if self.kind(cls) is not None:
                return self.node(value)
            return Obj.of(f"{cls.__module__}.{cls.__qualname__}", self.state(value))
        if isinstance(value, list):
            return [self.to_value(v, me, False) for v in value]
        if isinstance(value, tuple):
            return tuple(self.to_value(v, me, False) for v in value)
        if isinstance(value, dict):
            return {self.to_value(k, me, False): self.to_value(v, me, False) for k, v in value.items()}
        return value

    @staticmethod
    def state(obj) -> dict:
        state = obj._state()
        if type(state) is not dict or not all(type(k) is str for k in state):
            raise UnencodableValue("the port's instance gave a state that is not a dict of fields")
        return state

    def from_value(self, value):
        if value is SELF:  # recording@4: the call's own node, wherever a node may be
            if self.me is None:
                raise self.refused[0]("$self where the call has no instance")
            return self.me
        if isinstance(value, Obj):
            hit = self.built.get(id(value))
            if hit is not None:  # one recorded instance, one node: its sharing is rebuilt
                return hit[1]
            cls = self.by_qualname.get(value.qualname)
            if cls is None:
                raise self.refused[0](f"an instance of {value.qualname}, which the port does not have")
            if self.kind(cls) is None:
                return cls._from_state(value.state())
            inst = cls._from_state({k: self.from_value(v) for k, v in value.state().items()})
            self.built[id(value)] = (value, inst)
            return inst
        if isinstance(value, list):
            return [self.from_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.from_value(v) for v in value)
        if isinstance(value, dict):
            return {self.from_value(k): self.from_value(v) for k, v in value.items()}
        return value


def call(shim, seq: int, fn_name: str, args_enc: list, kwargs_enc: dict, self_enc: dict | None = None, held: dict | None = None,
         numbering: bool = False) -> dict:
    """Run one call of the port; describe it like `_worker.call`, plus `seq` and, when the
    bridge or the port refused it, `refused`. Output is captured from file descriptor 1, where
    Mojo's print writes, with Python's own prints in the order they were made.

    `numbering` (recording@4, docs/hierarchies.md, part 2): the case is decoded and encoded whole,
    in its walk order (self, the arguments, then the outcome and the states after), so the port's
    sharing is numbered as the recording's. The answer then also holds `walked` (the encodings of
    self and the arguments as the port rebuilt them, which open the numbering) and, when the
    outcome holds a node built before the call that the call was not given, `earlier`."""
    with numbered(numbering):
        line = _call(shim, seq, fn_name, args_enc, kwargs_enc, self_enc, held, numbering)
    if numbering and ("unencodable" in line or "refused" in line and "walked" not in line):
        # Values without the walk that numbers them could not be read: what was refused or could
        # not be encoded is the answer.
        line.pop("ok", None)
        line.pop("self_after", None)
        line.pop("earlier", None)
        line["args_after"], line["kwargs_after"] = [], {}
    return line


def _call(shim, seq: int, fn_name: str, args_enc: list, kwargs_enc: dict, self_enc: dict | None, held: dict | None, numbering: bool) -> dict:
    classes = ShimClasses(shim)
    line: dict = {"seq": seq}
    cls_name, _, method = fn_name.rpartition(".")
    obj = None
    try:  # instances are rebuilt from their recorded state: a refusal is the port's (a type it cannot take)
        with numbered(numbering):  # the recorded walk, in a numbering of its own: the port's starts afresh below
            state = {k: decode_value(v) for k, v in (self_enc or {}).items()}  # first in the walk
            args_dec = [decode_value(a) for a in args_enc]
            kwargs_dec = {k: decode_value(v) for k, v in kwargs_enc.items()}
        if cls_name and method != "__init__":
            if held is not None:  # one instance through a whole sequence, built by its constructor
                obj = held["obj"]
                if numbering and classes.kind(type(obj)) is not None:
                    classes.bind(state, obj)  # the case's self is the sequence's node
            else:
                obj = classes.by_name[cls_name]._from_state({k: classes.from_value(v) for k, v in state.items()} if numbering else state)
        classes.me = obj if numbering else None
        args = [classes.from_value(a) for a in args_dec]
        kwargs = {k: classes.from_value(v) for k, v in kwargs_dec.items()}
    except classes.refused as e:
        return {"seq": seq, "err": {"type": exception_type_name(e), "message": str(e)}, "refused": type(e).__name__,
                "stdout": "", "args_after": list(args_enc), "kwargs_after": dict(kwargs_enc)}
    me = obj if numbering else None  # a graph class's node is `$self` wherever a node may be
    if numbering:
        try:  # the walk's start: what the port rebuilt, before the call can change any container
            walked: dict = {}
            if obj is not None:
                walked["self"] = {k: encode_value(v) for k, v in classes.node_fields(obj).items()}
            walked["args"] = [encode_value(classes.to_value(a, me, False)) for a in args]
            walked["kwargs"] = {k: encode_value(classes.to_value(v, me, False)) for k, v in kwargs.items()}
        except UnencodableValue as e:
            return {"seq": seq, "unencodable": f"the port rebuilt an argument record cannot hold: {e}", "stdout": "",
                    "args_after": [], "kwargs_after": {}}
        line["walked"] = walked
        lengths = getattr(shim, "_mojo_anything_lengths", None)
        classes.lengths = dict(lengths()) if lengths is not None else {}
    if cls_name and method == "__init__":
        target = classes.by_name[cls_name]
    elif cls_name:
        target = getattr(obj, method)
    else:
        target = getattr(shim, fn_name)
    built = None
    before = len(_log)
    captured = _capture_file
    captured.seek(0)
    captured.truncate()
    sys.stdout.flush()
    saved_fd, saved_stdout = os.dup(1), sys.stdout
    os.dup2(captured.fileno(), 1)
    sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), encoding="utf-8", errors="surrogatepass", write_through=True)
    try:
        result = target(*args, **kwargs)
        if cls_name and method == "__init__":
            built, result = result, None
    except BaseException as e:  # noqa: BLE001 - every exception is behavior to compare
        line["err"] = {"type": exception_type_name(e), "message": str(e)}
        if isinstance(e, classes.refused):
            line["refused"] = type(e).__name__
    else:
        try:
            line["ok"] = encode_value(classes.to_value(result, me=obj))
        except UnencodableValue as e:
            line["unencodable"] = f"the port returned a value record cannot hold: {e}"
    finally:
        sys.stdout.flush()
        sys.stdout = saved_stdout
        os.dup2(saved_fd, 1)
        os.close(saved_fd)
    captured.seek(0)
    raw = captured.read()
    try:
        line["stdout"] = raw.decode("utf-8", errors="surrogatepass")
    except UnicodeDecodeError:
        line["stdout"] = raw.decode("utf-8", errors="backslashreplace")
        line["stdout_not_utf8"] = True
    try:
        line["args_after"] = [encode_value(classes.to_value(a, me, False)) for a in args]
        line["kwargs_after"] = {k: encode_value(classes.to_value(v, me, False)) for k, v in kwargs.items()}
        if obj is not None or built is not None:
            instance = obj if obj is not None else built
            fields = classes.node_fields(instance) if numbering and classes.kind(type(instance)) is not None else classes.state(instance)
            line["self_after"] = {k: encode_value(v) for k, v in fields.items()}
    except UnencodableValue as e:
        line["unencodable"] = f"the port left an argument record cannot hold: {e}"
    if classes.earlier:
        line["earlier"] = [f"{name} at arena index {index}" for _, index, name in sorted(set(classes.earlier))]
    reached = reached_since(before)
    if reached:
        line["reached_original"] = reached
    if held is not None and built is not None:
        held["obj"] = built
    return line


def chain(shim, first_seq: int, steps: list, numbering: bool = False) -> list[dict]:
    """A sequence's calls on one instance, the one its constructor built (steps: [fn, args,
    kwargs], or [fn, args, kwargs, self] where `self` is the recorded state of the instance the
    step is on); stops after a constructor that raised. Hidden state a port keeps, or behavior
    that differs on an instance `_from_state` built, shows here. `numbering` (recording@4): each
    step is a case of its own, numbered as `call` numbers one, its self the sequence's node."""
    held: dict = {"obj": None}
    out = []
    for i, (fn, args, kwargs, *self_) in enumerate(steps):
        if i and held["obj"] is None:
            break
        out.append(call(shim, first_seq + i, fn, args, kwargs, self_[0] if self_ else None, held, numbering))
    return out


def main(conn, shim: str, shim_module: str, module: str, unit_file: str, allowed: list[str], hidden: list[str],
         denied: list[str] | None, bench: bool = False) -> None:
    """`denied`: the paths Landlock keeps from the port, or None to run without isolation.
    `bench`: set up measuring the time the port spends in Python (PythonTime)."""
    isolate.no_core_dumps()
    global _capture_file
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    # Its standard output is diff's: the port must never write there (it would corrupt --json).
    # Each call's output is captured from a file put on fd 1 for the call.
    sys.stdout.flush()
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, 1)
    os.close(sink)
    sys.stdin = open(0, closefd=False)
    sys.dont_write_bytecode = True
    loaded, refused = None, None
    # Mojo finds libpython by running the python executable, which isolation forbids: name it.
    if "MOJO_PYTHON_LIBRARY" not in os.environ and (library := _libpython()):
        os.environ["MOJO_PYTHON_LIBRARY"] = library
    # The only folder the port may write to; its temporary files go there.
    private = tempfile.mkdtemp(prefix="mojo-anything-port-")
    os.environ["TMPDIR"] = private
    tempfile.tempdir = private
    _capture_file = tempfile.TemporaryFile()
    close_inherited({conn.fileno(), _capture_file.fileno()})
    if bench:
        PythonTime.setup()  # only for bench: diff's runs need none of it
    try:
        if denied is not None:
            # Landlock restricts the calling thread and the threads and processes it starts
            # later: there must be no other thread yet. Before the guard, which refuses ctypes.
            if threading.active_count() != 1 or len(os.listdir("/proc/self/task")) != 1:
                raise RuntimeError("diff cannot isolate the port: its process already runs other threads")
            isolate.restrict(denied, [private])
        install_guard(module, unit_file, allowed, hidden)
    except (RuntimeError, OSError) as e:
        refused = str(e)
    while True:
        try:
            request = json.loads(conn.recv_bytes())
        except EOFError:
            return
        try:
            if request[0] == "load":
                if refused:
                    raise RuntimeError(refused)
                loaded = load_shim(shim, shim_module)
                if bench:
                    PythonTime.bind(runtime_of(loaded))
                answer = ("ok", None)
            elif request[0] == "bench" and loaded is not None:
                from mojo_anything import _timing

                _, fn_name, cases, min_time, samples, cpu, fresh, loops, share, *numbering = request  # numbering: recording@4
                numbering = bool(numbering and numbering[0])
                fn, prepare = bench_target(loaded, fn_name, numbering)
                fresh = fresh or prepare is not None
                timed = _timing.time_calls(fn, cases, min_time=min_time, samples=samples, cpu=cpu, fresh=fresh, loops=loops, prepare=prepare,
                                           numbering=numbering)
                timed["python_share"] = PythonTime.share(fn, cases, timed["loops"], fresh, prepare, numbering) if share else None
                answer = ("ok", timed)
            elif request[0] == "chain" and loaded is not None:
                answer = ("ok", chain(loaded, request[1], request[2], bool(request[3]) if len(request) > 3 else False))
            elif request[0] == "call" and loaded is not None:
                # ["call", seq, fn, args, kwargs, self, numbering]: numbering only for recording@4
                answer = ("ok", call(loaded, *request[1:6], numbering=bool(request[6]) if len(request) > 6 else False))
            else:
                raise RuntimeError(f"unexpected request {request[0]!r}")
        except BaseException as e:  # noqa: BLE001 - report every failure to the parent
            answer = ("error", f"{exception_type_name(e)}: {e}\n{traceback.format_exc(limit=5)}")
        try:
            conn.send_bytes(json.dumps(answer).encode())  # ASCII: lone surrogates escaped
        except BaseException as e:  # noqa: BLE001
            conn.send_bytes(json.dumps(["error", f"could not send the answer: {exception_type_name(e)}: {e}"]).encode())
