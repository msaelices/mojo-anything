# Lessons from rust-anything

[rust-anything](https://github.com/erkamyaman/rust-anything) does for Rust what this project does for Mojo, across eleven languages. We
studied its history (967 commits, v1.0.0 to v5.1.0, 2026-11-16 to 2026-12-02) and its design
documents to skip the mistakes it had to fix. Sources link to its commits, and to its documents
at commit [`682669e`](https://github.com/erkamyaman/rust-anything/tree/682669ee301ab3c463619df399079a71eb115358).

Where a lesson became one of our decisions, the decision is named (see [DECISIONS.md](../DECISIONS.md)).

## How its history went

- **Day 1:** the whole loop (analyze, bridge, record, diff, gate, bench) and six languages.
- **Days 2 to 13:** each new failure got its own patch, usually first for TypeScript and then
  ported to the other languages. About 300 of the 967 commits are fixes.
- **Day 14:** an end-to-end verification audit
  ([`d948d7f`](https://github.com/erkamyaman/rust-anything/commit/d948d7f)) and `selftest` ([`8135461`](https://github.com/erkamyaman/rust-anything/commit/8135461)), which
  immediately found more false passes.
- Versions 3.0 and 4.0 changed little; the release that changed behavior most was a minor one,
  5.1. There were no reverts: reversals happened as forward fixes and withdrawn claims.

## The lessons

### 1. The hard part is making the verifier impossible to fool

Most fixes closed a way a wrong port passed `gate`. Build the refusals first and test them
(lesson 2). → V2, V6.

### 2. `selftest` from day one

When it arrived it found a port that called the original for every answer and passed, and that
deleting the fingerprint file hid removed cases ([`8135461`](https://github.com/erkamyaman/rust-anything/commit/8135461); its
DECISIONS.md L18). Each row must be refused by the check meant to refuse it; a catch by another
check is "unexpected", and each new row is run once with its check removed (its
docs/pitfalls.md, "Checking the checks"). → V6.

### 3. The return value is not the behavior

An empty port of `sort_in_place(xs) -> None` passed every case, the audit's only critical
finding for unit ports. Record the arguments after the call and stdout
([`5ae92bd`](https://github.com/erkamyaman/rust-anything/commit/5ae92bd)), decode a copy of the arguments, and write mutations back
into the caller's own object. Refuse what cannot be observed: environment, module state that
changes after import, callbacks, instances (constants are fine; see F4). → V3, F4.

### 4. Errors were compared wrongly three times

A panic matched any recorded error, mostly until [`caea59a`](https://github.com/erkamyaman/rust-anything/commit/caea59a); a `TypeError` from
the bindings matched any error (its audit A7b-02); the exception class was only required from
5.1; messages became opt-in with `--messages` ([`74d4ecc`](https://github.com/erkamyaman/rust-anything/commit/74d4ecc)). Compare by
class (its DECISIONS.md M7), and a crash never matches an exception (`caea59a`; its CHANGELOG
5.1.0). The reverse trap: a *recorded* crash accepts any port behavior (its M5). → V3.

### 5. Recorded cases get memorized

The cheat guard (recorded literals, references to recording files, fewer tests than last time)
came first ([`c1f4a53`](https://github.com/erkamyaman/rust-anything/commit/c1f4a53); its DECISIONS.md L14), then held-out inputs:
fresh seeded draws plus recorded arguments with one change ([`2c836e8`](https://github.com/erkamyaman/rust-anything/commit/2c836e8),
for Python [`3d71811`](https://github.com/erkamyaman/rust-anything/commit/3d71811)). "0/0" read as a pass there ([`5163ed8`](https://github.com/erkamyaman/rust-anything/commit/5163ed8) only reworded
it); ours must fail. Pin seeds in tests: a clock seed missed a region in 32 of
20,000 draws. → V2.

### 6. Recordings must be tamper-evident and stale-aware

Fingerprint the source ([`03d7861`](https://github.com/erkamyaman/rust-anything/commit/03d7861)) and its imports (added in
[`d948d7f`](https://github.com/erkamyaman/rust-anything/commit/d948d7f): an edited helper left a recording "fresh"). It never
fingerprinted the runtime version (its audit A5b-08); we should. Hash the recorded lines, write
atomically under a per-unit lock, and restore after an interrupted fuzz ([`4face54`](https://github.com/erkamyaman/rust-anything/commit/4face54)). A check
that cannot run must fail: deleting `recorded-from.json` silently switched off two checks (its
DECISIONS.md L16). → V4.

### 7. Every loosening knob became a cheat path

Known differences got capped at a tenth of the cases and need acceptance when they grow;
tolerance above 1e-6 needs a flag (both 5.1.0, [`d948d7f`](https://github.com/erkamyaman/rust-anything/commit/d948d7f); later extended to
`app record` in [`682669e`](https://github.com/erkamyaman/rust-anything/commit/682669e)); counting bugs followed
([`6c83512`](https://github.com/erkamyaman/rust-anything/commit/6c83512), [`ca5ae04`](https://github.com/erkamyaman/rust-anything/commit/ca5ae04)); per-case entries could not
say "Python int beyond i64" ([`10d380c`](https://github.com/erkamyaman/rust-anything/commit/10d380c)). Print every loosening on the
verdict's first line (its DECISIONS.md L17). → V5.

### 8. Stale outputs give false passes

A port whose body was `exit(0)` re-read the previous green result file and got "17/17 cases
match" (its audit A1-01). Delete the result file before each run, check it belongs to this run,
and refuse a build older than its sources. Reject empty recordings
([`13b25fc`](https://github.com/erkamyaman/rust-anything/commit/13b25fc)).

### 9. Input quality decides everything

Without type inference `colorsys` got 1,709 garbage cases out of 1,800, and int results were
never recorded until every fourth case passed ints (its DECISIONS.md M8). `record` must fail
when it drops cases (its audit A1-02). `--from-tests` kept the first 1,000 calls and caught 0 of
12 planted bugs until it sampled the whole run ([`25d2260`](https://github.com/erkamyaman/rust-anything/commit/25d2260)); it also
dropped keyword arguments ([`7b9f7e9`](https://github.com/erkamyaman/rust-anything/commit/7b9f7e9)) and confused an explicit `None`
with an omitted argument ([`2693a7d`](https://github.com/erkamyaman/rust-anything/commit/2693a7d)). Other Python values that needed
care: float subclasses ([`3f99b7d`](https://github.com/erkamyaman/rust-anything/commit/3f99b7d)), lone surrogates
([`9fdcd3e`](https://github.com/erkamyaman/rust-anything/commit/9fdcd3e)). Measure line coverage of the original
([`4d6113d`](https://github.com/erkamyaman/rust-anything/commit/4d6113d)).

### 10. Floats need care in the comparison

Tolerance must keep key order ([`3b7a32e`](https://github.com/erkamyaman/rust-anything/commit/3b7a32e)), NaN and the infinities
([`cdb2272`](https://github.com/erkamyaman/rust-anything/commit/cdb2272)), and `3` and `3.0` stay different.

### 11. One refusal rule for analyze and bridge

Two copies drifted, and `analyze` suggested units `bridge` then refused (its docs/pitfalls.md;
audit A3 and A9a). → F3.

### 12. C

Compile the original as a shared library and call it through `ctypes`, one forked child per
case; a signal is recorded as `crash: <signal>` (its DECISIONS.md M5; fork means no Windows,
[`b51b761`](https://github.com/erkamyaman/rust-anything/commit/b51b761)). Pin `LC_ALL=C` (its 1.2.0, [`c08e9de`](https://github.com/erkamyaman/rust-anything/commit/c08e9de)). Count crashes outside N/N and flag
recordings where many cases crash. Refuse array pointer plus count (it was once misread as a
one-cell out parameter and recorded garbage), other `**`, function pointers, variadics and
macro-defined functions (its DECISIONS.md M6 for pointers, structs and variadics; its audit
A6a-03 for array pointer plus count). Fail before recording when a symbol is missing: functions
under `#ifdef` were silently not exported (audit A6a-09) and a missing symbol was recorded as a
`KeyError` (audit A7b-09). Bench by linking both libraries into one C program
([`76181b0`](https://github.com/erkamyaman/rust-anything/commit/76181b0)). Gaps it left that we can close: recording
`errno`, running the original under sanitizers. → V7, S4.

### 13. Honest benchmarks

Batch speedup claims compared 4 cores with a serial loop and were withdrawn: Java 3x in 2.0.1,
Go 4x in 5.1.0.
Bench only functions that pass `diff` ([`8718e86`](https://github.com/erkamyaman/rust-anything/commit/8718e86)), with the same thread
count on both sides.

### 14. Evals must prove computation

Its eval probe showed the native module was entered, not that it computed anything; a grader
was a regex over the commands run; a skill eval passed without the asked function being ported;
the held-out set was public. Add a poison pass that breaks the port and must drop the score.
Tracked in [#23](https://github.com/msaelices/mojo-anything/issues/23).

### 15. Label claims by evidence

"Verified" was applied against its own definition, and tests that skip silently without a
toolchain read as green (its docs/audit). Status claims need a run someone can repeat.

### 16. Breadth first caused churn

Six languages on day one, then checks built for one language and ported to the rest. Staying
with Python and C avoids most of it. → S1, P1.

## What does not apply here

Whole-app ports (`app`, front door, `lift`, obligations), `profile` and `go`, batch and
wire-speed work, and the other languages. Shadow mode, `enable`, the MCP server and packaging
are out of scope until [#22](https://github.com/msaelices/mojo-anything/issues/22).
