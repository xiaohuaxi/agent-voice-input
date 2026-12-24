#!/usr/bin/env python3
"""Tiered statement and pure-branch coverage gate (and parallel test runner) for agent-voice-input.

Supports three execution modes using zero runtime package dependencies:
1. Primary mode (when ``coverage`` is installed, e.g. CI or a temporary venv):
   Runs ``coverage run --branch`` over all ``tests/test_*.py`` modules (in parallel by default
   via ``--parallel-mode`` + ``coverage combine``) and computes independent **Statement %**
   (``covered_lines / num_statements``) and **Pure Branch %** (``covered_branches / num_branches``)
   per module and per tier—never relying on ``coverage.py``'s blended percentage column.
2. Stdlib fallback mode (``--stdlib-trace`` or when ``coverage`` is not installed locally
   and neither ``--require-branch`` nor ``--no-coverage`` is set):
   Uses Python's built-in ``sys.settrace``/``threading.settrace`` + ``ast`` modules to verify
   statement coverage gates and ``# pragma: no cover - <reason>`` hygiene without third-party packages.
3. No-coverage mode (``--no-coverage``):
   Runs all offline unit tests with ``-W error::ResourceWarning`` (in parallel by default)
   using only the Python standard library, reporting aggregated counts and wall-clock time.
"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
from types import FrameType
from typing import Any, Callable
import unittest
import warnings

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
PKG_DIR = SRC_DIR / "agent_voice_input"
TESTS_DIR = REPO_ROOT / "tests"

DEFAULT_JOBS = min(os.cpu_count() or 1, 4)
_SMALL_FILE_THRESHOLD_BYTES = 60_000
_SMALL_BATCH_TARGET_BYTES = 120_000
_SMALL_BATCH_MAX_FILES = 4

TIER_1_MODULES: tuple[str, ...] = (
    "__init__",
    "cancel",
    "hud",
    "app_scope",
    "prompts",
    "llm_common",
    "config_toml",
    "config",
    "hotwords",
    "hotwords_budget",
    "inline_hotwords",
    "linux_env",
    "general_history",
)

TIER_2_MODULES: tuple[str, ...] = (
    "daemon",
    "control_ipc",
    "daemon_pipeline",
    "deferred_paste",
    "diagnose",
    "general_history_store",
    "hotwords_edit",
    "http_retry",
    "http_transport",
    "openai_oauth",
    "session_model",
    "session_discovery",
    "session_registry",
    "session_ctx",
    "_remote_probe",
    "remote_foreground",
    "remote_ssh",
    "workspace_ctx",
    "workspace_agy",
    "workspace_codex",
    "workspace_claude",
    "workspace_grokbot",
    "session_title",
    "integrate",
    "_tmux",
    "audio_proc",
    "transcribe",
)

TIER_3_MODULES: tuple[str, ...] = (
    "_os_compat",
    "local_cli",
    "_shim_transport",
    "platform_common",
    "ffmpeg_recorder",
    "platform_win_shim",
    "platform_wsl",
    "platform_windows",
    "platform_macos",
    "platform_linux",
    "linux_hotkeys_common",
    "linux_hotkeys_gnome",
    "linux_hotkeys_kde",
    "linux_hotkeys",
    "asr_base",
    "asr_doubao",
    "asr_providers",
    "refiner_core",
    "refiner_agy",
    "refiner_codex_cli",
    "refiner_responses",
    "refiner",
    "_entry",
    "cli_common",
    "cli_auth",
    "cli_ping",
    "cli_hotwords",
    "cli_doctor",
    "cli_setup",
    "cli_service",
    "cli_run",
    "cli",
)

TIER_1_MIN_STMT_PCT = 95.0
TIER_1_MIN_BRANCH_PCT = 90.0
TIER_2_MIN_STMT_PCT = 85.0
TIER_2_MIN_BRANCH_PCT = 74.0
TOTAL_MIN_STMT_PCT = 85.0
TOTAL_MIN_BRANCH_PCT = 74.0

_NO_COVER_TOKEN_RE = re.compile(r"#\s*pragma:\s*no\s+cover\b", re.IGNORECASE)
_NO_COVER_WITH_REASON_RE = re.compile(
    r"#\s*pragma:\s*no\s+cover\s*[-:]\s*\S+", re.IGNORECASE
)
_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in [0-9.]+s", re.MULTILINE)
_UNITTEST_SKIPPED_RE = re.compile(r"\bskipped=(\d+)\b")


@dataclass(frozen=True)
class ModuleMetrics:
    name: str
    covered_stmts: int
    total_stmts: int
    covered_branches: int | None = None
    total_branches: int | None = None

    @property
    def stmt_pct(self) -> float:
        if self.total_stmts <= 0:
            return 100.0
        return (self.covered_stmts / self.total_stmts) * 100.0

    @property
    def branch_pct(self) -> float | None:
        if self.covered_branches is None or self.total_branches is None:
            return None
        if self.total_branches <= 0:
            return 100.0
        return (self.covered_branches / self.total_branches) * 100.0


@dataclass(frozen=True)
class WorkerResult:
    modules: tuple[str, ...]
    returncode: int
    output: str
    tests_run: int | None
    tests_skipped: int
    elapsed_sec: float


def _aggregate_metrics(name: str, items: list[ModuleMetrics]) -> ModuleMetrics:
    cov_s = sum(m.covered_stmts for m in items)
    tot_s = sum(m.total_stmts for m in items)
    if items and all(m.covered_branches is not None and m.total_branches is not None for m in items):
        cov_b = sum(m.covered_branches or 0 for m in items)
        tot_b = sum(m.total_branches or 0 for m in items)
        return ModuleMetrics(name, cov_s, tot_s, cov_b, tot_b)
    return ModuleMetrics(name, cov_s, tot_s, None, None)


def check_pragma_no_cover_hygiene(pkg_dir: Path = PKG_DIR) -> tuple[int, list[str]]:
    """Return ``(total_count, violations)`` across ``pkg_dir/*.py``.

    Every ``# pragma: no cover`` comment must carry an explicit reason on the same line
    (e.g. ``# pragma: no cover - py310 fallback import``). No arbitrary numeric cap is imposed.
    """
    count = 0
    violations: list[str] = []
    for py_path in sorted(pkg_dir.glob("*.py")):
        raw_bytes = py_path.read_bytes()
        for tok in tokenize.tokenize(io.BytesIO(raw_bytes).readline):
            if tok.type != tokenize.COMMENT:
                continue
            if _NO_COVER_TOKEN_RE.search(tok.string):
                count += 1
                if not _NO_COVER_WITH_REASON_RE.search(tok.string):
                    violations.append(
                        f"{py_path.name}:{tok.start[0]} missing reason in {tok.string.strip()!r} "
                        "(expected '# pragma: no cover - <reason>')"
                    )
    return count, violations


def _verify_module_partition(discovered: set[str]) -> list[str]:
    configured = set(TIER_1_MODULES) | set(TIER_2_MODULES) | set(TIER_3_MODULES)
    errors: list[str] = []
    missing = sorted(discovered - configured)
    extra = sorted(configured - discovered)
    if missing:
        errors.append(f"Unclassified package modules missing from tier table: {missing}")
    if extra:
        errors.append(f"Tier table references non-existent modules: {extra}")
    return errors


def _build_subprocess_env(
    extra: dict[str, str] | None = None,
    *,
    extra_pythonpath: list[Path] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    pp_parts: list[str] = [str(SRC_DIR)]
    if extra_pythonpath:
        for p in extra_pythonpath:
            sp = str(p)
            if sp not in pp_parts:
                pp_parts.append(sp)
    existing_pp = env.get("PYTHONPATH", "").strip()
    if existing_pp:
        pp_parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)
    if extra:
        env.update(extra)
    return env


def discover_test_modules(tests_dir: Path = TESTS_DIR) -> list[tuple[str, int]]:
    """Discover ``test_*.py`` modules under ``tests_dir`` sorted by file size descending (LPT)."""
    base_pkg = tests_dir.name
    discovered: list[tuple[str, int]] = []
    for py_path in tests_dir.rglob("test_*.py"):
        if not py_path.is_file():
            continue
        rel = py_path.relative_to(tests_dir)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        parent = py_path.parent
        valid_pkg = True
        while parent != tests_dir:
            if not (parent / "__init__.py").is_file():
                valid_pkg = False
                break
            parent = parent.parent
        if not valid_pkg:
            continue
        mod_parts = [base_pkg, *rel.with_suffix("").parts]
        mod_name = ".".join(mod_parts)
        try:
            size = py_path.stat().st_size
        except OSError:
            size = 0
        discovered.append((mod_name, size))
    discovered.sort(key=lambda item: (-item[1], item[0]))
    return discovered


def plan_test_batches(modules: list[tuple[str, int]], jobs: int) -> list[list[str]]:
    """Build LPT-ordered test batches: large files run solo at t=0, tiny files are lightly grouped."""
    if not modules:
        return []
    if jobs <= 1 or len(modules) <= jobs:
        return [[mod] for mod, _ in modules]

    large_batches: list[tuple[int, list[str]]] = []
    small_items: list[tuple[str, int]] = []
    for mod, size in modules:
        if size >= _SMALL_FILE_THRESHOLD_BYTES:
            large_batches.append((size, [mod]))
        else:
            small_items.append((mod, size))

    small_batches: list[tuple[int, list[str]]] = []
    cur_mods: list[str] = []
    cur_bytes = 0
    for mod, size in small_items:
        if cur_mods and (
            len(cur_mods) >= _SMALL_BATCH_MAX_FILES
            or cur_bytes + size > _SMALL_BATCH_TARGET_BYTES
        ):
            small_batches.append((cur_bytes, cur_mods))
            cur_mods = []
            cur_bytes = 0
        cur_mods.append(mod)
        cur_bytes += size
    if cur_mods:
        small_batches.append((cur_bytes, cur_mods))

    combined = large_batches + small_batches
    combined.sort(key=lambda item: (-item[0], item[1][0]))
    return [mods for _, mods in combined]


def _parse_unittest_summary(output: str) -> tuple[int | None, int]:
    matches = list(_UNITTEST_RAN_RE.finditer(output))
    if not matches:
        return None, 0
    last = matches[-1]
    ran = int(last.group(1))
    tail = output[last.end() :]
    skip_m = _UNITTEST_SKIPPED_RE.search(tail)
    skipped = int(skip_m.group(1)) if skip_m else 0
    return ran, skipped


def _format_run_summary(
    *,
    total_tests: int | None,
    total_skipped: int,
    workers: int,
    elapsed_sec: float,
    status: str = "OK",
) -> str:
    count_str = f"{total_tests}" if total_tests is not None else "?"
    test_label = "test" if total_tests == 1 else "tests"
    worker_label = "worker" if workers == 1 else "workers"
    extra = f", skipped={total_skipped}" if total_skipped > 0 else ""
    return f"Ran {count_str} {test_label} across {workers} {worker_label} in {elapsed_sec:.2f}s ({status}{extra})"


def _run_parallel_batches(
    batches: list[list[str]],
    *,
    jobs: int,
    cmd_builder: Callable[[int, list[str]], list[str]],
    env: dict[str, str],
    cwd: Path,
    verbose_tests: bool,
) -> tuple[int, int, float]:
    """Execute test batches in independent subprocesses via ThreadPoolExecutor (never fork)."""
    if not batches:
        sys.stderr.write("ERROR: no test modules discovered.\n")
        raise SystemExit(2)

    effective_workers = min(max(1, jobs), len(batches))
    print_lock = threading.Lock()
    t0 = time.monotonic()

    def _exec_batch(idx: int, mods: list[str]) -> WorkerResult:
        bt0 = time.monotonic()
        cmd = cmd_builder(idx, mods)
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        dt = time.monotonic() - bt0
        out = proc.stdout or ""
        ran, skipped = _parse_unittest_summary(out)
        if verbose_tests:
            with print_lock:
                label = ", ".join(mods)
                sys.stdout.write(f"\n--- [{idx + 1}/{len(batches)}] {label} ({dt:.2f}s) ---\n")
                if out:
                    sys.stdout.write(out)
                    if not out.endswith("\n"):
                        sys.stdout.write("\n")
                sys.stdout.flush()
        return WorkerResult(
            modules=tuple(mods),
            returncode=proc.returncode,
            output=out,
            tests_run=ran,
            tests_skipped=skipped,
            elapsed_sec=dt,
        )

    results: list[WorkerResult] = []
    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        future_map = {
            pool.submit(_exec_batch, idx, mods): (idx, mods)
            for idx, mods in enumerate(batches)
        }
        for fut in as_completed(future_map):
            results.append(fut.result())

    elapsed = time.monotonic() - t0
    failed = [r for r in results if r.returncode != 0]
    if failed:
        for item in failed:
            label = ", ".join(item.modules)
            sys.stderr.write(
                f"\n=== FAILED worker batch ({label}) rc={item.returncode} ({item.elapsed_sec:.2f}s) ===\n"
            )
            if not verbose_tests and item.output:
                sys.stderr.write(item.output)
                if not item.output.endswith("\n"):
                    sys.stderr.write("\n")
        total_ran_known = sum(r.tests_run for r in results if r.tests_run is not None)
        total_skipped = sum(r.tests_skipped for r in results)
        sys.stderr.write(
            _format_run_summary(
                total_tests=total_ran_known,
                total_skipped=total_skipped,
                workers=effective_workers,
                elapsed_sec=elapsed,
                status=f"FAILED batches={len(failed)}/{len(batches)}",
            )
            + "\n"
        )
        raise SystemExit(failed[0].returncode or 1)

    unparsed = [r for r in results if r.tests_run is None]
    if unparsed:
        for item in unparsed:
            sys.stderr.write(
                f"ERROR: could not parse unittest summary for batch {item.modules}: {item.output[-400:]!r}\n"
            )
        raise SystemExit(2)

    total_tests = sum(r.tests_run or 0 for r in results)
    total_skipped = sum(r.tests_skipped for r in results)
    if total_tests <= 0:
        sys.stderr.write("ERROR: 0 tests executed across all worker batches.\n")
        raise SystemExit(2)

    print(
        _format_run_summary(
            total_tests=total_tests,
            total_skipped=total_skipped,
            workers=effective_workers,
            elapsed_sec=elapsed,
            status="OK",
        )
    )
    return total_tests, total_skipped, elapsed


def _run_no_coverage_mode(
    *,
    jobs: int,
    verbose_tests: bool = False,
    tests_dir: Path = TESTS_DIR,
) -> int:
    cwd = tests_dir.parent
    extra_pp = [cwd] if cwd != REPO_ROOT else None
    env = _build_subprocess_env(extra_pythonpath=extra_pp)

    if jobs <= 1:
        t0 = time.monotonic()
        cmd = [
            sys.executable,
            "-W",
            "error::ResourceWarning",
            "-m",
            "unittest",
            "discover",
            "-s",
            str(tests_dir),
        ]
        if verbose_tests:
            cmd.append("-v")
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        elapsed = time.monotonic() - t0
        out = proc.stdout or ""
        if verbose_tests or proc.returncode != 0:
            if out:
                sys.stdout.write(out)
                if not out.endswith("\n"):
                    sys.stdout.write("\n")
        if proc.returncode != 0:
            return proc.returncode
        ran, skipped = _parse_unittest_summary(out)
        if ran is None or ran <= 0:
            if out and not verbose_tests:
                sys.stdout.write(out)
            sys.stderr.write("ERROR: failed to verify non-zero unittest execution count.\n")
            return 2
        print(
            _format_run_summary(
                total_tests=ran,
                total_skipped=skipped,
                workers=1,
                elapsed_sec=elapsed,
                status="OK",
            )
        )
        return 0

    modules = discover_test_modules(tests_dir)
    batches = plan_test_batches(modules, jobs)

    def _build_cmd(_idx: int, mods: list[str]) -> list[str]:
        cmd = [
            sys.executable,
            "-W",
            "error::ResourceWarning",
            "-m",
            "unittest",
        ]
        if verbose_tests:
            cmd.append("-v")
        cmd.extend(mods)
        return cmd

    _run_parallel_batches(
        batches,
        jobs=jobs,
        cmd_builder=_build_cmd,
        env=env,
        cwd=cwd,
        verbose_tests=verbose_tests,
    )
    return 0


def _load_coverage_json_metrics(json_file: Path, *, pkg_dir: Path = PKG_DIR) -> dict[str, ModuleMetrics]:
    payload = json.loads(json_file.read_text(encoding="utf-8"))
    files_map = payload.get("files", {})
    if not isinstance(files_map, dict):
        sys.stderr.write("ERROR: malformed coverage JSON report (missing 'files' mapping).\n")
        raise SystemExit(2)

    required_keys = ("covered_lines", "num_statements", "covered_branches", "num_branches")
    metrics: dict[str, ModuleMetrics] = {}
    for py_path in sorted(pkg_dir.glob("*.py")):
        stem = py_path.stem
        matched_summary = None
        resolved_target = py_path.resolve()
        for raw_file, info in files_map.items():
            cand = (REPO_ROOT / raw_file).resolve() if not os.path.isabs(raw_file) else Path(raw_file).resolve()
            if cand == resolved_target:
                matched_summary = info.get("summary") if isinstance(info, dict) else None
                break
        if not isinstance(matched_summary, dict):
            sys.stderr.write(
                f"ERROR: module {py_path.name} missing from coverage JSON report.\n"
            )
            raise SystemExit(2)
        missing_fields = [k for k in required_keys if k not in matched_summary]
        if missing_fields:
            sys.stderr.write(
                f"ERROR: module {py_path.name} missing summary fields {missing_fields} "
                "(ensure coverage was run with --branch).\n"
            )
            raise SystemExit(2)
        metrics[stem] = ModuleMetrics(
            name=stem,
            covered_stmts=int(matched_summary["covered_lines"]),
            total_stmts=int(matched_summary["num_statements"]),
            covered_branches=int(matched_summary["covered_branches"]),
            total_branches=int(matched_summary["num_branches"]),
        )
    return metrics


def _run_coverage_py_mode(
    *,
    jobs: int,
    verbose_tests: bool = False,
    tests_dir: Path = TESTS_DIR,
) -> dict[str, ModuleMetrics]:
    cwd = tests_dir.parent
    extra_pp = [cwd] if cwd != REPO_ROOT else None
    with tempfile.TemporaryDirectory(prefix="avi-cov-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        data_file = tmp_path / ".coverage"
        json_file = tmp_path / "coverage.json"
        env = _build_subprocess_env(
            extra={"COVERAGE_FILE": str(data_file)},
            extra_pythonpath=extra_pp,
        )

        if jobs <= 1:
            t0 = time.monotonic()
            discover_args = ["-m", "unittest", "discover", "-s", str(tests_dir)]
            if verbose_tests:
                discover_args.append("-v")

            run_cmd = [
                sys.executable,
                "-W",
                "error::ResourceWarning",
                "-m",
                "coverage",
                "run",
                f"--data-file={data_file}",
                "--branch",
                f"--source={PKG_DIR}",
                f"--omit={PKG_DIR / '_vendor' / '*'}",
                *discover_args,
            ]
            proc = subprocess.run(
                run_cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            elapsed = time.monotonic() - t0
            out = proc.stdout or ""
            if verbose_tests or proc.returncode != 0:
                if out:
                    sys.stdout.write(out)
                    if not out.endswith("\n"):
                        sys.stdout.write("\n")
            if proc.returncode != 0:
                raise SystemExit(proc.returncode)
            ran, skipped = _parse_unittest_summary(out)
            if ran is None or ran <= 0:
                sys.stderr.write("ERROR: failed to verify non-zero unittest execution count.\n")
                raise SystemExit(2)
            print(
                _format_run_summary(
                    total_tests=ran,
                    total_skipped=skipped,
                    workers=1,
                    elapsed_sec=elapsed,
                    status="OK",
                )
            )
        else:
            modules = discover_test_modules(tests_dir)
            batches = plan_test_batches(modules, jobs)

            def _build_cov_cmd(_idx: int, mods: list[str]) -> list[str]:
                cmd = [
                    sys.executable,
                    "-W",
                    "error::ResourceWarning",
                    "-m",
                    "coverage",
                    "run",
                    "--parallel-mode",
                    "--branch",
                    f"--data-file={data_file}",
                    f"--source={PKG_DIR}",
                    f"--omit={PKG_DIR / '_vendor' / '*'}",
                    "-m",
                    "unittest",
                ]
                if verbose_tests:
                    cmd.append("-v")
                cmd.extend(mods)
                return cmd

            _run_parallel_batches(
                batches,
                jobs=jobs,
                cmd_builder=_build_cov_cmd,
                env=env,
                cwd=cwd,
                verbose_tests=verbose_tests,
            )

            combine_cmd = [
                sys.executable,
                "-m",
                "coverage",
                "combine",
                f"--data-file={data_file}",
                str(tmp_path),
            ]
            proc_comb = subprocess.run(
                combine_cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc_comb.returncode != 0:
                sys.stderr.write(proc_comb.stderr or proc_comb.stdout)
                raise SystemExit(proc_comb.returncode)

        json_cmd = [
            sys.executable,
            "-m",
            "coverage",
            "json",
            f"--data-file={data_file}",
            "-o",
            str(json_file),
        ]
        proc_json = subprocess.run(
            json_cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_json.returncode != 0:
            sys.stderr.write(proc_json.stderr or proc_json.stdout)
            raise SystemExit(proc_json.returncode)

        return _load_coverage_json_metrics(json_file)


def _no_cover_comment_lines(raw_bytes: bytes) -> set[int]:
    lines: set[int] = set()
    for tok in tokenize.tokenize(io.BytesIO(raw_bytes).readline):
        if tok.type == tokenize.COMMENT and _NO_COVER_TOKEN_RE.search(tok.string):
            lines.add(tok.start[0])
    return lines


def _is_docstring_expr(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _ast_executable_lines(py_path: Path) -> tuple[set[int], set[int]]:
    """Return ``(executable_statement_lines, excluded_lines)`` for stdlib ``trace`` mode."""
    raw_bytes = py_path.read_bytes()
    src = raw_bytes.decode("utf-8")
    tree = ast.parse(src, filename=str(py_path))
    no_cover_lines = _no_cover_comment_lines(raw_bytes)
    excluded: set[int] = set()
    stmts: set[int] = set()

    def _exclude_span(start: int, end: int | None) -> None:
        stop = end if end is not None and end >= start else start
        excluded.update(range(start, stop + 1))

    def _header_has_no_cover(node: ast.AST, body: list[ast.stmt]) -> bool:
        start = getattr(node, "lineno", 0)
        if not start:
            return False
        first_body_line = body[0].lineno if body else getattr(node, "end_lineno", start)
        end_hdr = max(start, first_body_line - 1 if first_body_line > start else start)
        return any(ln in no_cover_lines for ln in range(start, end_hdr + 1))

    def _walk_body(body: list[ast.stmt], *, allow_docstring: bool) -> None:
        for idx, stmt in enumerate(body):
            if idx == 0 and allow_docstring and _is_docstring_expr(stmt):
                continue
            _walk_stmt(stmt)

    def _walk_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, ast.If) and _is_main_guard(stmt):
            _exclude_span(stmt.lineno, getattr(stmt, "end_lineno", stmt.lineno))
            return

        child_blocks: list[tuple[list[ast.stmt], bool]] = []
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if _header_has_no_cover(stmt, stmt.body):
                _exclude_span(stmt.lineno, getattr(stmt, "end_lineno", stmt.lineno))
                return
            stmts.add(stmt.lineno)
            _walk_body(stmt.body, allow_docstring=True)
            return

        if isinstance(stmt, ast.If):
            if _header_has_no_cover(stmt, stmt.body):
                for s in stmt.body:
                    _exclude_span(s.lineno, getattr(s, "end_lineno", s.lineno))
            else:
                stmts.add(stmt.lineno)
                child_blocks.append((stmt.body, False))
            if stmt.orelse:
                if len(stmt.orelse) == 1 and isinstance(stmt.orelse[0], ast.If):
                    _walk_stmt(stmt.orelse[0])
                else:
                    else_start = getattr(stmt.body[-1], "end_lineno", stmt.lineno) + 1
                    first_else_line = stmt.orelse[0].lineno
                    if first_else_line > else_start and any(
                        ln in no_cover_lines for ln in range(else_start, first_else_line)
                    ):
                        for s in stmt.orelse:
                            _exclude_span(s.lineno, getattr(s, "end_lineno", s.lineno))
                    else:
                        child_blocks.append((stmt.orelse, False))
            for blk, allow_doc in child_blocks:
                _walk_body(blk, allow_docstring=allow_doc)
            return

        if isinstance(stmt, ast.Try):
            if _header_has_no_cover(stmt, stmt.body):
                _exclude_span(stmt.lineno, getattr(stmt, "end_lineno", stmt.lineno))
                return
            stmts.add(stmt.lineno)
            _walk_body(stmt.body, allow_docstring=False)
            for handler in stmt.handlers:
                if _header_has_no_cover(handler, handler.body):
                    _exclude_span(handler.lineno, getattr(handler, "end_lineno", handler.lineno))
                else:
                    stmts.add(handler.lineno)
                    _walk_body(handler.body, allow_docstring=False)
            if stmt.orelse:
                _walk_body(stmt.orelse, allow_docstring=False)
            if stmt.finalbody:
                _walk_body(stmt.finalbody, allow_docstring=False)
            return

        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
            if _header_has_no_cover(stmt, stmt.body):
                _exclude_span(stmt.lineno, getattr(stmt, "end_lineno", stmt.lineno))
                return
            stmts.add(stmt.lineno)
            _walk_body(stmt.body, allow_docstring=False)
            if hasattr(stmt, "orelse") and stmt.orelse:
                _walk_body(stmt.orelse, allow_docstring=False)
            return

        end_ln = getattr(stmt, "end_lineno", stmt.lineno)
        if any(ln in no_cover_lines for ln in range(stmt.lineno, end_ln + 1)):
            _exclude_span(stmt.lineno, end_ln)
            return
        if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
            # Bare type annotations without runtime assignment are often skipped by frame tracing.
            return
        stmts.add(stmt.lineno)

    _walk_body(tree.body, allow_docstring=True)
    return stmts - excluded, excluded


def _trace_and_run_unittest(
    suite_loader: Callable[[], unittest.TestSuite],
    *,
    verbose_tests: bool = False,
) -> tuple[unittest.TestResult, dict[str, set[int]]]:
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))

    # Evict already-imported package modules so module-level definitions are traced cleanly.
    for mod_name in list(sys.modules):
        if mod_name == "agent_voice_input" or mod_name.startswith("agent_voice_input."):
            sys.modules.pop(mod_name, None)

    pkg_files: dict[str, set[int]] = {}
    real_buckets: dict[str, set[int]] = {}
    for py_path in sorted(PKG_DIR.glob("*.py")):
        abs_key = os.path.abspath(str(py_path))
        real_key = os.path.realpath(abs_key)
        bucket: set[int] = set()
        pkg_files[abs_key] = bucket
        pkg_files[real_key] = bucket
        real_buckets[real_key] = bucket

    code_cache: dict[object, Any] = {}

    def _fast_pkg_tracer(frame: FrameType, event: str, _arg: Any) -> Any:
        if event != "call":
            return None
        code = frame.f_code
        cached = code_cache.get(code)
        if cached is False:
            return None
        if cached is not None:
            return cached
        line_set = pkg_files.get(os.path.abspath(code.co_filename))
        if line_set is None:
            code_cache[code] = False
            return None

        def _line_tracer(f: FrameType, ev: str, _a: Any) -> Any:
            if ev == "line":
                line_set.add(f.f_lineno)
            return _line_tracer

        code_cache[code] = _line_tracer
        line_set.add(frame.f_lineno)
        return _line_tracer

    prev_sys_trace = sys.gettrace()
    threading.settrace(_fast_pkg_tracer)
    sys.settrace(_fast_pkg_tracer)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            suite = suite_loader()
            runner = unittest.TextTestRunner(verbosity=2 if verbose_tests else 1)
            result = runner.run(suite)
    finally:
        sys.settrace(prev_sys_trace)
        threading.settrace(None)

    return result, real_buckets


def _build_stdlib_metrics(hits_by_realpath: dict[str, set[int]]) -> dict[str, ModuleMetrics]:
    metrics: dict[str, ModuleMetrics] = {}
    for py_path in sorted(PKG_DIR.glob("*.py")):
        exec_lines, _ = _ast_executable_lines(py_path)
        hits = hits_by_realpath.get(os.path.realpath(str(py_path)), set())
        covered = len(exec_lines & hits)
        metrics[py_path.stem] = ModuleMetrics(
            name=py_path.stem,
            covered_stmts=covered,
            total_stmts=len(exec_lines),
            covered_branches=None,
            total_branches=None,
        )
    return metrics


def _run_stdlib_trace_worker(
    modules: list[str],
    out_json: Path,
    *,
    verbose_tests: bool = False,
) -> int:
    cwd_str = os.getcwd()
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)
    result, real_buckets = _trace_and_run_unittest(
        lambda: unittest.defaultTestLoader.loadTestsFromNames(modules),
        verbose_tests=verbose_tests,
    )
    if not result.wasSuccessful():
        return 1
    payload = {real_key: sorted(lines) for real_key, lines in real_buckets.items() if lines}
    tmp_out = out_json.with_suffix(out_json.suffix + ".tmp")
    tmp_out.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_out, out_json)
    return 0


def _run_stdlib_trace_mode(
    *,
    jobs: int,
    verbose_tests: bool = False,
    tests_dir: Path = TESTS_DIR,
) -> dict[str, ModuleMetrics]:
    if jobs <= 1:
        t0 = time.monotonic()
        result, real_buckets = _trace_and_run_unittest(
            lambda: unittest.defaultTestLoader.discover(str(tests_dir)),
            verbose_tests=verbose_tests,
        )
        elapsed = time.monotonic() - t0
        if not result.wasSuccessful():
            raise SystemExit(1)
        print(
            _format_run_summary(
                total_tests=result.testsRun,
                total_skipped=len(result.skipped),
                workers=1,
                elapsed_sec=elapsed,
                status="OK",
            )
        )
        return _build_stdlib_metrics(real_buckets)

    cwd = tests_dir.parent
    extra_pp = [cwd] if cwd != REPO_ROOT else None
    env = _build_subprocess_env(extra_pythonpath=extra_pp)
    modules = discover_test_modules(tests_dir)
    batches = plan_test_batches(modules, jobs)
    script_path = str(Path(__file__).resolve())

    with tempfile.TemporaryDirectory(prefix="avi-trace-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_files = [tmp_path / f"trace_{idx}.json" for idx in range(len(batches))]

        def _build_trace_cmd(idx: int, mods: list[str]) -> list[str]:
            cmd = [
                sys.executable,
                "-W",
                "error::ResourceWarning",
                script_path,
                "--_stdlib-trace-worker-out",
                str(out_files[idx]),
            ]
            if verbose_tests:
                cmd.append("-v")
            cmd.append("--_worker-modules")
            cmd.extend(mods)
            return cmd

        _run_parallel_batches(
            batches,
            jobs=jobs,
            cmd_builder=_build_trace_cmd,
            env=env,
            cwd=cwd,
            verbose_tests=verbose_tests,
        )

        merged_hits: dict[str, set[int]] = {}
        for out_json in out_files:
            if not out_json.is_file():
                sys.stderr.write(f"ERROR: missing stdlib-trace worker output {out_json}\n")
                raise SystemExit(2)
            part = json.loads(out_json.read_text(encoding="utf-8"))
            if not isinstance(part, dict):
                sys.stderr.write(f"ERROR: malformed stdlib-trace worker output {out_json}\n")
                raise SystemExit(2)
            for real_key, lines in part.items():
                merged_hits.setdefault(real_key, set()).update(int(ln) for ln in lines)

    return _build_stdlib_metrics(merged_hits)


def _format_pct(val: float | None) -> str:
    return f"{val:6.2f}%" if val is not None else "   n/a "


def _format_ratio(cov: int | None, tot: int | None) -> str:
    if cov is None or tot is None:
        return "        n/a"
    return f"{cov:5d}/{tot:<5d}"


def _print_and_evaluate(
    metrics: dict[str, ModuleMetrics],
    *,
    has_branch: bool,
    no_cover_count: int,
    no_cover_violations: list[str],
) -> list[str]:
    failures: list[str] = []
    failures.extend(_verify_module_partition(set(metrics.keys())))
    failures.extend(no_cover_violations)

    mode_label = (
        "coverage.py --branch (independent Statement % + Pure Branch %)"
        if has_branch
        else "stdlib settrace + ast (Statement % fast-check; install 'coverage' for Pure Branch %)"
    )
    print(f"\n=== agent-voice-input Tiered Coverage Report [{mode_label}] ===")
    header = (
        f"{'Module / Tier':<28} | {'Stmts':>11} | {'Stmt %':>7} | "
        f"{'Branches':>11} | {'Pure Br %':>9} | {'Gate'}"
    )
    sep = "-" * len(header)
    print(sep)
    print(header)
    print(sep)

    tiers = (
        ("Tier 1 (Pure Core)", TIER_1_MODULES, TIER_1_MIN_STMT_PCT, TIER_1_MIN_BRANCH_PCT, True),
        ("Tier 2 (Concurrency & I/O)", TIER_2_MODULES, TIER_2_MIN_STMT_PCT, TIER_2_MIN_BRANCH_PCT, False),
        ("Tier 3 (Platform & Cloud)", TIER_3_MODULES, None, None, False),
    )

    all_items: list[ModuleMetrics] = []
    for tier_title, mod_names, min_stmt, min_br, enforce_per_module in tiers:
        tier_items = [metrics[m] for m in mod_names if m in metrics]
        all_items.extend(tier_items)
        for m in tier_items:
            mod_ok = True
            if enforce_per_module and min_stmt is not None:
                if m.stmt_pct + 1e-9 < min_stmt:
                    mod_ok = False
                    failures.append(
                        f"Tier 1 module {m.name}.py statement coverage {m.stmt_pct:.2f}% < {min_stmt:.1f}%"
                    )
                if has_branch and min_br is not None and (m.branch_pct or 0.0) + 1e-9 < min_br:
                    mod_ok = False
                    failures.append(
                        f"Tier 1 module {m.name}.py pure branch coverage {m.branch_pct:.2f}% < {min_br:.1f}%"
                    )
            gate_str = ("PASS" if mod_ok else "FAIL") if enforce_per_module else "-"
            print(
                f"  {m.name + '.py':<26} | {_format_ratio(m.covered_stmts, m.total_stmts)} | "
                f"{_format_pct(m.stmt_pct)} | {_format_ratio(m.covered_branches, m.total_branches)} | "
                f"{_format_pct(m.branch_pct):>9} | {gate_str}"
            )

        agg = _aggregate_metrics(tier_title, tier_items)
        tier_ok = True
        if min_stmt is not None and agg.stmt_pct + 1e-9 < min_stmt:
            tier_ok = False
            failures.append(
                f"{tier_title} aggregate statement coverage {agg.stmt_pct:.2f}% < {min_stmt:.1f}%"
            )
        if has_branch and min_br is not None and (agg.branch_pct or 0.0) + 1e-9 < min_br:
            tier_ok = False
            failures.append(
                f"{tier_title} aggregate pure branch coverage {agg.branch_pct:.2f}% < {min_br:.1f}%"
            )
        tier_gate = (
            f"{'PASS' if tier_ok else 'FAIL'} (>={min_stmt:.0f}%/{min_br:.0f}%)"
            if min_stmt is not None and min_br is not None
            else "info (CI multi-OS)"
        )
        print(
            f"> {tier_title:<26} | {_format_ratio(agg.covered_stmts, agg.total_stmts)} | "
            f"{_format_pct(agg.stmt_pct)} | {_format_ratio(agg.covered_branches, agg.total_branches)} | "
            f"{_format_pct(agg.branch_pct):>9} | {tier_gate}"
        )
        print(sep)

    total_agg = _aggregate_metrics("Repository Total", all_items)
    total_ok = True
    if total_agg.stmt_pct + 1e-9 < TOTAL_MIN_STMT_PCT:
        total_ok = False
        failures.append(
            f"Repository total statement coverage {total_agg.stmt_pct:.2f}% < {TOTAL_MIN_STMT_PCT:.1f}%"
        )
    if has_branch and (total_agg.branch_pct or 0.0) + 1e-9 < TOTAL_MIN_BRANCH_PCT:
        total_ok = False
        failures.append(
            f"Repository total pure branch coverage {total_agg.branch_pct:.2f}% < {TOTAL_MIN_BRANCH_PCT:.1f}%"
        )
    print(
        f"* {'Repository Total':<26} | {_format_ratio(total_agg.covered_stmts, total_agg.total_stmts)} | "
        f"{_format_pct(total_agg.stmt_pct)} | {_format_ratio(total_agg.covered_branches, total_agg.total_branches)} | "
        f"{_format_pct(total_agg.branch_pct):>9} | "
        f"{'PASS' if total_ok else 'FAIL'} (>={TOTAL_MIN_STMT_PCT:.0f}%/{TOTAL_MIN_BRANCH_PCT:.0f}%)"
    )
    print(sep)
    hygiene_status = "PASS" if not no_cover_violations else f"FAIL ({len(no_cover_violations)} missing reason)"
    print(f"Pragma 'no cover' annotations in src/: {no_cover_count} ({hygiene_status})")
    if not has_branch:
        print(
            "Tip: run inside an isolated venv with `pip install coverage` to verify Pure Branch % gates."
        )
    return failures


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run unit tests (in parallel by default) and enforce tiered statement & pure-branch coverage gates."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--stdlib-trace",
        action="store_true",
        help="Force zero-dependency stdlib trace + AST statement coverage mode.",
    )
    mode_group.add_argument(
        "--require-branch",
        action="store_true",
        help="Require third-party 'coverage' package so Pure Branch %% gates are strictly enforced.",
    )
    mode_group.add_argument(
        "--no-coverage",
        action="store_true",
        help="Run unit tests only (strict ResourceWarning, zero third-party deps) without coverage collection.",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help=f"Number of parallel worker subprocesses (default: {DEFAULT_JOBS}; pass 1 for serial execution).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Pass -v to unittest runner.",
    )
    # Internal worker arguments for parallel --stdlib-trace subprocesses.
    parser.add_argument("--_stdlib-trace-worker-out", default="", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-modules", nargs="*", default=[], help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args._stdlib_trace_worker_out:
        if not args._worker_modules:
            sys.stderr.write("ERROR: internal worker invoked without --_worker-modules.\n")
            return 2
        return _run_stdlib_trace_worker(
            list(args._worker_modules),
            Path(args._stdlib_trace_worker_out),
            verbose_tests=args.verbose,
        )

    if args.jobs < 1:
        parser.error("--jobs must be >= 1")

    if args.no_coverage:
        return _run_no_coverage_mode(jobs=args.jobs, verbose_tests=args.verbose)

    has_cov_pkg = importlib.util.find_spec("coverage") is not None
    if args.require_branch and not has_cov_pkg:
        sys.stderr.write(
            "ERROR: --require-branch specified, but 'coverage' package is not installed in "
            f"{sys.executable}.\n"
        )
        return 2

    use_branch_mode = has_cov_pkg and not args.stdlib_trace
    no_cover_count, no_cover_violations = check_pragma_no_cover_hygiene()

    if use_branch_mode:
        metrics = _run_coverage_py_mode(jobs=args.jobs, verbose_tests=args.verbose)
    else:
        metrics = _run_stdlib_trace_mode(jobs=args.jobs, verbose_tests=args.verbose)

    failures = _print_and_evaluate(
        metrics,
        has_branch=use_branch_mode,
        no_cover_count=no_cover_count,
        no_cover_violations=no_cover_violations,
    )
    if failures:
        sys.stderr.write("\nCoverage gate failed:\n")
        for item in failures:
            sys.stderr.write(f"  - {item}\n")
        return 1

    print("\nAll coverage and hygiene gates PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
