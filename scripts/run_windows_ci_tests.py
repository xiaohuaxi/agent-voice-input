#!/usr/bin/env python3
"""Curated offline unit-test runner for native Windows CI.

Runs all offline test modules verified to pass natively on Windows with per-module
non-zero execution enforcement (preventing silent full-module skips via setUpClass /
setUpModule or decorators), zero timeouts, and strict ResourceWarning checks.
Covers native Windows M0-M3 capabilities (runtime/IPC/service, desktop & terminal
session routing, SQLite zero-interference gates, local codex-cli/agy refiners) plus
cross-platform pure-logic, OAuth, hotwords, archive, cache, and resilience suites.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Sequence, TextIO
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
    # Architecture boundaries, contracts, and packaging / 7-bit ASCII PowerShell checks
    "tests.test_arch_boundaries",
    "tests.test_architecture_contracts",
    "tests.test_check_package",
    # Standalone ChatGPT OAuth client, auth CLI, and OAuth integration matrix
    "tests.test_openai_oauth",
    "tests.test_cli_auth",
    "tests.test_chatgpt_oauth_integration",
    # Cross-platform config, audio, initial silence, cancel, restart guard & capture-lane suites
    "tests.test_config_and_audio",
    "tests.test_ffmpeg_recorder",
    "tests.test_cancellable_start_recording",
    "tests.test_initial_silence_alert",
    "tests.test_cancel",
    "tests.test_capture_lane_b1",
    "tests.test_cli_restart_guard",
    "tests.test_phase3a_pipeline_cancel",
    "tests.test_phase3b_linear_pipeline",
    "tests.test_batch_a_reliability",
    "tests.test_long_running_resilience",
    "tests.test_concurrency_races",
    # Cross-platform hotwords, suppress, tail recall, review cycle, and inline hotword suites
    "tests.test_hotwords",
    "tests.test_hotwords_suppress",
    "tests.test_hotwords_tail_recall",
    "tests.test_v019_hotwords",
    "tests.test_manage_hotwords_review",
    "tests.test_inline_hotwords",
    "tests.test_inline_hotwords_pipeline",
    # Cross-platform general history, persistence, refiner cache, ASR/audio, HUD, diagnose, routing & archive suites
    "tests.test_general_history",
    "tests.test_general_history_persistence",
    "tests.test_linux_env",
    "tests.test_title_contract_vectors",
    "tests.test_title_hooks",
    "tests.test_regress_matrix",
    "tests.test_resume_routing_and_diag",
    "tests.test_cold_start_fallback",
    "tests.test_wave1_bundle3_asr_audio",
    "tests.test_wave1_bundle4_refiner_cache",
    "tests.test_refiner_fast_optin",
    "tests.test_hud_language",
    "tests.test_diagnose",
    "tests.test_diag_observability",
    "tests.test_app_scope_and_global_delivery",
    "tests.test_delivery_focus_drift_matrix",
    "tests.test_deferred_paste",
    "tests.test_truncated_uuid_routing",
    "tests.test_cross_window_concurrent_journeys",
    "tests.test_bridge_rpc_and_delivery",
    "tests.test_desktop_context_v093",
    "tests.test_v018_ping_hud_status",
    "tests.test_v018_batch2_leaf1",
    "tests.test_v018_batch2_leaf2",
    "tests.test_v018_batch3a_archive_config",
    "tests.test_v018_batch3b_fixes",
    "tests.test_v018_r1_review_fixes",
    "tests.test_v0181_fixes",
    "tests.test_v019_oobe",
    "tests.test_v0191_oobe_polish",
    "tests.test_onboarding_v010_1",
    "tests.test_v100_audit_fixes",
    "tests.test_batch1_opus_p2_and_feedback",
    "tests.test_core_scenarios_coverage",
    "tests.test_asr_and_session",
    "tests.test_refiner_and_daemon",
    "tests.test_remote_ssh_windows",
    "tests.test_transcribe",
    "tests.test_eval_recordings",
    # Local CLI refiners (agy ACP, codex-cli app-server) & CLI integration manager
    "tests.test_agy_refiner",
    "tests.test_refiner_codex_cli",
    "tests.test_codex_cli_audio",
    "tests.test_integrate",
)


class _CountingTestResult(unittest.TextTestResult):
    """TextTestResult that tracks truly executed (non-skipped) parent test cases accurately."""

    def __init__(self, stream: TextIO, descriptions: bool, verbosity: int) -> None:
        super().__init__(stream, descriptions, verbosity)
        self.executed_count: int = 0
        self._active_test: unittest.TestCase | None = None
        self._active_counted: bool = False
        self._other_executed_ids: set[int] = set()

    def startTest(self, test: unittest.TestCase) -> None:
        self._active_test = test
        self._active_counted = False
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        if test is self._active_test:
            self._active_test = None
            self._active_counted = False
        super().stopTest(test)

    def _record_executed(self, test: object) -> None:
        if not isinstance(test, unittest.TestCase):
            return
        if test is self._active_test:
            if not self._active_counted:
                self._active_counted = True
                self.executed_count += 1
        elif id(test) not in self._other_executed_ids:
            self._other_executed_ids.add(id(test))
            self.executed_count += 1

    def addSuccess(self, test: unittest.TestCase) -> None:
        self._record_executed(test)
        super().addSuccess(test)

    def addFailure(self, test: unittest.TestCase, err: object) -> None:
        self._record_executed(test)
        super().addFailure(test, err)  # type: ignore[arg-type]

    def addError(self, test: unittest.TestCase, err: object) -> None:
        self._record_executed(test)
        super().addError(test, err)  # type: ignore[arg-type]

    def addExpectedFailure(self, test: unittest.TestCase, err: object) -> None:
        self._record_executed(test)
        super().addExpectedFailure(test, err)  # type: ignore[arg-type]

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        self._record_executed(test)
        super().addUnexpectedSuccess(test)

    def addSubTest(
        self,
        test: unittest.TestCase,
        subtest: unittest.TestCase,
        err: object,
    ) -> None:
        is_skip = (
            isinstance(err, tuple)
            and len(err) >= 1
            and isinstance(err[0], type)
            and issubclass(err[0], unittest.SkipTest)
        )
        if err is None or not is_skip:
            self._record_executed(test)
        super().addSubTest(test, subtest, err)  # type: ignore[arg-type]


@dataclass(frozen=True)
class ModuleRunReport:
    module: str
    status: str  # "OK", "FAIL", or "ZERO-EXEC"
    discovered: int
    ran: int
    executed: int
    skipped: int
    failures: int
    errors: int


def run_modules(
    modules: Sequence[str],
    *,
    verbosity: int = 1,
    stream: TextIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> tuple[int, list[ModuleRunReport]]:
    """Run each test module individually and enforce ``discovered > 0`` and ``executed > 0``."""
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    runner_stream = sys.stderr if stream is None else stream

    loader = unittest.TestLoader()
    reports: list[ModuleRunReport] = []
    failed_modules: list[str] = []
    zero_exec_modules: list[str] = []

    for mod in modules:
        try:
            suite = loader.loadTestsFromName(mod)
        except Exception as exc:
            print(f"error: failed to load {mod}: {exc}", file=err_stream)
            rep = ModuleRunReport(
                module=mod,
                status="FAIL",
                discovered=0,
                ran=0,
                executed=0,
                skipped=0,
                failures=0,
                errors=1,
            )
            reports.append(rep)
            failed_modules.append(mod)
            print(
                f"[FAIL] {mod}: discovered=0 ran=0 executed=0 skipped=0 failures=0 errors=1",
                file=out_stream,
            )
            continue

        discovered = int(suite.countTestCases())
        runner = unittest.TextTestRunner(
            stream=runner_stream,
            verbosity=verbosity,
            resultclass=_CountingTestResult,
        )
        result = runner.run(suite)
        assert isinstance(result, _CountingTestResult)
        ran = int(result.testsRun)
        skipped = len(result.skipped)
        failures = len(result.failures)
        errors = len(result.errors)
        executed = int(result.executed_count)

        if failures > 0 or errors > 0 or not result.wasSuccessful():
            status = "FAIL"
            failed_modules.append(mod)
        elif discovered <= 0 or executed <= 0:
            status = "ZERO-EXEC"
            zero_exec_modules.append(mod)
        else:
            status = "OK"

        rep = ModuleRunReport(
            module=mod,
            status=status,
            discovered=discovered,
            ran=ran,
            executed=executed,
            skipped=skipped,
            failures=failures,
            errors=errors,
        )
        reports.append(rep)
        print(
            f"[{status}] {mod}: discovered={discovered} ran={ran} executed={executed} "
            f"skipped={skipped} failures={failures} errors={errors}",
            file=out_stream,
        )

    tot_disc = sum(r.discovered for r in reports)
    tot_ran = sum(r.ran for r in reports)
    tot_exec = sum(r.executed for r in reports)
    tot_skip = sum(r.skipped for r in reports)
    tot_fail = sum(r.failures for r in reports)
    tot_err = sum(r.errors for r in reports)
    print(
        f"windows-ci-tests summary: modules={len(reports)} discovered={tot_disc} "
        f"ran={tot_ran} executed={tot_exec} skipped={tot_skip} "
        f"failures={tot_fail} errors={tot_err} zero_exec={len(zero_exec_modules)}",
        file=out_stream,
    )
    if failed_modules:
        print(
            f"error: failed module(s): {', '.join(failed_modules)}",
            file=err_stream,
        )
        return 1, reports
    if zero_exec_modules or tot_exec <= 0:
        detail = ", ".join(zero_exec_modules) if zero_exec_modules else "<none>"
        print(
            f"error: zero non-skipped tests executed in module(s): {detail}",
            file=err_stream,
        )
        return 2, reports
    return 0, reports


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

    rc, _ = run_modules(WINDOWS_CI_TEST_MODULES, verbosity=2 if args.verbose else 1)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
