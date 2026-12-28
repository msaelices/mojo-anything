"""`bench` for a C unit (#21): both libraries linked into one C program, not called through ctypes.

The original is compiled as `record` compiles it (the project's `CC` and `CFLAGS`, `-O2` by
default) and the port as `diff` builds it; a generated C program opens both (`dlopen`, each
`RTLD_LOCAL`: the same names, apart) and calls each function's recorded calls through a function
pointer from each, the arguments in static tables built before the clock starts. Each sample pair
is a fresh process pinned to one CPU, which times both sides one after the other, alternating
which goes first; the numbers are summed up as a Python unit's (`bench._summary`).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import subprocess
import tempfile
from pathlib import Path

from mojo_anything import c_unit, isolate
from mojo_anything._timing import MAX_LOOPS

HARNESS_TIMEOUT = 600.0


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


def _c_type(p: dict, structs: dict[str, str]) -> str:
    kind = p["kind"]
    if kind == "scalar":
        return p["type"]
    if kind == "string":
        return "const char *"
    if kind == "buffer":
        return f"{'const ' if p['const'] else ''}{p['type']} *"
    if kind == "out":
        return f"{p['type']} *"
    if kind == "struct":
        return structs[p["struct"]]
    if kind == "void":
        return "void"
    raise CBenchFailed(f"no C type for {kind}")


def harness_source(functions: dict[str, c_unit.Function], cases: dict[str, list[list]]) -> str:
    """The program: `harness ORIGINAL PORT FN CPU calibrate MIN_TIME` prints the passes each side
    needs for a sample of MIN_TIME seconds; `harness ORIGINAL PORT FN CPU pair PASSES_O PASSES_P
    FIRST` times one sample per side (FIRST 0: the original first). Each prints one JSON line on
    the descriptor stdout was (the calls' own output goes to /dev/null)."""
    structs: dict[str, str] = {}  # a struct's fields, by their types and names: one C type each
    defs: list[str] = []
    for fn in functions.values():
        for s in fn.structs():
            if s["struct"] not in structs:
                name = f"st{len(defs)}"
                structs[s["struct"]] = name
                fields = " ".join(f"{t} {f};" for f, t in s["fields"])
                defs.append(f"typedef struct {{ {fields} }} {name};")
    out = [HEADER, *defs, ""]
    names = sorted(cases)
    for k, name in enumerate(names):
        fn = functions[name]
        params = fn.params
        ret = _c_type(fn.returns, structs)
        out.append(f"typedef {ret} (*fn{k}_t)({', '.join(_c_type(p, structs) for p in params) or 'void'});")
        fields = []
        for p in params:
            t = _c_type(p, structs)
            if p["kind"] == "buffer":
                fields.append(f"{p['type']} *{p['name']}_data;")  # the recorded content
            elif p["kind"] == "out":
                fields.append(f"{p['type']} {p['name']}_init;")
            elif p["kind"] == "string":
                fields.append(f"const char *{p['name']};")
            else:
                fields.append(f"{t} {p['name']};")
        out.append(f"typedef struct {{ {' '.join(fields) or 'char unused;'} }} args{k}_t;")
        out.append(f"static args{k}_t cases{k}[{len(cases[name])}];")
        lengths = {p["len"]: p["name"] for p in params if p["kind"] == "buffer"}
        buffers = [p for p in params if p["kind"] == "buffer"]
        size = {p["name"]: max((len(args[_py_index(fn, p["name"])]) for args in cases[name]), default=0) for p in buffers}
        # Initialization, before any clock: the recorded arguments into the table.
        init = [f"static void init{k}(void) {{"]
        for i, args in enumerate(cases[name]):
            given = dict(zip((p["name"] for p in fn.python_params()), args))
            for p in params:
                n, kind = p["name"], p["kind"]
                if n in lengths:
                    init.append(f"    cases{k}[{i}].{n} = {len(given[lengths[n]])};")
                elif kind == "scalar":
                    init.append(f"    cases{k}[{i}].{n} = {_scalar(given[n], p['type'])};")
                elif kind == "string":
                    init.append(f"    {{ static const unsigned char s[] = {_bytes(bytes(given[n]) + b'\0')}; cases{k}[{i}].{n} = (const char *)s; }}")
                elif kind == "buffer":
                    init.append(f"    {{ static unsigned char b[] = {_bytes(bytes(given[n]))};"
                                f" cases{k}[{i}].{n}_data = ({p['type']} *)b; }}")
                elif kind == "out":
                    init.append(f"    cases{k}[{i}].{n}_init = {_scalar(given[n], p['type'])};")
                elif kind == "struct":
                    values = ", ".join(_scalar(given[n][f], t) for f, t in p["fields"])
                    init.append(f"    cases{k}[{i}].{n} = ({structs[p['struct']]}){{{values}}};")
        init.append("}")
        out += init
        # One pass over the recorded calls; a buffer the call may change gets its recorded
        # content back first, an out-cell its value: the same work on both sides.
        body = [f"static void pass{k}(void *f_) {{", f"    fn{k}_t f = (fn{k}_t)f_;"]
        for p in buffers:
            if not p["const"]:
                body.append(f"    static unsigned char work_{p['name']}[{max(size[p['name']], 1)}];")
        body.append(f"    for (size_t i = 0; i < {len(cases[name])}; i++) {{")
        body.append(f"        args{k}_t *a = &cases{k}[i];")
        call_args = []
        for p in params:
            n, kind = p["name"], p["kind"]
            if kind == "buffer" and not p["const"]:
                body.append(f"        memcpy(work_{n}, a->{n}_data, a->{p['len']});")
                call_args.append(f"({p['type']} *)work_{n}")
            elif kind == "buffer":
                call_args.append(f"a->{n}_data")
            elif kind == "out":
                body.append(f"        {p['type']} out_{n} = a->{n}_init;")
                call_args.append(f"&out_{n}")
            else:
                call_args.append(f"a->{n}")
        call = f"f({', '.join(call_args)})"
        if fn.returns["kind"] == "void":
            body.append(f"        {call};")
        elif fn.returns["kind"] == "struct":
            body.append(f"        {{ volatile {ret} r = {call}; (void)r; }}")
        else:
            body.append(f"        {{ {ret} volatile r = {call}; (void)r; }}")
        for p in params:
            if p["kind"] == "out":
                body.append(f"        sink_bytes(&out_{p['name']}, sizeof out_{p['name']});")
        body += ["    }", "}"]
        out += body
    table = ",\n".join(f'    {{"{name}", init{k}, pass{k}, {len(cases[name])}}}' for k, name in enumerate(names))
    out.append(f"static const entry_t entries[] = {{\n{table}\n}};")
    out.append(f"static const size_t n_entries = {len(names)};")
    out.append(MAIN)
    return "\n".join(out) + "\n"


def _py_index(fn: c_unit.Function, name: str) -> int:
    return [p["name"] for p in fn.python_params()].index(name)


HEADER = r"""#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <math.h>
#include <sched.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

static double dbits(uint64_t u) { double d; memcpy(&d, &u, sizeof d); return d; }
static float fbits(uint32_t u) { float f; memcpy(&f, &u, sizeof f); return f; }
static volatile unsigned char sink;
static void sink_bytes(const void *p, size_t n) { const unsigned char *b = p; for (size_t i = 0; i < n; i++) sink ^= b[i]; }
typedef struct { const char *name; void (*init)(void); void (*pass)(void *); size_t calls; } entry_t;
"""

MAIN = r"""
static uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000u + (uint64_t)t.tv_nsec;
}

/* Time spent waiting for the CPU, from the scheduler; -1 where the kernel keeps none. */
static int64_t queued_ns(void) {
    FILE *f = fopen("/proc/thread-self/schedstat", "r");
    if (!f) return -1;
    unsigned long long run = 0, wait = 0;
    int got = fscanf(f, "%llu %llu", &run, &wait);
    fclose(f);
    return got == 2 ? (int64_t)wait : -1;
}

/* Every thread of this process held to one CPU (a port's runtime may have started some). */
static int all_pinned(int *threads) {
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
    if (argc < 7) { fprintf(stderr, "usage\n"); return 2; }
    int cpu = atoi(argv[4]);
    if (cpu >= 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(cpu, &set);
        if (sched_setaffinity(0, sizeof set, &set) != 0) { fprintf(stderr, "cannot pin to CPU %d\n", cpu); return 3; }
    }
    const entry_t *e = NULL;
    for (size_t i = 0; i < n_entries; i++) if (strcmp(entries[i].name, argv[3]) == 0) e = &entries[i];
    if (!e) { fprintf(stderr, "no function %s\n", argv[3]); return 2; }
    int out = dup(1);
    fflush(stdout);
    if (out < 0 || !freopen("/dev/null", "w", stdout)) return 3;
    FILE *report = fdopen(out, "w");
    e->init();
    void *f[2] = { open_fn(argv[1], e->name), open_fn(argv[2], e->name) };
    int threads = 0;
    if (strcmp(argv[5], "calibrate") == 0) {
        double min_time = atof(argv[6]) * 1e9;
        long passes[2];
        for (int side = 0; side < 2; side++) {
            long n = 1;
            for (;;) {
                uint64_t t0 = now_ns();
                for (long i = 0; i < n; i++) e->pass(f[side]);
                double elapsed = (double)(now_ns() - t0);
                if (elapsed >= min_time || n >= MAX_LOOPS) break;
                long next = elapsed > 0 ? (long)(n * (min_time / elapsed) * 1.2) + 1 : n * 10;
                n = next > n * 10 ? n * 10 : (next > n ? next : n * 2);
                if (n > MAX_LOOPS) n = MAX_LOOPS;
            }
            passes[side] = n;
        }
        int pinned = all_pinned(&threads);
        fprintf(report, "{\"passes\": [%ld, %ld], \"pinned\": %s, \"threads\": %d}\n", passes[0], passes[1], pinned ? "true" : "false", threads);
    } else if (strcmp(argv[5], "pair") == 0 && argc >= 9) {
        long passes[2] = { atol(argv[6]), atol(argv[7]) };
        int first = atoi(argv[8]);
        double ns[2], queued[2];
        for (int j = 0; j < 2; j++) {
            int side = j == 0 ? first : 1 - first;
            ns[side] = sample(e, f[side], passes[side], &queued[side]);
        }
        int pinned = all_pinned(&threads);
        fprintf(report, "{\"ns\": [%.17g, %.17g], \"queued\": [%.17g, %.17g], \"pinned\": %s, \"threads\": %d}\n",
                ns[0], ns[1], queued[0], queued[1], pinned ? "true" : "false", threads);
    } else {
        fprintf(stderr, "usage\n");
        return 2;
    }
    fflush(report);
    return 0;
}
"""


# ---------------------------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------------------------


class Harness:
    """The compiled program and the two libraries, in a scratch folder."""

    def __init__(self, scratch: Path, original: Path, port: Path, program: Path, cpu: int | None, preexec):
        self.scratch, self.original, self.port, self.program, self.cpu, self.preexec = scratch, original, port, program, cpu, preexec

    def run(self, fn: str, *args: str) -> dict:
        cmd = [str(self.program), str(self.original), str(self.port), fn, str(-1 if self.cpu is None else self.cpu), *args]
        try:
            run = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=HARNESS_TIMEOUT,
                                 cwd=self.scratch, preexec_fn=self.preexec)
        except subprocess.TimeoutExpired:
            raise CBenchFailed(f"timing {fn} took longer than {HARNESS_TIMEOUT:g}s") from None
        if run.returncode != 0:
            what = f"signal {-run.returncode}" if run.returncode < 0 else f"exit {run.returncode}"
            raise CBenchFailed(f"timing {fn} failed ({what}): {run.stderr.strip()[:500]}")
        try:
            return json.loads(run.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise CBenchFailed(f"timing {fn}: the harness printed what bench cannot read: {run.stdout[:200]!r}") from None


def _number(x) -> bool:
    return type(x) in (int, float) and x > 0 and math.isfinite(x)


def calibrate(h: Harness, fn: str, min_time: float) -> dict:
    got = h.run(fn, "calibrate", repr(min_time))
    if not (type(got.get("passes")) is list and len(got["passes"]) == 2 and all(type(n) is int and 0 < n <= MAX_LOOPS for n in got["passes"])
            and type(got.get("pinned")) is bool and type(got.get("threads")) is int):
        raise CBenchFailed(f"timing {fn}: a calibration bench cannot read: {got!r}")
    return got


def pair(h: Harness, fn: str, passes: list[int], first: int) -> dict:
    got = h.run(fn, "pair", str(passes[0]), str(passes[1]), str(first))
    if not (type(got.get("ns")) is list and len(got["ns"]) == 2 and all(_number(x) for x in got["ns"])
            and type(got.get("queued")) is list and len(got["queued"]) == 2
            and all(type(x) in (int, float) and math.isfinite(x) and -1 <= x < 1e6 for x in got["queued"])
            and type(got.get("pinned")) is bool and type(got.get("threads")) is int):
        raise CBenchFailed(f"timing {fn}: a sample bench cannot read: {got!r}")
    got["queued"] = [None if q < 0 else q for q in got["queued"]]
    return got


def prepare(scratch: Path, source: Path, port_dir: Path, unit: dict, cases: dict[str, list[list]], cpu: int | None,
            denied: list[str] | None) -> tuple[Harness, str]:
    """Build the original, the port and the harness in `scratch`; the harness and the port's
    sha256. With `denied`, each run of the harness is isolated as diff isolates the port (it runs
    the port's code; the original's library is in `scratch`, allowed)."""
    from mojo_anything import c_port
    from mojo_anything.diff import DiffFailed

    functions = {name: c_unit.Function(name, d["params"], d["returns"]) for name, d in unit["functions"].items() if name in cases}
    try:
        original = c_unit.compile_library(source, scratch / "liboriginal.so")
        port, _ = c_port.build(port_dir, scratch)
    except (c_unit.CUnitError, DiffFailed) as e:
        raise CBenchFailed(str(e)) from None
    program_source = scratch / "harness.c"
    program_source.write_text(harness_source(functions, cases))
    program = scratch / "harness"
    run = subprocess.run([*c_unit.compiler(), "-O2", "-std=gnu11", f"-DMAX_LOOPS={MAX_LOOPS}L", str(program_source), "-o", str(program), "-ldl", "-lm"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=c_unit.COMPILE_TIMEOUT)
    if run.returncode != 0:
        raise CBenchFailed(f"the timing program does not compile (a bug in mojo-anything):\n{(run.stdout + run.stderr).strip()[:3000]}")

    # Isolated, the harness may execute itself and its loader only: nothing the port starts.
    allowed = tuple(p for p in (str(program), isolate.interpreter(str(program))) if p)

    def preexec() -> None:  # in the child, before exec
        isolate.no_core_files()
        if denied is not None:
            isolate.restrict(denied, [str(scratch)], allowed)

    return Harness(scratch, original, port, program, cpu, preexec), hashlib.sha256(port.read_bytes()).hexdigest()


def scratch_dir():
    return tempfile.TemporaryDirectory(prefix="mojo-anything-cbench-")
