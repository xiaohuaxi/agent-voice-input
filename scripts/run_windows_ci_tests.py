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
from typing import Mapping, Sequence, TextIO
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
    "tests.test_daemon_log_bridge",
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
    # Expanded cross-platform CLI, runtime, and SSH remote suites (POSIX-only cases selectively skipped on nt)
    "tests.test_cli_pipeline_diagnose_v010",
    "tests.test_runtime_v010_2",
    "tests.test_ssh_remote_v011",
    # Local CLI refiners (agy ACP, codex-cli app-server) & CLI integration manager
    "tests.test_agy_refiner",
    "tests.test_agy_audio",
    "tests.test_refiner_codex_cli",
    "tests.test_codex_cli_audio",
    "tests.test_integrate",
)

# Per-module maximum legitimate skipped tests on native Windows (unlisted modules default to 0).
# Ceilings accommodate both bare Windows 11 hosts (without optional git.exe / ffmpeg / openssl)
# and GitHub `windows-latest` runners, while catching accidental broad/silent skips immediately.
MAX_SKIPPED_BY_MODULE: dict[str, int] = {
    "tests.test_windows_m1a_ipc_and_transport": 1,  # POSIX pipe fd test
    "tests.test_windows_m1b_runtime": 1,  # POSIX fchmod deduplication check
    "tests.test_arch_boundaries": 4,  # POSIX host-specific uid/fchmod/flock/kill checks
    "tests.test_architecture_contracts": 3,  # POSIX AF_UNIX / SIGTERM tests
    "tests.test_openai_oauth": 5,  # POSIX S_IMODE / symlink / select(stdin) / mkfifo tests
    "tests.test_cli_auth": 1,  # POSIX chmod/S_IMODE warning test
    "tests.test_chatgpt_oauth_integration": 6,  # POSIX chmod 0644/0755 OAuth permission tests
    "tests.test_config_and_audio": 9,  # 8 POSIX-only + 1 optional host ffmpeg conversion test
    "tests.test_initial_silence_alert": 6,  # POSIX FfmpegWavRecorder / Wsl / macOS / Linux routing
    "tests.test_capture_lane_b1": 2,  # POSIX platform / WslPlatform tests
    "tests.test_batch_a_reliability": 3,  # 2 POSIX WslPlatform RPC + 1 WslPlatform subTest skip
    "tests.test_long_running_resilience": 5,  # 1 POSIX log mode/symlink + up to 4 optional openssl TLS tests
    "tests.test_concurrency_races": 13,  # POSIX non-blocking os.pipe() / select() backpressure tests
    "tests.test_hotwords": 2,  # POSIX symlink / flock / mode assertions
    "tests.test_hotwords_suppress": 2,  # POSIX symlink / dir fsync / mode assertions
    "tests.test_hotwords_tail_recall": 1,  # POSIX shebang fake agy script
    "tests.test_general_history": 8,  # 6 POSIX shebang fake agy + 2 macOS Grok Bot MAX_PATH tests
    "tests.test_general_history_persistence": 5,  # 4 POSIX mode/flock/symlink/uid + 1 SIGHUP unavailable
    "tests.test_title_contract_vectors": 2,  # 2 macOS-only (Swift/JXA); Windows PowerShell differential MUST run
    "tests.test_title_hooks": 5,  # POSIX fcntl/pty/remote-title-hook.sh tests
    "tests.test_regress_matrix": 7,  # 6 POSIX AF_UNIX/symlink + 1 POSIX /tmp tempdir test
    "tests.test_resume_routing_and_diag": 16,  # POSIX /proc symlink tests
    "tests.test_cold_start_fallback": 22,  # 19 POSIX /proc/symlink/chmod + up to 3 optional git.exe tests
    "tests.test_hud_language": 6,  # POSIX Wsl / macOS / FfmpegWavRecorder HUD RPC tests
    "tests.test_diagnose": 1,  # POSIX LinuxPlatform / PulseAudio path
    "tests.test_truncated_uuid_routing": 3,  # POSIX /proc symlink fixtures
    "tests.test_bridge_rpc_and_delivery": 4,  # POSIX macOS swiftc binary / process-group tests
    "tests.test_desktop_context_v093": 1,  # POSIX/WSL2 /mnt/ slow-mount symlink guard
    "tests.test_v018_batch2_leaf1": 2,  # POSIX XDG runtime dir / SIGTERM tests
    "tests.test_v018_batch3a_archive_config": 2,  # POSIX 0700/0600 mode / symlink tests
    "tests.test_v018_batch3b_fixes": 1,  # POSIX AF_UNIX control.sock sun_path test
    "tests.test_v018_r1_review_fixes": 1,  # POSIX /bin/sh PGID reaping test
    "tests.test_v0181_fixes": 3,  # POSIX 0600 / bin symlink / WSL2 doctor tests
    "tests.test_v019_oobe": 1,  # POSIX install.sh sh execution test
    "tests.test_v0191_oobe_polish": 2,  # POSIX install.sh sh execution tests
    "tests.test_v100_audit_fixes": 3,  # POSIX macOS Ghostty + tmux pane drift tests
    "tests.test_core_scenarios_coverage": 1,  # POSIX Linux _remote_probe /proc + fcntl test
    "tests.test_asr_and_session": 4,  # 3 POSIX /proc/flock/Ghostty + 1 optional git.exe test
    "tests.test_refiner_and_daemon": 1,  # POSIX AF_UNIX SHUT_WR vs close() test
    "tests.test_remote_ssh_windows": 2,  # POSIX process-group / ControlPersist regressions
    "tests.test_transcribe": 4,  # 2 POSIX SIGTERM/os.pipe() + 2 optional host ffmpeg tests
    "tests.test_integrate": 2,  # POSIX sh -c hook / dotfiles symlink tests
    "tests.test_cli_pipeline_diagnose_v010": 3,  # POSIX fcntl/AF_UNIX, remote-title-hook.sh/pty, LC_ALL=C surrogate
    "tests.test_runtime_v010_2": 2,  # POSIX daemon.lock fcntl/AF_UNIX/symlink + session registry /proc/fcntl prune
    "tests.test_ssh_remote_v011": 8,  # POSIX /proc, pty, ControlMaster, shebang fake_ssh, symlink & setgid tests
}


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
    status: str  # "OK", "FAIL", "ZERO-EXEC", or "SKIP-EXCEEDED"
    discovered: int
    ran: int
    executed: int
    skipped: int
    failures: int
    errors: int
    max_skipped: int | None = None
    effective_skipped: int = 0


def run_modules(
    modules: Sequence[str],
    *,
    verbosity: int = 1,
    stream: TextIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    max_skipped_by_module: Mapping[str, int] | None = None,
    default_max_skipped: int | None = 0,
) -> tuple[int, list[ModuleRunReport]]:
    """Run each test module individually and enforce ``executed > 0``, 0 failures/errors, and skip ceilings."""
    out_stream = sys.stdout if out is None else out
    err_stream = sys.stderr if err is None else err
    runner_stream = sys.stderr if stream is None else stream
    skip_caps: Mapping[str, int] = MAX_SKIPPED_BY_MODULE if max_skipped_by_module is None else max_skipped_by_module

    loader = unittest.TestLoader()
    reports: list[ModuleRunReport] = []
    failed_modules: list[str] = []
    zero_exec_modules: list[str] = []
    skip_exceeded_modules: list[str] = []

    for mod in modules:
        mod_max_skip = skip_caps.get(mod, default_max_skipped)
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
                max_skipped=mod_max_skip,
                effective_skipped=0,
            )
            reports.append(rep)
            failed_modules.append(mod)
            print(
                f"[FAIL] {mod}: discovered=0 ran=0 executed=0 skipped=0 effective_skipped=0 failures=0 errors=1",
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
        effective_skipped = max(skipped, max(0, discovered - executed))

        if failures > 0 or errors > 0 or not result.wasSuccessful():
            status = "FAIL"
            failed_modules.append(mod)
        elif discovered <= 0 or executed <= 0:
            status = "ZERO-EXEC"
            zero_exec_modules.append(mod)
        elif ran < discovered or (mod_max_skip is not None and effective_skipped > mod_max_skip):
            status = "SKIP-EXCEEDED"
            if ran < discovered and mod_max_skip is not None and effective_skipped > mod_max_skip:
                skip_exceeded_modules.append(
                    f"{mod} (ran={ran} < discovered={discovered}, effective_skipped={effective_skipped} > {mod_max_skip})"
                )
            elif ran < discovered:
                skip_exceeded_modules.append(
                    f"{mod} (ran={ran} < discovered={discovered}, effective_skipped={effective_skipped})"
                )
            else:
                skip_exceeded_modules.append(f"{mod} ({effective_skipped} > {mod_max_skip})")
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
            max_skipped=mod_max_skip,
            effective_skipped=effective_skipped,
        )
        reports.append(rep)
        cap_detail = f" max_skipped={mod_max_skip}" if mod_max_skip is not None else ""
        print(
            f"[{status}] {mod}: discovered={discovered} ran={ran} executed={executed} "
            f"skipped={skipped} effective_skipped={effective_skipped}{cap_detail} "
            f"failures={failures} errors={errors}",
            file=out_stream,
        )

    tot_disc = sum(r.discovered for r in reports)
    tot_ran = sum(r.ran for r in reports)
    tot_exec = sum(r.executed for r in reports)
    tot_skip = sum(r.skipped for r in reports)
    tot_eff_skip = sum(r.effective_skipped for r in reports)
    tot_fail = sum(r.failures for r in reports)
    tot_err = sum(r.errors for r in reports)
    print(
        f"windows-ci-tests summary: modules={len(reports)} discovered={tot_disc} "
        f"ran={tot_ran} executed={tot_exec} skipped={tot_skip} "
        f"effective_skipped={tot_eff_skip} failures={tot_fail} errors={tot_err} "
        f"zero_exec={len(zero_exec_modules)} skip_exceeded={len(skip_exceeded_modules)}",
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
    if skip_exceeded_modules:
        print(
            f"error: skip ceiling exceeded in module(s): {', '.join(skip_exceeded_modules)}",
            file=err_stream,
        )
        return 3, reports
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
