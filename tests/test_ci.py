"""Tests for scripts/ci.py outcome accounting (Q2).

Fixture suites run in a temp root through ci.main directly:
a skip counts as skipped (never passed), zero executed checks
fail, an unlisted test file fails discovery, and a hung suite
is killed at its per-suite deadline instead of stalling CI.
"""
import contextlib
import importlib.util
import io
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "warren_ci", ROOT / "scripts" / "ci.py")
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)

PASS_SUITE = 'print("[PASS] fixture_ok")\n'
SKIP_SUITE = 'print("[SKIP] fixture framework missing")\n'
ZERO_SUITE = 'print("nothing ran")\n'
FAIL_SUITE = 'print("[FAIL] fixture_bad")\n'
HUNG_SUITE = "import time\ntime.sleep(60)\n"


def _run_fixtures(files, suites, argv=()):
    """ci.main over a temp root; return (exit_code, output)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "tests").mkdir()
        for name, body in files.items():
            (root / "tests" / name).write_text(body)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = ci.main(list(argv), root=root, suites=suites)
        return code, buffer.getvalue()


def test_ci_skip_counted_distinctly():
    code, out = _run_fixtures(
        {"test_pass.py": PASS_SUITE, "test_skip.py": SKIP_SUITE},
        ["tests/test_pass.py", "tests/test_skip.py"], argv=["-q"])
    assert code == 0, out
    assert "SKIP tests/test_skip.py" in out
    # The skip is not folded into the passed total.
    assert "1 passed, 0 failed, 1 skipped, 2 suites" in out
    # A release run can refuse skips outright.
    code, out = _run_fixtures(
        {"test_skip.py": SKIP_SUITE}, ["tests/test_skip.py"],
        argv=["-q", "--require-no-skip"])
    assert code == 1 and "0 passed, 0 failed, 1 skipped" in out


def test_ci_zero_checks_fail():
    code, out = _run_fixtures(
        {"test_zero.py": ZERO_SUITE}, ["tests/test_zero.py"],
        argv=["-q"])
    assert code == 1, out
    assert "FAIL tests/test_zero.py" in out
    assert "zero checks executed" in out
    assert "0 passed, 1 failed, 0 skipped, 1 suites" in out


def test_ci_unlisted_suite_fails_discovery():
    code, out = _run_fixtures(
        {"test_listed.py": PASS_SUITE,
         "test_unlisted.py": PASS_SUITE},
        ["tests/test_listed.py"], argv=["-q"])
    assert code == 1, out
    assert "unlisted test suite: tests/test_unlisted.py" in out
    # Discovery fails before anything runs.
    assert "[PASS] fixture_ok" not in out
    # A listed suite missing from disk also fails discovery.
    code, out = _run_fixtures(
        {"test_listed.py": PASS_SUITE},
        ["tests/test_listed.py", "tests/test_gone.py"],
        argv=["-q"])
    assert code == 1 and "missing on disk" in out


def test_ci_hung_suite_killed_at_deadline():
    started = time.monotonic()
    code, out = _run_fixtures(
        {"test_hung.py": HUNG_SUITE}, ["tests/test_hung.py"],
        argv=["-q", "--timeout", "0.5"])
    elapsed = time.monotonic() - started
    assert code == 1, out
    assert "TIMEOUT tests/test_hung.py" in out
    assert "per-suite deadline exceeded" in out
    assert "0 passed, 1 failed, 0 skipped, 1 suites" in out
    # Killed at the deadline, not awaited for its 60s sleep.
    assert elapsed < 20, elapsed


def test_ci_mixed_outcomes_counted_independently():
    code, out = _run_fixtures(
        {"test_pass.py": PASS_SUITE,
         "test_skip.py": SKIP_SUITE,
         "test_fail.py": FAIL_SUITE},
        ["tests/test_pass.py", "tests/test_skip.py",
         "tests/test_fail.py"], argv=["-q"])
    assert code == 1, out
    assert "1 passed, 1 failed, 1 skipped, 3 suites" in out


def test_ci_real_discovery_matches_suites():
    # The repository itself: every tests/test_*.py is listed.
    assert ci.discovery_errors(ROOT, ci.SUITES) == []
    assert "tests/test_ci.py" in ci.SUITES


if __name__ == "__main__":
    import sys
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"[PASS] {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"[FAIL] {name}: {exc!r}")
    sys.exit(1 if failures else 0)
