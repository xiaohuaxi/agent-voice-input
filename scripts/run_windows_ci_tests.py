#!/usr/bin/env python3
"""Curated offline unit-test runner for native Windows CI.

Runs all offline test modules verified to pass natively on Windows with zero
false-green full-module skips, zero timeouts, and strict ResourceWarning checks.
Covers native Windows M0-M3 capabilities (runtime/IPC/service, desktop & terminal
session routing, SQLite zero-interference gates, and local codex-cli/agy refiners).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import unittest

WINDOWS_CI_TEST_MODULES: tuple[str, ...] = (
    # Native Windows M1 runtime, IPC/transport, and HKCU autostart service
    "tests.test_windows_m1a_ipc_and_transport",
    "tests.test_windows_m1b_runtime",
    "tests.test_windows_m1b2_service",
    # Native Windows M2-A desktop routing, cross-platform paths/URIs, and SQLite WAL guards
    "tests.test_windows_m2a_desktop_paths",
    # Native Windows M2-B terminal routing, OSC 2/CONOUT$, registry, and PowerShell $PROFILE integration
    "tests.test_windows_m2b_terminal_integrate",
    # Native Windows M3 local CLI refiner primitives, BatBadBut guard, StdinPipeWriter & Job tree
    "tests.test_windows_m3_local_cli_refiners",
    # Cross-platform third-party SQLite zero-interference behavioral gate (WAL, checkpoint, handle release)
    "tests.test_sqlite_zero_interference",
    # Architecture boundaries and packaging / 7-bit ASCII PowerShell checks
    "tests.test_arch_boundaries",
    "tests.test_check_package",
    # Standalone ChatGPT OAuth client and auth CLI (cross-platform + Windows ACL/browser)
    "tests.test_openai_oauth",
    "tests.test_cli_auth",
    # Cross-platform pure-logic cancel, pipeline, HUD/status, inline hotwords, and ASR/VAD suites
    "tests.test_cancel",
    "tests.test_inline_hotwords",
    "tests.test_inline_hotwords_pipeline",
    "tests.test_phase3a_pipeline_cancel",
    "tests.test_phase3b_linear_pipeline",
    "tests.test_v018_ping_hud_status",
    "tests.test_wave1_bundle3_asr_audio",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run curated native Windows offline unit tests.")
    parser.add_argument("--list", action="store_true", help="Print curated test modules and exit.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output.")
    args = parser.parse_args(argv)

    if args.list:
        for mod in WINDOWS_CI_TEST_MODULES:
            print(mod)
        return 0

    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    for entry in (str(src_dir), str(repo_root)):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(list(WINDOWS_CI_TEST_MODULES))
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    ran = int(result.testsRun)
    skipped = len(result.skipped)
    failures = len(result.failures)
    errors = len(result.errors)
    executed = ran - skipped
    print(
        f"windows-ci-tests summary: ran={ran} executed={executed} skipped={skipped} "
        f"failures={failures} errors={errors}"
    )
    if executed <= 0:
        print("error: zero non-skipped tests executed", file=sys.stderr)
        return 2
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
