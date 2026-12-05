# Reviewing a pull request

Review adversarially: treat every claim in the diff, the docs and the PR description as false
until checked, and look for what is wrong, misleading, unverified or missing. This project exists
to tell a correct port from a wrong one; a review that trusts the author makes the same mistake
one level up.

## How to review

1. Read the diff (`git diff main...<branch>`), the PR description and the issue it closes.
2. Run what the change touches: `pixi run test`, `pixi run format` (then `git diff --exit-code`),
   and every command the change adds or documents; `pixi run -e nightly test` when it depends on
   Mojo behavior.
3. While reviewing, do not edit, commit, push, comment on the PR or merge. Experiment in a scratch
   directory, never in the repository tree.
4. Rank findings **blocking**, **should fix** or **nit**, each with `file:line`, evidence (command
   output, a source URL, a failing input) and a concrete fix. List separately the claims you
   checked and found correct. Mark what you could not check as unverified, not wrong.
5. The author answers each finding: fixed, or not fixed with a reason. A finding stays open until
   both sides agree.

## What to check

### Verification tooling (record, diff, fuzz, bench, gate, selftest; planned)

The tooling must refuse wrong ports. For any change to it, ask how a wrong port could now pass:

- Does a check that cannot run fail instead of passing silently? (Missing fingerprint, missing
  result file, zero cases compared.)
- Is the outcome compared in full: result, exception class, stdout, arguments after the call?
  Can a crash, abort or timeout of the port ever match a recorded exception?
- Can a stale result, a stale build or an edited recording pass for a fresh pass?
- Does a new option loosen a verdict? If so, is it explicit, bounded and printed on the verdict's
  first line?
- Does `selftest` have a planted wrong port that this check, and only this check, refuses?
  Does `tests/test_selftest.py` show the row is no longer refused by it once the check is removed?
- `3` and `3.0`, NaN, `-0.0`, ints beyond 64 bits, non-ASCII strings, explicit `None` against an
  omitted argument: are they kept distinct where they should be?

### Mojo code

- Written for Mojo 1.2, in the syntax of Modular's `mojo-syntax` skill (no `fn`, `inout`, `owned`,
  `alias`, `@value`; explicit `raises`; `std.` imports). When the skill and the compiler disagree,
  the compiler wins.
- Formatted by `pixi run format`, and covered by that task if in a new directory.
- No undeclared calls back into Python inside ported code.

### Python tooling

- Child processes have a deadline and closed stdin; files other steps read are written
  atomically.
- Behavior covered by tests that fail without the change; no test skips silently when a
  toolchain is missing.

### Docs and claims

- Every documented command runs and does what it says.
- Facts about Mojo, Modular's skills or other tools are checked against the source (installed
  compiler, mojolang.org, upstream repository), with the version they hold for.
- Links resolve; tables do not describe nonexistent files or directories without saying so.
- Status claims ("verified", "passes", speedups) are backed by a run someone can repeat.

### Repository rules

- No personal data, secrets or machine-specific paths.
- Scope stays Python and C, with Mojo 1.2 as the target (see `DECISIONS.md`).
