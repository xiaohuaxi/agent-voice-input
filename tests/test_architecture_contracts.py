"""Architectural contract guards: module DAG, mock.patch liveness, HUD parity, providers, and terminals."""
from __future__ import annotations

import ast
import builtins
import dis
import importlib
import inspect
import os
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
PKG_DIR = SRC_DIR / "agent_voice_input"
TESTS_DIR = REPO_ROOT / "tests"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import hud as hud_mod  # noqa: E402
from agent_voice_input.platform_macos import read_mac_shim_source  # noqa: E402
from agent_voice_input.platform_wsl import read_win_shim_source  # noqa: E402
from agent_voice_input.app_scope import (  # noqa: E402
    DEDICATED_SSH_CLIENT_PATTERNS,
    LINUX_NO_CTRL_SHIFT_V_TERMINALS,
    LINUX_ONLY_TERMINALS,
    LINUX_TERMINALS,
    MACOS_TERMINAL_BUNDLE_IDS,
    MACOS_TERMINALS,
    WINDOWS_CTRL_SHIFT_V_PROCS,
    WINDOWS_SHIFT_INSERT_PROCS,
    WINDOWS_TERMINALS,
    is_linux_terminal_window,
    is_windows_terminal_process,
    resolve_windows_paste_chord,
)
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.asr_providers import create_asr_provider  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    ASR_AUTO_PRIORITY,
    CREDENTIAL_ENV_ORDER,
    DEFAULT_ASR_BASE_URLS,
    DEFAULT_ASR_MODELS,
    DEFAULT_REFINER_BASE_URLS,
    DEFAULT_REFINER_MODELS,
    REFINER_AUTO_PRIORITY,
    VALID_ASR_PROVIDERS,
    VALID_REFINER_PROVIDERS,
    AsrConfig,
    Config,
    RefinerConfig,
    resolve_credentials,
)
from agent_voice_input.refiner import create_refiner  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, NoopRefiner  # noqa: E402

# Python 3.10 does not list Python 3.11+ ``tomllib`` in ``sys.stdlib_module_names``.
_ALLOWED_STDLIB_MODULES: frozenset[str] = frozenset(
    set(sys.stdlib_module_names) | {"__future__", "tomllib"}
)

MACOS_ONLY_TERMINALS: frozenset[str] = frozenset(
    {"terminal", "终端", "iterm2", "iterm"}
)
WINDOWS_ONLY_TERMINALS: frozenset[str] = frozenset(
    {"windowsterminal", "openconsole", "mintty", "conhost", "putty"}
)
_PENDING_WINDOWS_TERMINAL_PARITY: frozenset[str] = frozenset()


def _parse_package_asts() -> dict[str, ast.Module]:
    trees: dict[str, ast.Module] = {}
    for py_path in sorted(PKG_DIR.glob("*.py")):
        trees[py_path.stem] = ast.parse(
            py_path.read_text(encoding="utf-8"), filename=str(py_path)
        )
    return trees


def _load_coverage_tier_modules() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    cov_script = REPO_ROOT / "scripts" / "check_coverage.py"
    tree = ast.parse(cov_script.read_text(encoding="utf-8"), filename=str(cov_script))
    tier_names = ("TIER_1_MODULES", "TIER_2_MODULES", "TIER_3_MODULES")
    found: dict[str, tuple[str, ...]] = {}
    for stmt in tree.body:
        target_name: str | None = None
        value_node: ast.AST | None = None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_name = stmt.target.id
            value_node = stmt.value
        elif (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
            value_node = stmt.value
        if target_name in tier_names and value_node is not None:
            raw = ast.literal_eval(value_node)
            found[target_name] = tuple(str(item) for item in raw)
    missing = [name for name in tier_names if name not in found]
    if missing:
        raise AssertionError(f"Missing coverage tier definitions in {cov_script}: {missing}")
    return found["TIER_1_MODULES"], found["TIER_2_MODULES"], found["TIER_3_MODULES"]


def _collect_compiled_runtime_loads(
    src: str, filename: str = "<mem>"
) -> tuple[set[str], set[str]]:
    """Return ``(loaded_module_globals, loaded_dotted_attrs)`` from compiled function/method bytecode.

    Uses CPython's own symbol-table compiler (``LOAD_GLOBAL`` + consecutive ``LOAD_ATTR``/``LOAD_METHOD``)
    inside runtime callables/lambdas/comprehensions, while skipping module top-level and ``class`` body
    code objects executed at import time. This handles nested ``def``, ``global``, ``nonlocal``,
    parameter shadowing, and import-time default arguments with 100% Python language fidelity.
    """
    top_code = compile(src, filename, "exec")
    names: set[str] = set()
    dotted: set[str] = set()

    def _is_class_body(code_obj: types.CodeType) -> bool:
        return "__qualname__" in code_obj.co_names and "__module__" in code_obj.co_names

    def _walk(code_obj: types.CodeType, *, is_runtime_fn: bool) -> None:
        if is_runtime_fn:
            chain: list[str] = []
            for instr in dis.get_instructions(code_obj):
                op = instr.opname
                if op == "LOAD_GLOBAL":
                    sym = str(instr.argval)
                    names.add(sym)
                    chain = [sym]
                elif op in ("LOAD_ATTR", "LOAD_METHOD") and chain:
                    chain.append(str(instr.argval))
                    dotted.add(".".join(chain))
                elif op not in ("EXTENDED_ARG", "NOP"):
                    chain = []
        for const in code_obj.co_consts:
            if isinstance(const, types.CodeType):
                _walk(const, is_runtime_fn=not _is_class_body(const))

    _walk(top_code, is_runtime_fn=False)
    return names, dotted


_POSIX_ONLY_OS_ATTRS: frozenset[str] = frozenset(
    {"getuid", "geteuid", "fchmod", "killpg"}
)


def _minimal_python_subprocess_env(**extra: str) -> dict[str, str]:
    env: dict[str, str] = {"PYTHONPATH": str(SRC_DIR)}
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"):
            val = os.environ.get(key)
            if val:
                env[key] = val
    env.update(extra)
    return env


def _verify_module_patch_chain(
    *,
    mod_obj: types.ModuleType | None,
    fn_names: set[str],
    fn_dotted: set[str],
    attr_parts: list[str],
) -> str | None:
    """Return violation reason when ``attr_parts`` is missing or dangling in ``mod_obj`` / AST."""
    if not attr_parts:
        return "empty attribute chain"
    top_attr = attr_parts[0]
    if mod_obj is not None:
        cur: object = mod_obj
        for seg in attr_parts:
            if os.name == "nt" and cur is os and seg in _POSIX_ONLY_OS_ATTRS:
                break
            if not hasattr(cur, seg):
                return f"attribute segment {seg!r} does not exist at runtime"
            cur = getattr(cur, seg)

    if len(attr_parts) == 1:
        if top_attr not in fn_names:
            return (
                f"{top_attr!r} is never read inside any function/method body "
                "(dangling re-export, unused constant, or import-time default arg)"
            )
        return None

    first_obj = getattr(mod_obj, top_attr, None) if mod_obj is not None else None
    if isinstance(first_obj, types.ModuleType):
        full_dotted = ".".join(attr_parts)
        if full_dotted not in fn_dotted:
            return (
                f"submodule attribute {full_dotted!r} is never read inside any "
                "function/method body of this module"
            )
    return None


class TestModuleImportDagAndProbeIsolation(unittest.TestCase):
    def test_intra_package_imports_form_strict_dag(self) -> None:
        trees = _parse_package_asts()
        known_modules = set(trees.keys())
        tier1_list, tier2_list, tier3_list = _load_coverage_tier_modules()
        all_tier_entries = (*tier1_list, *tier2_list, *tier3_list)
        self.assertEqual(
            len(all_tier_entries),
            len(set(all_tier_entries)),
            "Duplicate module entries found across scripts/check_coverage.py Tier 1/2/3",
        )
        self.assertEqual(
            known_modules,
            set(all_tier_entries),
            "Package modules must exactly match scripts/check_coverage.py Tier 1/2/3 union",
        )
        self.assertTrue(
            {"__init__", "_entry", "cli", "daemon", "cancel", "_remote_probe", "linux_env", "config_toml"}.issubset(
                known_modules
            ),
            "Critical entrypoints and zero-dependency leaf modules must exist",
        )
        init_defined_symbols = {
            t.id
            for stmt in trees["__init__"].body
            if isinstance(stmt, ast.Assign)
            for t in stmt.targets
            if isinstance(t, ast.Name)
        }

        edges: dict[str, set[str]] = {m: set() for m in known_modules}
        unknown_targets: list[str] = []
        has_vendor_pkg = (PKG_DIR / "_vendor" / "__init__.py").is_file()

        for mod_name, tree in trees.items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        if parts[0] == "agent_voice_input" and len(parts) >= 2:
                            target = parts[1]
                            if target == "_vendor" and has_vendor_pkg:
                                continue
                            if target not in known_modules:
                                unknown_targets.append(f"{mod_name}: {alias.name}")
                            elif target != mod_name:
                                edges[mod_name].add(target)
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if node.level > 1:
                            unknown_targets.append(
                                f"{mod_name}: parent-relative import level={node.level}"
                            )
                            continue
                        if node.module:
                            target = node.module.split(".")[0]
                            if target == "_vendor" and has_vendor_pkg:
                                continue
                            if target not in known_modules:
                                unknown_targets.append(f"{mod_name}: .{node.module}")
                            elif target != mod_name:
                                edges[mod_name].add(target)
                        else:
                            for alias in node.names:
                                if alias.name == "_vendor" and has_vendor_pkg:
                                    continue
                                if alias.name in known_modules:
                                    if alias.name != mod_name:
                                        edges[mod_name].add(alias.name)
                                elif alias.name in init_defined_symbols:
                                    if mod_name != "__init__":
                                        edges[mod_name].add("__init__")
                                else:
                                    unknown_targets.append(f"{mod_name}: from . import {alias.name}")
                    elif node.module:
                        parts = node.module.split(".")
                        if parts[0] == "agent_voice_input":
                            if len(parts) >= 2:
                                target = parts[1]
                                if target == "_vendor" and has_vendor_pkg:
                                    continue
                                if target not in known_modules:
                                    unknown_targets.append(f"{mod_name}: {node.module}")
                                elif target != mod_name:
                                    edges[mod_name].add(target)
                            else:
                                for alias in node.names:
                                    if alias.name in known_modules and alias.name != mod_name:
                                        edges[mod_name].add(alias.name)

        self.assertEqual(unknown_targets, [], f"Unknown intra-package imports: {unknown_targets}")

        # 3-color DFS cycle detection across BOTH top-level and lazy function-level imports.
        color: dict[str, int] = {m: 0 for m in known_modules}  # 0=unvisited, 1=visiting, 2=done
        stack: list[str] = []
        cycles: list[list[str]] = []

        def _dfs(u: str) -> None:
            color[u] = 1
            stack.append(u)
            for v in sorted(edges[u]):
                if color[v] == 1:
                    idx = stack.index(v)
                    cycles.append(stack[idx:] + [v])
                elif color[v] == 0:
                    _dfs(v)
            stack.pop()
            color[u] = 2

        for mod_name in sorted(known_modules):
            if color[mod_name] == 0:
                _dfs(mod_name)

        self.assertEqual(cycles, [], f"Circular module dependencies detected: {cycles}")
        self.assertEqual(
            edges["cancel"],
            set(),
            "cancel.py must have zero intra-package dependencies",
        )
        self.assertEqual(
            edges["_remote_probe"],
            set(),
            "_remote_probe.py must have zero intra-package dependencies",
        )
        self.assertEqual(
            edges["linux_env"],
            set(),
            "linux_env.py must have zero intra-package dependencies",
        )
        self.assertEqual(
            edges["config_toml"],
            set(),
            "config_toml.py must have zero intra-package dependencies",
        )
        for mod_name in (
            "refiner_core",
            "refiner_agy",
            "refiner_codex_cli",
            "refiner_responses",
            "refiner",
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
            "session_model",
            "session_discovery",
            "session_registry",
            "session_ctx",
            "workspace_ctx",
            "workspace_agy",
            "workspace_codex",
            "workspace_claude",
            "workspace_grokbot",
        ):
            if mod_name in edges:
                for forbidden_asr_mod in ("asr_base", "asr_doubao", "asr_providers"):
                    self.assertNotIn(
                        forbidden_asr_mod,
                        edges[mod_name],
                        f"{mod_name}.py must not import {forbidden_asr_mod}; use http_transport or llm_common",
                    )
        for mod_name in (
            "workspace_ctx",
            "workspace_agy",
            "workspace_codex",
            "workspace_claude",
            "workspace_grokbot",
        ):
            for forbidden_ws_dep in (
                "refiner_core",
                "refiner_agy",
                "refiner_codex_cli",
                "refiner_responses",
                "refiner",
                "daemon",
                "daemon_pipeline",
                "control_ipc",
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
            ):
                self.assertNotIn(
                    forbidden_ws_dep,
                    edges[mod_name],
                    f"{mod_name}.py must not import {forbidden_ws_dep}",
                )
        for adapter_mod in ("workspace_agy", "workspace_codex", "workspace_claude", "workspace_grokbot"):
            self.assertNotIn(
                adapter_mod,
                edges["workspace_ctx"],
                f"workspace_ctx.py must not import {adapter_mod}",
            )
            for peer_mod in ("workspace_agy", "workspace_codex", "workspace_claude", "workspace_grokbot"):
                if peer_mod != adapter_mod:
                    self.assertNotIn(
                        peer_mod,
                        edges[adapter_mod],
                        f"{adapter_mod}.py must not import sibling adapter {peer_mod}",
                    )
        self.assertNotIn(
            "asr_doubao",
            edges["asr_base"],
            "asr_base.py must not import asr_doubao",
        )
        self.assertNotIn(
            "asr_providers",
            edges["asr_base"],
            "asr_base.py must not import asr_providers",
        )
        self.assertNotIn(
            "asr_providers",
            edges["asr_doubao"],
            "asr_doubao.py must not import asr_providers",
        )
        for forbidden_ref_mod in ("refiner_agy", "refiner_codex_cli", "refiner_responses", "refiner"):
            self.assertNotIn(
                forbidden_ref_mod,
                edges["refiner_core"],
                f"refiner_core.py must not import {forbidden_ref_mod}",
            )
        for forbidden_ref_mod in ("refiner_codex_cli", "refiner_responses", "refiner"):
            self.assertNotIn(
                forbidden_ref_mod,
                edges["refiner_agy"],
                f"refiner_agy.py must not import {forbidden_ref_mod}",
            )
        for forbidden_ref_mod in ("refiner_agy", "refiner_responses", "refiner"):
            self.assertNotIn(
                forbidden_ref_mod,
                edges["refiner_codex_cli"],
                f"refiner_codex_cli.py must not import {forbidden_ref_mod}",
            )
        for forbidden_ref_mod in ("refiner_agy", "refiner_codex_cli", "refiner"):
            self.assertNotIn(
                forbidden_ref_mod,
                edges["refiner_responses"],
                f"refiner_responses.py must not import {forbidden_ref_mod}",
            )
        for mod_name in (
            "platform_win_shim",
            "platform_windows",
            "platform_macos",
            "platform_linux",
            "linux_hotkeys_common",
            "linux_hotkeys_gnome",
            "linux_hotkeys_kde",
            "linux_hotkeys",
            "refiner_core",
            "refiner_agy",
            "refiner_codex_cli",
            "refiner_responses",
            "refiner",
            "platform_common",
            "ffmpeg_recorder",
        ):
            self.assertNotIn(
                "platform_wsl",
                edges[mod_name],
                f"{mod_name}.py must not import platform_wsl; use platform_common",
            )
        self.assertNotIn(
            "ffmpeg_recorder",
            edges["platform_win_shim"],
            "platform_win_shim.py must not import ffmpeg_recorder; use platform_common",
        )
        for mod_name in sorted(known_modules - {"platform_wsl", "platform_windows"}):
            self.assertNotIn(
                "platform_win_shim",
                edges[mod_name],
                f"{mod_name}.py must not import platform_win_shim (Windows-only shared bridge base)",
            )
        self.assertNotIn(
            "ffmpeg_recorder",
            edges["platform_common"],
            "platform_common.py must not import ffmpeg_recorder",
        )
        for mod_name in ("platform_common", "ffmpeg_recorder"):
            for forbidden_plat_dep in (
                "platform_win_shim",
                "platform_windows",
                "platform_macos",
                "platform_linux",
                "linux_hotkeys_common",
                "linux_hotkeys_gnome",
                "linux_hotkeys_kde",
                "linux_hotkeys",
                "refiner_core",
                "refiner_agy",
                "refiner_codex_cli",
                "refiner_responses",
                "refiner",
                "daemon",
                "daemon_pipeline",
                "control_ipc",
                "session_model",
                "session_discovery",
                "session_registry",
                "session_ctx",
                "workspace_ctx",
                "workspace_agy",
                "workspace_codex",
                "workspace_claude",
                "workspace_grokbot",
            ):
                self.assertNotIn(
                    forbidden_plat_dep,
                    edges[mod_name],
                    f"{mod_name}.py must not import {forbidden_plat_dep}",
                )
        for mod_name in (
            "platform_linux",
            "linux_hotkeys_common",
            "linux_hotkeys_gnome",
            "linux_hotkeys_kde",
            "linux_hotkeys",
        ):
            self.assertNotIn(
                "platform_macos",
                edges[mod_name],
                f"{mod_name}.py must not import platform_macos; use platform_common or _tmux",
            )
        for forbidden_cli_mod in ("cli_ping", "cli_hotwords", "cli_doctor", "cli_setup", "cli_service", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_common"],
                f"cli_common.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_hotwords", "cli_doctor", "cli_setup", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_ping"],
                f"cli_ping.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_ping", "cli_doctor", "cli_setup", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_hotwords"],
                f"cli_hotwords.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_hotwords", "cli_setup", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_doctor"],
                f"cli_doctor.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_ping", "cli_hotwords", "cli_doctor", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_setup"],
                f"cli_setup.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_ping", "cli_hotwords", "cli_doctor", "cli_setup", "cli_run", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_service"],
                f"cli_service.py must not import {forbidden_cli_mod}",
            )
        for forbidden_cli_mod in ("cli_hotwords", "cli_doctor", "cli_setup", "cli"):
            self.assertNotIn(
                forbidden_cli_mod,
                edges["cli_run"],
                f"cli_run.py must not import {forbidden_cli_mod}",
            )

        for mod_name in (
            "session_model",
            "session_discovery",
            "session_registry",
            "session_ctx",
        ):
            for forbidden_sess_dep in (
                "refiner_core",
                "refiner_agy",
                "refiner_codex_cli",
                "refiner_responses",
                "refiner",
                "daemon",
                "daemon_pipeline",
                "control_ipc",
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
                "cli_common",
                "cli_ping",
                "cli_hotwords",
                "cli_doctor",
                "cli_setup",
                "cli_run",
                "cli",
            ):
                self.assertNotIn(
                    forbidden_sess_dep,
                    edges[mod_name],
                    f"{mod_name}.py must not import {forbidden_sess_dep}",
                )
        for forbidden_sm_dep in ("session_discovery", "session_registry", "session_ctx"):
            self.assertNotIn(
                forbidden_sm_dep,
                edges["session_model"],
                f"session_model.py must not import {forbidden_sm_dep}",
            )
        for forbidden_sd_dep in ("session_registry", "session_ctx"):
            self.assertNotIn(
                forbidden_sd_dep,
                edges["session_discovery"],
                f"session_discovery.py must not import {forbidden_sd_dep}",
            )
        self.assertEqual(
            edges["http_retry"],
            {"cancel"},
            "http_retry.py must depend solely on cancel.py (zero dependency on http_transport.py)",
        )
        self.assertNotIn(
            "http_retry",
            edges["http_transport"],
            "http_transport.py must not import http_retry (parallel layers)",
        )
        self.assertEqual(
            edges["remote_foreground"],
            {"app_scope"},
            "remote_foreground.py must depend solely on app_scope.py (zero dependency on remote_ssh/_remote_probe)",
        )
        self.assertNotIn(
            "remote_foreground",
            edges["remote_ssh"],
            "remote_ssh.py must not import remote_foreground (parallel layers)",
        )
        self.assertNotIn(
            "remote_ssh",
            edges["session_model"],
            "session_model.py must not import remote_ssh (avoid _remote_probe.py disk read on import)",
        )
        self.assertNotIn(
            "session_ctx",
            edges["session_registry"],
            "session_registry.py must not import session_ctx",
        )
        for forbidden_hw_dep in ("hotwords_budget", "hotwords_edit"):
            self.assertNotIn(
                forbidden_hw_dep,
                edges["hotwords"],
                f"hotwords.py must not import {forbidden_hw_dep}",
            )
        self.assertEqual(
            edges["hotwords_budget"],
            {"config", "hotwords"},
            "hotwords_budget.py must depend solely on config.py and hotwords.py",
        )
        self.assertEqual(
            edges["_os_compat"],
            set(),
            "_os_compat.py (Layer 4) must have zero intra-package dependencies",
        )
        self.assertEqual(
            edges["local_cli"],
            {"_os_compat"},
            "local_cli.py must depend solely on _os_compat.py",
        )
        self.assertEqual(
            edges["_shim_transport"],
            {"cancel"},
            "_shim_transport.py must depend solely on cancel.py",
        )
        self.assertEqual(
            edges["hotwords_edit"],
            {"_os_compat", "config", "hotwords"},
            "hotwords_edit.py must depend solely on _os_compat.py, config.py, and hotwords.py",
        )
        self.assertEqual(
            edges["linux_hotkeys_common"],
            set(),
            "linux_hotkeys_common.py must have zero intra-package dependencies",
        )
        self.assertEqual(
            edges["linux_hotkeys_gnome"],
            {"config", "linux_env", "linux_hotkeys_common"},
            "linux_hotkeys_gnome.py must depend solely on config, linux_env, and linux_hotkeys_common (no KDE/dispatcher dep)",
        )
        self.assertEqual(
            edges["linux_hotkeys_kde"],
            {"config", "linux_env", "linux_hotkeys_common"},
            "linux_hotkeys_kde.py must depend solely on config, linux_env, and linux_hotkeys_common (no GNOME/dispatcher dep)",
        )
        self.assertEqual(
            edges["linux_hotkeys"],
            {"linux_env", "linux_hotkeys_common", "linux_hotkeys_gnome", "linux_hotkeys_kde"},
            "linux_hotkeys.py must stay a thin dispatcher over linux_env and linux_hotkeys_{common,gnome,kde}",
        )

    def test_session_ctx_and_remote_probe_have_zero_duplicate_top_level_definitions(self) -> None:
        trees = _parse_package_asts()
        probe_tree = trees["_remote_probe"]
        session_mods = ("session_model", "session_discovery", "session_registry", "session_ctx")

        def _callable_names(tree: ast.Module) -> set[str]:
            return {
                n.name
                for n in tree.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }

        def _assigned_names(tree: ast.Module) -> set[str]:
            out: set[str] = set()
            for stmt in tree.body:
                if isinstance(stmt, ast.Assign):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name):
                            out.add(t.id)
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    out.add(stmt.target.id)
            return out

        probe_callables = _callable_names(probe_tree)
        probe_assigned = _assigned_names(probe_tree)
        seen_defs: dict[str, str] = {}
        for mod_name in session_mods:
            mod_tree = trees[mod_name]
            mod_callables = _callable_names(mod_tree)
            mod_assigned = _assigned_names(mod_tree)
            self.assertEqual(
                sorted(mod_callables & probe_callables),
                [],
                f"Duplicate functions/classes re-introduced between {mod_name}.py and _remote_probe.py; "
                "import shared pure helpers from ._remote_probe instead of copy-pasting.",
            )
            self.assertEqual(
                sorted(mod_assigned & probe_assigned),
                [],
                f"Duplicate top-level constants re-introduced between {mod_name}.py and _remote_probe.py",
            )
            for sym in sorted(mod_callables | mod_assigned):
                self.assertNotIn(
                    sym,
                    seen_defs,
                    f"Duplicate top-level definition {sym!r} across {seen_defs.get(sym)}.py and {mod_name}.py",
                )
                seen_defs[sym] = mod_name

    def test_zero_undefined_module_globals_in_compiled_bytecode(self) -> None:
        builtin_names = set(dir(builtins))
        missing_globals: list[str] = []

        def _walk_code(code_obj: types.CodeType, mod_name: str, mod_ns: set[str]) -> None:
            for instr in dis.get_instructions(code_obj):
                if instr.opname == "LOAD_GLOBAL":
                    sym = str(instr.argval)
                    if sym not in mod_ns and sym not in builtin_names:
                        missing_globals.append(
                            f"{mod_name}:{code_obj.co_name}@L{code_obj.co_firstlineno} -> {sym!r}"
                        )
            for const in code_obj.co_consts:
                if isinstance(const, types.CodeType):
                    _walk_code(const, mod_name, mod_ns)

        for py_path in sorted(PKG_DIR.glob("*.py")):
            stem = py_path.stem
            mod = importlib.import_module(
                "agent_voice_input" if stem == "__init__" else f"agent_voice_input.{stem}"
            )
            mod_symbols = {k for k in set(mod.__dict__.keys()) | set(dir(mod)) if hasattr(mod, k)}
            compiled = compile(py_path.read_text(encoding="utf-8"), str(py_path), "exec")
            _walk_code(compiled, stem, mod_symbols)

        self.assertEqual(
            missing_globals,
            [],
            "Undefined global symbol references in compiled bytecode:\n  "
            + "\n  ".join(missing_globals),
        )

    def test_all_exports_exist_on_every_package_module(self) -> None:
        dangling_exports: list[str] = []
        for py_path in sorted(PKG_DIR.glob("*.py")):
            stem = py_path.stem
            mod = importlib.import_module(
                "agent_voice_input" if stem == "__init__" else f"agent_voice_input.{stem}"
            )
            if "__all__" not in mod.__dict__:
                continue
            exported = mod.__dict__["__all__"]
            self.assertIsInstance(
                exported,
                (list, tuple),
                f"{stem}.__all__ must be a list or tuple",
            )
            for name in exported:
                if not isinstance(name, str) or not name:
                    dangling_exports.append(f"{stem}.__all__ contains invalid name {name!r}")
                    continue
                if not hasattr(mod, name):
                    dangling_exports.append(f"{stem}.{name}")
                else:
                    getattr(mod, name)

        self.assertEqual(
            dangling_exports,
            [],
            "Dangling __all__ entries found in package modules:\n  "
            + "\n  ".join(dangling_exports),
        )

    def test_remote_probe_and_package_use_stdlib_only(self) -> None:
        trees = _parse_package_asts()
        probe_tree = trees["_remote_probe"]
        probe_stdlib = set(sys.stdlib_module_names) | {"__future__"}

        for node in ast.walk(probe_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    self.assertIn(
                        root,
                        probe_stdlib,
                        f"_remote_probe.py must be standalone stdlib-only, got import {alias.name!r}",
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    f"_remote_probe.py must not use relative imports (line {node.lineno})",
                )
                root = (node.module or "").split(".")[0]
                self.assertIn(
                    root,
                    probe_stdlib,
                    f"_remote_probe.py must be standalone stdlib-only, got from {node.module!r}",
                )

        non_stdlib: list[str] = []
        for mod_name, tree in trees.items():
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root != "agent_voice_input" and root not in _ALLOWED_STDLIB_MODULES:
                            non_stdlib.append(f"{mod_name}:{node.lineno} import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    root = node.module.split(".")[0]
                    if root != "agent_voice_input" and root not in _ALLOWED_STDLIB_MODULES:
                        non_stdlib.append(f"{mod_name}:{node.lineno} from {node.module}")

        vendor_dir = PKG_DIR / "_vendor"
        if vendor_dir.is_dir():
            for py_path in sorted(vendor_dir.rglob("*.py")):
                if "__pycache__" in py_path.parts:
                    continue
                v_tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
                v_rel = py_path.relative_to(PKG_DIR).as_posix()
                for node in ast.walk(v_tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            root = alias.name.split(".")[0]
                            if root not in _ALLOWED_STDLIB_MODULES:
                                non_stdlib.append(f"{v_rel}:{node.lineno} import {alias.name}")
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        root = node.module.split(".")[0]
                        if root not in _ALLOWED_STDLIB_MODULES:
                            non_stdlib.append(f"{v_rel}:{node.lineno} from {node.module}")

        self.assertEqual(non_stdlib, [], f"Unexpected third-party runtime imports: {non_stdlib}")

    def test_cli_session_hook_fast_path_avoids_heavy_imports_and_no_kwarg_probe_shell(self) -> None:
        import subprocess

        code = (
            "import sys; "
            "from agent_voice_input.cli import main; "
            "sys.stdin = __import__('io').StringIO('{}'); "
            "rc = main(['session-hook', '--cli', 'claude', '--quiet']); "
            "assert rc == 0; "
            "heavy = [m for m in ('asr_base', 'asr_doubao', 'asr_providers', 'refiner_core', 'refiner_agy', 'refiner_codex_cli', 'refiner_responses', 'refiner', 'daemon', 'control_ipc', 'daemon_pipeline', 'http_retry', 'http_transport', "
            "'platform_common', 'ffmpeg_recorder', 'platform_wsl', 'platform_windows', 'platform_macos', 'platform_linux', "
            "'linux_hotkeys_common', 'linux_hotkeys_gnome', 'linux_hotkeys_kde', 'linux_hotkeys', 'audio_proc', 'hud', 'prompts', "
            "'workspace_ctx', 'workspace_agy', 'workspace_codex', 'workspace_claude', 'workspace_grokbot', "
            "'session_model', 'session_discovery', 'session_registry', 'session_ctx', "
            "'remote_foreground', 'remote_ssh', "
            "'hotwords', 'hotwords_budget', 'hotwords_edit', "
            "'cli_common', 'cli_ping', 'cli_hotwords', 'cli_doctor', 'cli_setup', 'cli_run') "
            "if f'agent_voice_input.{m}' in sys.modules]; "
            "assert not heavy, f'session-hook loaded heavy modules: {heavy}'"
        )
        p = subprocess.run(
            [sys.executable, "-c", code],
            env=_minimal_python_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr or p.stdout)

        patch_code = "\n".join(
            [
                "import io, sys",
                "from unittest.mock import patch",
                "import agent_voice_input.cli as cli",
                "assert not hasattr(cli, '_LAZY_CLI_CACHE')",
                "assert not hasattr(cli, '_LAZY_CLI_ATTR_NAMES')",
                "assert '__getattr__' not in cli.__dict__",
                "with patch('agent_voice_input.session_title.run_session_hook', return_value=37) as m_hook:",
                "    assert cli.main(['session-hook', '--cli', 'claude', '--quiet']) == 37",
                "    m_hook.assert_called_once_with(cli_mode='claude', quiet_stdout=True)",
                "with patch('agent_voice_input._remote_probe.run_probe', return_value={'ok': True}) as m_rp:",
                "    fake_in = io.TextIOWrapper(io.BytesIO(b'{}'))",
                "    fake_out = io.TextIOWrapper(io.BytesIO())",
                "    with patch.object(sys, 'stdin', fake_in), patch.object(sys, 'stdout', fake_out):",
                "        assert cli.main(['remote-ctx', '--raw-json']) == 0",
                "    m_rp.assert_called_once()",
            ]
        )
        p_patch = subprocess.run(
            [sys.executable, "-c", patch_code],
            env=_minimal_python_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(p_patch.returncode, 0, p_patch.stderr or p_patch.stdout)

        for py_path in sorted(PKG_DIR.glob("*.py")):
            src_txt = py_path.read_text(encoding="utf-8")
            self.assertNotIn(
                "_callable_accepts_kw",
                src_txt,
                f"{py_path.name} still references legacy _callable_accepts_kw shell",
            )
            self.assertNotIn(
                "_deliver_with_origin",
                src_txt,
                f"{py_path.name} still references legacy _deliver_with_origin reflection shim",
            )
            self.assertNotIn(
                "inspect.signature",
                src_txt,
                f"{py_path.name} still uses inspect.signature reflection compat shell",
            )

    def test_cli_session_hook_valid_payload_avoids_heavy_imports(self) -> None:
        import json
        import os
        import subprocess

        sid = "12345678-1234-4123-8123-123456789abc"
        with tempfile.TemporaryDirectory(prefix="avi-hook-lazy-") as td:
            td_path = Path(td)
            iso_home = td_path / "home"
            iso_avi_home = iso_home / ".agent-voice-input"
            iso_rt = td_path / "rt"
            iso_proj = iso_home / "demo-project"
            iso_proj.mkdir(parents=True, exist_ok=True)
            iso_tp = iso_home / f"{sid}.jsonl"
            iso_tp.write_text("", encoding="utf-8")

            payload = json.dumps(
                {
                    "session_id": sid,
                    "cwd": str(iso_proj),
                    "transcript_path": str(iso_tp),
                }
            )
            win_stub = (
                "import os; "
                "from agent_voice_input import session_title as _st; "
                "_st._find_ancestor_cli = lambda *a, **k: (os.getpid(), ['claude']); "
                "_st.write_osc2 = lambda *a, **k: True; "
                if os.name == "nt"
                else ""
            )
            code = (
                "import io, sys; "
                f"{win_stub}"
                "from agent_voice_input.cli import main; "
                f"sys.stdin = io.StringIO({payload!r}); "
                "rc = main(['session-hook', '--cli', 'claude', '--quiet']); "
                "assert rc == 0, f'unexpected rc={rc}'; "
                "heavy = [m for m in ("
                "'session_ctx', 'remote_ssh', 'daemon', 'control_ipc', 'daemon_pipeline', "
                "'asr_base', 'asr_doubao', 'asr_providers', "
                "'refiner_core', 'refiner_agy', 'refiner_codex_cli', 'refiner_responses', 'refiner', "
                "'http_retry', 'http_transport', 'llm_common', "
                "'platform_common', 'ffmpeg_recorder', 'platform_wsl', 'platform_windows', 'platform_macos', 'platform_linux', "
                "'linux_env', 'linux_hotkeys_common', 'linux_hotkeys_gnome', 'linux_hotkeys_kde', 'linux_hotkeys', "
                "'audio_proc', 'hud', 'prompts', "
                "'workspace_agy', 'workspace_codex', 'workspace_claude', 'workspace_grokbot', "
                "'hotwords', 'hotwords_budget', 'hotwords_edit', "
                "'cli_common', 'cli_ping', 'cli_hotwords', 'cli_doctor', 'cli_setup', 'cli_run', "
                "'archive', 'diag', 'context_sync', 'credentials', 'credentials_codex', 'credentials_agy'"
                ") if f'agent_voice_input.{m}' in sys.modules]; "
                "assert not heavy, f'valid session-hook payload loaded heavy modules: {heavy}'"
            )
            sub_env = _minimal_python_subprocess_env(
                HOME=str(iso_home),
                USERPROFILE=str(iso_home),
                LOCALAPPDATA=str(iso_home / "AppData" / "Local"),
                AGENT_VOICE_INPUT_HOME=str(iso_avi_home),
                AGENT_VOICE_INPUT_RUNTIME_DIR=str(iso_rt),
                PATH=os.environ.get("PATH", "/usr/bin:/bin"),
            )
            popen_kw: dict[str, object] = {"start_new_session": True} if os.name == "posix" else {}
            p = subprocess.run(
                [sys.executable, "-c", code],
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                **popen_kw,
            )
            self.assertEqual(p.returncode, 0, p.stderr or p.stdout)

            reg_file = iso_rt / "sessions" / f"claude-{sid[:8]}.json"
            self.assertTrue(
                reg_file.is_file(),
                f"expected session-hook to write isolated registry entry {reg_file}",
            )
            reg_data = json.loads(reg_file.read_text(encoding="utf-8"))
            self.assertEqual(reg_data.get("session_id"), sid)
            self.assertEqual(reg_data.get("cli"), "claude")
            self.assertEqual(reg_data.get("jsonl_path"), str(iso_tp))

    @unittest.skipIf(os.name == "nt", "POSIX-only: AF_UNIX fast-path socket and XDG runtime dir")
    def test_entry_fast_path_toggle_cancel_avoids_heavy_imports_and_matches_runtime_dir(self) -> None:
        import json
        import os
        import socket
        import subprocess
        import threading

        from agent_voice_input import _entry
        from agent_voice_input.config import get_runtime_dir

        # 1. Runtime directory resolution parity with config.get_runtime_dir across env matrix
        env_cases = [
            {"HOME": "/tmp/avi-home-1"},
            {"HOME": "/tmp/avi-home-2", "XDG_CACHE_HOME": "/tmp/avi-cache-2"},
            {"HOME": "/tmp/avi-home-3", "XDG_CACHE_HOME": "~/my-cache"},
            {"HOME": "/tmp/avi-home-4", "XDG_RUNTIME_DIR": "/run/user/1000"},
            {"HOME": "/tmp/avi-home-5", "XDG_RUNTIME_DIR": "relative/path"},
            {"HOME": "/tmp/avi-home-6", "AGENT_VOICE_INPUT_RUNTIME_DIR": "/tmp/explicit-rt"},
            {"HOME": "/tmp/avi-home-7", "AGENT_VOICE_INPUT_RUNTIME_DIR": "~/rt-custom"},
        ]
        for case_env in env_cases:
            self.assertEqual(
                _entry._resolve_fast_runtime_dir(case_env),
                str(get_runtime_dir(case_env, create=False)),
                f"runtime_dir mismatch for env={case_env!r}",
            )
        # Custom config or invalid runtime_dir must decline fast path (return None -> fallback to cli.main)
        self.assertIsNone(_entry._resolve_fast_runtime_dir({"AGENT_VOICE_INPUT_CONFIG": "/tmp/c.toml"}))
        self.assertIsNone(_entry._resolve_fast_runtime_dir({"AGENT_VOICE_INPUT_RUNTIME_DIR": "relative/rt"}))

        # 2. Cold subprocess fast-path toggle & cancel against a live AF_UNIX socket: zero heavy imports
        with tempfile.TemporaryDirectory(prefix="avi-fast-") as td:
            rt_dir = Path(td)
            sock_path = rt_dir / "control.sock"
            received: list[dict[str, object]] = []
            ready_evt = threading.Event()

            def _serve() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    srv.settimeout(15.0)
                    ready_evt.set()
                    for _ in range(2):
                        conn, _ = srv.accept()
                        with conn:
                            raw = conn.recv(8192).decode("utf-8").strip()
                            req = json.loads(raw)
                            received.append(req)
                            if req.get("cmd") == "toggle":
                                resp = {"ok": True, "state": "recording", "seq_id": 7}
                            else:
                                resp = {"ok": True, "cancelled_ids": [7], "state": "idle"}
                            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            self.assertTrue(ready_evt.wait(timeout=10.0))

            heavy_check = (
                "heavy = [m for m in ("
                "'argparse', 'urllib', 'tomllib', 'pathlib', "
                "'agent_voice_input.cli', 'agent_voice_input.cli_common', 'agent_voice_input.cli_ping', "
                "'agent_voice_input.cli_hotwords', 'agent_voice_input.cli_doctor', "
                "'agent_voice_input.cli_setup', 'agent_voice_input.cli_run', "
                "'agent_voice_input.config_toml', 'agent_voice_input.config', 'agent_voice_input.daemon', "
                "'agent_voice_input.hotwords', 'agent_voice_input.hotwords_budget', 'agent_voice_input.hotwords_edit', "
                "'agent_voice_input.control_ipc', 'agent_voice_input.http_retry', "
                "'agent_voice_input.http_transport', 'agent_voice_input.platform_common', "
                "'agent_voice_input.ffmpeg_recorder', 'agent_voice_input.platform_linux', "
                "'agent_voice_input.linux_hotkeys_common', 'agent_voice_input.linux_hotkeys_gnome', "
                "'agent_voice_input.linux_hotkeys_kde', 'agent_voice_input.linux_hotkeys', 'agent_voice_input.asr_base', "
                "'agent_voice_input.asr_doubao', 'agent_voice_input.asr_providers', "
                "'agent_voice_input.refiner_core', 'agent_voice_input.refiner_agy', 'agent_voice_input.refiner_codex_cli', "
                "'agent_voice_input.refiner_responses', 'agent_voice_input.refiner', "
                "'agent_voice_input.workspace_ctx', 'agent_voice_input.workspace_agy', "
                "'agent_voice_input.workspace_codex', 'agent_voice_input.workspace_claude', "
                "'agent_voice_input.workspace_grokbot', "
                "'agent_voice_input.session_model', 'agent_voice_input.session_discovery', "
                "'agent_voice_input.session_registry', 'agent_voice_input.session_ctx', "
                "'agent_voice_input.remote_foreground', 'agent_voice_input.remote_ssh'"
                ") if m in sys.modules]; "
                "assert not heavy, f'fast path loaded heavy modules: {heavy}'"
            )
            sub_env = {
                "PYTHONPATH": str(SRC_DIR),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                "PATH": os.environ.get("PATH", ""),
            }
            code_toggle = (
                "import sys; from agent_voice_input._entry import main; "
                "rc = main(['toggle', '--desktop-hotkey', '--tmux-socket', '/tmp/t.sock', "
                "'--tmux-pane', '%2', '--tmux-client-tty', '/dev/pts/3']); "
                "assert rc == 0; " + heavy_check
            )
            p1 = subprocess.run(
                [sys.executable, "-c", code_toggle],
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr or p1.stdout)
            self.assertIn("recording (seq=7)", p1.stdout)

            code_cancel = (
                "import sys; from agent_voice_input._entry import main; "
                "rc = main(['cancel']); assert rc == 0; " + heavy_check
            )
            p2 = subprocess.run(
                [sys.executable, "-c", code_cancel],
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr or p2.stdout)
            self.assertIn("cancelled (seq=7, state=idle)", p2.stdout)
            th.join(timeout=10.0)

            self.assertEqual(
                received,
                [
                    {
                        "cmd": "toggle",
                        "desktop_hotkey": True,
                        "tmux_socket": "/tmp/t.sock",
                        "tmux_pane": "%2",
                        "tmux_client_tty": "/dev/pts/3",
                    },
                    {"cmd": "cancel"},
                ],
            )


def _collect_function_local_import_targets(trees: dict[str, ast.Module]) -> dict[str, set[str]]:
    """Collect ``(target_module, symbol)`` imported at call time via function-local ``from .mod import sym``."""
    out: dict[str, set[str]] = {m: set() for m in trees}

    def _walk_stmt(node: ast.AST, *, in_fn: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in node.body:
                _walk_stmt(child, in_fn=True)
            return
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                _walk_stmt(child, in_fn=False)
            return
        if in_fn and isinstance(node, ast.ImportFrom):
            target_mod = ""
            if node.level == 1 and node.module:
                target_mod = node.module.split(".")[0]
            elif node.level == 0 and node.module and node.module.startswith("agent_voice_input."):
                target_mod = node.module.split(".", 1)[1].split(".")[0]
            if target_mod in out:
                for alias in node.names:
                    out[target_mod].add(alias.name)
        for child in ast.iter_child_nodes(node):
            _walk_stmt(child, in_fn=in_fn)

    for tree in trees.values():
        for stmt in tree.body:
            _walk_stmt(stmt, in_fn=False)
    return out


class TestMockPatchTargetGuards(unittest.TestCase):
    def test_all_suite_mock_patches_hit_live_runtime_references(self) -> None:
        trees = _parse_package_asts()
        fn_loads = {
            p.stem: _collect_compiled_runtime_loads(
                p.read_text(encoding="utf-8"), filename=str(p)
            )
            for p in sorted(PKG_DIR.glob("*.py"))
        }
        for mod_stem, local_syms in _collect_function_local_import_targets(trees).items():
            fn_loads[mod_stem][0].update(local_syms)
        loaded_mods = {
            m: importlib.import_module(f"agent_voice_input.{m}") for m in trees
        }

        checked_count = 0
        violations: list[str] = []

        for test_path in sorted(TESTS_DIR.glob("test_*.py")):
            test_tree = ast.parse(
                test_path.read_text(encoding="utf-8"), filename=str(test_path)
            )
            mod_aliases: dict[str, str] = {}
            imported_symbols: dict[str, tuple[str, str]] = {}

            for node in ast.walk(test_tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "agent_voice_input":
                            mod_aliases[alias.asname or "agent_voice_input"] = "__pkg__"
                        elif alias.name.startswith("agent_voice_input."):
                            sub = alias.name.split(".", 1)[1]
                            if "." not in sub and sub in trees:
                                mod_aliases[alias.asname or alias.name] = sub
                elif isinstance(node, ast.ImportFrom):
                    if node.module == "agent_voice_input":
                        for alias in node.names:
                            if alias.name in trees:
                                mod_aliases[alias.asname or alias.name] = alias.name
                    elif node.module and node.module.startswith("agent_voice_input."):
                        sub = node.module.split(".", 1)[1]
                        if sub in trees:
                            for alias in node.names:
                                imported_symbols[alias.asname or alias.name] = (
                                    sub,
                                    alias.name,
                                )

            for node in ast.walk(test_tree):
                if not isinstance(node, ast.Call):
                    continue
                fn_expr = ast.unparse(node.func)
                resolved: tuple[str, list[str], str] | None = None

                if fn_expr in ("patch", "mock.patch", "unittest.mock.patch") and node.args:
                    arg0 = node.args[0]
                    if (
                        isinstance(arg0, ast.Constant)
                        and isinstance(arg0.value, str)
                        and arg0.value.startswith("agent_voice_input.")
                    ):
                        parts = arg0.value.split(".")[1:]
                        if not parts or parts[0] not in trees:
                            violations.append(
                                f"{test_path.name}:{node.lineno} unknown module in patch({arg0.value!r})"
                            )
                            continue
                        resolved = (parts[0], parts[1:], arg0.value)

                elif (
                    fn_expr in ("patch.object", "mock.patch.object", "unittest.mock.patch.object")
                    and len(node.args) >= 2
                ):
                    obj_expr = ast.unparse(node.args[0])
                    arg1 = node.args[1]
                    if isinstance(arg1, ast.Constant) and isinstance(arg1.value, str):
                        parts = obj_expr.split(".")
                        if parts[0] in mod_aliases and mod_aliases[parts[0]] != "__pkg__":
                            resolved = (
                                mod_aliases[parts[0]],
                                parts[1:] + [arg1.value],
                                f"{obj_expr}.{arg1.value}",
                            )
                        elif (
                            len(parts) >= 2
                            and parts[0] in mod_aliases
                            and mod_aliases[parts[0]] == "__pkg__"
                            and parts[1] in trees
                        ):
                            resolved = (
                                parts[1],
                                parts[2:] + [arg1.value],
                                f"{obj_expr}.{arg1.value}",
                            )
                        elif parts[0] in imported_symbols:
                            sub, orig_sym = imported_symbols[parts[0]]
                            resolved = (
                                sub,
                                [orig_sym] + parts[1:] + [arg1.value],
                                f"{obj_expr}.{arg1.value}",
                            )

                if resolved is not None:
                    mod_stem, attr_parts, raw_desc = resolved
                    checked_count += 1
                    names, dotted = fn_loads[mod_stem]
                    err = _verify_module_patch_chain(
                        mod_obj=loaded_mods[mod_stem],
                        fn_names=names,
                        fn_dotted=dotted,
                        attr_parts=attr_parts,
                    )
                    if err is not None:
                        violations.append(
                            f"{test_path.name}:{node.lineno} [{mod_stem}] {raw_desc}: {err}"
                        )

        self.assertGreaterEqual(checked_count, 200)
        self.assertEqual(
            violations,
            [],
            "Dangling or invalid mock.patch targets found:\n  " + "\n  ".join(violations),
        )

    def test_dangling_reexport_and_default_arg_trap_detector(self) -> None:
        fake_mod = types.ModuleType("fake_mod")
        fake_mod.helper = lambda: 1  # type: ignore[attr-defined]
        fake_mod.os = importlib.import_module("os")  # type: ignore[attr-defined]

        dangling_src = """
from .other import helper
import os
__all__ = ["helper"]
legacy_alias = helper

class _Holder:
    cls_attr = helper

def only_default_arg(cb=helper):
    return os.stat(".")

def shadowed_local_param(helper):
    return helper()

def nested_local_def():
    def helper():
        return 2
    return helper()
"""
        names, dotted = _collect_compiled_runtime_loads(dangling_src)
        self.assertIsNotNone(
            _verify_module_patch_chain(
                mod_obj=fake_mod,
                fn_names=names,
                fn_dotted=dotted,
                attr_parts=["helper"],
            )
        )
        self.assertIsNotNone(
            _verify_module_patch_chain(
                mod_obj=fake_mod,
                fn_names=names,
                fn_dotted=dotted,
                attr_parts=["os", "scandir"],
            )
        )
        self.assertIsNone(
            _verify_module_patch_chain(
                mod_obj=fake_mod,
                fn_names=names,
                fn_dotted=dotted,
                attr_parts=["os", "stat"],
            )
        )

        live_src = """
from .other import helper

def outer(helper):
    def inner():
        global helper
        return helper()
    return inner()
"""
        live_names, live_dotted = _collect_compiled_runtime_loads(live_src)
        self.assertIsNone(
            _verify_module_patch_chain(
                mod_obj=fake_mod,
                fn_names=live_names,
                fn_dotted=live_dotted,
                attr_parts=["helper"],
            )
        )


class TestHudCrossPlatformContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mac_swift = read_mac_shim_source()
        cls.win_ps1 = read_win_shim_source()

    def test_hud_layer_routing_matches_across_python_macos_and_windows(self) -> None:
        expected_control = set(hud_mod._CONTROL_HUD_STATES)
        expected_main = set(hud_mod._MAIN_HUD_STATES)

        # Extract macOS resolveHudLayer block
        m_mac = re.search(
            r"func resolveHudLayer\([^{]+\{(.*?)\n\}",
            self.mac_swift,
            re.DOTALL,
        )
        self.assertIsNotNone(m_mac)
        mac_body = m_mac.group(1)  # type: ignore[union-attr]
        mac_ctrl_line = mac_body.split("return \"control\"", 1)[0]
        mac_control = set(re.findall(r'st\s*==\s*"([^"]*)"', mac_ctrl_line))
        if "st.isEmpty" in mac_ctrl_line:
            mac_control.add("")
        m_mac_main = re.search(r'case\s+([^\n:]+):\s*\n\s*return\s+"main"', mac_body)
        self.assertIsNotNone(m_mac_main)
        mac_main = set(re.findall(r'"([^"]+)"', m_mac_main.group(1)))  # type: ignore[union-attr]

        # Extract Windows ResolveHudLayer block
        m_win = re.search(
            r"public static string ResolveHudLayer\([^{]+\{(.*?)\n    \}",
            self.win_ps1,
            re.DOTALL,
        )
        self.assertIsNotNone(m_win)
        win_body = m_win.group(1)  # type: ignore[union-attr]
        win_ctrl_line = win_body.split('return "control"', 1)[0]
        win_control = set(re.findall(r'st\s*==\s*"([^"]*)"', win_ctrl_line))
        win_main_line = win_body.split('return "main"', 1)[0].rsplit("if (", 1)[-1]
        win_main = set(re.findall(r'st\s*==\s*"([^"]+)"', win_main_line))

        self.assertEqual(mac_control, expected_control)
        self.assertEqual(win_control, expected_control)
        self.assertEqual(mac_main, expected_main)
        self.assertEqual(win_main, expected_main)

        for st in expected_control:
            self.assertEqual(hud_mod.hud_layer_for_state(st), "control")
        for st in expected_main:
            self.assertEqual(hud_mod.hud_layer_for_state(st), "main")
        for st in set(hud_mod._STATIC_HUD_COPY.keys()) - expected_main:
            self.assertEqual(hud_mod.hud_layer_for_state(st), "toast")

    def test_hud_visual_states_and_durations_match_across_three_ends(self) -> None:
        expected_visual_states = {"recording"} | set(hud_mod._STATIC_HUD_COPY.keys())

        # Parse mac_shim resolveHudVisualStyle switch cases and autoHideMs
        m_mac_style = re.search(
            r"func resolveHudVisualStyle\([^{]+\{(.*?)\n\}",
            self.mac_swift,
            re.DOTALL,
        )
        self.assertIsNotNone(m_mac_style)
        mac_style_body = m_mac_style.group(1)  # type: ignore[union-attr]
        mac_durations: dict[str, int] = {}
        for case_match in re.finditer(
            r"case\s+([^\n:]+):(.*?)(?=\n\s*(?:case\s+|default:))",
            mac_style_body,
            re.DOTALL,
        ):
            labels = re.findall(r'"([^"]+)"', case_match.group(1))
            dur_m = re.search(r"autoHideMs:\s*(\d+)", case_match.group(2))
            self.assertIsNotNone(dur_m, f"Missing autoHideMs for {labels}")
            dur_val = int(dur_m.group(1))  # type: ignore[union-attr]
            for lb in labels:
                mac_durations[lb] = dur_val

        m_mac_default = re.search(
            r"default:(.*)",
            mac_style_body,
            re.DOTALL,
        )
        self.assertIsNotNone(m_mac_default)
        mac_default_ms = int(
            re.search(r"autoHideMs:\s*(\d+)", m_mac_default.group(1)).group(1)  # type: ignore[union-attr]
        )

        # Parse win_shim.ps1 ResolveHudVisualStyle branches and ms values
        m_win_style = re.search(
            r"private static void ResolveHudVisualStyle\([^{]+\{(.*?)\n    \}",
            self.win_ps1,
            re.DOTALL,
        )
        self.assertIsNotNone(m_win_style)
        win_style_body = m_win_style.group(1)  # type: ignore[union-attr]
        win_durations: dict[str, int] = {}
        for br_match in re.finditer(
            r'(?:else\s+)?if\s*\((st\s*==\s*"[^)]+)\)\s*\{(.*?)\}',
            win_style_body,
            re.DOTALL,
        ):
            labels = re.findall(r'st\s*==\s*"([^"]+)"', br_match.group(1))
            dur_m = re.search(r"\bms\s*=\s*(\d+)\s*;", br_match.group(2))
            dur_val = int(dur_m.group(1)) if dur_m else 0
            for lb in labels:
                win_durations[lb] = dur_val

        m_win_else = re.search(
            r"\}\s*else\s*\{([^}]*Transcription failed[^}]*)\}",
            win_style_body,
            re.DOTALL,
        )
        self.assertIsNotNone(m_win_else)
        win_default_ms = int(
            re.search(r"\bms\s*=\s*(\d+)\s*;", m_win_else.group(1)).group(1)  # type: ignore[union-attr]
        )

        self.assertEqual(set(mac_durations.keys()), expected_visual_states)
        self.assertEqual(set(win_durations.keys()), expected_visual_states)
        for st in sorted(expected_visual_states):
            py_ms = hud_mod.default_hud_duration_ms(st)
            self.assertEqual(mac_durations[st], py_ms, f"macOS duration mismatch for {st!r}")
            self.assertEqual(win_durations[st], py_ms, f"Windows duration mismatch for {st!r}")

        self.assertEqual(mac_default_ms, hud_mod.DEFAULT_ERROR_HUD_DURATION_MS)
        self.assertEqual(win_default_ms, hud_mod.DEFAULT_ERROR_HUD_DURATION_MS)

        # All 10 high-cost terminal failure states unified to 15000 ms across all three ends;
        # refiner_fallback keeps 4000 ms and unknown default error stays 2600 ms.
        expected_retryable = {
            "error_retry",
            "asr_empty_retry",
            "paste_failed_retry",
            "partial_asr",
            "partial_asr_copied",
        }
        self.assertEqual(set(hud_mod.RETRYABLE_FAILURE_HUD_STATES), expected_retryable)
        for st in sorted(hud_mod.TERMINAL_FAILURE_HUD_STATES):
            self.assertEqual(hud_mod.default_hud_duration_ms(st), 15000, st)
            self.assertEqual(mac_durations[st], 15000, st)
            self.assertEqual(win_durations[st], 15000, st)
        self.assertEqual(hud_mod.default_hud_duration_ms("refiner_fallback"), 4000)
        self.assertEqual(mac_durations["refiner_fallback"], 4000)
        self.assertEqual(win_durations["refiner_fallback"], 4000)

    def test_terminal_failure_reanchor_contract_across_three_ends(self) -> None:
        m_mac_tf = re.search(
            r"func isTerminalFailureToastState\([^{]+\{(.*?)\n\}",
            self.mac_swift,
            re.DOTALL,
        )
        self.assertIsNotNone(m_mac_tf)
        mac_tf_states = set(re.findall(r'"([^"]+)"', m_mac_tf.group(1)))  # type: ignore[union-attr]

        m_win_tf = re.search(
            r"public static bool IsTerminalFailureToastState\([^{]+\{(.*?)\n    \}",
            self.win_ps1,
            re.DOTALL,
        )
        self.assertIsNotNone(m_win_tf)
        win_tf_states = set(re.findall(r's\s*==\s*"([^"]+)"', m_win_tf.group(1)))  # type: ignore[union-attr]

        py_tf_states = set(hud_mod.TERMINAL_FAILURE_HUD_STATES)
        self.assertEqual(mac_tf_states, py_tf_states)
        self.assertEqual(win_tf_states, py_tf_states)
        self.assertTrue(set(hud_mod.RETRYABLE_FAILURE_HUD_STATES).issubset(py_tf_states))

    def test_toast_layer_is_single_slot_without_queue_stacking(self) -> None:
        # macOS: single optional NSPanel slot + in-place timer cancellation
        self.assertRegex(self.mac_swift, r"private\s+var\s+toastPanel:\s*NSPanel\?")
        self.assertRegex(
            self.mac_swift,
            r"private\s+func\s+updateToast\([^{]+\{\s*toastHideWorkItem\?\.cancel\(\)",
        )
        self.assertNotRegex(self.mac_swift, r"\[\s*NSPanel\s*\].*toast|toastQueue|toastStack")

        # Windows: single static HudPillForm _toastHud reused in-place via ShowStatus
        self.assertRegex(self.win_ps1, r"private\s+static\s+HudPillForm\s+_toastHud\s*;")
        self.assertIn("_toastHud.ShowStatus(", self.win_ps1)
        self.assertNotRegex(
            self.win_ps1,
            r"(?:Queue|List|Stack)<\s*HudPillForm\s*>",
        )

        # Mouse pass-through + updated recording prompt copy parity across all three ends
        self.assertIn("p.ignoresMouseEvents = true", self.mac_swift)
        self.assertIn("0x00000020", self.win_ps1)
        self.assertEqual(
            hud_mod.format_hud_text("recording", "zh", hotkey="RControl", trigger_mode="tap_toggle"),
            "● 录音中… (按右 Ctrl 结束)",
        )
        self.assertEqual(
            hud_mod.format_hud_text("recording", "en", hotkey="RControl", trigger_mode="tap_toggle"),
            "● Listening… (press Right Ctrl to end)",
        )
        self.assertIn(r" \u7ED3\u675F)", self.win_ps1)
        self.assertIn(" to end)", self.win_ps1)
        self.assertNotIn(" to finish)", self.win_ps1)
        self.assertIn(" 结束)", self.mac_swift)
        self.assertIn(" to end)", self.mac_swift)
        self.assertNotIn(" to finish)", self.mac_swift)

        # Hold-to-cancel bilingual preview hint + cancellable state set + real-time FSM parity across all three ends
        zh_hold, en_hold = hud_mod.HOLD_CANCEL_HINT_COPY
        self.assertEqual(hud_mod.format_hold_cancel_hint("zh"), zh_hold)
        self.assertEqual(hud_mod.format_hold_cancel_hint("en"), en_hold)
        self.assertIn(zh_hold, self.mac_swift)
        self.assertIn(en_hold, self.mac_swift)
        self.assertIn(r"\u7EE7\u7EED\u6309\u4F4F\u53D6\u6D88\u2026", self.win_ps1)
        self.assertIn(r"keep holding to cancel\u2026", self.win_ps1)
        self.assertIn("OnHoldCancelTimeout", self.win_ps1)
        self.assertIn("onHoldCancelTimeout", self.mac_swift)
        self.assertIn("PruneStaleOtherKeys", self.win_ps1)
        self.assertIn("hasAnyNonModifierKeyPhysicallyDown", self.mac_swift)
        self.assertIn("preserveHoldPreview", self.win_ps1)
        self.assertIn("HoldCancelMs", self.win_ps1)
        self.assertIn("--hold-cancel-ms", self.mac_swift)
        self.assertIn("RunHotkeyFsmSelfCheck", self.win_ps1)
        self.assertIn("hotkey_fsm_checks", self.win_ps1)
        self.assertIn("hotkey_fsm_checks", self.mac_swift)

    def test_center_hud_states_contract_and_win_shim_ascii_passthrough(self) -> None:
        expected_center = {
            "no_mic",
            "mic_permission",
            "mic_unavailable",
            "mic_no_stream",
            "queue_full",
            "missing_asr_key",
            "config_drift",
            "wayland_scope_unsupported",
            "capture_failed",
            "mic_disconnected",
            "initial_silence",
            "max_duration_warn",
            "max_duration",
            "error_retry",
            "error",
            "asr_empty_retry",
            "asr_empty",
            "paste_failed_retry",
            "paste_failed",
            "partial_asr",
            "partial_asr_unsaved",
            "partial_asr_copied",
            "partial_asr_copied_unsaved",
        }
        self.assertEqual(set(hud_mod.CENTER_HUD_STATES), expected_center)
        self.assertEqual(len(hud_mod.CENTER_HUD_STATES), 23)
        self.assertTrue(set(hud_mod.TERMINAL_FAILURE_HUD_STATES).issubset(hud_mod.CENTER_HUD_STATES))
        for st in expected_center:
            self.assertTrue(hud_mod.is_center_hud_state(st), st)
            self.assertEqual(hud_mod.hud_layer_for_state(st), "toast", st)
        for non_center in (
            "recording",
            "recognizing",
            "processing",
            "refining",
            "done",
            "copied",
            "cancelled",
            "empty",
            "audio_recovered",
            "refiner_fallback",
        ):
            self.assertFalse(hud_mod.is_center_hud_state(non_center), non_center)

        # macOS Swift centered toast anchor isolation, circle-badge icons & position normalization contracts
        self.assertIn("func normalizeHudToastPosition(", self.mac_swift)
        self.assertIn("func isCenteredToastPosition(", self.mac_swift)
        self.assertIn("toastUsesOwnAnchor", self.mac_swift)
        self.assertIn("toastAnchoredVisibleFrame", self.mac_swift)
        self.assertIn("if isCenteredToastPosition(lastToastPosition)", self.mac_swift)
        self.assertIn("func formatMaxDurationWarnText(", self.mac_swift)
        self.assertIn('case "max_duration_warn":', self.mac_swift)
        self.assertIn("syncCenterCountdownToast(", self.mac_swift)
        self.assertIn("drawCenterCircleBadge()", self.mac_swift)

        # Windows C# centered toast anchor isolation, circle-badge icons, native countdown & host-clock rec_max_duration contracts
        self.assertIn("IsCenteredToast", self.win_ps1)
        self.assertIn("if (IsCenteredToast) return;", self.win_ps1)
        self.assertIn("&& !_toastHud.IsCenteredToast", self.win_ps1)
        self.assertIn("EnsureFontsFor(", self.win_ps1)
        self.assertIn("FormatMaxDurationWarnText(", self.win_ps1)
        self.assertIn('st == "max_duration_warn"', self.win_ps1)
        self.assertIn("SyncCenterCountdownToast(", self.win_ps1)
        self.assertIn("DrawCenterCircleBadge(", self.win_ps1)
        self.assertIn("rec_max_duration", self.win_ps1)
        self.assertIn("ShouldEmitRecMaxDuration(", self.win_ps1)
        self.assertIn("max_duration_sec", self.win_ps1)

        # Verify win_shim.ps1 passes duration_ms through unchanged without clamping and both
        # native SelfChecks and style tables match Python's exact 23 CENTER_HUD_STATES and
        # 10 TERMINAL_FAILURE_HUD_STATES (15000ms) without whole-file substring false positives.
        self.assertIn(
            "$dms = if ($null -ne $cmdObj.duration_ms) { [int]$cmdObj.duration_ms } else { 0 }",
            self.win_ps1,
        )
        self.assertIn("if (durationMs > 0) ms = durationMs;", self.win_ps1)
        self.assertIn("let autoHideMs = (durationMs > 0) ? durationMs : style.autoHideMs", self.mac_swift)

        pkg_dir = Path(__file__).resolve().parents[1] / "src" / "agent_voice_input"
        mac_layout = (pkg_dir / "mac_shim" / "HudLayout.swift").read_text(encoding="utf-8")
        mac_selfcheck = (pkg_dir / "mac_shim" / "SelfCheck.swift").read_text(encoding="utf-8")
        win_pill = (pkg_dir / "win_shim" / "HudPill.cs").read_text(encoding="utf-8")
        win_selfcheck = (pkg_dir / "win_shim" / "SelfCheck.cs").read_text(encoding="utf-8")

        # 1) Exact centered SelfCheck coverage (main loop union dedicated truncate case) == 23 CENTER_HUD_STATES
        m_mac_center = re.search(r"for\s+cst\s+in\s+\[([^\]]+)\]", mac_selfcheck)
        self.assertIsNotNone(m_mac_center, "mac SelfCheck.swift centered loop not found")
        mac_center_loop = set(re.findall(r'"([a-z0-9_]+)"', m_mac_center.group(1)))
        m_mac_trunc = re.search(
            r'label:\s*"mac_center_truncate_[^"]*"[\s\S]{0,120}?state:\s*"([a-z0-9_]+)"',
            mac_selfcheck,
        )
        self.assertIsNotNone(m_mac_trunc, "mac SelfCheck.swift center truncate case not found")
        self.assertEqual(
            mac_center_loop | {m_mac_trunc.group(1)},
            set(hud_mod.CENTER_HUD_STATES),
        )

        m_win_center = re.search(
            r"string\[\]\s+centerStates\s*=\s*new\s+string\[\]\s*\{([^}]+)\}",
            win_selfcheck,
        )
        self.assertIsNotNone(m_win_center, "win SelfCheck.cs centerStates array not found")
        win_center_loop = set(re.findall(r'"([a-z0-9_]+)"', m_win_center.group(1)))
        m_win_trunc = re.search(
            r'VerifyHudLayoutCase\("center_truncate_[^"]*"[^,]*,\s*"([a-z0-9_]+)"',
            win_selfcheck,
        )
        self.assertIsNotNone(m_win_trunc, "win SelfCheck.cs center truncate case not found")
        self.assertEqual(
            win_center_loop | {m_win_trunc.group(1)},
            set(hud_mod.CENTER_HUD_STATES),
        )

        # 2) Exact terminal-failure sets in Swift / C# helpers & SelfChecks == 10 TERMINAL_FAILURE_HUD_STATES
        m_mac_tf_fn = re.search(
            r"func\s+isTerminalFailureToastState\([^)]*\)\s*->\s*Bool\s*\{([\s\S]*?)\n\}",
            mac_layout,
        )
        self.assertIsNotNone(m_mac_tf_fn, "mac HudLayout.swift isTerminalFailureToastState not found")
        self.assertEqual(
            set(re.findall(r'"([a-z0-9_]+)"', m_mac_tf_fn.group(1))),
            set(hud_mod.TERMINAL_FAILURE_HUD_STATES),
        )

        m_win_tf_fn = re.search(
            r"public\s+static\s+bool\s+IsTerminalFailureToastState\([^)]*\)\s*\{([\s\S]*?)\n\s*\}",
            win_pill,
        )
        self.assertIsNotNone(m_win_tf_fn, "win HudPill.cs IsTerminalFailureToastState not found")
        self.assertEqual(
            set(re.findall(r'"([a-z0-9_]+)"', m_win_tf_fn.group(1))),
            set(hud_mod.TERMINAL_FAILURE_HUD_STATES),
        )

        mac_tf_loops = re.findall(r"for\s+tfSt\s+in\s+\[([^\]]+)\]", mac_selfcheck)
        self.assertGreaterEqual(len(mac_tf_loops), 2)
        for body in mac_tf_loops:
            self.assertEqual(
                set(re.findall(r'"([a-z0-9_]+)"', body)),
                set(hud_mod.TERMINAL_FAILURE_HUD_STATES),
            )
        m_win_tf_loop = re.search(
            r"foreach\s*\(string\s+tfSt\s+in\s+new\s+string\[\]\s*\{([^}]+)\}\)",
            win_selfcheck,
        )
        self.assertIsNotNone(m_win_tf_loop, "win SelfCheck.cs terminal failure loop not found")
        self.assertEqual(
            set(re.findall(r'"([a-z0-9_]+)"', m_win_tf_loop.group(1))),
            set(hud_mod.TERMINAL_FAILURE_HUD_STATES),
        )

        # 3) Every TERMINAL_FAILURE_HUD_STATES style branch in Swift and C# uses exact 15000ms
        for tf_st in sorted(hud_mod.TERMINAL_FAILURE_HUD_STATES):
            m_mac_case = re.search(
                rf'case\s+"{re.escape(tf_st)}":([\s\S]{{0,500}}?autoHideMs:\s*(\d+))',
                mac_layout,
            )
            self.assertIsNotNone(m_mac_case, f"mac HudLayout.swift missing case {tf_st}")
            self.assertEqual(m_mac_case.group(2), "15000", f"mac HudLayout.swift {tf_st} != 15000ms")

            m_win_case = re.search(
                rf'st\s*==\s*"{re.escape(tf_st)}"\)([\s\S]{{0,500}}?ms\s*=\s*(\d+);)',
                win_pill,
            )
            self.assertIsNotNone(m_win_case, f"win HudPill.cs missing branch {tf_st}")
            self.assertEqual(m_win_case.group(2), "15000", f"win HudPill.cs {tf_st} != 15000ms")

        # win_shim.ps1 passes cmdObj.position straight through to UpdateHud without whitelist override,
        # and win_shim.ps1 + all win_shim/*.cs are strictly 7-bit ASCII without UTF-8 BOM.
        ps1_path = pkg_dir / "win_shim.ps1"
        ps1_raw = ps1_path.read_bytes()
        self.assertFalse(ps1_raw.startswith(b"\xef\xbb\xbf"), "win_shim.ps1 must not have UTF-8 BOM")
        ps1_text = ps1_raw.decode("ascii")
        self.assertIn("[VoiceWinShim]::UpdateHud(", ps1_text)
        self.assertIn("[string]$cmdObj.position", ps1_text)
        cs_files = sorted((pkg_dir / "win_shim").glob("*.cs"))
        self.assertGreater(len(cs_files), 0)
        for path in (ps1_path, *cs_files):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            bad = [(i, b) for i, b in enumerate(raw) if b >= 0x80]
            self.assertEqual(bad, [], f"{path.name} contains non-ASCII bytes: {bad[:5]}")


class TestProviderCompletenessContracts(unittest.TestCase):
    def test_asr_providers_complete_across_models_credentials_and_factory(self) -> None:
        concrete_asr = VALID_ASR_PROVIDERS - {"auto"}
        self.assertEqual(set(DEFAULT_ASR_MODELS.keys()), concrete_asr)
        self.assertEqual(len(ASR_AUTO_PRIORITY), len(set(ASR_AUTO_PRIORITY)))
        self.assertEqual(set(ASR_AUTO_PRIORITY), concrete_asr - {"agy", "codex-cli", "openai-compatible"})
        self.assertEqual(
            set(DEFAULT_ASR_BASE_URLS.keys()),
            concrete_asr - {"agy", "codex-cli", "dashscope", "openai-compatible"},
        )

        # Populate synthetic hermetic env with every known vendor credential
        hermetic_env = {
            names[0]: f"test-secret-{group}"
            for group, names in CREDENTIAL_ENV_ORDER.items()
        }
        creds = resolve_credentials(Config(), hermetic_env)

        for prov in sorted(concrete_asr):
            if prov not in ("agy", "codex-cli"):
                self.assertIsNotNone(
                    creds.for_provider(prov),
                    f"ProviderCredentials.for_provider({prov!r}) returned None",
                )
            base_url = "https://example.test/v1" if prov == "openai-compatible" else ""
            cfg = Config(asr=AsrConfig(provider=prov, base_url=base_url))
            instance = create_asr_provider(
                cfg,
                creds,
                env=hermetic_env,
                transport=lambda req: (_ for _ in ()).throw(AssertionError("offline test")),
            )
            self.assertIsInstance(instance, BaseAsrProvider)
            instance.close()

    def test_refiner_providers_complete_across_models_credentials_and_factory(self) -> None:
        concrete_refiner = VALID_REFINER_PROVIDERS - {"auto", "off"}
        self.assertEqual(
            set(DEFAULT_REFINER_MODELS.keys()),
            concrete_refiner - {"openai-compatible"},
        )
        self.assertEqual(len(REFINER_AUTO_PRIORITY), len(set(REFINER_AUTO_PRIORITY)))
        self.assertEqual(
            set(REFINER_AUTO_PRIORITY),
            concrete_refiner - {"chatgpt", "codex-cli", "agy", "openai-compatible"},
        )
        self.assertEqual(
            set(DEFAULT_REFINER_BASE_URLS.keys()),
            concrete_refiner - {"codex-cli", "agy", "openai-compatible"},
        )

        hermetic_env = {
            names[0]: f"test-secret-{group}"
            for group, names in CREDENTIAL_ENV_ORDER.items()
        }
        creds = resolve_credentials(Config(), hermetic_env)

        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td)
            noop = create_refiner(
                Config(refiner=RefinerConfig(provider="off")),
                creds,
                env=hermetic_env,
                runtime_dir=rt_dir,
            )
            self.assertIsInstance(noop, NoopRefiner)

            for prov in sorted(concrete_refiner):
                if prov not in ("chatgpt", "codex-cli", "agy"):
                    self.assertIsNotNone(
                        creds.for_provider(prov),
                        f"ProviderCredentials.for_provider({prov!r}) returned None",
                    )
                base_url = "https://example.test/v1" if prov == "openai-compatible" else ""
                model = "test-model" if prov == "openai-compatible" else ""
                cfg = Config(
                    refiner=RefinerConfig(provider=prov, base_url=base_url, model=model)
                )
                instance = create_refiner(
                    cfg,
                    creds,
                    env=hermetic_env,
                    runtime_dir=rt_dir,
                    transport=lambda req: (_ for _ in ()).throw(AssertionError("offline test")),
                )
                self.assertIsInstance(instance, BaseRefiner)
                self.assertNotIsInstance(instance, NoopRefiner)

    def test_vendor_default_base_url_literals_live_solely_in_config(self) -> None:
        canonical_urls = (
            set(DEFAULT_ASR_BASE_URLS.values())
            | set(DEFAULT_REFINER_BASE_URLS.values())
            | {
                "https://chatgpt.com/backend-api/codex",
                "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            }
        )
        violations: list[str] = []
        for py_path in sorted(PKG_DIR.glob("*.py")):
            if py_path.stem == "config":
                continue
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    s = node.value.strip().rstrip("/")
                    for u in canonical_urls:
                        if s == u or s.startswith(u + "/"):
                            violations.append(f"{py_path.name}:{node.lineno} -> {node.value!r}")
        self.assertEqual(
            violations,
            [],
            f"Hardcoded vendor default URLs found outside config.py: {violations}",
        )


class TestCrossPlatformTerminalSymmetry(unittest.TestCase):
    def test_desktop_terminal_sets_are_symmetric_modulo_explicit_platform_sets(self) -> None:
        self.assertTrue(MACOS_ONLY_TERMINALS.issubset(MACOS_TERMINALS))
        self.assertTrue(MACOS_ONLY_TERMINALS.isdisjoint(WINDOWS_TERMINALS))
        self.assertTrue(WINDOWS_ONLY_TERMINALS.issubset(WINDOWS_TERMINALS))
        self.assertTrue(WINDOWS_ONLY_TERMINALS.isdisjoint(MACOS_TERMINALS))

        self.assertEqual(_PENDING_WINDOWS_TERMINAL_PARITY, frozenset())
        macos_cross_platform = MACOS_TERMINALS - MACOS_ONLY_TERMINALS
        windows_cross_platform = WINDOWS_TERMINALS - WINDOWS_ONLY_TERMINALS
        self.assertEqual(
            macos_cross_platform,
            windows_cross_platform,
            "Cross-platform terminal set drifted between MACOS_TERMINALS and WINDOWS_TERMINALS; "
            "update both platforms or declare genuinely OS-exclusive apps in *_ONLY_TERMINALS.",
        )
        self.assertTrue(LINUX_ONLY_TERMINALS.issubset(LINUX_TERMINALS))
        self.assertTrue(LINUX_ONLY_TERMINALS.isdisjoint(MACOS_TERMINALS))
        self.assertTrue(LINUX_ONLY_TERMINALS.isdisjoint(WINDOWS_TERMINALS))
        self.assertTrue(LINUX_NO_CTRL_SHIFT_V_TERMINALS.issubset(LINUX_TERMINALS))
        linux_cross_platform = LINUX_TERMINALS - LINUX_ONLY_TERMINALS
        self.assertEqual(
            linux_cross_platform,
            macos_cross_platform,
            "Cross-platform terminal set drifted between LINUX_TERMINALS and MACOS_TERMINALS; "
            "update all platforms or declare genuinely OS-exclusive apps in *_ONLY_TERMINALS.",
        )
        self.assertTrue(
            is_linux_terminal_window(
                types.SimpleNamespace(process="gnome-terminal-server", bundle_id="", title="")
            )
        )
        self.assertIn("warp", WINDOWS_TERMINALS)
        self.assertTrue(is_windows_terminal_process("warp.exe"))
        self.assertFalse(is_windows_terminal_process("mintty.app"))
        self.assertEqual(resolve_windows_paste_chord("warp.exe"), "ctrl_shift_v")

        # Verify win_shim.ps1 $AllowedTerminals default array stays aligned with WINDOWS_TERMINALS
        # and accepts -AllowedTerminals CLI override from Python WslPlatform._build_shim_cmd
        win_ps1 = read_win_shim_source()
        m_shim = re.search(r"\$AllowedTerminals\s*=\s*@\(([^)]+)\)", win_ps1)
        self.assertIsNotNone(m_shim)
        shim_terms = set(re.findall(r'"([^"]+)"', m_shim.group(1)))  # type: ignore[union-attr]
        self.assertEqual(shim_terms, set(WINDOWS_TERMINALS))
        self.assertIn('[Alias("AllowedTerminals")]', win_ps1)

        # Every Windows paste-chord override proc must be an allowed terminal, dedicated SSH GUI, or emacs
        dedicated_ssh = {
            p.rstrip("*") for p in DEDICATED_SSH_CLIENT_PATTERNS if "." not in p
        }
        paste_procs = set(WINDOWS_SHIFT_INSERT_PROCS) | set(WINDOWS_CTRL_SHIFT_V_PROCS)
        unaccounted = paste_procs - (set(WINDOWS_TERMINALS) | dedicated_ssh | {"emacs"})
        self.assertEqual(unaccounted, set())

        self.assertGreaterEqual(len(MACOS_TERMINAL_BUNDLE_IDS), 10)


class TestNestedTimeoutBudgetInvariants(unittest.TestCase):
    """Lock outer > inner nested-budget invariants across SSH, preflight, ping, shim, audio, and origin probes."""

    def test_ssh_and_remote_probe_nested_budget_invariants(self) -> None:
        from unittest import mock

        from agent_voice_input import _remote_probe as rp_mod
        from agent_voice_input import remote_ssh as rs_mod
        from agent_voice_input import workspace_ctx as wctx_mod
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig

        # remote.timeout_ms default remains 400ms (bounded hot-path wait)
        self.assertEqual(RemoteConfig().timeout_ms, 400)

        # Outer SSH hard timeout covers actual ConnectTimeout + full remote probe budget + startup/reply reserve
        hard = rs_mod.PREFETCH_HARD_TIMEOUT_SEC
        self.assertEqual(hard, 18.0)
        self.assertEqual(rs_mod.SSH_PREFETCH_HARD_TIMEOUT_SEC, hard)
        self.assertEqual(rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC, 6)
        self.assertEqual(rs_mod.SSH_DEFAULT_CONNECT_TIMEOUT_SEC, rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC)
        self.assertLessEqual(rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC, rs_mod.SSH_MAX_CONNECT_TIMEOUT_SEC)
        self.assertLess(rs_mod.SSH_MAX_CONNECT_TIMEOUT_SEC, hard)
        self.assertLess(rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC, rs_mod.SSH_DOCTOR_PING_TIMEOUT_SEC)
        self.assertLess(
            rs_mod.SSH_SERVER_ALIVE_INTERVAL_SEC * rs_mod.SSH_SERVER_ALIVE_COUNT_MAX,
            hard,
        )
        self.assertLessEqual(
            rs_mod.SSH_SERVER_ALIVE_INTERVAL_SEC * rs_mod.SSH_SERVER_ALIVE_COUNT_MAX,
            rs_mod.SSH_DOCTOR_PING_TIMEOUT_SEC,
        )

        # Verify actual ConnectTimeout passed by RemoteSshManager._run_ssh_probe_once for prefetch, ping, and short cap
        # Disable multiplexing & pass an isolated runtime_dir so tests never touch host /tmp/avi-ssh-<uid>.
        host = RemoteHostConfig(name="devbox", ssh_target="ubuntu@devbox")
        with tempfile.TemporaryDirectory() as td_ssh:
            rm = rs_mod.RemoteSshManager(
                RemoteConfig(hosts=(host,)),
                env={"PATH": "/usr/bin"},
                runtime_dir=Path(td_ssh),
                enable_multiplexing=False,
            )
            try:
                captured_argvs: list[list[str]] = []

                def _capture_popen(argv: list[str], *a: object, **kw: object) -> object:
                    captured_argvs.append(list(argv))
                    raise OSError("captured")

                with (
                    mock.patch.object(rs_mod, "resolve_ssh_executable", return_value="/usr/bin/ssh"),
                    mock.patch.object(rs_mod.subprocess, "Popen", side_effect=_capture_popen),
                ):
                    rm._run_ssh_probe_once(host, {"v": 2, "title": "codex"})
                    rm._run_ssh_probe_once(
                        host, {"v": 1, "ping_only": True}, timeout_sec=rs_mod.SSH_DOCTOR_PING_TIMEOUT_SEC
                    )
                    rm._run_ssh_probe_once(host, {"v": 2, "title": "codex"}, timeout_sec=2.5)
            finally:
                rm.close()

        def _extract_connect_timeout(argv: list[str]) -> int:
            matches = [a.split("=", 1)[1] for a in argv if a.startswith("ConnectTimeout=")]
            self.assertEqual(len(matches), 1)
            return int(matches[0])

        prefetch_conn_to = _extract_connect_timeout(captured_argvs[0])
        ping_conn_to = _extract_connect_timeout(captured_argvs[1])
        short_conn_to = _extract_connect_timeout(captured_argvs[2])
        self.assertEqual(prefetch_conn_to, rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC)
        self.assertEqual(ping_conn_to, rs_mod.SSH_PREFETCH_CONNECT_TIMEOUT_SEC)
        self.assertEqual(short_conn_to, 2)

        # Every remote probe sub-timeout and their COMPLETE worst-case sequential sum (2x tmux + git status +
        # git ls-files + git log + prior scan) fit inside REMOTE_PROBE_TOTAL_BUDGET_SEC, which with ConnectTimeout
        # and startup/reply reserve fits inside PREFETCH_HARD_TIMEOUT_SEC
        probe_total = rp_mod.REMOTE_PROBE_TOTAL_BUDGET_SEC
        self.assertEqual(probe_total, 11.0)
        self.assertLess(rp_mod.REMOTE_TMUX_TIMEOUT_SEC, probe_total)
        self.assertLess(rp_mod.REMOTE_GIT_STATUS_TIMEOUT_SEC, probe_total)
        self.assertLess(rp_mod.REMOTE_GIT_REPO_TIMEOUT_SEC, probe_total)
        self.assertLess(rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC, probe_total)
        self.assertLess(rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC, rp_mod.COLD_START_MAX_SCAN_SEC)
        self.assertLess(rp_mod.READONLY_SQLITE_TIMEOUT_SEC, rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC)
        worst_remote_seq = (
            2.0 * rp_mod.REMOTE_TMUX_TIMEOUT_SEC
            + rp_mod.REMOTE_GIT_STATUS_TIMEOUT_SEC
            + 2.0 * rp_mod.REMOTE_GIT_REPO_TIMEOUT_SEC
            + rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC
        )
        self.assertLessEqual(worst_remote_seq, probe_total)
        self.assertLessEqual(
            prefetch_conn_to + probe_total + rs_mod.SSH_PROBE_STARTUP_RESERVE_SEC,
            hard,
        )

        # Local workspace repo scan defaults fit inside local cold-start scan cap
        self.assertLess(
            float(inspect.signature(wctx_mod.read_repo_structure).parameters["timeout_sec"].default),
            rp_mod.COLD_START_MAX_SCAN_SEC,
        )
        self.assertLess(
            float(inspect.signature(wctx_mod.read_repo_core_files).parameters["timeout_sec"].default),
            rp_mod.COLD_START_MAX_SCAN_SEC,
        )

    def test_preflight_doctor_ping_and_startup_wait_nested_invariants(self) -> None:
        from agent_voice_input import asr_doubao as asr_doubao_mod
        from agent_voice_input import cli_ping as cli_ping_mod
        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input import http_transport as http_mod
        from agent_voice_input import openai_oauth as oauth_mod
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input import platform_wsl as wsl_mod
        from agent_voice_input import refiner as ref_mod
        from agent_voice_input import refiner_agy as ref_agy_mod
        from agent_voice_input import refiner_codex_cli as ref_codex_mod
        from agent_voice_input import refiner_responses as ref_resp_mod

        # Startup preflight outer (8.0s) > inner subprocess soft deadline (6.5s)
        preflight = cli_ping_mod.STARTUP_PREFLIGHT_TIMEOUT_SEC
        self.assertEqual(preflight, 8.0)
        reap_reserve = min(1.5, max(0.35, preflight * 0.20))
        inner_soft = preflight - reap_reserve
        self.assertGreater(inner_soft, 0.0)
        self.assertLess(inner_soft, preflight)
        self.assertAlmostEqual(inner_soft, 6.5, places=6)

        # Doctor --ping (30.0s) >= HTTP connect timeout (9.0s) & OAuth token HTTP timeout (15.0s), aligned across probes;
        # start preflight stays strictly zero-inference and shorter (8.0s < 30.0s).
        doc_ping = cli_ping_mod.DOCTOR_PING_TIMEOUT_SEC
        self.assertEqual(doc_ping, 30.0)
        self.assertLess(preflight, doc_ping)
        self.assertGreaterEqual(doc_ping, http_mod.DEFAULT_CONNECT_TIMEOUT_SEC)
        self.assertGreaterEqual(doc_ping, oauth_mod.DEFAULT_HTTP_TIMEOUT_SEC)
        probe_sig = inspect.signature(cli_ping_mod._probe_stage_ping)
        self.assertEqual(float(probe_sig.parameters["timeout_sec"].default), doc_ping)
        self.assertIs(probe_sig.parameters["allow_inference"].default, False)
        self.assertEqual(
            float(inspect.signature(asr_doubao_mod.DoubaoAsrProvider.probe_ping).parameters["timeout_sec"].default),
            doc_ping,
        )
        agy_ping_sig = inspect.signature(ref_agy_mod.AgyRefiner.probe_ping)
        self.assertEqual(float(agy_ping_sig.parameters["timeout_sec"].default), doc_ping)
        self.assertIs(agy_ping_sig.parameters["allow_inference"].default, False)
        codex_ping_sig = inspect.signature(ref_codex_mod.CodexCliRefiner.probe_ping)
        self.assertEqual(float(codex_ping_sig.parameters["timeout_sec"].default), doc_ping)
        self.assertIs(codex_ping_sig.parameters["allow_inference"].default, False)
        self.assertEqual(
            float(inspect.signature(ref_resp_mod.OpenAIResponsesRefiner.probe_live_inference).parameters["timeout_sec"].default),
            doc_ping,
        )
        self.assertEqual(
            float(inspect.signature(ref_mod.probe_api_key_refiner_inference).parameters["timeout_sec"].default),
            doc_ping,
        )

        # Startup wait > shim ready / self-check timeouts on both macOS and WSL2
        self.assertGreater(cli_run_mod.MACOS_START_WAIT_SEC, mac_mod.MacOSPlatform._shim_ready_timeout)
        self.assertGreater(cli_run_mod.MACOS_START_WAIT_SEC, mac_mod.MAC_SHIM_SELF_CHECK_TIMEOUT_SEC)
        wsl_self_check = float(
            inspect.signature(wsl_mod.run_win_shim_self_check).parameters["timeout"].default
        )
        self.assertGreater(wsl_mod.WSL_SHIM_COLD_TIMEOUT_SEC, wsl_self_check)

    def test_audio_start_wasapi_and_origin_probe_nested_invariants(self) -> None:
        from agent_voice_input import _tmux as tmux_mod
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input import ffmpeg_recorder as ffrec_mod
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input import platform_wsl as wsl_mod
        from agent_voice_input import session_ctx as sctx_mod
        from agent_voice_input import session_discovery as sdisc_mod

        # WASAPI startup chain: first-frame (6000ms) < C# init wait (7000ms) < Python rec_start RPC (8000ms)
        wasapi_src = (PKG_DIR / "win_shim" / "WasapiRecorder.cs").read_text(encoding="ascii")
        m_first = re.search(r"WasapiStartupFirstFrameTimeoutMs\s*=\s*(\d+)L", wasapi_src)
        m_init = re.search(r"ElapsedStopwatchMs\(waitStartTick,\s*Stopwatch\.GetTimestamp\(\)\)\s*>=\s*(\d+)L", wasapi_src)
        self.assertIsNotNone(m_first)
        self.assertIsNotNone(m_init)
        first_ms = int(m_first.group(1))  # type: ignore[union-attr]
        init_ms = int(m_init.group(1))  # type: ignore[union-attr]

        win_shim_src = (PKG_DIR / "platform_win_shim.py").read_text(encoding="utf-8")
        self.assertRegex(
            win_shim_src,
            re.compile(r'"cmd":\s*"rec_start".*?timeout_sec\s*=\s*WIN_WASAPI_REC_START_TIMEOUT_SEC', re.S),
        )
        rec_rpc_ms = int(round(wsl_mod.WSL_WASAPI_REC_START_TIMEOUT_SEC * 1000))
        self.assertEqual((first_ms, init_ms, rec_rpc_ms), (6000, 7000, 8000))
        self.assertLess(first_ms, init_ms)
        self.assertLess(init_ms, rec_rpc_ms)
        self.assertEqual(wsl_mod.WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC, 6.0)

        # WASAPI single-shot startup soft reopen budget & Thread.Sleep prohibition contracts
        m_probe = re.search(r"WasapiStartupProbeMs\s*=\s*(\d+)L", wasapi_src)
        m_backoff = re.search(r"WasapiStartupReopenBackoffMs\s*=\s*(\d+)L", wasapi_src)
        m_min_rem = re.search(r"WasapiStartupReopenMinRemainMs\s*=\s*(\d+)L", wasapi_src)
        m_max_reopen = re.search(r"WasapiStartupMaxReopens\s*=\s*(\d+)", wasapi_src)
        self.assertIsNotNone(m_probe)
        self.assertIsNotNone(m_backoff)
        self.assertIsNotNone(m_min_rem)
        self.assertIsNotNone(m_max_reopen)
        probe_ms = int(m_probe.group(1))  # type: ignore[union-attr]
        backoff_ms = int(m_backoff.group(1))  # type: ignore[union-attr]
        min_rem_ms = int(m_min_rem.group(1))  # type: ignore[union-attr]
        max_reopens = int(m_max_reopen.group(1))  # type: ignore[union-attr]
        self.assertEqual((probe_ms, backoff_ms, min_rem_ms, max_reopens), (1800, 150, 1500, 1))
        self.assertLessEqual(probe_ms + backoff_ms + min_rem_ms, first_ms)
        launch_body = wasapi_src.split("private static RecSession LaunchWasapiRecSession(", 1)[1].split(
            "public static bool HasPendingRecStartUpdate()", 1
        )[0]
        self.assertNotIn("Thread.Sleep", launch_body)
        self.assertLess(
            launch_body.index('"mic_busy:wasapi_startup_no_frames"'),
            launch_body.index("sess.InitOk = true;"),
        )
        # Post-backoff recheck must verify original initialDeviceId is still active BEFORE GetDefaultAudioEndpoint
        reopen_part = launch_body.split("WasapiStartupReopenBackoffMs", 1)[1]
        self.assertIn("ShouldProceedWasapiStartupReopenAfterBackoff", reopen_part)
        self.assertLess(
            reopen_part.index("IsEndpointStillActive(en, initialDeviceId)"),
            reopen_part.index("en.GetDefaultAudioEndpoint(1, 0, out dev)"),
        )

        # FFmpeg startup timeouts & macOS soft-reopen budget fit inside macOS busy-wait ceiling
        ff_start_default = float(
            inspect.signature(ffrec_mod.FfmpegWavRecorder.start).parameters["startup_timeout_sec"].default
        )
        self.assertEqual(ff_start_default, 6.0)
        self.assertEqual(mac_mod.MACOS_FFMPEG_STARTUP_TIMEOUT_SEC, 6.0)
        self.assertEqual(mac_mod.MACOS_STARTUP_REOPEN_MAX, 1)
        self.assertEqual(mac_mod.MACOS_STARTUP_REOPEN_GRACE_SEC, 0.4)
        self.assertEqual(mac_mod.MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC, 2.5)
        self.assertLess(
            mac_mod.MACOS_STARTUP_NONZERO_TIMEOUT_SEC
            + mac_mod.MACOS_STARTUP_REOPEN_GRACE_SEC
            + mac_mod.MACOS_STARTUP_REOPEN_MIN_REMAIN_SEC,
            mac_mod.MACOS_FFMPEG_STARTUP_TIMEOUT_SEC,
        )
        self.assertLess(ff_start_default, mac_mod.MACOS_REC_BUSY_WAIT_TIMEOUT_SEC)
        self.assertLess(mac_mod.MACOS_FFMPEG_STARTUP_TIMEOUT_SEC, mac_mod.MACOS_REC_BUSY_WAIT_TIMEOUT_SEC)

        # Local origin_probe outer timeout > inner subprocess probes (lsof, shared multi-socket tmux, osascript)
        origin_outer = daemon_mod.VoiceInputDaemon._origin_resolve_timeout_sec
        lsof_default = float(
            inspect.signature(sdisc_mod._query_pids_open_files_and_cwds).parameters["timeout"].default
        )
        tmux_sig = inspect.signature(tmux_mod.probe_tmux_snapshot)
        tmux_per_sock = float(tmux_sig.parameters["timeout_sec"].default)
        tmux_total = float(tmux_sig.parameters["total_timeout_sec"].default)
        osascript_default = float(
            inspect.signature(mac_mod.MacOSPlatform._run_osascript).parameters["timeout"].default
        )
        self.assertEqual(tmux_per_sock, tmux_mod.TMUX_PROBE_SOCKET_TIMEOUT_SEC)
        self.assertEqual(tmux_total, tmux_mod.TMUX_PROBE_TOTAL_TIMEOUT_SEC)
        self.assertGreaterEqual(tmux_total, tmux_per_sock)
        self.assertGreater(tmux_mod._MAX_TMUX_SOCKET_TARGETS, 1)
        self.assertLess(tmux_total, tmux_mod._MAX_TMUX_SOCKET_TARGETS * tmux_per_sock)
        self.assertGreater(origin_outer, lsof_default)
        self.assertGreater(origin_outer, tmux_total)
        self.assertGreater(origin_outer, osascript_default)
        self.assertGreater(origin_outer, osascript_default + tmux_total)
        self.assertGreater(origin_outer, lsof_default + tmux_total)
        self.assertLess(mac_mod.MACOS_FG_PROBE_BUDGET_SEC, origin_outer)

        # Verify Apple Terminal full focus chain (AppleScript + tmux list-clients + probe_tmux_snapshot)
        # shares MACOS_FG_PROBE_BUDGET_SEC (< 4.0s origin outer timeout).
        from unittest import mock

        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow

        with tempfile.TemporaryDirectory() as td_mac:
            plat = mac_mod.MacOSPlatform(
                Config(),
                env={"TMUX": "/tmp/fake-tmux,123,0", "PATH": "/usr/bin"},
                cache_dir=Path(td_mac),
            )
            hint = ForegroundWindow(
                hwnd=42,
                process="Terminal",
                title="Terminal",
                bundle_id=mac_mod.APPLE_TERMINAL_BUNDLE_ID,
                pid=999,
                ax_trusted=True,
            )

            # Case 1: AppleScript burns 2.5s -> remaining 1.2s -> list-clients trimmed to 0.8s (0.4s reserved),
            # then burns 0.5s -> probe_tmux_snapshot receives remaining 0.7s; total budget <= 3.7s < 4.0s.
            clock1 = {"t": 0.0}
            seen1: list[tuple[str, float]] = []

            def _fake_osa1(args: list[str], timeout: float = 2.5, **_kw: object) -> object:
                del args
                seen1.append(("osa", float(timeout)))
                clock1["t"] += 2.5
                return type("P", (), {"returncode": 0, "stdout": "at1\x1f42\x1f/dev/ttys001\x1fTerminal\x1f\x1f1", "stderr": ""})()

            def _fake_sub1(cmd: list[str], **kw: object) -> object:
                self.assertIn("list-clients", cmd)
                seen1.append(("list_clients", float(kw["timeout"])))  # type: ignore[arg-type]
                clock1["t"] += 0.5
                return type("P", (), {"returncode": 0, "stdout": f"/dev/ttys001{mac_mod._TMUX_FIELD_SEP}codex\n", "stderr": ""})()

            def _fake_tmux1(**kw: object) -> object:
                seen1.append(("tmux_snap", float(kw["total_timeout_sec"])))  # type: ignore[arg-type]
                return tmux_mod.TmuxServerSnapshot()

            with (
                mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: clock1["t"]),
                mock.patch.object(plat, "_run_osascript", side_effect=_fake_osa1),
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(mac_mod.subprocess, "run", side_effect=_fake_sub1),
                mock.patch.object(mac_mod, "probe_tmux_snapshot", side_effect=_fake_tmux1),
            ):
                fg1 = plat.get_foreground_window(hint=hint)

            self.assertIn("codex", fg1.title)
            self.assertEqual([k for k, _ in seen1], ["osa", "list_clients", "tmux_snap"])
            self.assertAlmostEqual(seen1[0][1], 2.5, places=3)
            self.assertAlmostEqual(seen1[1][1], 0.8, places=3)
            self.assertAlmostEqual(seen1[2][1], 0.7, places=3)
            self.assertLess(clock1["t"] + seen1[2][1], origin_outer)

            # Case 2: AppleScript burns 3.4s -> remaining 0.3s -> low-priority list-clients is skipped
            # so probe_tmux_snapshot still gets the full 0.3s remaining within MACOS_FG_PROBE_BUDGET_SEC.
            clock2 = {"t": 0.0}
            seen2: list[tuple[str, float]] = []

            def _fake_osa2(args: list[str], timeout: float = 2.5, **_kw: object) -> object:
                del args
                seen2.append(("osa", float(timeout)))
                clock2["t"] += 3.4
                return type("P", (), {"returncode": 0, "stdout": "at1\x1f42\x1f/dev/ttys001\x1fTerminal\x1f\x1f1", "stderr": ""})()

            def _fake_tmux2(**kw: object) -> object:
                seen2.append(("tmux_snap", float(kw["total_timeout_sec"])))  # type: ignore[arg-type]
                return tmux_mod.TmuxServerSnapshot()

            with (
                mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: clock2["t"]),
                mock.patch.object(plat, "_run_osascript", side_effect=_fake_osa2),
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(
                    mac_mod.subprocess,
                    "run",
                    side_effect=AssertionError("list-clients must be skipped when budget is tight"),
                ),
                mock.patch.object(mac_mod, "probe_tmux_snapshot", side_effect=_fake_tmux2),
            ):
                plat.get_foreground_window(hint=hint)

            self.assertEqual([k for k, _ in seen2], ["osa", "tmux_snap"])
            self.assertAlmostEqual(seen2[1][1], 0.3, places=3)
            self.assertLess(clock2["t"] + seen2[1][1], origin_outer)

            # Case 3: No-TTY Terminal window + non-empty tmux snapshot -> Darwin ps lookup is clamped to
            # remaining MACOS_FG_PROBE_BUDGET_SEC and skipped altogether when remaining < 0.05s.
            non_empty_snap = tmux_mod.TmuxServerSnapshot(
                clients=(
                    tmux_mod.TmuxClientInfo(
                        session_id="$1",
                        window_id="@1",
                        pane_id="%1",
                        client_tty="/dev/ttys009",
                        client_pid=1001,
                        socket_path="/tmp/fake-tmux",
                    ),
                ),
                panes=(
                    tmux_mod.TmuxPaneInfo(
                        pane_id="%1",
                        session_id="$1",
                        window_id="@1",
                        window_active=True,
                        pane_active=True,
                        pane_pid=1002,
                        pane_tty="/dev/ttys010",
                        socket_path="/tmp/fake-tmux",
                        current_path="/tmp",
                        pane_title="codex",
                    ),
                ),
            )

            # 3a: Remaining budget 0.5s (< 1.5s default) -> ps lookup receives timeout_sec=0.5
            clock3 = {"t": 0.0}
            seen_ps: list[float] = []

            def _fake_osa_no_tty(args: list[str], timeout: float = 2.5, **_kw: object) -> object:
                del args, timeout
                clock3["t"] += 2.5
                return type("P", (), {"returncode": 0, "stdout": "at1\x1f42\x1f\x1fTerminal\x1f", "stderr": ""})()

            def _fake_tmux_burn(**kw: object) -> object:
                del kw
                clock3["t"] += 0.7
                return non_empty_snap

            def _fake_ps_rows(tracker_self: object, *, timeout_sec: float = 1.5) -> list[object]:
                del tracker_self
                seen_ps.append(float(timeout_sec))
                return []

            with (
                mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: clock3["t"]),
                mock.patch.object(plat, "_run_osascript", side_effect=_fake_osa_no_tty),
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(mac_mod, "probe_tmux_snapshot", side_effect=_fake_tmux_burn),
                mock.patch.object(sctx_mod.SessionTracker, "_list_darwin_user_ps_rows", _fake_ps_rows),
            ):
                plat.get_foreground_window(hint=hint)

            self.assertEqual(len(seen_ps), 1)
            self.assertAlmostEqual(seen_ps[0], 0.5, places=3)
            self.assertLess(clock3["t"] + seen_ps[0], origin_outer)

            # 3b: Remaining budget 0.02s (< 0.05s) -> ps lookup is skipped entirely
            clock4 = {"t": 0.0}

            def _fake_osa_heavy(args: list[str], timeout: float = 2.5, **_kw: object) -> object:
                del args, timeout
                clock4["t"] += 3.0
                return type("P", (), {"returncode": 0, "stdout": "at1\x1f42\x1f\x1fTerminal\x1f", "stderr": ""})()

            def _fake_tmux_heavy(**kw: object) -> object:
                del kw
                clock4["t"] += 0.68
                return non_empty_snap

            with (
                mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: clock4["t"]),
                mock.patch.object(plat, "_run_osascript", side_effect=_fake_osa_heavy),
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(mac_mod, "probe_tmux_snapshot", side_effect=_fake_tmux_heavy),
                mock.patch.object(
                    sctx_mod.SessionTracker,
                    "_list_darwin_user_ps_rows",
                    side_effect=AssertionError("ps lookup must be skipped when focus budget is exhausted"),
                ),
            ):
                plat.get_foreground_window(hint=hint)


class TestPhase1BStructuralContracts(unittest.TestCase):
    """Low-maintenance, high-signal AST redlines and shutdown/Linux/IPC budget contracts."""

    def test_hot_paths_never_reference_cold_probes(self) -> None:
        hot_methods = {"get_foreground_window", "deliver_text", "start_recording"}
        banned_refs = {"probe_wsl_host", "compile_mac_shim"}
        for fname in ("platform_win_shim.py", "platform_macos.py"):
            tree = ast.parse((PKG_DIR / fname).read_text(encoding="utf-8"), fname)
            found_methods: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in hot_methods:
                    found_methods.add(node.name)
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Name) and sub.id in banned_refs:
                            self.fail(f"{fname}:{sub.lineno} hot method {node.name}() references {sub.id}")
                        if isinstance(sub, ast.Attribute) and sub.attr in banned_refs:
                            self.fail(f"{fname}:{sub.lineno} hot method {node.name}() references .{sub.attr}")
            self.assertEqual(found_methods, hot_methods, f"missing hot methods in {fname}")

    def test_sqlite_connect_restricted_to_single_readonly_entrypoint_and_remote_probe(self) -> None:
        readonly_allowlist: set[tuple[str, str]] = {
            ("src/agent_voice_input/workspace_ctx.py", "_open_readonly_sqlite"),
            ("src/agent_voice_input/_remote_probe.py", "_open_remote_readonly_sqlite"),
            (".agents/skills/manage-hotwords/scripts/extract_corpus.py", "_open_agy_readonly_sqlite"),
        }
        fixture_allowlist: set[tuple[str, str]] = {
            (".agents/skills/voice-eval/scripts/regress_matrix.py", "_create_wal_sqlite"),
        }
        connect_allowlist = readonly_allowlist | fixture_allowlist

        banned_uri_or_pragma_re = re.compile(
            r"(?i)(?:immutable\s*=\s*1|nolock\s*=\s*1|mode\s*=\s*rwc?\b"
            r"|pragma\s+(?:[\w\"'`\[\]]+\s*\.\s*)?"
            r"(?:wal_checkpoint\b"
            r"|(?:journal_mode|locking_mode|synchronous|wal_autocheckpoint)\s*(?:=|\()"
            r"|query_only\s*(?:=\s*|\(\s*)(?:off|0|false|no)\b))"
        )
        banned_exec_sql_re = re.compile(
            r"(?i)\b(?:attach|detach|vacuum|reindex|insert\s+into|update\s+\w+\s+set|delete\s+from|create\s+table|drop\s+table|alter\s+table|replace\s+into)\b"
        )

        def _extract_static_text(expr: ast.AST) -> str:
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return expr.value
            if isinstance(expr, ast.JoinedStr):
                return "".join(
                    v.value for v in expr.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
                )
            if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                return _extract_static_text(expr.left) + _extract_static_text(expr.right)
            return ""

        def _attr_chain(expr: ast.AST) -> list[str] | None:
            parts: list[str] = []
            cur: ast.AST = expr
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                parts.append(cur.id)
                parts.reverse()
                return parts
            return None

        def _scan_tree(rel_path: str, tree: ast.AST) -> tuple[list[str], set[tuple[str, str]]]:
            errs: list[str] = []
            seen_ro_calls: set[tuple[str, str]] = set()
            parents: dict[int, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[id(child)] = parent

            def _enclosing_fn(node: ast.AST) -> tuple[str, ast.AST | None]:
                cur: ast.AST | None = node
                while cur is not None:
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        return cur.name, cur
                    cur = parents.get(id(cur))
                return "", None

            sqlite_mods: set[str] = set()
            sqlite_ctors: set[str] = set()
            uses_sqlite = False
            ro_factory_names = {
                "open_readonly_sqlite",
                "_open_readonly_sqlite",
                "_open_remote_readonly_sqlite",
                "_open_agy_readonly_sqlite",
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "sqlite3":
                            uses_sqlite = True
                            sqlite_mods.add(alias.asname or alias.name)
                        elif alias.name == "sqlite3.dbapi2":
                            uses_sqlite = True
                            sqlite_mods.add(alias.asname or "sqlite3")
                elif isinstance(node, ast.ImportFrom) and node.module in ("sqlite3", "sqlite3.dbapi2"):
                    uses_sqlite = True
                    for alias in node.names:
                        if alias.name in ("connect", "Connection"):
                            sqlite_ctors.add(alias.asname or alias.name)
                        elif node.module == "sqlite3" and alias.name == "dbapi2":
                            sqlite_mods.add(alias.asname or alias.name)
                elif isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name in ro_factory_names:
                            uses_sqlite = True
                        if (
                            rel_path != "src/agent_voice_input/workspace_ctx.py"
                            and alias.name == "_open_readonly_sqlite"
                        ):
                            errs.append(f"{rel_path}:{node.lineno} imports private _open_readonly_sqlite")
                elif isinstance(node, ast.Call):
                    cf = node.func
                    if (isinstance(cf, ast.Name) and cf.id in ro_factory_names) or (
                        isinstance(cf, ast.Attribute) and cf.attr in ro_factory_names
                    ):
                        uses_sqlite = True

            # Collect docstring Constant node ids so comments/docstrings explaining rules do not false-positive.
            docstring_ids: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        docstring_ids.add(id(node.body[0].value))

            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    enclosing, fn_node = _enclosing_fn(node)
                    key = (rel_path, enclosing)

                    # Block bypassing open_readonly_sqlite via private _open_readonly_sqlite outside workspace_ctx.py
                    if rel_path != "src/agent_voice_input/workspace_ctx.py":
                        if (isinstance(func, ast.Name) and func.id == "_open_readonly_sqlite") or (
                            isinstance(func, ast.Attribute) and func.attr == "_open_readonly_sqlite"
                        ):
                            errs.append(f"{rel_path}:{node.lineno} direct _open_readonly_sqlite() call in {enclosing or '<module>'}")

                    chain = _attr_chain(func)
                    is_sqlite_open = (
                        isinstance(func, ast.Name) and func.id in sqlite_ctors
                    ) or (
                        chain is not None
                        and chain[-1] in ("connect", "Connection")
                        and (
                            (len(chain) == 2 and chain[0] in sqlite_mods)
                            or (len(chain) == 3 and chain[0] in sqlite_mods and chain[1] == "dbapi2")
                        )
                    )

                    if is_sqlite_open:
                        if key not in connect_allowlist:
                            errs.append(f"{rel_path}:{node.lineno} unauthorized sqlite3 open in {enclosing or '<module>'}")
                        elif key in readonly_allowlist:
                            seen_ro_calls.add(key)
                            kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
                            uri_kw = kw_map.get("uri")
                            iso_kw = kw_map.get("isolation_level")
                            if not (isinstance(uri_kw, ast.Constant) and uri_kw.value is True):
                                errs.append(f"{rel_path}:{node.lineno} readonly sqlite open missing uri=True")
                            if not (isinstance(iso_kw, ast.Constant) and iso_kw.value is None):
                                errs.append(f"{rel_path}:{node.lineno} readonly sqlite open missing isolation_level=None")
                            if "timeout" not in kw_map:
                                errs.append(f"{rel_path}:{node.lineno} readonly sqlite open missing explicit timeout=")
                            fn_texts = [
                                _extract_static_text(sub)
                                for sub in ast.walk(fn_node)  # type: ignore[arg-type]
                                if isinstance(sub, (ast.Constant, ast.JoinedStr))
                                and id(sub) not in docstring_ids
                            ]
                            joined_fn = "\n".join(fn_texts)
                            if "mode=ro" not in joined_fn:
                                errs.append(f"{rel_path}:{node.lineno} readonly sqlite factory missing mode=ro")
                            if not re.search(r"(?i)pragma\s+query_only\s*=\s*on", joined_fn):
                                errs.append(f"{rel_path}:{node.lineno} readonly sqlite factory missing PRAGMA query_only = ON")

                    # Forbid write/maintenance SQL inside .execute()/.executemany()/.executescript() in sqlite modules/consumers
                    if (
                        uses_sqlite
                        and key not in fixture_allowlist
                        and isinstance(func, ast.Attribute)
                        and func.attr in ("execute", "executemany", "executescript")
                        and node.args
                    ):
                        sql_txt = _extract_static_text(node.args[0])
                        if sql_txt and (banned_uri_or_pragma_re.search(sql_txt) or banned_exec_sql_re.search(sql_txt)):
                            errs.append(
                                f"{rel_path}:{node.lineno} forbidden write/maintenance SQL in {enclosing or '<module>'}: {sql_txt[:80]!r}"
                            )

                if (
                    uses_sqlite
                    and isinstance(node, (ast.Constant, ast.JoinedStr))
                    and id(node) not in docstring_ids
                ):
                    enclosing, _ = _enclosing_fn(node)
                    if (rel_path, enclosing) in fixture_allowlist:
                        continue
                    txt = _extract_static_text(node)
                    if txt and banned_uri_or_pragma_re.search(txt):
                        errs.append(
                            f"{rel_path}:{getattr(node, 'lineno', 0)} forbidden sqlite URI/PRAGMA in {enclosing or '<module>'}: {txt[:80]!r}"
                        )

            return errs, seen_ro_calls

        # Self-check AST detector on synthetic violations so alias/bypass regressions cannot slip past.
        for bad_src, expected_sub in (
            ("import sqlite3 as sq\ndef f():\n    return sq.connect('x')\n", "unauthorized sqlite3 open"),
            ("import sqlite3.dbapi2 as db\ndef f():\n    return db.connect('x')\n", "unauthorized sqlite3 open"),
            ("import sqlite3.dbapi2\ndef f():\n    return sqlite3.dbapi2.connect('x')\n", "unauthorized sqlite3 open"),
            ("from sqlite3 import dbapi2 as db\ndef f():\n    return db.Connection('x')\n", "unauthorized sqlite3 open"),
            ("from sqlite3.dbapi2 import connect as c\ndef f():\n    return c('x')\n", "unauthorized sqlite3 open"),
            ("from sqlite3 import connect as open_db\ndef f():\n    return open_db('x')\n", "unauthorized sqlite3 open"),
            ("from sqlite3 import Connection\ndef f():\n    return Connection('x')\n", "unauthorized sqlite3 open"),
            ("import sqlite3\ndef f(c):\n    c.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n", "forbidden"),
            (
                "from agent_voice_input.workspace_ctx import open_readonly_sqlite\n"
                "def f(p):\n    with open_readonly_sqlite(p) as c:\n        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')\n",
                "forbidden",
            ),
            ("import sqlite3\ndef f(c):\n    c.execute('PRAGMA main.journal_mode = WAL')\n", "forbidden"),
            ("import sqlite3\ndef f(c):\n    c.execute('PRAGMA main.synchronous(OFF)')\n", "forbidden"),
            ("import sqlite3\ndef f(c):\n    c.execute('PRAGMA query_only = OFF')\n", "forbidden"),
            ("import sqlite3\ndef f(c):\n    c.execute('PRAGMA main.query_only(0)')\n", "forbidden"),
            ("import sqlite3\ndef f():\n    return 'file:a.db?immutable=1'\n", "forbidden sqlite URI/PRAGMA"),
            ("from agent_voice_input.workspace_ctx import _open_readonly_sqlite\n", "imports private _open_readonly_sqlite"),
        ):
            syn_errs, _ = _scan_tree("src/agent_voice_input/synthetic.py", ast.parse(bad_src, "synthetic.py"))
            self.assertTrue(
                any(expected_sub in e for e in syn_errs),
                f"AST self-check failed for {bad_src!r}: got {syn_errs}",
            )
        good_src = (
            "from agent_voice_input.workspace_ctx import open_readonly_sqlite\n"
            "def f(p):\n"
            "    with open_readonly_sqlite(p) as c:\n"
            "        c.execute('PRAGMA table_info(t)')\n"
            "        c.execute('SELECT 1')\n"
        )
        good_errs, _ = _scan_tree("src/agent_voice_input/synthetic_ok.py", ast.parse(good_src, "synthetic_ok.py"))
        self.assertEqual(good_errs, [], f"AST self-check false-positive on valid consumer: {good_errs}")

        scan_files: list[Path] = []
        for py_path in sorted(PKG_DIR.rglob("*.py")):
            if "_vendor" not in py_path.parts:
                scan_files.append(py_path)
        for extra_root in (REPO_ROOT / "scripts", REPO_ROOT / "integrations"):
            if extra_root.is_dir():
                scan_files.extend(sorted(extra_root.rglob("*.py")))
        skills_root = REPO_ROOT / ".agents" / "skills"
        if skills_root.is_dir():
            for skill_scripts in sorted(skills_root.glob("*/scripts")):
                if skill_scripts.is_dir():
                    scan_files.extend(sorted(skill_scripts.rglob("*.py")))

        violations: list[str] = []
        seen_readonly_factories: set[tuple[str, str]] = set()
        for py_path in scan_files:
            rel = py_path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_path.read_text(encoding="utf-8"), str(py_path))
            file_errs, file_ro = _scan_tree(rel, tree)
            violations.extend(file_errs)
            seen_readonly_factories.update(file_ro)

        self.assertEqual(violations, [], f"SQLite zero-interference AST gate violations:\n" + "\n".join(violations))
        self.assertEqual(
            seen_readonly_factories,
            readonly_allowlist,
            f"Expected all whitelisted read-only SQLite factories to be verified: missing={readonly_allowlist - seen_readonly_factories}",
        )

    def test_shim_rpc_default_allow_retry_is_false(self) -> None:
        from agent_voice_input.platform_common import JsonlShimMixin

        sig = inspect.signature(JsonlShimMixin._shim_rpc)
        self.assertIn("allow_retry", sig.parameters)
        self.assertIs(sig.parameters["allow_retry"].default, False)

    def test_platform_macos_has_no_fg_tls_or_threading_local(self) -> None:
        tree = ast.parse((PKG_DIR / "platform_macos.py").read_text(encoding="utf-8"), "platform_macos.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_fg_tls":
                self.fail(f"platform_macos.py:{node.lineno} must not reference _fg_tls")
            if isinstance(node, ast.Attribute) and node.attr == "_fg_tls":
                self.fail(f"platform_macos.py:{node.lineno} must not reference ._fg_tls")
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "local"
                and isinstance(node.value, ast.Name)
                and node.value.id == "threading"
            ):
                self.fail(f"platform_macos.py:{node.lineno} must not use threading.local")

    def test_entry_cli_shared_ipc_timeouts_and_zero_heavy_or_pkg_imports(self) -> None:
        from agent_voice_input import _entry as entry_mod
        from agent_voice_input import cli as cli_mod

        self.assertIs(cli_mod.FAST_IPC_TIMEOUTS, entry_mod.FAST_IPC_TIMEOUTS)
        self.assertEqual(set(entry_mod.FAST_IPC_TIMEOUTS.keys()), {"toggle", "cancel"})
        self.assertGreater(entry_mod.FAST_IPC_TIMEOUTS["toggle"], entry_mod.FAST_IPC_TIMEOUTS["cancel"])

        # _entry.py top-level imports must remain strictly limited to `sys` + zero-import package root constants
        entry_tree = ast.parse((PKG_DIR / "_entry.py").read_text(encoding="utf-8"), "_entry.py")
        top_imports: list[str] = []
        for stmt in entry_tree.body:
            if isinstance(stmt, ast.Import):
                top_imports.extend(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom):
                top_imports.append(f"from {'.' * stmt.level}{stmt.module or ''}")
        self.assertEqual(top_imports, ["sys", "from ."])

        # Inside _entry.py functions, only lightweight stdlib + deferred cli.main in main()
        allowed_entry_local = {"json", "os", "socket", "time"}
        for node in ast.walk(entry_tree):
            if isinstance(node, ast.FunctionDef):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Import):
                        for alias in sub.names:
                            self.assertIn(
                                alias.name,
                                allowed_entry_local,
                                f"_entry.py:{sub.lineno} imports heavy module {alias.name!r}",
                            )
                    elif isinstance(sub, ast.ImportFrom):
                        self.assertEqual(node.name, "main", f"unexpected ImportFrom in _entry.{node.name}")
                        self.assertEqual(sub.module, "agent_voice_input.cli")

        # cli.py must import FAST_IPC_TIMEOUTS from the shared zero-import package root
        cli_tree = ast.parse((PKG_DIR / "cli.py").read_text(encoding="utf-8"), "cli.py")
        cli_imports_fast = any(
            isinstance(n, ast.ImportFrom)
            and n.level == 1
            and n.module is None
            and any(a.name == "FAST_IPC_TIMEOUTS" for a in n.names)
            for n in ast.walk(cli_tree)
        )
        self.assertTrue(cli_imports_fast, "cli.py must import shared FAST_IPC_TIMEOUTS from .")

        # _remote_probe.py must stay 100% self-contained (zero package-internal imports)
        rp_tree = ast.parse((PKG_DIR / "_remote_probe.py").read_text(encoding="utf-8"), "_remote_probe.py")
        for node in ast.walk(rp_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith("agent_voice_input"),
                        f"_remote_probe.py:{node.lineno} imports package module {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level, 0, f"_remote_probe.py:{node.lineno} must not use relative imports"
                )
                mod = node.module or ""
                self.assertFalse(
                    mod.startswith("agent_voice_input"),
                    f"_remote_probe.py:{node.lineno} imports package module {mod}",
                )

    def test_shutdown_and_linux_budget_invariants(self) -> None:
        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input import control_ipc as ipc_mod
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input import linux_hotkeys_gnome as lhk_gnome_mod
        from agent_voice_input import linux_hotkeys_kde as lhk_kde_mod
        from agent_voice_input import platform_linux as linux_mod

        # Shutdown single source of truth & outer > inner invariants
        self.assertEqual(ipc_mod.DAEMON_CLOSE_BUDGET_SEC, 12.0)
        self.assertEqual(
            ipc_mod.DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
            ipc_mod.DAEMON_CLOSE_BUDGET_SEC + 3.0,
        )
        sig_stop = inspect.signature(cli_run_mod._cmd_stop)
        self.assertEqual(
            float(sig_stop.parameters["graceful_timeout_sec"].default),
            ipc_mod.DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
        )
        self.assertEqual(
            float(sig_stop.parameters["term_timeout_sec"].default),
            ipc_mod.DAEMON_STOP_TERM_TIMEOUT_SEC,
        )
        self.assertGreater(
            ipc_mod.DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
            ipc_mod.DAEMON_CLOSE_BUDGET_SEC,
        )
        self.assertGreater(
            ipc_mod.DAEMON_CLOSE_BUDGET_SEC,
            daemon_mod._CLOSE_JOIN_TIMEOUT_SEC + daemon_mod._PLATFORM_CLOSE_RESERVE_SEC,
        )
        self.assertGreaterEqual(dp_mod.ONCE_ARCHIVE_WAIT_SAFETY_SEC, 10.0)
        self.assertLess(dp_mod.ONCE_ARCHIVE_TRANSCODE_BUDGET_SEC, dp_mod.ONCE_ARCHIVE_WAIT_SAFETY_SEC - 3.0)
        self.assertGreaterEqual(dp_mod.LOCAL_OPTIONAL_CONTEXT_SOFT_CAP_SEC, 2.0)
        self.assertLessEqual(dp_mod.LOCAL_OPTIONAL_CONTEXT_SOFT_CAP_SEC, 3.0)

        # Linux focus, delivery, probe, and hotkeys budget invariants
        origin_outer = daemon_mod.VoiceInputDaemon._origin_resolve_timeout_sec
        self.assertLess(linux_mod.LINUX_FG_PROBE_BUDGET_SEC, origin_outer)
        self.assertGreaterEqual(linux_mod.LINUX_DELIVER_BUDGET_SEC, 5.0)
        self.assertGreaterEqual(
            linux_mod.LINUX_PROBE_HOST_BUDGET_SEC, linux_mod.LINUX_FG_PROBE_BUDGET_SEC
        )
        self.assertLessEqual(
            linux_mod.LINUX_FFMPEG_STARTUP_TIMEOUT_SEC,
            linux_mod.LINUX_BT_FFMPEG_STARTUP_TIMEOUT_SEC,
        )
        self.assertGreater(lhk_gnome_mod._DEFAULT_GSETTINGS_BUDGET_SEC, 0.0)
        self.assertGreater(lhk_kde_mod._DEFAULT_KDE_STATUS_BUDGET_SEC, 0.0)
        self.assertGreater(
            lhk_kde_mod._DEFAULT_KDE_SETUP_BUDGET_SEC,
            lhk_kde_mod._KDE_ROLLBACK_BUDGET_SEC + lhk_kde_mod._KDE_UNLOAD_POLL_TIMEOUT_SEC,
        )

    def test_except_base_exception_audit_never_silently_swallows_operation_cancelled(self) -> None:
        # Audited non-raising boundaries that store exceptions for caller-thread re-raise or startup cleanup
        audited_non_raising = {
            ("http_transport.py", "_worker"),
            ("daemon_pipeline.py", "_bg"),
            ("platform_macos.py", "start_recording"),
        }
        seen_non_raising: set[tuple[str, str]] = set()
        violations: list[str] = []

        for py_path in sorted(PKG_DIR.rglob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), str(py_path))
            parents: dict[int, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[id(child)] = parent

            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                is_be = False
                if isinstance(node.type, ast.Name) and node.type.id == "BaseException":
                    is_be = True
                elif isinstance(node.type, ast.Tuple):
                    is_be = any(
                        isinstance(elt, ast.Name) and elt.id == "BaseException"
                        for elt in node.type.elts
                    )
                if not is_be:
                    continue

                enclosing = "<module>"
                cur: ast.AST | None = node
                while cur is not None:
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        enclosing = cur.name
                        break
                    cur = parents.get(id(cur))

                has_raise = any(isinstance(sub, ast.Raise) for sub in ast.walk(node))
                if not has_raise:
                    key = (py_path.name, enclosing)
                    seen_non_raising.add(key)
                    if key not in audited_non_raising:
                        violations.append(f"{py_path.name}:{node.lineno} in {enclosing}()")

        self.assertEqual(
            violations,
            [],
            f"un-audited `except BaseException:` without raise (risks swallowing OperationCancelled): {violations}",
        )
        self.assertEqual(
            seen_non_raising,
            audited_non_raising,
            f"stale entries in audited BaseException allowlist: {audited_non_raising - seen_non_raising}",
        )


class TestPhase1BRealBoundaryGuards(unittest.TestCase):
    """Real stdlib boundary tests (upper-bound timing only to stay rock-solid on slow CI)."""

    @unittest.skipIf(os.name == "nt", "POSIX-only: AF_UNIX control.sock slow-drip test")
    def test_control_ipc_and_fast_entry_enforce_total_deadline_under_slow_drip_peer(self) -> None:
        import io
        import socket
        import threading
        import time
        from unittest import mock

        from agent_voice_input import _entry as entry_mod
        from agent_voice_input import control_ipc as ipc_mod
        from agent_voice_input.cancel import deadline_after

        def _spawn_slow_drip_peer(peer_sock: socket.socket, stop_ev: threading.Event) -> threading.Thread:
            def _drip() -> None:
                try:
                    peer_sock.settimeout(0.5)
                    try:
                        peer_sock.recv(4096)
                    except OSError:
                        pass
                    while not stop_ev.is_set():
                        try:
                            peer_sock.sendall(b" ")
                        except OSError:
                            break
                        stop_ev.wait(0.03)
                finally:
                    try:
                        peer_sock.close()
                    except OSError:
                        pass

            th = threading.Thread(target=_drip, daemon=True)
            th.start()
            return th

        # 1. control_ipc._exchange_control_socket via real socketpair
        c1, s1 = socket.socketpair()
        stop1 = threading.Event()
        th1 = _spawn_slow_drip_peer(s1, stop1)
        try:
            t0 = time.monotonic()
            with self.assertRaises((TimeoutError, socket.timeout)):
                ipc_mod._exchange_control_socket(c1, b'{"cmd":"status"}\n', deadline_after(0.2))
            self.assertLess(time.monotonic() - t0, 2.0)
        finally:
            stop1.set()
            c1.close()
            th1.join(timeout=10.0)

        # 2. _entry._exchange_control_socket via real socketpair
        c2, s2 = socket.socketpair()
        stop2 = threading.Event()
        th2 = _spawn_slow_drip_peer(s2, stop2)
        try:
            t0 = time.monotonic()
            with self.assertRaises((TimeoutError, socket.timeout)):
                entry_mod._exchange_control_socket(c2, b'{"cmd":"cancel"}\n', time.monotonic() + 0.2)
            self.assertLess(time.monotonic() - t0, 2.0)
        finally:
            stop2.set()
            c2.close()
            th2.join(timeout=10.0)

        # 3. End-to-end AF_UNIX control.sock slow drip against both send_control_command and _try_fast_control_command
        with tempfile.TemporaryDirectory(prefix="avi-drip-") as td:
            rt = Path(td)
            sock_path = rt / "control.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_stop = threading.Event()
            srv.bind(str(sock_path))
            srv.listen(4)
            srv.settimeout(0.1)
            drip_threads: list[threading.Thread] = []

            def _accept_loop() -> None:
                while not srv_stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    drip_threads.append(_spawn_slow_drip_peer(conn, srv_stop))

            acc_th = threading.Thread(target=_accept_loop, daemon=True)
            acc_th.start()
            try:
                t0 = time.monotonic()
                with self.assertRaises((TimeoutError, socket.timeout)):
                    ipc_mod.send_control_command(rt, {"cmd": "status"}, timeout_sec=0.2)
                self.assertLess(time.monotonic() - t0, 2.0)

                err_buf = io.StringIO()
                t1 = time.monotonic()
                with (
                    mock.patch.dict(entry_mod.FAST_IPC_TIMEOUTS, {"cancel": 0.2}),
                    mock.patch.object(sys, "stderr", err_buf),
                ):
                    rc = entry_mod._try_fast_control_command(
                        ["cancel"],
                        env={"AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)},
                    )
                self.assertEqual(rc, 1)
                self.assertIn("timed out", err_buf.getvalue().lower())
                self.assertLess(time.monotonic() - t1, 2.0)
            finally:
                srv_stop.set()
                srv.close()
                acc_th.join(timeout=10.0)
                for dth in drip_threads:
                    dth.join(timeout=10.0)

    def test_readonly_sqlite_lock_deadline_cancel_and_corruption_boundaries(self) -> None:
        import sqlite3
        import threading
        import time

        from agent_voice_input.cancel import CancelToken, OperationCancelled, deadline_after
        from agent_voice_input.workspace_ctx import open_readonly_sqlite

        with tempfile.TemporaryDirectory(prefix="avi-sql-") as td:
            root = Path(td)
            db_path = root / "test.sqlite"
            wconn = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                wconn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
                wconn.executemany("INSERT INTO items VALUES (?, ?)", [(i, f"v{i}") for i in range(200)])

                # 1. Pre-expired deadline & pre-cancelled token short-circuit immediately
                with self.assertRaises(TimeoutError):
                    with open_readonly_sqlite(
                        db_path, wsl=False, deadline=time.monotonic() - 0.1, raise_on_error=True
                    ):
                        pass
                pre_tok = CancelToken()
                pre_tok.cancel("already_done")
                with self.assertRaises(OperationCancelled) as cm_pre:
                    with open_readonly_sqlite(
                        db_path, wsl=False, cancel_token=pre_tok, raise_on_error=True
                    ):
                        pass
                self.assertEqual(cm_pre.exception.reason, "already_done")

                # 2. Exclusive lock wait clamped by deadline (min(0.3, rem))
                wconn.execute("BEGIN EXCLUSIVE")
                wconn.execute("INSERT INTO items VALUES (9999, 'locked')")
                t0 = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError) as cm_lock:
                    with open_readonly_sqlite(
                        db_path, wsl=False, deadline=deadline_after(0.08), raise_on_error=True
                    ) as rconn:
                        self.assertIsNotNone(rconn)
                        rconn.execute("SELECT COUNT(*) FROM items").fetchone()  # type: ignore[union-attr]
                self.assertIn("locked", str(cm_lock.exception).lower())
                self.assertLess(time.monotonic() - t0, 2.0)
                wconn.execute("ROLLBACK")
            finally:
                wconn.close()

            heavy_sql = (
                "WITH RECURSIVE cnt(x) AS ("
                "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 50000000"
                ") SELECT SUM(x) FROM cnt"
            )

            # 3. Slow query interrupted via set_progress_handler at deadline
            t1 = time.monotonic()
            with self.assertRaises(TimeoutError):
                with open_readonly_sqlite(
                    db_path, wsl=False, deadline=deadline_after(0.12), raise_on_error=True
                ) as rconn:
                    self.assertIsNotNone(rconn)
                    rconn.execute(heavy_sql).fetchone()  # type: ignore[union-attr]
            self.assertLess(time.monotonic() - t1, 2.5)

            # 4. Cross-thread cancel_token.cancel() interrupts via conn.interrupt()
            tok = CancelToken()
            query_running = threading.Event()

            def _canceller() -> None:
                if query_running.wait(timeout=10.0):
                    tok.cancel("user_cancelled")

            cth = threading.Thread(target=_canceller, daemon=True)
            cth.start()
            t2 = time.monotonic()
            try:
                with self.assertRaises(OperationCancelled) as cm_c:
                    with open_readonly_sqlite(
                        db_path, wsl=False, cancel_token=tok, raise_on_error=True
                    ) as rconn:
                        self.assertIsNotNone(rconn)
                        assert rconn is not None
                        rconn.create_function(
                            "notify_running", 0, lambda: (query_running.set(), 1)[1]
                        )
                        heavy_notifying_sql = heavy_sql.replace(
                            "SELECT 1 UNION ALL",
                            "SELECT notify_running() UNION ALL",
                        )
                        rconn.execute(heavy_notifying_sql).fetchone()
                self.assertEqual(cm_c.exception.reason, "user_cancelled")
                self.assertLess(time.monotonic() - t2, 2.0)
            finally:
                query_running.set()
                cth.join(timeout=10.0)

            # 5. Genuine database corruption must preserve original sqlite3.DatabaseError diagnostic
            corrupt_path = root / "corrupt.sqlite"
            corrupt_path.write_bytes(b"not-a-valid-sqlite-database-header" * 64)
            with self.assertRaises(sqlite3.DatabaseError) as cm_bad:
                with open_readonly_sqlite(
                    corrupt_path,
                    wsl=False,
                    deadline=deadline_after(10.0),
                    cancel_token=CancelToken(),
                    raise_on_error=True,
                ) as bconn:
                    self.assertIsNotNone(bconn)
                    bconn.execute("SELECT name FROM sqlite_master").fetchall()  # type: ignore[union-attr]
            self.assertNotIsInstance(cm_bad.exception, TimeoutError)
            self.assertIn("not a database", str(cm_bad.exception).lower())

    def test_local_optional_context_soft_cap_preserves_turns_and_avoids_negative_cache_or_cursor_advance(
        self,
    ) -> None:
        import json
        import time
        from unittest import mock

        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.session_ctx import SessionTracker
        from agent_voice_input.workspace_ctx import SessionMatch

        with tempfile.TemporaryDirectory(prefix="avi-optcap-") as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            jsonl = root / "sess.jsonl"
            jsonl.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": "fix sqlite timeout"}}) + "\n",
                encoding="utf-8",
            )
            match = SessionMatch(
                cli="claude",
                session_id="sid-optcap-1",
                jsonl_path=str(jsonl),
                cwd=str(ws),
                matched_by="title_uuid",
            )
            tr = SessionTracker(home_dir=root, runtime_dir=root / "rt", env={"HOME": str(root)})

            # 1. Cancelled before sync: must NOT advance incremental byte_offset cursor
            tok = CancelToken()
            tok.cancel("cancelled")
            snap_c = tr.sync_session(match=match, cancel_token=tok, optional_budget_sec=2.5)
            self.assertIsNone(snap_c)
            self.assertNotIn(match.session_key, tr._states)

            # 2. Already-expired optional_deadline: preserves complete transcript turns, skips optional git/repo/prior,
            #    and does NOT write negative cache entries into _git_cache / _repo_cache / _prior_cache
            with (
                mock.patch("agent_voice_input.session_ctx.read_git_status_summary") as m_git,
                mock.patch("agent_voice_input.session_ctx.read_repo_structure") as m_repo,
            ):
                snap_ok = tr.sync_session(
                    match=match,
                    optional_deadline=time.monotonic() - 0.1,
                    cold_start_fallback="auto",
                )
            self.assertIsNotNone(snap_ok)
            assert snap_ok is not None
            self.assertEqual(len(snap_ok.clean_turns), 1)
            self.assertIn("fix sqlite timeout", snap_ok.clean_turns[0][1])
            self.assertEqual(m_git.call_count, 0)
            self.assertEqual(m_repo.call_count, 0)
            self.assertNotIn(str(ws), tr._git_cache)
            self.assertNotIn(str(ws), tr._repo_cache)
            self.assertEqual(len(tr._prior_cache), 0)

    @unittest.skipIf(os.name == "nt", "POSIX-only: self-signaled SIGTERM urgent shutdown test")
    def test_busy_daemon_stop_shares_single_deadline_urgent_sigterm_skips_archive_and_releases_lock(
        self,
    ) -> None:
        import threading
        import time
        from unittest import mock

        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input.asr_base import BaseAsrProvider
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.config import Config
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
        from agent_voice_input.refiner_core import NoopRefiner

        class _DummyAsr(BaseAsrProvider):
            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: object = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                return AsrResult(text="ok")

        class _SpyPlatform:
            def __init__(self) -> None:
                self.close_deadlines: list[float | None] = []

            def start_event_listener(self, cb: object, *, stop_evt: object = None) -> None:
                del cb

            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow()

            def deliver_text(self, *a: object, **kw: object) -> PasteOutcome:
                del a, kw
                return PasteOutcome(True, True, "ok", "", False)

            def close(self, *, deadline: float | None = None) -> None:
                self.close_deadlines.append(deadline)

        with tempfile.TemporaryDirectory(prefix="avi-stop-") as td:
            rt = Path(td)
            plat = _SpyPlatform()
            daemon = VoiceInputDaemon(
                Config(),
                platform=plat,
                asr_provider=_DummyAsr(),
                refiner=NoopRefiner(),
                runtime_dir=rt,
                env={"HOME": td},
            )
            daemon.acquire_lock()

            # Attach a slow archive thread blocked on an event
            archive_release = threading.Event()
            in_archive_join = threading.Event()

            class _ObservedArchiveThread(threading.Thread):
                def join(self, timeout: float | None = None) -> None:
                    in_archive_join.set()
                    super().join(timeout=timeout)

            slow_arch = _ObservedArchiveThread(target=lambda: archive_release.wait(15.0), daemon=True)
            slow_arch.start()
            daemon._register_archive_thread(slow_arch)

            # First _initiate_shutdown locks _close_deadline; second call reuses exact same deadline
            from agent_voice_input.cancel import deadline_after as _real_deadline_after

            real_mono = time.monotonic
            mono_shift = [0.0]

            def _shifted_deadline_after(seconds: float, *, clock: object = None) -> float:
                eff_clock = (lambda: real_mono() + mono_shift[0]) if clock is None else clock
                return _real_deadline_after(seconds, clock=eff_clock)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.daemon.deadline_after", side_effect=_shifted_deadline_after):
                daemon._initiate_shutdown()
                dl_first = daemon._close_deadline
                self.assertIsNotNone(dl_first)
                mono_shift[0] += 1.0
                daemon._initiate_shutdown()
                self.assertEqual(daemon._close_deadline, dl_first)

            # Trigger urgent shutdown via real SIGTERM handler during serve_forever -> close(),
            # verifying SIGTERM sets _shutdown_urgent_evt, skips slow archive wait, passes locked
            # deadline to platform.close, and frees daemon.lock.
            import os
            import signal

            orig_close = daemon.close
            urgent_seen_in_close: list[bool] = []

            def _wrapped_close() -> None:
                stop_uth = threading.Event()

                def _send_term() -> None:
                    if in_archive_join.wait(timeout=10.0) and not stop_uth.is_set():
                        os.kill(os.getpid(), signal.SIGTERM)

                uth = threading.Thread(target=_send_term, daemon=True)
                uth.start()
                try:
                    orig_close()
                    urgent_seen_in_close.append(daemon._shutdown_urgent_evt.is_set())
                finally:
                    stop_uth.set()
                    in_archive_join.set()
                    uth.join(timeout=10.0)

            t0 = time.monotonic()
            try:
                daemon.close = _wrapped_close  # type: ignore[method-assign]
                daemon.serve_forever()
                elapsed = time.monotonic() - t0
            finally:
                archive_release.set()
                slow_arch.join(timeout=10.0)

            self.assertEqual(urgent_seen_in_close, [True], "SIGTERM during close must set _shutdown_urgent_evt")
            self.assertLess(elapsed, 2.0, "urgent SIGTERM must skip slow archive wait during close()")
            self.assertEqual(plat.close_deadlines, [dl_first])
            self.assertIsNone(daemon._lock_fd)

            # Confirm daemon.lock is cleanly released and immediately re-claimable
            claimed_lock = cli_run_mod._try_claim_daemon_lock(rt, time.monotonic() + 10.0)
            self.assertIsNotNone(claimed_lock, "daemon.lock must be cleanly released after close()")
            if claimed_lock is not None:
                claimed_lock.release()


class TestDocsContractDriftGuards(unittest.TestCase):
    def test_roadmap_baseline_matches_package_version(self) -> None:
        from agent_voice_input import __version__

        roadmap_text = (REPO_ROOT / "ROADMAP.md").read_text(encoding="utf-8")
        m = re.search(r"当前已发布基线[^`]*`v([0-9]+\.[0-9]+\.[0-9]+)`", roadmap_text)
        self.assertIsNotNone(m, "ROADMAP.md must declare `当前已发布基线` with `vX.Y.Z`")
        assert m is not None
        self.assertEqual(
            m.group(1),
            __version__,
            f"ROADMAP.md baseline v{m.group(1)} drifted from agent_voice_input.__version__={__version__!r}",
        )

    def test_agents_md_tier1_modules_match_coverage_script(self) -> None:
        tier1_list, _, _ = _load_coverage_tier_modules()
        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        m = re.search(r"第一档纯确定性逻辑核（([^）]+)）", agents_text)
        self.assertIsNotNone(m, "AGENTS.md must list Tier 1 modules inside `第一档纯确定性逻辑核（...）`")
        assert m is not None
        doc_modules = tuple(re.findall(r"`([A-Za-z0-9_]+)`", m.group(1)))
        self.assertEqual(
            doc_modules,
            tier1_list,
            f"AGENTS.md Tier 1 module list drifted from scripts/check_coverage.py: {doc_modules!r} != {tier1_list!r}",
        )

    def test_readme_pypi_render_uses_absolute_links_and_no_github_alerts(self) -> None:
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        # Strip fenced code blocks (``` or ~~~) so code examples do not trigger false positives.
        stripped = re.sub(r"(?ms)^[ \t]*(?:```|~~~)[^\n]*\n.*?^[ \t]*(?:```|~~~)[ \t]*$", "", readme_text)

        def _is_pypi_safe_url(raw_url: str) -> bool:
            target = raw_url.strip().split()[0].strip("<>")
            return target.startswith(("https://", "http://", "#", "mailto:"))

        def _find_bad_pypi_links(text: str) -> list[str]:
            found: list[str] = []
            # Iteratively unwrap nested inline links/images (e.g. [![badge](img)](target))
            # so both inner image URLs and outer link targets are validated.
            scan = text
            while True:
                matched_any = False
                for match in re.finditer(r"!?\[[^\[\]]*\]\(([^)]+)\)", scan):
                    matched_any = True
                    url = match.group(1).strip()
                    if not _is_pypi_safe_url(url):
                        found.append(f"inline: {match.group(0)}")
                if not matched_any:
                    break
                scan = re.sub(r"!?\[[^\[\]]*\]\([^)]+\)", "LINK", scan)
            for match in re.finditer(r"^\s*\[[^\]]+\]:\s*(\S+)", text, flags=re.M):
                url = match.group(1).strip()
                if not _is_pypi_safe_url(url):
                    found.append(f"ref: {match.group(0).strip()}")
            for match in re.finditer(r"""(?:src|href)\s*=\s*['"]([^'"]+)['"]""", text, flags=re.I):
                url = match.group(1).strip()
                if not _is_pypi_safe_url(url):
                    found.append(f"html: {match.group(0)}")
            return found

        # Self-check: nested badge links with a relative outer target must be caught.
        self.assertTrue(
            _find_bad_pypi_links("[![badge](https://example.org/b.svg)](./doc.md)"),
            "nested badge link with relative outer target must be detected",
        )
        self.assertEqual(
            _find_bad_pypi_links("[![badge](https://example.org/b.svg)](https://example.org/doc)"),
            [],
        )

        bad_links = _find_bad_pypi_links(stripped)

        self.assertEqual(
            bad_links,
            [],
            f"README.md must use absolute URLs (PyPI does not resolve repo-relative paths): {bad_links}",
        )

        gh_alerts = re.findall(
            r"^\s*>\s*\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]",
            stripped,
            flags=re.M | re.I,
        )
        self.assertEqual(
            gh_alerts,
            [],
            f"README.md must not use GitHub-only alert syntax unsupported on PyPI: {gh_alerts}",
        )

    def test_vendored_py_zerokit_matches_vendor_txt_sha256(self) -> None:
        import hashlib

        vendor_dir = PKG_DIR / "_vendor"
        manifest_path = vendor_dir / "vendor.txt"
        self.assertTrue(manifest_path.is_file(), f"missing vendoring manifest: {manifest_path}")

        def _parse_vendor_manifest(
            text: str,
            *,
            expected_version: str | None = None,
        ) -> tuple[str, tuple[str, ...], dict[str, str]]:
            version_lines: list[str] = []
            module_lines: list[str] = []
            expected_hashes: dict[str, str] = {}
            for line_no, raw in enumerate(text.splitlines(), start=1):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("# modules:"):
                    module_lines.append(line.split(":", 1)[1].strip())
                    continue
                if line.startswith("# sha256 "):
                    parts = line.split()
                    if len(parts) != 4:
                        raise AssertionError(f"malformed sha256 line {line_no} in vendor.txt: {raw!r}")
                    rel_path, digest = parts[2], parts[3]
                    if not rel_path.startswith("py_zerokit/"):
                        raise AssertionError(f"unexpected vendored path in vendor.txt: {rel_path!r}")
                    if not re.fullmatch(r"[0-9a-f]{64}", digest):
                        raise AssertionError(f"invalid sha256 digest for {rel_path}")
                    if rel_path in expected_hashes:
                        raise AssertionError(f"duplicate sha256 path in vendor.txt: {rel_path!r}")
                    expected_hashes[rel_path] = digest
                    continue
                if line.startswith("#"):
                    continue
                version_lines.append(line)

            if len(version_lines) != 1:
                raise AssertionError(
                    f"vendor.txt must contain exactly 1 version requirement line, got {version_lines!r}"
                )
            version_spec = version_lines[0]
            version_match = re.fullmatch(r"py-zerokit==(\d+\.\d+\.\d+(?:[A-Za-z0-9._+-]*)?)", version_spec)
            if not version_match:
                raise AssertionError(f"malformed py-zerokit version spec in vendor.txt: {version_spec!r}")
            manifest_version = version_match.group(1)
            if expected_version is not None and manifest_version != expected_version:
                raise AssertionError(
                    f"vendor.txt version {manifest_version!r} does not match vendored py_zerokit.__version__ {expected_version!r}"
                )

            if len(module_lines) != 1 or not module_lines[0]:
                raise AssertionError(
                    f"vendor.txt must contain exactly 1 non-empty '# modules:' line, got {module_lines!r}"
                )
            modules = tuple(m.strip() for m in module_lines[0].split(","))
            if any(not re.fullmatch(r"[a-z][a-z0-9_]*", m) for m in modules) or len(set(modules)) != len(modules):
                raise AssertionError(f"invalid or duplicate module list in vendor.txt: {modules!r}")

            return version_spec, modules, expected_hashes

        # Self-check: parser must reject malformed version specs, version mismatch, and duplicate sha256 path entries.
        dummy_hex = "a" * 64
        with self.assertRaises(AssertionError):
            _parse_vendor_manifest(f"# modules: toml\npy-zerokit>=0.2.0\n# sha256 py_zerokit/toml.py {dummy_hex}\n")
        with self.assertRaises(AssertionError):
            _parse_vendor_manifest(
                f"# modules: toml\npy-zerokit==0.0.0\n# sha256 py_zerokit/toml.py {dummy_hex}\n",
                expected_version="0.2.0",
            )
        with self.assertRaises(AssertionError):
            _parse_vendor_manifest(
                f"# modules: toml\npy-zerokit==0.2.0\n"
                f"# sha256 py_zerokit/toml.py {dummy_hex}\n"
                f"# sha256 py_zerokit/toml.py {dummy_hex}\n"
            )

        from agent_voice_input._vendor import py_zerokit as vendored_py_zerokit

        actual_version = vendored_py_zerokit.__version__
        version_spec, declared_modules, expected = _parse_vendor_manifest(
            manifest_path.read_text(encoding="utf-8"),
            expected_version=actual_version,
        )
        self.assertEqual(version_spec, f"py-zerokit=={actual_version}")
        self.assertGreater(len(expected), 0, "vendor.txt must list at least one vendored file sha256")

        pkg_root = vendor_dir / "py_zerokit"
        self.assertTrue(pkg_root.is_dir(), f"missing vendored package directory: {pkg_root}")
        actual_top_modules = sorted(
            p.stem
            for p in pkg_root.glob("*.py")
            if p.is_file() and not p.name.startswith("_")
        )
        self.assertEqual(
            sorted(declared_modules),
            actual_top_modules,
            f"vendor.txt '# modules:' {declared_modules!r} must match vendored top-level modules {actual_top_modules!r}",
        )
        for mod in declared_modules:
            self.assertIn(f"py_zerokit/{mod}.py", expected)
        actual_rels = sorted(
            p.relative_to(vendor_dir).as_posix()
            for p in pkg_root.rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and p.suffix not in (".pyc", ".pyo")
        )
        self.assertEqual(
            actual_rels,
            sorted(expected.keys()),
            "Vendored files under _vendor/py_zerokit/ must exactly match vendor.txt manifest",
        )

        mismatches: list[str] = []
        for rel_path, want_hex in sorted(expected.items()):
            raw_bytes = (vendor_dir / rel_path).read_bytes()
            got_hex = hashlib.sha256(raw_bytes).hexdigest()
            if got_hex != want_hex:
                crlf_hint = ""
                if (
                    b"\r\n" in raw_bytes
                    and hashlib.sha256(raw_bytes.replace(b"\r\n", b"\n")).hexdigest() == want_hex
                ):
                    crlf_hint = (
                        " (pure CRLF line-ending mismatch; preserve any local edits first, "
                        "then re-checkout LF per .gitattributes)"
                    )
                mismatches.append(f"{rel_path}: expected {want_hex}, got {got_hex}{crlf_hint}")
        self.assertEqual(mismatches, [], f"Vendored file SHA-256 mismatch: {mismatches}")


if __name__ == "__main__":
    unittest.main()
