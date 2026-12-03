"""`record`: run the original on generated edge cases and given inputs, and save what it did.

    python -m mojo_anything.record <unit.py or module> --out <dir> [options]

Recording runs the original's real code: work on a copy, and point anything with side effects
at test resources.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import re
import signal
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mojo_anything import _worker
from mojo_anything.cases import Case, Recording, RecordingError, case_line, write_recording
from mojo_anything.lock import unit_lock

DEFAULT_CASES = 200
DEFAULT_SEED = 0
DEFAULT_TIMEOUT = 5.0
MAX_TOLERANCE_WITHOUT_FLAG = 1e-6
SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSW|API_?KEY|PRIVATE|CREDENTIAL", re.IGNORECASE)


class RecordFailed(Exception):
    """`record` refuses to write a recording; the message says why and what to do."""


@dataclass
class Report:
    cases: int = 0
    per_fn: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    skipped: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [f"Recorded {self.cases} cases."]
        for fn, counts in sorted(self.per_fn.items()):
            parts = ", ".join(f"{counts[k]} {k}" for k in ("ok", "err", "timeout", "crash") if counts[k])
            lines.append(f"  {fn}: {parts}")
        for fn, reason in sorted(self.skipped.items()):
            lines.append(f"  left out {fn}: {reason}")
        lines.extend(f"warning: {w}" for w in self.warnings)
        return "\n".join(lines)


class Original:
    """The original, running in a child process with a deadline per call."""

    def __init__(self, target: str, timeout: float):
        self.target, self.timeout = target, timeout
        self.ctx = multiprocessing.get_context("spawn")
        self.proc = self.conn = None

    def _start(self):
        parent, child = self.ctx.Pipe()
        self.proc = self.ctx.Process(target=_worker.main, args=(child, self.target), daemon=True)
        self.proc.start()
        child.close()
        self.conn = parent

    def _stop(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.join()
            self.conn.close()
        self.proc = self.conn = None

    def request(self, message, timeout: float) -> tuple[str, Any]:
        """Send one request. Returns ("ok", answer), ("error", message) when the worker caught a
        failure, ("timeout", None) or ("crash", signal or exit code)."""
        if self.proc is None:
            self._start()
        self.conn.send(message)
        if not self.conn.poll(timeout):
            self._stop()
            return "timeout", None
        try:
            return self.conn.recv()
        except EOFError:
            self.proc.join()
            code = self.proc.exitcode
            self.proc = None
            if code is not None and code < 0:
                return "crash", signal.Signals(-code).name
            return "crash", f"exit {code}"

    def close(self):
        self._stop()


def _read_inputs(path: Path) -> list[dict]:
    calls = []
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as e:
            raise RecordFailed(f"{path}:{number}: not JSON: {e}") from None
        if type(data) is not dict or type(data.get("fn")) is not str or type(data.get("args", [])) is not list or type(data.get("kwargs", {})) is not dict:
            raise RecordFailed(f'{path}:{number}: each line is {{"fn": name, "args": [...], "kwargs": {{...}}}}')
        calls.append({"fn": data["fn"], "args": data.get("args", []), "kwargs": data.get("kwargs", {})})
    return calls


def _secrets() -> list[str]:
    return [v for k, v in os.environ.items() if SECRET_NAME.search(k) and len(v) >= 8]


def record(
    target: str,
    out: Path,
    *,
    functions: list[str] | None = None,
    inputs: Path | None = None,
    count: int = DEFAULT_CASES,
    seed: int = DEFAULT_SEED,
    timeout: float = DEFAULT_TIMEOUT,
    compare_messages: bool = False,
    float_tolerance: float | None = None,
    allow_large_tolerance: bool = False,
) -> Report:
    """Record the unit into `out`. Raises `RecordFailed` instead of writing a partial recording."""
    if float_tolerance is not None:
        if not (float_tolerance > 0):
            raise RecordFailed("--float-tolerance must be positive")
        if float_tolerance > MAX_TOLERANCE_WITHOUT_FLAG and not allow_large_tolerance:
            raise RecordFailed(f"--float-tolerance above {MAX_TOLERANCE_WITHOUT_FLAG} hides real differences; pass --allow-large-tolerance only if the user decided so")
    report = Report()
    original = Original(target, timeout)
    try:
        with unit_lock(out):
            # Plan in its own process, so the calls run in a fresh import of the unit.
            status, answer = original.request(("plan", functions, count, seed), max(timeout, 30.0))
            original.close()
            if status != "ok":
                raise RecordFailed(f"could not import or plan {target}: {status}: {answer}")
            plan = answer
            report.skipped = plan["skipped"]
            calls = [{"fn": fn, "args": a, "kwargs": k, "src": "generated"} for fn, items in plan["functions"].items() for a, k in items]
            if inputs is not None:
                for call in _read_inputs(inputs):
                    if call["fn"] not in plan["functions"]:
                        reason = plan["skipped"].get(call["fn"], "is not an exported function of the unit")
                        raise RecordFailed(f"{inputs}: {call['fn']} {reason}")
                    calls.append({**call, "src": "inputs"})
            if not calls:
                raise RecordFailed(f"nothing to record in {target}: " + ("; ".join(f"{k} {v}" for k, v in plan["skipped"].items()) or "no exported functions"))

            cases, dropped = [], []
            for call in calls:
                status, answer = original.request(("call", call["fn"], call["args"], call["kwargs"]), timeout)
                base = {"fn": call["fn"], "args": call["args"], "kwargs": call["kwargs"], "stdout": "",
                        "args_after": call["args"], "kwargs_after": call["kwargs"], "src": call["src"]}
                if status == "timeout":
                    line = {**base, "timeout": True}
                elif status == "crash":
                    line = {**base, "crash": answer}
                elif status == "error":
                    raise RecordFailed(f"the recorder failed on {call['fn']}: {answer}")
                else:
                    line = answer
                    if "dropped" in line:
                        dropped.append(f"{call['fn']}{tuple(call['args'])}: {line['dropped']}")
                        continue
                    line["src"] = call["src"]
                try:
                    case = Case.from_json(line)
                except RecordingError as e:
                    dropped.append(f"{call['fn']}: {e}")
                    continue
                cases.append(case)
                kind = case.outcome()
                report.per_fn[case.fn][kind] += 1
            if dropped:
                shown = "\n  ".join(dropped[:10]) + (f"\n  ... and {len(dropped) - 10} more" if len(dropped) > 10 else "")
                raise RecordFailed(f"{len(dropped)} of {len(calls)} calls could not be recorded; nothing was written:\n  {shown}")
            if len(cases) != len(calls):
                raise RecordFailed(f"recorded {len(cases)} of {len(calls)} calls; nothing was written")

            leaked = [s for s in _secrets() if any(s in case_line(c) for c in cases)]
            if leaked:
                raise RecordFailed("a recorded case contains the value of a secret-named environment variable; nothing was written. Unset it or record with test credentials")

            for fn, counts in report.per_fn.items():
                total = sum(counts.values())
                if counts["err"] * 2 > total:
                    report.warnings.append(f"{fn} raised in {counts['err']} of {total} cases: the generated inputs may have the wrong types; add type hints or real inputs with --inputs")
                if counts["timeout"]:
                    report.warnings.append(f"{fn} timed out in {counts['timeout']} cases (limit {timeout}s)")

            unit = {
                "language": "python",
                "module": plan["module"],
                "target": target,
                "functions": sorted(plan["functions"]),
                "skipped": plan["skipped"],
                "generator": {"cases_per_function": count, "seed": seed},
                "timeout": timeout,
            }
            settings = {"compare_messages": compare_messages, "float_tolerance": float_tolerance}
            try:
                write_recording(out, Recording(cases=cases, fingerprint=plan["fingerprint"], settings=settings, unit=unit))
            except RecordingError as e:
                raise RecordFailed(f"{e}; nothing was written") from None
            report.cases = len(cases)
    finally:
        original.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mojo_anything.record", description=__doc__.split("\n\n")[0])
    parser.add_argument("target", help="the unit: a .py file or an importable module name")
    parser.add_argument("--out", type=Path, required=True, help="directory for cases.jsonl and recording.json")
    parser.add_argument("--fn", action="append", dest="functions", help="record only this function (repeatable)")
    parser.add_argument("--inputs", type=Path, help='JSONL of extra calls: {"fn": name, "args": [...], "kwargs": {...}}, values encoded as in docs/cases-schema.md')
    parser.add_argument("--cases", type=int, default=DEFAULT_CASES, help=f"generated cases per function (default {DEFAULT_CASES})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"seconds per call (default {DEFAULT_TIMEOUT})")
    parser.add_argument("--messages", action="store_true", help="compare exception messages too, not only their types")
    parser.add_argument("--float-tolerance", type=float, help="accepted relative float difference; decided by the user")
    parser.add_argument("--allow-large-tolerance", action="store_true", help=f"allow --float-tolerance above {MAX_TOLERANCE_WITHOUT_FLAG}")
    args = parser.parse_args(argv)
    try:
        report = record(
            args.target, args.out, functions=args.functions, inputs=args.inputs, count=args.cases, seed=args.seed,
            timeout=args.timeout, compare_messages=args.messages, float_tolerance=args.float_tolerance,
            allow_large_tolerance=args.allow_large_tolerance,
        )
    except RecordFailed as e:
        print(f"record failed: {e}", file=sys.stderr)
        return 1
    print(report.text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
