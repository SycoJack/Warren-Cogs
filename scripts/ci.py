#!/usr/bin/env python3
"""Run the warren-cogs test suites. Exit nonzero on any failure.

Usage: python3 scripts/ci.py [-q] [--timeout SECONDS]
       [--require-no-skip]

Each suite runs as its own process so import state stays
isolated, under a per-suite deadline (default 300s; a hung
suite is killed and counted failed, never stalled on).

Outcomes are counted independently — passed, failed and
skipped are distinct totals, and a skipped suite is never
reported as passed. A suite fails if it exits nonzero, prints
a [FAIL] line, times out, or runs zero checks without
explicitly skipping ([SKIP] with no [PASS] checks). Discovery
is verified against tests/test_*.py: a test file missing from
SUITES (or a listed suite missing from disk) fails the run
before anything executes, so new suites cannot be silently
omitted. --require-no-skip additionally fails when any suite
skips (release CI uses it with the real framework installed).
"""
import argparse
import math
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
SUITES = ["tests/test_sync_core.py", "tests/test_batch_core.py",
          "tests/test_ci.py", "tests/test_real_framework.py"]
DEFAULT_SUITE_TIMEOUT_SECONDS = 300.0


class SuiteResult(NamedTuple):
    suite: str
    label: str  # PASS, FAIL, SKIP or TIMEOUT
    passes: int
    skips: int
    output: str
    detail: str = ""

    @property
    def ok(self):
        return self.label in ("PASS", "SKIP")


def count_checks(output):
    """(passed_checks, skipped_markers) in one suite's output."""
    passes = output.count("[PASS]") + sum(
        1 for line in output.splitlines()
        if line.startswith("PASS "))
    skips = output.count("[SKIP]")
    return passes, skips


def evaluate_suite(suite, returncode, output, timed_out=False):
    """Classify one finished (or killed) suite run."""
    passes, skips = count_checks(output)
    if timed_out:
        return SuiteResult(suite, "TIMEOUT", passes, skips,
                           output, "per-suite deadline exceeded")
    if returncode != 0 or "[FAIL]" in output:
        return SuiteResult(suite, "FAIL", passes, skips, output,
                           f"exit {returncode}")
    if passes == 0 and skips > 0:
        return SuiteResult(suite, "SKIP", passes, skips, output)
    if passes == 0:
        # Exit 0 with no checks and no explicit skip proves
        # nothing; that is a failure, not a pass.
        return SuiteResult(suite, "FAIL", passes, skips, output,
                           "zero checks executed")
    return SuiteResult(suite, "PASS", passes, skips, output)


def run_suite(root, suite, timeout):
    """Run one suite as a subprocess under its deadline."""
    try:
        proc = subprocess.run(
            [sys.executable, str(root / suite)],
            capture_output=True, text=True, cwd=root,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # subprocess.run has already killed the child. Keep
        # whatever partial output it produced.
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        return evaluate_suite(suite, None, out + err,
                              timed_out=True)
    return evaluate_suite(
        suite, proc.returncode, proc.stdout + proc.stderr)


def discovery_errors(root, suites):
    """Listed suites vs tests/test_*.py on disk must agree."""
    tests_dir = root / "tests"
    discovered = sorted(
        f"tests/{path.name}"
        for path in tests_dir.glob("test_*.py")) \
        if tests_dir.is_dir() else []
    listed = list(suites)
    errors = []
    for suite in discovered:
        if suite not in listed:
            errors.append(f"unlisted test suite: {suite}")
    for suite in listed:
        if suite not in discovered:
            errors.append(f"listed suite missing on disk: {suite}")
    if len(set(listed)) != len(listed):
        errors.append("duplicate suite in SUITES")
    return errors


def main(argv=None, root=ROOT, suites=SUITES) -> int:
    parser = argparse.ArgumentParser(
        description="Run the warren-cogs test suites.")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="only print suite output on failure")
    parser.add_argument(
        "--timeout", type=float,
        default=DEFAULT_SUITE_TIMEOUT_SECONDS,
        help="per-suite deadline in seconds (default %(default)s)")
    parser.add_argument(
        "--require-no-skip", action="store_true",
        help="fail if any suite skips (release runs)")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a positive number")
    root = Path(root)
    errors = discovery_errors(root, suites)
    if errors:
        for error in errors:
            print(f"FAIL discovery: {error}")
        print(f"0 passed, {len(errors)} failed, 0 skipped, "
              f"{len(suites)} suites")
        return 1
    passed = failed = skipped = 0
    for suite in suites:
        result = run_suite(root, suite, args.timeout)
        if result.label == "PASS":
            passed += 1
        elif result.label == "SKIP":
            skipped += 1
        else:
            failed += 1
        detail = f" — {result.detail}" if result.detail else ""
        print(f"{result.label} {suite} "
              f"({result.passes} checks){detail}")
        if not args.quiet or not result.ok:
            if result.output.strip():
                print(result.output.rstrip())
    print(f"{passed} passed, {failed} failed, {skipped} skipped, "
          f"{len(suites)} suites")
    if failed:
        return 1
    if args.require_no_skip and skipped:
        print("FAIL: skipped suites are not allowed in this run")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
