"""`bench` for a C unit (#21): both libraries linked into one C program, not called through ctypes.

The original is compiled as `record` compiles it (the project's `CC` and `CFLAGS`, `-O2` by
default) and the port as `diff` builds it; a generated C program opens both (`dlopen`, each
`RTLD_LOCAL`: the same names, apart) and calls each function's recorded calls through a function
pointer from each, the arguments in static tables built before the clock starts. Before any
timing, each side's results on every call are checked against the recording (`check`): what is
timed is what diff checked. Each sample pair is a fresh process pinned to one CPU, which times
both sides one after the other, alternating which goes first; the numbers are summed up as a
Python unit's (`bench._summary`).

Isolated, the program runs as diff runs the port (`isolate.restrict`), and before it loads
either library it adds a Landlock layer that executes nothing, so not even its loader can start
a program for the port. It still trusts the port's process with its own numbers: both libraries
share it, so bench's figures are not a check, diff's verdict is.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from mojo_anything import c_unit, isolate

HARNESS_TIMEOUT = 600.0
MAX_PASSES = 1 << 26  # passes over a function's calls in one sample: C calls take nanoseconds


class CBenchFailed(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# The harness's source
# ---------------------------------------------------------------------------------------------


def _int(value: int, type_name: str) -> str:
    if value < 0:  # the most negative value has no positive literal of its width
        return f"({type_name})(-{-value - 1}LL - 1)"
    return f"({type_name}){value}ULL"


def _scalar(value, type_name: str) -> str:
    kind = c_unit.SCALARS[type_name][1]
    if kind == "bool":
        return "true" if value else "false"
    if kind == "float":  # the exact bits: a decimal literal may round, and inf and nan have none
        if type_name == "float":
            return f"fbits(0x{struct.unpack('<I', struct.pack('<f', value))[0]:08x}u)"
        return f"dbits(0x{struct.unpack('<Q', struct.pack('<d', value))[0]:016x}ull)"
    return _int(int(value), type_name)


def _bytes(data: bytes) -> str:
    return "{" + ", ".join(str(b) for b in data) + ("" if data else "0") + "}"


def harness_source(functions: dict[str, c_unit.Function], cases: dict[str, list[list]], *, char_signed: bool = True) -> str:
    """The program, run as `harness ORIGINAL PORT FN CPU MODE ...` (CPU -1: not pinned):

    - `check`: each side calls every case once and prints, per case, the result and what the
      call changed (out-cells, mutable buffers), for `expected` to compare with the recording;
    - `calibrate MIN_TIME`: the passes each side needs for a sample of MIN_TIME seconds;
    - `pair PASSES_O PASSES_P FIRST`: one untimed pass per side, then one sample per side, FIRST
      (0: the original) first.

    Each prints one JSON line on the descriptor stdout was; the calls' own output, and stderr
    once both libraries are open, go to /dev/null. Built with `-DISOLATED`, it executes nothing
    from before it opens a library on. Names in it are positional (`p0`, `f0`): a parameter or
    field may be named like anything C or the harness uses."""
    char = "signed char" if char_signed else "unsigned char"  # `char` as the unit's compiler has it

    def scalar_type(t: str) -> str:
        return char if t == "char" else t

    structs: dict[str, str] = {}  # one C type per struct spelling, its fields positional
    defs: list[str] = []
    for fn in functions.values():
        for s in fn.structs():
            if s["struct"] not in structs:
                name = f"st{len(defs)}"
                structs[s["struct"]] = name
                fields = " ".join(f"{scalar_type(t)} f{j};" for j, (_, t) in enumerate(s["fields"]))
                defs.append(f"typedef struct {{ {fields} }} {name};")

    def c_type(p: dict) -> str:
        kind = p["kind"]
        if kind == "scalar":
            return scalar_type(p["type"])
        if kind == "string":
            return "const char *"
        if kind == "buffer":
            return f"{'const ' if p['const'] else ''}{p['type']} *"
        if kind == "out":
            return f"{scalar_type(p['type'])} *"
        if kind == "struct":
            return structs[p["struct"]]
        return "void"

    def emit(value: str, type_name: str) -> str:
        """C that prints one scalar as JSON: an integer, a bool, or a float's bits in hex."""
        kind, bits, signed = c_unit.SCALARS[type_name][1:]
        if kind == "bool":
            return f'fputs({value} ? "true" : "false", report);'
        if kind == "float":  # its bits, but any NaN as "nan": a recording keeps no NaN's sign or payload
            return (f'{{ {"uint32_t" if bits == 32 else "uint64_t"} bits_u; {type_name} bits_v = {value};'
                    f' if (isnan(bits_v)) fputs("\\"nan\\"", report);'
                    f' else {{ memcpy(&bits_u, &bits_v, sizeof bits_u); fprintf(report, "\\"%llx\\"", (unsigned long long)bits_u); }} }}')
        if type_name == "char":
            signed = char_signed
        return f'fprintf(report, "%lld", (long long)({value}));' if signed else f'fprintf(report, "%llu", (unsigned long long)({value}));'

    out = [HEADER, *defs, ""]
    names = sorted(cases)
    for k, name in enumerate(names):
        fn = functions[name]
        params = fn.params
        index = {p["name"]: j for j, p in enumerate(params)}
        ret = c_type(fn.returns)
        out.append(f"typedef {ret} (*fn{k}_t)({', '.join(c_type(p) for p in params) or 'void'});")
        fields = []
        for j, p in enumerate(params):
            if p["kind"] == "buffer":
                fields.append(f"{p['type']} *p{j}_data;")  # the recorded content
            elif p["kind"] == "out":
                fields.append(f"{scalar_type(p['type'])} p{j}_init;")
            else:
                fields.append(f"{c_type(p)} p{j};")
        out.append(f"typedef struct {{ {' '.join(fields) or 'char unused;'} }} args{k}_t;")
        out.append(f"static args{k}_t cases{k}[{len(cases[name])}];")
        lengths = {p["len"]: p["name"] for p in params if p["kind"] == "buffer"}
        buffers = [p for p in params if p["kind"] == "buffer"]
        py_names = [p["name"] for p in fn.python_params()]
        size = {p["name"]: max((len(args[py_names.index(p["name"])]) for args in cases[name]), default=0) for p in buffers}
        init = [f"static void init{k}(void) {{"]
        for i, args in enumerate(cases[name]):
            given = dict(zip(py_names, args))
            for j, p in enumerate(params):
                n, kind = p["name"], p["kind"]
                if n in lengths:
                    init.append(f"    cases{k}[{i}].p{j} = {len(given[lengths[n]])};")
                elif kind == "scalar":
                    init.append(f"    cases{k}[{i}].p{j} = {_scalar(given[n], p['type'])};")
                elif kind == "string":
                    init.append(f"    {{ static const unsigned char s[] = {_bytes(bytes(given[n]) + bytes(1))}; cases{k}[{i}].p{j} = (const char *)s; }}")
                elif kind == "buffer":
                    init.append(f"    {{ static unsigned char b[] = {_bytes(bytes(given[n]))}; cases{k}[{i}].p{j}_data = ({p['type']} *)b; }}")
                elif kind == "out":
                    init.append(f"    cases{k}[{i}].p{j}_init = {_scalar(given[n], p['type'])};")
                elif kind == "struct":
                    values = ", ".join(_scalar(given[n][f], t) for f, t in p["fields"])
                    init.append(f"    cases{k}[{i}].p{j} = ({structs[p['struct']]}){{{values}}};")
        init.append("}")
        out += init

        def call_lines(report: bool) -> list[str]:
            """One call of case `i`: a buffer the call may change gets its recorded content back
            first and an out-cell its value, the same work on both sides; with `report`, what it
            returned and changed is printed."""
            lines = [f"        args{k}_t *a = &cases{k}[i];"]
            call_args = []
            for j, p in enumerate(params):
                kind = p["kind"]
                if kind == "buffer" and not p["const"]:
                    lines.append(f"        memcpy(work{j}, a->p{j}_data, a->p{index[p['len']]});")
                    call_args.append(f"({p['type']} *)work{j}")
                elif kind == "buffer":
                    call_args.append(f"a->p{j}_data")
                elif kind == "out":
                    lines.append(f"        {scalar_type(p['type'])} cell{j} = a->p{j}_init;")
                    call_args.append(f"&cell{j}")
                else:
                    call_args.append(f"a->p{j}")
            call = f"f({', '.join(call_args)})"
            r = fn.returns
            if r["kind"] == "void":
                lines.append(f"        {call};")
            elif r["kind"] == "struct":
                lines.append(f"        volatile {ret} r = {call};")
            else:
                lines.append(f"        {ret} volatile r = {call};")
            if not report:
                if r["kind"] != "void":
                    lines.append("        (void)r;")
                lines += [f"        sink_bytes(&cell{j}, sizeof cell{j});" for j, p in enumerate(params) if p["kind"] == "out"]
                return lines
            lines.append('        fputs(i ? ", {\\"ok\\": " : "{\\"ok\\": ", report);')
            if r["kind"] == "void":
                lines.append('        fputs("null", report);')
            elif r["kind"] == "scalar":
                lines.append("        " + emit("r", r["type"]))
            elif r["kind"] == "string":
                lines.append("        { const char *v = r; if (!v) fputs(\"null\", report); else put_hex(v, strlen(v)); }")
            else:
                lines.append(f"        {{ {ret} v = r; fputs(\"[\", report);")
                for j, (_, t) in enumerate(r["fields"]):
                    sep = 'fputs(", ", report); ' if j else ""
                    lines.append(f"        {sep}" + emit(f"v.f{j}", t))
                lines.append("        fputs(\"]\", report); }")
            lines.append('        fputs(", \\"after\\": [", report);')
            first = True
            for j, p in enumerate(params):
                sep = "" if first else 'fputs(", ", report); '
                if p["kind"] == "buffer" and not p["const"]:
                    lines.append(f"        {sep}put_hex(work{j}, a->p{index[p['len']]});")
                    first = False
                elif p["kind"] == "out":
                    lines.append(f"        {sep}" + emit(f"cell{j}", p["type"]))
                    first = False
            lines.append('        fputs("]}", report);')
            return lines

        for mode, report in (("pass", False), ("check", True)):
            body = [f"static void {mode}{k}(void *f_) {{", f"    fn{k}_t f = (fn{k}_t)f_;"]
            body += [f"    static unsigned char work{index[p['name']]}[{max(size[p['name']], 1)}];" for p in buffers if not p["const"]]
            body.append(f"    for (size_t i = 0; i < {len(cases[name])}; i++) {{")
            body += call_lines(report)
            body += ["    }", "}"]
            out += body
    table = ",\n".join(f'    {{"{name}", init{k}, pass{k}, check{k}, {len(cases[name])}}}' for k, name in enumerate(names))
    out.append(f"static const entry_t entries[] = {{\n{table}\n}};")
    out.append(f"static const size_t n_entries = {len(names)};")
    out.append(MAIN)
    return "\n".join(out) + "\n"


HEADER = r"""#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sched.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#endif

static FILE *report;
static double dbits(uint64_t u) { double d; memcpy(&d, &u, sizeof d); return d; }
static float fbits(uint32_t u) { float f; memcpy(&f, &u, sizeof f); return f; }
static volatile unsigned char sink;
static void sink_bytes(const volatile void *p, size_t n) { const volatile unsigned char *b = p; for (size_t i = 0; i < n; i++) sink ^= b[i]; }
static void put_hex(const void *p, size_t n) {
    const unsigned char *b = p;
    fputc('"', report);
    for (size_t i = 0; i < n; i++) fprintf(report, "%02x", b[i]);
    fputc('"', report);
}
typedef struct { const char *name; void (*init)(void); void (*pass)(void *); void (*check)(void *); size_t calls; } entry_t;
"""

MAIN = r"""
static uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000u + (uint64_t)t.tv_nsec;
}

/* Time this process's threads spent waiting for a CPU, from the scheduler; -1 where the kernel
   keeps none. */
static int64_t queued_ns(void) {
#ifdef __linux__
    DIR *d = opendir("/proc/self/task");
    if (!d) return -1;
    int64_t total = 0;
    int any = 0;
    struct dirent *e;
    char path[300];
    while ((e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        snprintf(path, sizeof path, "/proc/self/task/%s/schedstat", e->d_name);
        FILE *f = fopen(path, "r");
        if (!f) continue;
        unsigned long long run = 0, wait = 0;
        if (fscanf(f, "%llu %llu", &run, &wait) == 2) { total += (int64_t)wait; any = 1; }
        fclose(f);
    }
    closedir(d);
    return any ? total : -1;
#else
    return -1;
#endif
}

/* Every thread of this process held to one CPU (a port's runtime may have started some). */
static int all_pinned(int *threads) {
    *threads = 1;
#ifdef __linux__
    DIR *d = opendir("/proc/self/task");
    int ok = 1;
    *threads = 0;
    if (!d) return 0;
    struct dirent *e;
    while ((e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        (*threads)++;
        cpu_set_t set;
        CPU_ZERO(&set);
        if (sched_getaffinity((pid_t)atoi(e->d_name), sizeof set, &set) != 0 || CPU_COUNT(&set) != 1) ok = 0;
    }
    closedir(d);
    return ok;
#else
    return 0;
#endif
}

/* A Landlock layer that handles executing and allows none: from here on, nothing is executed,
   not through the loader either. */
static int execute_nothing(void) {
#ifdef __linux__
    uint64_t handled = 1; /* LANDLOCK_ACCESS_FS_EXECUTE */
    long fd = syscall(444 /* landlock_create_ruleset */, &handled, sizeof handled, 0);
    if (fd < 0) return -1;
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) { close((int)fd); return -1; }
    long r = syscall(446 /* landlock_restrict_self */, (int)fd, 0);
    close((int)fd);
    return r == 0 ? 0 : -1;
#else
    return -1;
#endif
}

static void *open_fn(const char *library, const char *name) {
    void *h = dlopen(library, RTLD_NOW | RTLD_LOCAL);
    if (!h) { fprintf(stderr, "cannot open %s: %s\n", library, dlerror()); exit(3); }
    void *f = dlsym(h, name);
    if (!f) { fprintf(stderr, "%s has no %s\n", library, name); exit(3); }
    return f;
}

static double sample(const entry_t *e, void *f, long passes, double *queued) {
    int64_t q0 = queued_ns();
    uint64_t t0 = now_ns();
    for (long i = 0; i < passes; i++) e->pass(f);
    uint64_t t1 = now_ns();
    int64_t q1 = queued_ns();
    double elapsed = (double)(t1 - t0);
    *queued = (q0 < 0 || q1 < 0 || elapsed <= 0) ? -1.0 : (double)(q1 - q0) / elapsed;
    return elapsed / ((double)passes * (double)e->calls);
}

int main(int argc, char **argv) {
    if (argc < 6) { fprintf(stderr, "usage\n"); return 2; }
    int cpu = atoi(argv[4]), pin_ok = cpu < 0;
#ifdef __linux__
    if (cpu >= 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(cpu, &set);
        pin_ok = sched_setaffinity(0, sizeof set, &set) == 0;  /* refused: reported unpinned */
    }
#endif
    const entry_t *e = NULL;
    for (size_t i = 0; i < n_entries; i++) if (strcmp(entries[i].name, argv[3]) == 0) e = &entries[i];
    if (!e) { fprintf(stderr, "no function %s\n", argv[3]); return 2; }
#ifdef ISOLATED
    if (execute_nothing() != 0) { fprintf(stderr, "cannot forbid executing programs (Landlock)\n"); return 3; }
#endif
    int out = dup(1);
    fflush(stdout);
    if (out < 0 || !freopen("/dev/null", "w", stdout)) return 3;
    report = fdopen(out, "w");
    e->init();
    void *f[2] = { open_fn(argv[1], e->name), open_fn(argv[2], e->name) };
    if (!freopen("/dev/null", "w", stderr)) return 3;
    int threads = 0;
    if (strcmp(argv[5], "check") == 0) {
        for (int side = 0; side < 2; side++) {
            fputs(side ? ", [" : "{\"cases\": [[", report);
            e->check(f[side]);
            fputs("]", report);
        }
        fputs("]}\n", report);
    } else if (strcmp(argv[5], "calibrate") == 0 && argc >= 7) {
        double min_time = atof(argv[6]) * 1e9;
        long passes[2];
        int short_[2];
        for (int side = 0; side < 2; side++) {
            long n = 1;
            double elapsed;
            for (;;) {
                uint64_t t0 = now_ns();
                for (long i = 0; i < n; i++) e->pass(f[side]);
                elapsed = (double)(now_ns() - t0);
                if (elapsed >= min_time || n >= MAX_PASSES) break;
                long next = elapsed > 0 ? (long)(n * (min_time / elapsed) * 1.2) + 1 : n * 10;
                n = next > n * 10 ? n * 10 : (next > n ? next : n * 2);
                if (n > MAX_PASSES) n = MAX_PASSES;
            }
            passes[side] = n;
            short_[side] = elapsed < min_time;
        }
        int pinned = all_pinned(&threads) && pin_ok;
        fprintf(report, "{\"passes\": [%ld, %ld], \"short\": [%s, %s], \"pinned\": %s, \"threads\": %d}\n", passes[0], passes[1],
                short_[0] ? "true" : "false", short_[1] ? "true" : "false", pinned ? "true" : "false", threads);
    } else if (strcmp(argv[5], "pair") == 0 && argc >= 9) {
        long passes[2] = { atol(argv[6]), atol(argv[7]) };
        int first = atoi(argv[8]);
        double ns[2], queued[2];
        e->pass(f[0]);  /* warm: the first pass in a fresh process is not a sample */
        e->pass(f[1]);
        for (int j = 0; j < 2; j++) {
            int side = j == 0 ? first : 1 - first;
            ns[side] = sample(e, f[side], passes[side], &queued[side]);
        }
        int pinned = all_pinned(&threads) && pin_ok;
        fprintf(report, "{\"ns\": [%.17g, %.17g], \"queued\": [%.17g, %.17g], \"pinned\": %s, \"threads\": %d}\n",
                ns[0], ns[1], queued[0], queued[1], pinned ? "true" : "false", threads);
    } else {
        return 2;
    }
    fflush(report);
    return 0;
}
"""


# ---------------------------------------------------------------------------------------------
# What `check` must print: the recording's results, in the harness's terms
# ---------------------------------------------------------------------------------------------


def _scalar_json(value, type_name: str):
    kind, bits, _ = c_unit.SCALARS[type_name][1:]
    if kind == "bool":
        return bool(value)
    if kind == "float":
        if math.isnan(value):
            return "nan"  # NaN equals NaN, as in diff
        return f"{struct.unpack('<I' if bits == 32 else '<Q', struct.pack('<f' if bits == 32 else '<d', value))[0]:x}"
    return int(value)


def expected(fn: c_unit.Function, case) -> dict:
    """What the harness's `check` prints for a recorded call that returned."""
    r = fn.returns
    if r["kind"] == "void":
        ok = None
    elif r["kind"] == "scalar":
        ok = _scalar_json(case.ok, r["type"])
    elif r["kind"] == "string":
        ok = None if case.ok is None else bytes(case.ok).hex()
    else:
        ok = [_scalar_json(case.ok[f], t) for f, t in r["fields"]]
    after = []
    given = dict(zip((p["name"] for p in fn.python_params()), case.args_after))
    for p in fn.params:
        if p["kind"] == "buffer" and not p["const"]:
            after.append(bytes(given[p["name"]]).hex())
        elif p["kind"] == "out":
            after.append(_scalar_json(given[p["name"]], p["type"]))
    return {"ok": ok, "after": after}


# ---------------------------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------------------------


class Harness:
    """The compiled program and the two libraries, in a scratch folder."""

    def __init__(self, scratch: Path, original: Path, port: Path, program: Path, cpu: int | None, preexec, calls: dict[str, int] | None = None):
        self.scratch, self.original, self.port, self.program, self.cpu, self.preexec = scratch, original, port, program, cpu, preexec
        self.calls = calls or {}  # per function: its recorded calls

    def run(self, fn: str, *args: str) -> tuple[dict, float]:
        """The program's answer, and how long its process took (seconds)."""
        cmd = [str(self.program), str(self.original), str(self.port), fn, str(-1 if self.cpu is None else self.cpu), *args]
        start = time.monotonic()
        try:
            run = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=HARNESS_TIMEOUT,
                                 cwd=self.scratch, preexec_fn=self.preexec)
        except subprocess.TimeoutExpired:
            raise CBenchFailed(f"timing {fn} took longer than {HARNESS_TIMEOUT:g}s") from None
        except (OSError, subprocess.SubprocessError) as e:
            raise CBenchFailed(f"the timing program cannot be started: {e}") from None
        took = time.monotonic() - start
        if run.returncode != 0:
            what = f"signal {-run.returncode}" if run.returncode < 0 else f"exit {run.returncode}"
            raise CBenchFailed(f"timing {fn} failed ({what}): {run.stderr[:500].decode(errors='replace').strip()}")
        try:
            return json.loads(run.stdout.decode().strip().splitlines()[-1]), took
        except (ValueError, IndexError, UnicodeDecodeError):
            raise CBenchFailed(f"timing {fn}: the program printed what bench cannot read: {run.stdout[:200]!r}") from None


def _number(x) -> bool:
    return type(x) in (int, float) and x > 0 and math.isfinite(x)


def check(h: Harness, fn: c_unit.Function, cases: list) -> None:
    """Each side returns, on every call, what the recording holds (and changes its arguments
    alike): the harness passes the recorded arguments, and the port timed is the port checked."""
    got, _ = h.run(fn.name, "check")
    want = [expected(fn, c) for c in cases]
    sides = got.get("cases") if type(got) is dict else None
    if type(sides) is not list or len(sides) != 2:
        raise CBenchFailed(f"timing {fn.name}: a check bench cannot read")
    for side, answers in zip(("original", "port"), sides):
        if answers != want:
            i = next((i for i, (a, b) in enumerate(zip(answers, want)) if a != b), min(len(answers), len(want)))
            raise CBenchFailed(f"{fn.name}: in the timing program, the {side} does not return what the recording holds"
                               f" (call {i + 1}: {answers[i] if i < len(answers) else 'nothing'} instead of {want[i] if i < len(want) else 'nothing'})")


def calibrate(h: Harness, fn: str, min_time: float) -> dict:
    got, _ = h.run(fn, "calibrate", repr(min_time))
    if not (type(got.get("passes")) is list and len(got["passes"]) == 2 and all(type(n) is int and 0 < n <= MAX_PASSES for n in got["passes"])
            and type(got.get("short")) is list and len(got["short"]) == 2 and all(type(s) is bool for s in got["short"])
            and type(got.get("pinned")) is bool and type(got.get("threads")) is int):
        raise CBenchFailed(f"timing {fn}: a calibration bench cannot read: {got!r}")
    return got


def pair(h: Harness, fn: str, passes: list[int], first: int) -> dict:
    got, took = h.run(fn, "pair", str(passes[0]), str(passes[1]), str(first))
    if not (type(got.get("ns")) is list and len(got["ns"]) == 2 and all(_number(x) for x in got["ns"])
            and type(got.get("queued")) is list and len(got["queued"]) == 2
            and all(type(x) in (int, float) and math.isfinite(x) and -1 <= x < 1e6 for x in got["queued"])
            and type(got.get("pinned")) is bool and type(got.get("threads")) is int):
        raise CBenchFailed(f"timing {fn}: a sample bench cannot read: {got!r}")
    claimed = sum(ns * n * h.calls.get(fn, 1) for ns, n in zip(got["ns"], passes)) / 1e9
    if claimed > took * 1.05 + 0.01:  # the samples cannot have taken longer than the process
        raise CBenchFailed(f"timing {fn}: the samples claim {claimed:.3f}s in a process that ran {took:.3f}s")
    got["queued"] = [None if q < 0 else q for q in got["queued"]]
    return got


def prepare(scratch: Path, source: Path, port_dir: Path, unit: dict, cases: dict[str, list[list]], cpu: int | None,
            denied: list[str] | None) -> tuple[Harness, str]:
    """Build the original, the port and the harness in `scratch`; the harness and the port's
    sha256. With `denied`, each run of the harness is isolated as diff isolates the port."""
    from mojo_anything import c_port
    from mojo_anything.diff import DiffFailed

    functions = {name: c_unit.Function(name, d["params"], d["returns"]) for name, d in unit["functions"].items() if name in cases}
    try:
        original = c_unit.compile_library(source, scratch / "liboriginal.so")
        port, _ = c_port.build(port_dir, scratch)
    except (c_unit.CUnitError, DiffFailed) as e:
        raise CBenchFailed(str(e)) from None
    program_source = scratch / "harness.c"
    program_source.write_text(harness_source(functions, cases, char_signed=unit.get("char", "signed") == "signed"))
    program = scratch / "harness"
    flags = ["-O2", "-std=c11", f"-DMAX_PASSES={MAX_PASSES}L", *(["-DISOLATED"] if denied is not None else [])]
    run = subprocess.run([*c_unit.compiler(), *flags, str(program_source), "-o", str(program), "-ldl", "-lm"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=c_unit.COMPILE_TIMEOUT)
    if run.returncode != 0:
        raise CBenchFailed(f"the timing program does not compile (a bug in mojo-anything):\n{(run.stdout + run.stderr).strip()[:3000]}")

    # Isolated, the program may be executed (and its loader), nothing else; it then adds a layer
    # that executes nothing at all before it opens a library.
    allowed = tuple(p for p in (str(program), isolate.interpreter(str(program))) if p)

    def preexec() -> None:  # in the child, before exec
        isolate.no_core_files()
        if denied is not None:
            isolate.restrict(denied, [str(scratch)], allowed)

    return (Harness(scratch, original, port, program, cpu, preexec, {fn: len(c) for fn, c in cases.items()}),
            hashlib.sha256(port.read_bytes()).hexdigest())


def scratch_dir():
    return tempfile.TemporaryDirectory(prefix="mojo-anything-cbench-")
