# Reviewing a pull request

Review adversarially. Assume every claim in the diff, the docs and the PR description is false
until you have checked it, and look for what is wrong, misleading, unverified or missing. The job
of this project is to tell a correct port from a wrong one; a review that trusts the author is the
same mistake one level up.

## How to review

1. Read the diff (`git diff main...<branch>`) and the PR description, and the issue it closes.
2. Run what the change touches: `pixi run test`, `pixi run format` (then `git diff --exit-code`),
   and every command the change adds or documents. Use `pixi run -e nightly test` when the change
   depends on Mojo behavior.
3. Do not edit, commit, push, comment on the PR or merge while reviewing. Experiments go in a
   scratch directory, never in the repository tree.
4. Report findings ranked **blocking**, **should fix** or **nit**, each with `file:line`, the
   evidence (command output, a source URL, a failing input) and a concrete fix. List separately
   the claims you checked and found correct. Mark anything you could not check as unverified,
   not as wrong.
5. The author answers each finding: fixed, or not fixed with a reason. A finding stays open until
   both sides agree.

## What to check

### Verification tooling (record, diff, fuzz, bench, gate, selftest; planned)

The tooling must refuse wrong ports. For any change to it, ask how a wrong port could now pass:

- Does a check that cannot run fail, rather than pass silently? (Missing fingerprint, missing
  result file, zero cases compared.)
- Is the outcome compared in full: result, exception class, stdout, arguments after the call?
  Can a crash, abort or timeout of the port ever match a recorded exception?
- Can a stale result, a stale build or an edited recording be mistaken for a fresh pass?
- Does any new option loosen a verdict? If so, is it explicit, bounded and printed on the
  verdict's first line?
- Once `selftest` exists: is there a planted wrong port in it that this check, and only this check, refuses?
  Does the row fail when the check is removed?
- `3` and `3.0`, NaN, `-0.0`, ints beyond 64 bits, non-ASCII strings, explicit `None` against an
  omitted argument: are they kept distinct where they should be?

### Mojo code

- Written for Mojo 1.2: the syntax in Modular's `mojo-syntax` skill (no `fn`, `inout`, `owned`,
  `alias`, `@value`; explicit `raises`; `std.` imports). When the skill and the compiler disagree,
  the compiler wins.
- Formatted by `pixi run format`, and covered by that task if it lives in a new directory.
- No undeclared calls back into Python inside ported code.

### Python tooling

- Child processes have a deadline and closed stdin; files that other steps read are written
  atomically.
- Behavior covered by tests that fail without the change; no test that skips silently when a
  toolchain is missing.

### Docs and claims

- Every command in the docs runs and does what it says.
- Facts about Mojo, Modular's skills or other tools are checked against the source (the installed
  compiler, mojolang.org, the upstream repository), with the version they hold for.
- Links resolve; tables do not describe files or directories that do not exist without saying so.
- Status claims ("verified", "passes", speedups) are backed by a run someone can repeat.

### Repository rules

- Commits, PR descriptions and issues carry no Claude attribution (`Co-Authored-By: Claude`,
  "Generated with Claude Code").
- No personal data, secrets or machine-specific paths.
- Scope stays Python and C, with Mojo 1.2 as the target (see `DECISIONS.md` once written).
