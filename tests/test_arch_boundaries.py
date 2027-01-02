"""Architecture boundary AST redlines and unit tests for Layer-4 ``_os_compat`` & Layer-3 ``WinShimPlatformBase``."""
from __future__ import annotations

import ast
import contextlib
import ctypes
import errno
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
PKG_DIR = SRC_ROOT / "agent_voice_input"
TESTS_DIR = REPO_ROOT / "tests"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import cli_run  # noqa: E402
from agent_voice_input import hotwords_edit  # noqa: E402
from agent_voice_input import integrate as integrate_mod  # noqa: E402
from agent_voice_input import session_discovery  # noqa: E402
from agent_voice_input import session_registry  # noqa: E402
from agent_voice_input._vendor.py_zerokit import atomic_io as _zerokit_atomic_io  # noqa: E402
from agent_voice_input._vendor.py_zerokit import file_lock as _zerokit_file_lock  # noqa: E402
from agent_voice_input._vendor.py_zerokit import private_fs as _zerokit_private_fs  # noqa: E402
from agent_voice_input.config import Config, ConfigError  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402
from agent_voice_input.platform_win_shim import WinShimPlatformBase  # noqa: E402
from agent_voice_input.platform_windows import WindowsPlatform  # noqa: E402
from agent_voice_input.platform_wsl import WslPlatform  # noqa: E402
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    assert_private_file_mode,
    harden_private_path,
)

# Layer-1 pure business / deterministic core & pipeline modules (must NEVER contain
# win32/nt branches, ctypes imports, or fcntl imports).
LAYER_1_MODULES: tuple[str, ...] = (
    "daemon_pipeline.py",
    "asr_base.py",
    "asr_doubao.py",
    "asr_providers.py",
    "prompts.py",
    "llm_common.py",
    "hotwords.py",
    "hotwords_budget.py",
    "inline_hotwords.py",
    "hud.py",
    "cancel.py",
    "general_history.py",
    "refiner.py",
    "refiner_core.py",
    "refiner_responses.py",
    "http_transport.py",
    "http_retry.py",
    "diagnose.py",
    "config.py",
    "config_toml.py",
    "app_scope.py",
)

_WIN_BRANCH_ALLOWLIST: frozenset[str] = frozenset(
    {
        "_os_compat.py",
        "local_cli.py",
        "platform_windows.py",
        "control_ipc.py",
        "_entry.py",
        "daemon.py",
    }
)

_CTYPES_ALLOWLIST: frozenset[str] = frozenset(
    {
        "_os_compat.py",
        "platform_windows.py",
        "platform_macos.py",
        "platform_linux.py",
    }
)

# Minimal allowlists for bare POSIX `os.killpg` / `os.getuid` / `os.geteuid` access.
# Cross-platform core modules (e.g. `remote_ssh.py`, `daemon*.py`, `session_*.py`) MUST use
# `_os_compat` or safe `getattr(os, ..., None)` instead of bare POSIX attributes.
_POSIX_UID_KILLPG_ALLOWLIST: frozenset[str] = frozenset(
    {
        "_os_compat.py",      # Layer-4 OS compat layer (all bare calls gated behind `if is_windows():`)
        "platform_linux.py",  # Linux-only platform bridge
        "platform_macos.py",  # macOS-only platform bridge
    }
)

# Cross-platform modules with existing inline `hasattr(os, "<sym>")`-guarded POSIX calls only.
# Every bare access in these files MUST be inside an `if` / `and` guard checking `hasattr(os, "<sym>")`.
_GUARDED_POSIX_UID_KILLPG_ALLOWLIST: dict[str, frozenset[str]] = {
    "openai_oauth.py": frozenset({"geteuid"}),
}

_SUBPROCESS_TEXT_CALL_NAMES: frozenset[str] = frozenset(
    {"run", "Popen", "check_output", "check_call", "call"}
)
_POSIX_UID_KILLPG_ATTRS: frozenset[str] = frozenset({"killpg", "getuid", "geteuid"})

# Explicit complement to ``scripts/run_windows_ci_tests.py::WINDOWS_CI_TEST_MODULES``.
# Every ``tests/test_*.py`` module MUST belong to exactly one of the two sets so newly
# added cross-platform tests cannot silently escape native Windows CI.
POSIX_ONLY_TEST_MODULES: frozenset[str] = frozenset(
    {
        "tests.test_daemon_multiprocess_e2e",
        "tests.test_grokbot_session",  # macOS-only Grok Bot paths exceed Win32 MAX_PATH under %TEMP%
        "tests.test_linux_cli_and_entry",
        "tests.test_linux_platform",
        "tests.test_macos_platform",
        "tests.test_pipeline_e2e",
        "tests.test_remote_agy_lock",
        "tests.test_remote_ssh_loopback_e2e",
        "tests.test_tmux",
    }
)


def _extract_str_constants(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        out: list[str] = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.append(elt.value)
        return out
    return []


def _collect_import_aliases(tree: ast.AST) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = {
        "sys_mods": {"sys"},
        "sys_platform_names": set(),
        "os_mods": {"os"},
        "os_name_names": set(),
        "platform_mods": {"platform"},
        "platform_system_names": set(),
        "os_compat_mods": {"_os_compat"},
        "is_windows_names": set(),
        "wsl_platform_mods": {"platform_wsl"},
        "wsl_platform_names": {"WslPlatform"},
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                bound = al.asname or al.name
                if al.name == "sys":
                    aliases["sys_mods"].add(bound)
                elif al.name == "os":
                    aliases["os_mods"].add(bound)
                elif al.name == "platform":
                    aliases["platform_mods"].add(bound)
                elif al.name in ("agent_voice_input._os_compat", "_os_compat"):
                    aliases["os_compat_mods"].add(bound)
                elif al.name in ("agent_voice_input.platform_wsl", "platform_wsl"):
                    aliases["wsl_platform_mods"].add(bound)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for al in node.names:
                bound = al.asname or al.name
                if mod == "sys" and al.name == "platform":
                    aliases["sys_platform_names"].add(bound)
                elif mod == "os" and al.name == "name":
                    aliases["os_name_names"].add(bound)
                elif mod == "platform" and al.name == "system":
                    aliases["platform_system_names"].add(bound)
                elif mod in ("_os_compat", "agent_voice_input._os_compat") and al.name == "is_windows":
                    aliases["is_windows_names"].add(bound)
                elif mod in ("", "agent_voice_input") and al.name == "_os_compat":
                    aliases["os_compat_mods"].add(bound)
                elif mod in ("platform_wsl", "agent_voice_input.platform_wsl") and al.name == "WslPlatform":
                    aliases["wsl_platform_names"].add(bound)
                elif mod in ("", "agent_voice_input") and al.name == "platform_wsl":
                    aliases["wsl_platform_mods"].add(bound)
    return aliases


def _is_attr_in(node: ast.AST, obj_names: set[str], attr_name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr_name
        and isinstance(node.value, ast.Name)
        and node.value.id in obj_names
    )


def _is_sys_platform_expr(node: ast.AST, aliases: dict[str, set[str]]) -> bool:
    return _is_attr_in(node, aliases["sys_mods"], "platform") or (
        isinstance(node, ast.Name) and node.id in aliases["sys_platform_names"]
    )


def _is_os_name_expr(node: ast.AST, aliases: dict[str, set[str]]) -> bool:
    return _is_attr_in(node, aliases["os_mods"], "name") or (
        isinstance(node, ast.Name) and node.id in aliases["os_name_names"]
    )


def _is_platform_system_call(node: ast.AST, aliases: dict[str, set[str]]) -> bool:
    if isinstance(node, ast.Call):
        if _is_attr_in(node.func, aliases["platform_mods"], "system"):
            return True
        if isinstance(node.func, ast.Name) and node.func.id in aliases["platform_system_names"]:
            return True
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("lower", "casefold", "strip")
            and _is_platform_system_call(node.func.value, aliases)
        ):
            return True
    return False


def _is_os_compat_is_windows_call(node: ast.AST, aliases: dict[str, set[str]]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if _is_attr_in(node.func, aliases["os_compat_mods"], "is_windows"):
        return True
    return isinstance(node.func, ast.Name) and node.func.id in aliases["is_windows_names"]


def _find_win_platform_checks(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(lineno, desc)`` for Windows/NT platform checks (incl. aliases & ``_os_compat.is_windows()``)."""
    aliases = _collect_import_aliases(tree)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            has_sys_platform = any(_is_sys_platform_expr(op, aliases) for op in operands)
            has_os_name = any(_is_os_name_expr(op, aliases) for op in operands)
            has_platform_system = any(_is_platform_system_call(op, aliases) for op in operands)
            str_vals: list[str] = []
            for op in operands:
                str_vals.extend(_extract_str_constants(op))
            low_vals = [v.lower() for v in str_vals]
            if has_sys_platform and any(v == "win32" or v.startswith("win") for v in low_vals):
                hits.append((node.lineno, f"sys.platform compare with {str_vals!r}"))
            if has_os_name and any(v == "nt" for v in low_vals):
                hits.append((node.lineno, f"os.name compare with {str_vals!r}"))
            if has_platform_system and any(v == "windows" or v.startswith("win") for v in low_vals):
                hits.append((node.lineno, f"platform.system() compare with {str_vals!r}"))
        elif isinstance(node, ast.Call):
            if _is_os_compat_is_windows_call(node, aliases):
                hits.append((node.lineno, "_os_compat.is_windows() call"))
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "startswith"
                and node.args
            ):
                prefixes = _extract_str_constants(node.args[0])
                low_prefixes = [p.lower() for p in prefixes]
                if _is_sys_platform_expr(node.func.value, aliases) and any(
                    p.startswith("win") for p in low_prefixes
                ):
                    hits.append((node.lineno, f"sys.platform.startswith({prefixes!r})"))
                elif _is_platform_system_call(node.func.value, aliases) and any(
                    p.startswith("win") for p in low_prefixes
                ):
                    hits.append((node.lineno, f"platform.system().startswith({prefixes!r})"))
    return hits


def _find_module_imports(tree: ast.AST, target_mod: str) -> list[int]:
    """Return line numbers of any ``import <target_mod>`` or ``from <target_mod>...``."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == target_mod or alias.name.startswith(f"{target_mod}."):
                    lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == target_mod or mod.startswith(f"{target_mod}."):
                lines.append(node.lineno)
    return lines


def _find_top_level_module_imports(tree: ast.Module, target_mod: str) -> list[int]:
    """Return line numbers of ``target_mod`` imports at module scope (including module-level ``if``/``try``)."""
    lines: list[int] = []

    def _visit_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name == target_mod or alias.name.startswith(f"{target_mod}."):
                        lines.append(stmt.lineno)
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                if mod == target_mod or mod.startswith(f"{target_mod}."):
                    lines.append(stmt.lineno)
            else:
                for attr in ("body", "orelse", "finalbody"):
                    child = getattr(stmt, attr, None)
                    if isinstance(child, list):
                        _visit_stmts(child)
                handlers = getattr(stmt, "handlers", None)
                if isinstance(handlers, list):
                    for h in handlers:
                        _visit_stmts(h.body)
                cases = getattr(stmt, "cases", None)
                if isinstance(cases, list):
                    for c in cases:
                        _visit_stmts(c.body)

    _visit_stmts(tree.body)
    return lines


def _find_isinstance_wsl_platform(tree: ast.AST) -> list[int]:
    aliases = _collect_import_aliases(tree)
    hits: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
            and len(node.args) >= 2
        ):
            for sub in ast.walk(node.args[1]):
                if (isinstance(sub, ast.Name) and sub.id in aliases["wsl_platform_names"]) or (
                    isinstance(sub, ast.Attribute)
                    and sub.attr == "WslPlatform"
                    and (
                        not isinstance(sub.value, ast.Name)
                        or sub.value.id in aliases["wsl_platform_mods"]
                    )
                ):
                    hits.append(node.lineno)
                    break
    return hits


def _iter_non_vendor_pkg_py() -> list[Path]:
    return sorted(
        p for p in PKG_DIR.rglob("*.py") if "_vendor" not in p.relative_to(PKG_DIR).parts
    )


_SUBPROCESS_TEXT_MODE_KEYS: tuple[str, ...] = ("text", "universal_newlines", "errors")


def _is_falsy_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in (False, None, 0, "")


def _is_missing_encoding_value(node: ast.AST | None) -> bool:
    return node is None or (isinstance(node, ast.Constant) and node.value in (None, ""))


def _extract_dict_literal_entries(
    expr: ast.AST,
    local_dicts: dict[str, dict[str, ast.AST]],
) -> dict[str, ast.AST] | None:
    """Extract static string-keyed entries from a dict literal, ``dict(...)``, or dict unpacking."""
    if isinstance(expr, ast.Dict):
        out: dict[str, ast.AST] = {}
        for k, v in zip(expr.keys, expr.values):
            if k is None:
                if isinstance(v, ast.Name) and v.id in local_dicts:
                    out.update(local_dicts[v.id])
                else:
                    sub = _extract_dict_literal_entries(v, local_dicts)
                    if sub:
                        out.update(sub)
            elif isinstance(k, ast.Constant) and isinstance(k.value, str):
                out[k.value] = v
        return out
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict":
        out = {}
        if expr.args:
            first = expr.args[0]
            if isinstance(first, ast.Name) and first.id in local_dicts:
                out.update(local_dicts[first.id])
            else:
                sub = _extract_dict_literal_entries(first, local_dicts)
                if sub:
                    out.update(sub)
        for kw in expr.keywords:
            if kw.arg is not None:
                out[kw.arg] = kw.value
            elif isinstance(kw.value, ast.Name) and kw.value.id in local_dicts:
                out.update(local_dicts[kw.value.id])
        return out
    return None


def _merge_branch_dicts(
    dicts_a: dict[str, dict[str, ast.AST]],
    dicts_b: dict[str, dict[str, ast.AST]],
) -> dict[str, dict[str, ast.AST]]:
    """Conservatively merge local dict states from two control-flow branches.

    Text-mode keys (``text``/``universal_newlines``/``errors``) propagate if EITHER branch enables
    text mode, while ``encoding`` is kept only when present and non-missing in BOTH branches.
    """
    merged: dict[str, dict[str, ast.AST]] = {}
    for var in set(dicts_a) | set(dicts_b):
        da = dicts_a.get(var, {})
        db = dicts_b.get(var, {})
        out: dict[str, ast.AST] = {}
        for key in set(da) | set(db):
            va = da.get(key)
            vb = db.get(key)
            if key == "encoding":
                if not _is_missing_encoding_value(va) and not _is_missing_encoding_value(vb):
                    assert va is not None
                    out[key] = va
            elif key in _SUBPROCESS_TEXT_MODE_KEYS:
                if va is not None and not _is_falsy_constant(va):
                    out[key] = va
                elif vb is not None and not _is_falsy_constant(vb):
                    out[key] = vb
                elif va is not None:
                    out[key] = va
                elif vb is not None:
                    out[key] = vb
            else:
                val = va if va is not None else vb
                if val is not None:
                    out[key] = val
        if out:
            merged[var] = out
    return merged


def _find_subprocess_text_without_encoding(tree: ast.AST) -> list[tuple[int, str]]:
    """Return ``(lineno, call_desc)`` for subprocess text-mode calls missing explicit ``encoding=``.

    Covers:
    - Direct ``subprocess.{run,Popen,check_output,check_call,call}`` (with module/from aliases)
    - ``_os_compat.spawn_process_tree`` / ``spawn_process_tree`` wrappers
    - Local function parameter defaults, conditional/direct variable aliases (e.g.
      ``runner = subprocess.run if run_fn is None else run_fn``), and helper factories returning
      a subprocess callable (e.g. ``self._standalone_subprocess_run()(...)``)
    - Text mode activated via ``text=``, ``universal_newlines=``, OR non-empty ``errors=``
    - Static local ``dict`` literal / subscript-assigned ``**kwargs`` unpacked into the call
    """
    sub_mods: set[str] = {"subprocess"}
    os_compat_mods: set[str] = {"_os_compat"}
    sub_funcs: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "subprocess":
                    sub_mods.add(bound)
                elif alias.name in ("_os_compat", "agent_voice_input._os_compat"):
                    os_compat_mods.add(bound)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                bound = alias.asname or alias.name
                if mod == "subprocess" and alias.name in _SUBPROCESS_TEXT_CALL_NAMES:
                    sub_funcs[bound] = f"subprocess.{alias.name}"
                elif mod in ("", "agent_voice_input") and alias.name == "_os_compat":
                    os_compat_mods.add(bound)
                elif mod in ("_os_compat", "agent_voice_input._os_compat") and alias.name == "spawn_process_tree":
                    sub_funcs[bound] = "_os_compat.spawn_process_tree"

    def _resolve_target(
        expr: ast.AST,
        local_aliases: dict[str, str],
        module_factories: dict[str, str],
        class_factories: dict[str, str],
    ) -> str:
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            if expr.value.id in sub_mods and expr.attr in _SUBPROCESS_TEXT_CALL_NAMES:
                return f"{expr.value.id}.{expr.attr}"
            if expr.value.id in os_compat_mods and expr.attr == "spawn_process_tree":
                return f"{expr.value.id}.spawn_process_tree"
        if isinstance(expr, ast.Name):
            if expr.id in local_aliases:
                return local_aliases[expr.id]
            if expr.id in sub_funcs:
                return sub_funcs[expr.id]
        if isinstance(expr, ast.IfExp):
            return _resolve_target(
                expr.body, local_aliases, module_factories, class_factories
            ) or _resolve_target(expr.orelse, local_aliases, module_factories, class_factories)
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            for val in expr.values:
                hit = _resolve_target(val, local_aliases, module_factories, class_factories)
                if hit:
                    return hit
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Attribute)
                and isinstance(expr.func.value, ast.Name)
                and expr.func.value.id in ("self", "cls")
                and expr.func.attr in class_factories
            ):
                return class_factories[expr.func.attr]
            if isinstance(expr.func, ast.Name) and expr.func.id in module_factories:
                return module_factories[expr.func.id]
        return ""

    def _collect_factories(stmts: list[ast.stmt]) -> dict[str, str]:
        factories: dict[str, str] = {}
        for stmt in stmts:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in stmt.body:
                if isinstance(sub, ast.Return) and sub.value is not None:
                    tgt = _resolve_target(sub.value, {}, {}, {})
                    if tgt:
                        factories[stmt.name] = tgt
                        break
        return factories

    top_stmts = tree.body if isinstance(tree, ast.Module) else []
    module_factories = _collect_factories(top_stmts)
    hits: list[tuple[int, str]] = []

    def _check_call(
        call: ast.Call,
        local_aliases: dict[str, str],
        local_dicts: dict[str, dict[str, ast.AST]],
        class_factories: dict[str, str],
    ) -> None:
        call_desc = _resolve_target(call.func, local_aliases, module_factories, class_factories)
        if not call_desc:
            return
        kw_map: dict[str, ast.AST] = {}
        for kw in call.keywords:
            if kw.arg is None:
                if isinstance(kw.value, ast.Name) and kw.value.id in local_dicts:
                    kw_map.update(local_dicts[kw.value.id])
                else:
                    inline = _extract_dict_literal_entries(kw.value, local_dicts)
                    if inline:
                        kw_map.update(inline)
        for kw in call.keywords:
            if kw.arg is not None:
                kw_map[kw.arg] = kw.value

        text_mode_kw: str | None = None
        for key in _SUBPROCESS_TEXT_MODE_KEYS:
            if key in kw_map and not _is_falsy_constant(kw_map[key]):
                text_mode_kw = key
                break
        if text_mode_kw is None:
            return
        if _is_missing_encoding_value(kw_map.get("encoding")):
            hits.append((call.lineno, f"{call_desc}({text_mode_kw}=...) without explicit encoding="))

    def _visit_expr(
        expr: ast.AST | None,
        local_aliases: dict[str, str],
        local_dicts: dict[str, dict[str, ast.AST]],
        class_factories: dict[str, str],
    ) -> None:
        if expr is None:
            return
        if isinstance(expr, ast.Call):
            _check_call(expr, local_aliases, local_dicts, class_factories)
        for child in ast.iter_child_nodes(expr):
            _visit_expr(child, local_aliases, local_dicts, class_factories)

    def _apply_binding(
        target: ast.AST,
        value: ast.AST | None,
        local_aliases: dict[str, str],
        local_dicts: dict[str, dict[str, ast.AST]],
        class_factories: dict[str, str],
    ) -> None:
        if isinstance(target, ast.Name):
            if value is None:
                return
            tgt = _resolve_target(value, local_aliases, module_factories, class_factories)
            if tgt:
                local_aliases[target.id] = tgt
            else:
                local_aliases.pop(target.id, None)
            entries = _extract_dict_literal_entries(value, local_dicts)
            if entries is not None:
                local_dicts[target.id] = entries
            elif isinstance(value, ast.IfExp):
                ea = _extract_dict_literal_entries(value.body, local_dicts)
                eb = _extract_dict_literal_entries(value.orelse, local_dicts)
                if ea is not None and eb is not None:
                    merged = _merge_branch_dicts({target.id: ea}, {target.id: eb})
                    local_dicts[target.id] = merged.get(target.id, {})
                else:
                    local_dicts.pop(target.id, None)
            else:
                local_dicts.pop(target.id, None)
        elif (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and isinstance(target.slice, ast.Constant)
            and isinstance(target.slice.value, str)
            and value is not None
        ):
            local_dicts.setdefault(target.value.id, {})[target.slice.value] = value

    def _apply_dict_method_mutation(
        expr: ast.AST,
        local_dicts: dict[str, dict[str, ast.AST]],
    ) -> None:
        if not (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and isinstance(expr.func.value, ast.Name)
        ):
            return
        var = expr.func.value.id
        method = expr.func.attr
        if method == "update":
            d = local_dicts.setdefault(var, {})
            if expr.args:
                arg0 = expr.args[0]
                if isinstance(arg0, ast.Name) and arg0.id in local_dicts:
                    d.update(local_dicts[arg0.id])
                else:
                    sub = _extract_dict_literal_entries(arg0, local_dicts)
                    if sub:
                        d.update(sub)
            for kw in expr.keywords:
                if kw.arg is not None:
                    d[kw.arg] = kw.value
        elif (
            method == "setdefault"
            and len(expr.args) == 2
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
        ):
            local_dicts.setdefault(var, {}).setdefault(expr.args[0].value, expr.args[1])
        elif (
            method == "pop"
            and expr.args
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
            and var in local_dicts
        ):
            local_dicts[var].pop(expr.args[0].value, None)

    def _visit_stmts(
        stmts: list[ast.stmt],
        local_aliases: dict[str, str],
        local_dicts: dict[str, dict[str, ast.AST]],
        class_factories: dict[str, str],
    ) -> tuple[dict[str, str], dict[str, dict[str, ast.AST]]]:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, local_aliases, local_dicts, class_factories)
                for dv in stmt.args.defaults:
                    _visit_expr(dv, local_aliases, local_dicts, class_factories)
                for dv in stmt.args.kw_defaults:
                    _visit_expr(dv, local_aliases, local_dicts, class_factories)

                child_aliases = dict(local_aliases)
                child_dicts = {k: dict(v) for k, v in local_dicts.items()}
                all_params = [*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs]
                if stmt.args.vararg is not None:
                    all_params.append(stmt.args.vararg)
                if stmt.args.kwarg is not None:
                    all_params.append(stmt.args.kwarg)
                for arg in all_params:
                    child_aliases.pop(arg.arg, None)
                    child_dicts.pop(arg.arg, None)

                pos_args = [*stmt.args.posonlyargs, *stmt.args.args]
                pos_offset = len(pos_args) - len(stmt.args.defaults)
                for arg, default_expr in zip(pos_args[pos_offset:], stmt.args.defaults):
                    tgt = _resolve_target(default_expr, local_aliases, module_factories, class_factories)
                    if tgt:
                        child_aliases[arg.arg] = tgt
                for arg, default_expr in zip(stmt.args.kwonlyargs, stmt.args.kw_defaults):
                    if default_expr is not None:
                        tgt = _resolve_target(default_expr, local_aliases, module_factories, class_factories)
                        if tgt:
                            child_aliases[arg.arg] = tgt

                _visit_stmts(stmt.body, child_aliases, child_dicts, class_factories)
            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, local_aliases, local_dicts, class_factories)
                for base in stmt.bases:
                    _visit_expr(base, local_aliases, local_dicts, class_factories)
                cls_factories = dict(class_factories)
                cls_factories.update(_collect_factories(stmt.body))
                _visit_stmts(
                    stmt.body,
                    dict(local_aliases),
                    {k: dict(v) for k, v in local_dicts.items()},
                    cls_factories,
                )
            elif isinstance(stmt, ast.Assign):
                _visit_expr(stmt.value, local_aliases, local_dicts, class_factories)
                for t in stmt.targets:
                    _apply_binding(t, stmt.value, local_aliases, local_dicts, class_factories)
            elif isinstance(stmt, ast.AnnAssign):
                _visit_expr(stmt.value, local_aliases, local_dicts, class_factories)
                _apply_binding(stmt.target, stmt.value, local_aliases, local_dicts, class_factories)
            elif isinstance(stmt, ast.Delete):
                for t in stmt.targets:
                    if (
                        isinstance(t, ast.Subscript)
                        and isinstance(t.value, ast.Name)
                        and isinstance(t.slice, ast.Constant)
                        and isinstance(t.slice.value, str)
                        and t.value.id in local_dicts
                    ):
                        local_dicts[t.value.id].pop(t.slice.value, None)
            elif isinstance(stmt, ast.Expr):
                _visit_expr(stmt.value, local_aliases, local_dicts, class_factories)
                _apply_dict_method_mutation(stmt.value, local_dicts)
            elif isinstance(stmt, ast.If):
                _visit_expr(stmt.test, local_aliases, local_dicts, class_factories)
                a_then, d_then = _visit_stmts(
                    stmt.body,
                    dict(local_aliases),
                    {k: dict(v) for k, v in local_dicts.items()},
                    class_factories,
                )
                a_else, d_else = _visit_stmts(
                    stmt.orelse,
                    dict(local_aliases),
                    {k: dict(v) for k, v in local_dicts.items()},
                    class_factories,
                )
                merged_aliases = dict(a_else)
                merged_aliases.update(a_then)
                local_aliases = merged_aliases
                local_dicts = _merge_branch_dicts(d_then, d_else)
            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                if isinstance(stmt, ast.While):
                    _visit_expr(stmt.test, local_aliases, local_dicts, class_factories)
                else:
                    _visit_expr(stmt.iter, local_aliases, local_dicts, class_factories)
                pre_aliases = dict(local_aliases)
                pre_dicts = {k: dict(v) for k, v in local_dicts.items()}
                a_body, d_body = _visit_stmts(
                    stmt.body,
                    dict(local_aliases),
                    {k: dict(v) for k, v in local_dicts.items()},
                    class_factories,
                )
                a_else, d_else = _visit_stmts(stmt.orelse, pre_aliases, pre_dicts, class_factories)
                merged_aliases = dict(a_else)
                merged_aliases.update(a_body)
                local_aliases = merged_aliases
                local_dicts = _merge_branch_dicts(d_body, d_else)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _visit_expr(item.context_expr, local_aliases, local_dicts, class_factories)
                local_aliases, local_dicts = _visit_stmts(
                    stmt.body, local_aliases, local_dicts, class_factories
                )
            elif isinstance(stmt, ast.Try):
                pre_aliases = dict(local_aliases)
                pre_dicts = {k: dict(v) for k, v in local_dicts.items()}
                local_aliases, local_dicts = _visit_stmts(
                    stmt.body, local_aliases, local_dicts, class_factories
                )
                for h in stmt.handlers:
                    _visit_stmts(
                        h.body,
                        dict(pre_aliases),
                        {k: dict(v) for k, v in pre_dicts.items()},
                        class_factories,
                    )
                local_aliases, local_dicts = _visit_stmts(
                    stmt.orelse, local_aliases, local_dicts, class_factories
                )
                local_aliases, local_dicts = _visit_stmts(
                    stmt.finalbody, local_aliases, local_dicts, class_factories
                )
            elif isinstance(stmt, ast.Match):
                _visit_expr(stmt.subject, local_aliases, local_dicts, class_factories)
                case_results = [
                    _visit_stmts(
                        c.body,
                        dict(local_aliases),
                        {k: dict(v) for k, v in local_dicts.items()},
                        class_factories,
                    )
                    for c in stmt.cases
                ]
                if case_results:
                    cur_a, cur_d = case_results[0]
                    for ca, cd in case_results[1:]:
                        cur_a = {**cur_a, **ca}
                        cur_d = _merge_branch_dicts(cur_d, cd)
                    local_aliases, local_dicts = cur_a, cur_d
            else:
                for child in ast.iter_child_nodes(stmt):
                    _visit_expr(child, local_aliases, local_dicts, class_factories)
        return local_aliases, local_dicts

    if isinstance(tree, ast.Module):
        _visit_stmts(tree.body, {}, {}, {})
    else:
        _visit_expr(tree, {}, {}, {})
    return hits


def _extract_hasattr_os_guards(expr: ast.AST, os_mods: set[str]) -> set[str]:
    """Extract target attribute names guarded by ``hasattr(os, '<attr>')`` in a positive condition."""
    guarded: set[str] = set()
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "hasattr"
        and len(expr.args) == 2
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in os_mods
        and isinstance(expr.args[1], ast.Constant)
        and isinstance(expr.args[1].value, str)
        and expr.args[1].value in _POSIX_UID_KILLPG_ATTRS
    ):
        guarded.add(expr.args[1].value)
    elif isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
        for val in expr.values:
            guarded.update(_extract_hasattr_os_guards(val, os_mods))
    return guarded


def _find_bare_posix_uid_killpg_uses(tree: ast.AST) -> list[tuple[int, str, bool]]:
    """Return ``(lineno, attr_name, guarded_by_hasattr)`` for bare ``os.killpg`` / ``os.getuid`` / ``os.geteuid`` uses.

    Safe dynamic lookups ``getattr(os, "killpg", None)`` and ``hasattr(os, "geteuid")`` are NOT flagged.
    """
    os_mods: set[str] = {"os"}
    direct_imports: dict[str, str] = {}
    hits: list[tuple[int, str, bool]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_mods.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in _POSIX_UID_KILLPG_ATTRS:
                    direct_imports[alias.asname or alias.name] = alias.name
                    hits.append((node.lineno, alias.name, False))

    def _visit(node: ast.AST, active_guards: frozenset[str]) -> None:
        if isinstance(node, ast.If):
            _visit(node.test, active_guards)
            then_guards = active_guards | _extract_hasattr_os_guards(node.test, os_mods)
            for stmt in node.body:
                _visit(stmt, then_guards)
            for stmt in node.orelse:
                _visit(stmt, active_guards)
            return
        if isinstance(node, ast.IfExp):
            _visit(node.test, active_guards)
            then_guards = active_guards | _extract_hasattr_os_guards(node.test, os_mods)
            _visit(node.body, then_guards)
            _visit(node.orelse, active_guards)
            return
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            cur_guards = active_guards
            for val in node.values:
                _visit(val, cur_guards)
                cur_guards = cur_guards | _extract_hasattr_os_guards(val, os_mods)
            return
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) == 2
            and not node.keywords
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in os_mods
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value in _POSIX_UID_KILLPG_ATTRS
        ):
            attr = node.args[1].value
            hits.append((node.lineno, attr, attr in active_guards))
            return
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _POSIX_UID_KILLPG_ATTRS
            and isinstance(node.value, ast.Name)
            and node.value.id in os_mods
        ):
            hits.append((node.lineno, node.attr, node.attr in active_guards))
            return
        if isinstance(node, ast.Name) and node.id in direct_imports:
            attr = direct_imports[node.id]
            hits.append((node.lineno, attr, attr in active_guards))
            return
        for child in ast.iter_child_nodes(node):
            _visit(child, active_guards)

    _visit(tree, frozenset())
    return hits


class TestArchitectureBoundaries(unittest.TestCase):
    """Static AST redlines enforcing the 4-layer cross-platform architecture."""

    def test_ast_gate_self_checks(self) -> None:
        positive_win_samples = [
            'import sys as s\nif s.platform == "win32": pass',
            'from sys import platform as p\nif p.startswith("win"): pass',
            'from os import name\nif name == "nt": pass',
            'import os as o\nif o.name == "nt": pass',
            'import platform as pf\nif pf.system() == "Windows": pass',
            'from platform import system\nif system().lower().startswith("win"): pass',
            'from . import _os_compat as oc\nif oc.is_windows(): pass',
            'from ._os_compat import is_windows as iw\nif iw(): pass',
        ]
        for sample in positive_win_samples:
            with self.subTest(positive=sample):
                hits = _find_win_platform_checks(ast.parse(sample))
                self.assertTrue(hits, f"expected win check hit for: {sample}")

        negative_win_samples = [
            'import sys\nif sys.platform == "darwin": pass',
            'import sys\nif sys.platform == "linux": pass',
            'import os\nif os.name == "posix": pass',
            'import platform\nif platform.system() == "Darwin": pass',
        ]
        for sample in negative_win_samples:
            with self.subTest(negative=sample):
                self.assertEqual(_find_win_platform_checks(ast.parse(sample)), [])

        # Module-level if/try fcntl imports MUST be caught; function-level lazy imports MUST pass.
        self.assertTrue(
            _find_top_level_module_imports(
                ast.parse("if True:\n    import fcntl\n"), "fcntl"
            )
        )
        self.assertTrue(
            _find_top_level_module_imports(
                ast.parse("try:\n    from fcntl import flock\nexcept ImportError:\n    pass\n"),
                "fcntl",
            )
        )
        self.assertEqual(
            _find_top_level_module_imports(
                ast.parse("def lazy():\n    import fcntl\n"), "fcntl"
            ),
            [],
        )

        # WslPlatform alias isinstance detection
        self.assertTrue(
            _find_isinstance_wsl_platform(
                ast.parse("from .platform_wsl import WslPlatform as WP\nisinstance(x, WP)")
            )
        )
        self.assertTrue(
            _find_isinstance_wsl_platform(
                ast.parse("import agent_voice_input.platform_wsl as pw\nisinstance(x, pw.WslPlatform)")
            )
        )
        self.assertEqual(
            _find_isinstance_wsl_platform(ast.parse("isinstance(x, WinShimPlatformBase)")),
            [],
        )

        # Redline A self-checks: subprocess text/universal_newlines/errors requires explicit encoding=
        # (including spawn_process_tree, local/default-arg aliases, factory helpers, and **kwargs dicts)
        for bad_sp in (
            "import subprocess\nsubprocess.run(['a'], text=True)",
            "import subprocess as sp\nsp.Popen(['a'], universal_newlines=True)",
            "from subprocess import check_output as co\nco(['a'], text=True)",
            "import subprocess\nsubprocess.check_call(['a'], text=True, encoding=None)",
            "import subprocess\nsubprocess.call(['a'], text=flag)",
            "import subprocess\nsubprocess.run(['a'], capture_output=True, errors='replace')",
            "import subprocess\nsubprocess.Popen(['a'], stdout=subprocess.PIPE, text=False, errors='strict')",
            "import subprocess\nsubprocess.run(['a'], text=True, encoding='')",
            "from . import _os_compat\n_os_compat.spawn_process_tree(['a'], text=True)",
            "from ._os_compat import spawn_process_tree as spt\nspt(['a'], errors='replace')",
            "import subprocess\ndef f(run_fn=None):\n    runner = subprocess.run if run_fn is None else run_fn\n    runner(['a'], text=True)",
            "import subprocess\ndef f(subprocess_run=subprocess.run):\n    subprocess_run(['a'], text=True)",
            "import subprocess\ndef f(popen_fn=subprocess.Popen):\n    popen_fn(['a'], errors='replace')",
            "import subprocess\nclass C:\n    def _run(self): return subprocess.run\n    def f(self): self._run()(['a'], text=True)",
            "import subprocess\ndef f():\n    kw = {'capture_output': True, 'text': True}\n    subprocess.run(['a'], **kw)",
            "import subprocess\ndef f():\n    kw = {}\n    kw['text'] = True\n    subprocess.run(['a'], **kw)",
            "import subprocess\ndef f(cond):\n    kw = {'text': True}\n    if cond:\n        kw['encoding'] = 'utf-8'\n    subprocess.run(['a'], **kw)",
        ):
            with self.subTest(bad_subprocess_text=bad_sp):
                self.assertTrue(_find_subprocess_text_without_encoding(ast.parse(bad_sp)))

        for ok_sp in (
            "import subprocess\nsubprocess.run(['a'], text=True, encoding='utf-8')",
            "import subprocess as sp\nsp.Popen(['a'], universal_newlines=True, encoding='utf-8', errors='replace')",
            "import subprocess\nsubprocess.run(['a'], capture_output=True, errors='replace', encoding='utf-8')",
            "import subprocess\nsubprocess.run(['a'], text=False, errors=None)",
            "import subprocess\nsubprocess.run(['a'], text=False, errors='')",
            "import subprocess\nsubprocess.run(['a'], text=False)",
            "import subprocess\nsubprocess.run(['a'])",
            "from . import _os_compat\n_os_compat.spawn_process_tree(['a'], text=True, encoding='utf-8')",
            "from . import _os_compat\n_os_compat.spawn_process_tree(['a'], stdout=1)",
            "import subprocess\ndef f(run_fn=None):\n    runner = subprocess.run if run_fn is None else run_fn\n    runner(['a'], text=True, encoding='utf-8')",
            "import subprocess\ndef f(subprocess_run=subprocess.run):\n    subprocess_run(['a'], text=True, encoding='utf-8')",
            "import subprocess\nclass C:\n    def _run(self): return subprocess.run\n    def f(self): self._run()(['a'], text=True, encoding='utf-8')",
            "import subprocess\ndef f():\n    kw = {'capture_output': True, 'text': True, 'encoding': 'utf-8'}\n    subprocess.run(['a'], **kw)",
            "import subprocess\ndef f():\n    kw = {'text': True}\n    kw['encoding'] = 'utf-8'\n    subprocess.run(['a'], **kw)",
            "import subprocess\ndef f():\n    kw = {'text': True}\n    subprocess.run(['a'], encoding='utf-8', **kw)",
        ):
            with self.subTest(ok_subprocess_text=ok_sp):
                self.assertEqual(_find_subprocess_text_without_encoding(ast.parse(ok_sp)), [])

        # Redline B self-checks: bare os.killpg / os.getuid / os.geteuid (incl. 2-arg getattr) vs safe 3-arg getattr / guarded hasattr
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(ast.parse("import os\nos.killpg(1, 9)")),
            [(2, "killpg", False)],
        )
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(ast.parse("import os as o\no.getuid()")),
            [(2, "getuid", False)],
        )
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(ast.parse("import os\ngetattr(os, 'getuid')()")),
            [(2, "getuid", False)],
        )
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(ast.parse("import os as o\ngetattr(o, 'killpg')")),
            [(2, "killpg", False)],
        )
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(ast.parse("import os\nif hasattr(os, 'geteuid'):\n    getattr(os, 'geteuid')()")),
            [(3, "geteuid", True)],
        )
        self.assertTrue(
            any(
                sym == "geteuid" and not guarded
                for _, sym, guarded in _find_bare_posix_uid_killpg_uses(
                    ast.parse("from os import geteuid\ngeteuid()")
                )
            )
        )
        self.assertEqual(
            _find_bare_posix_uid_killpg_uses(
                ast.parse("import os\nfn = getattr(os, 'killpg', None)\nfn2 = getattr(os, 'getuid', lambda: 0)\nhasattr(os, 'getuid')")
            ),
            [],
        )
        guarded_hits = _find_bare_posix_uid_killpg_uses(
            ast.parse("import os\nif hasattr(os, 'geteuid') and os.geteuid() == 0:\n    pass")
        )
        self.assertEqual(guarded_hits, [(2, "geteuid", True)])

    def test_layer1_modules_free_of_win32_nt_ctypes_and_fcntl(self) -> None:
        violations: list[str] = []
        for fname in LAYER_1_MODULES:
            path = PKG_DIR / fname
            self.assertTrue(path.is_file(), f"expected Layer-1 module missing: {fname}")
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=fname)
            for lineno, desc in _find_win_platform_checks(tree):
                violations.append(f"{fname}:{lineno} forbidden platform check: {desc}")
            for lineno in _find_module_imports(tree, "ctypes"):
                violations.append(f"{fname}:{lineno} forbidden ctypes import")
            for lineno in _find_module_imports(tree, "fcntl"):
                violations.append(f"{fname}:{lineno} forbidden fcntl import")
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level >= 1:
                    mod = node.module or ""
                    if mod == "cli" or mod.startswith("cli_"):
                        violations.append(
                            f"{fname}:{node.lineno} forbidden Layer-1 reverse import from {mod}"
                        )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_repo_wide_platform_branch_and_ctypes_allowlist(self) -> None:
        violations: list[str] = []
        for py_path in _iter_non_vendor_pkg_py():
            fname = py_path.name
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=fname)
            win_hits = _find_win_platform_checks(tree)
            if fname not in _WIN_BRANCH_ALLOWLIST:
                for lineno, desc in win_hits:
                    violations.append(f"{fname}:{lineno} non-allowlisted win/nt branch: {desc}")
            elif fname == "daemon.py":
                if len(win_hits) > 1:
                    violations.append(f"daemon.py has {len(win_hits)} win/nt checks (max 1 factory)")
                factory_spans = [
                    (node.lineno, node.end_lineno or node.lineno)
                    for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "create_platform"
                ]
                for lineno, desc in win_hits:
                    if not any(start <= lineno <= end for start, end in factory_spans):
                        violations.append(
                            f"daemon.py:{lineno} win/nt check outside create_platform(): {desc}"
                        )
            ctypes_hits = _find_module_imports(tree, "ctypes")
            if fname not in _CTYPES_ALLOWLIST:
                for lineno in ctypes_hits:
                    violations.append(f"{fname}:{lineno} non-allowlisted ctypes import")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_repo_wide_zero_bare_fcntl_except_remote_probe_lazy_import(self) -> None:
        violations: list[str] = []
        for py_path in _iter_non_vendor_pkg_py():
            fname = py_path.name
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=fname)
            fcntl_lines = _find_module_imports(tree, "fcntl")
            if not fcntl_lines:
                continue
            if fname != "_remote_probe.py":
                for lineno in fcntl_lines:
                    violations.append(f"{fname}:{lineno} forbidden bare fcntl import")
                continue
            for lineno in _find_top_level_module_imports(tree, "fcntl"):
                violations.append(f"_remote_probe.py:{lineno} top-level fcntl import")
            allowed_lines: set[int] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_is_flock_held":
                    allowed_lines.update(_find_module_imports(node, "fcntl"))
            for lineno in fcntl_lines:
                if lineno not in allowed_lines:
                    violations.append(
                        f"_remote_probe.py:{lineno} fcntl import outside _is_flock_held()"
                    )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_no_isinstance_wsl_platform_and_clean_win_shim_base(self) -> None:
        violations: list[str] = []
        for py_path in _iter_non_vendor_pkg_py():
            fname = py_path.name
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=fname)
            for lineno in _find_isinstance_wsl_platform(tree):
                violations.append(f"{fname}:{lineno} forbidden isinstance(..., WslPlatform)")
        self.assertEqual(violations, [], "\n".join(violations))

        win_shim_path = PKG_DIR / "platform_win_shim.py"
        win_shim_src = win_shim_path.read_text(encoding="utf-8")
        forbidden_tokens = (
            "FfmpegWavRecorder",
            "wslpath",
            "WSLG_PULSE_SOCK",
            "probe_wsl_host",
            "platform_wsl",
            "wsl_source",
        )
        for forbidden in forbidden_tokens:
            self.assertNotIn(forbidden, win_shim_src)
        win_shim_tree = ast.parse(win_shim_src, filename="platform_win_shim.py")
        self.assertEqual(_find_module_imports(win_shim_tree, "agent_voice_input.platform_wsl"), [])
        self.assertEqual(_find_module_imports(win_shim_tree, "agent_voice_input.ffmpeg_recorder"), [])
        self.assertTrue(issubclass(WslPlatform, WinShimPlatformBase))
        self.assertTrue(issubclass(WindowsPlatform, WinShimPlatformBase))

    def test_no_top_level_fcntl_import_in_tests(self) -> None:
        violations: list[str] = []
        for py_path in sorted(TESTS_DIR.rglob("*.py")):
            rel = py_path.relative_to(TESTS_DIR)
            if "__pycache__" in rel.parts:
                continue
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(rel))
            for lineno in _find_top_level_module_imports(tree, "fcntl"):
                violations.append(f"tests/{rel}:{lineno} top-level fcntl import")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_subprocess_text_mode_requires_explicit_encoding(self) -> None:
        """AST Redline A: subprocess text/universal_newlines calls in src/ MUST pass explicit encoding=."""
        violations: list[str] = []
        for py_path in _iter_non_vendor_pkg_py():
            rel = py_path.relative_to(PKG_DIR)
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(rel))
            for lineno, desc in _find_subprocess_text_without_encoding(tree):
                violations.append(f"{rel}:{lineno} {desc}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_cross_platform_core_forbids_bare_os_killpg_getuid_geteuid(self) -> None:
        """AST Redline B: bare os.killpg/getuid/geteuid restricted to minimal verified POSIX allowlist."""
        # 1. Allowlist existence check (prevents stale filenames after refactors)
        all_allowlisted = set(_POSIX_UID_KILLPG_ALLOWLIST) | set(_GUARDED_POSIX_UID_KILLPG_ALLOWLIST)
        for fname in sorted(all_allowlisted):
            self.assertTrue(
                (PKG_DIR / fname).is_file(),
                f"stale allowlist entry missing in src/agent_voice_input/: {fname}",
            )
        self.assertEqual(
            set(_POSIX_UID_KILLPG_ALLOWLIST) & set(_GUARDED_POSIX_UID_KILLPG_ALLOWLIST),
            set(),
            "allowlist sets must be disjoint",
        )

        # 2. Scan all non-vendor package modules and track actual hits per allowlisted file
        violations: list[str] = []
        seen_allowlist_hits: dict[str, set[str]] = {fn: set() for fn in all_allowlisted}
        for py_path in _iter_non_vendor_pkg_py():
            rel = str(py_path.relative_to(PKG_DIR))
            fname = py_path.name
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
            hits = _find_bare_posix_uid_killpg_uses(tree)
            if not hits:
                continue
            if fname in _POSIX_UID_KILLPG_ALLOWLIST and rel == fname:
                seen_allowlist_hits[fname].update(sym for _, sym, _ in hits)
                continue
            if fname in _GUARDED_POSIX_UID_KILLPG_ALLOWLIST and rel == fname:
                allowed_syms = _GUARDED_POSIX_UID_KILLPG_ALLOWLIST[fname]
                for lineno, sym, guarded in hits:
                    if sym not in allowed_syms:
                        violations.append(
                            f"{rel}:{lineno} forbidden bare os.{sym} (only guarded {sorted(allowed_syms)} allowed)"
                        )
                    elif not guarded:
                        violations.append(
                            f"{rel}:{lineno} unguarded bare os.{sym} (must be guarded by hasattr(os, {sym!r}))"
                        )
                    else:
                        seen_allowlist_hits[fname].add(sym)
                continue
            for lineno, sym, _ in hits:
                violations.append(
                    f"{rel}:{lineno} forbidden bare os.{sym} in cross-platform module "
                    "(use _os_compat or getattr(os, ..., None))"
                )

        # 3. Non-staleness check: every allowlist entry/symbol must still have at least one real hit
        for fname in sorted(_POSIX_UID_KILLPG_ALLOWLIST):
            if not seen_allowlist_hits[fname]:
                violations.append(
                    f"stale _POSIX_UID_KILLPG_ALLOWLIST entry (no bare os.killpg/getuid/geteuid found): {fname}"
                )
        for fname, req_syms in sorted(_GUARDED_POSIX_UID_KILLPG_ALLOWLIST.items()):
            missing_syms = sorted(req_syms - seen_allowlist_hits[fname])
            if missing_syms:
                violations.append(
                    f"stale _GUARDED_POSIX_UID_KILLPG_ALLOWLIST entry for {fname}: unused symbols {missing_syms}"
                )

        self.assertEqual(violations, [], "\n".join(violations))

    def test_windows_ci_and_posix_only_test_modules_partition_all_tests(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_avi_run_windows_ci_tests", REPO_ROOT / "scripts" / "run_windows_ci_tests.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
            win_list = list(mod.WINDOWS_CI_TEST_MODULES)
            max_skipped_map = dict(mod.MAX_SKIPPED_BY_MODULE)
        finally:
            sys.modules.pop(spec.name, None)

        win_set = set(win_list)
        self.assertEqual(len(win_list), len(win_set), "duplicate entries in WINDOWS_CI_TEST_MODULES")
        overlap = sorted(win_set & POSIX_ONLY_TEST_MODULES)
        self.assertEqual(overlap, [], f"modules in both WINDOWS_CI_TEST_MODULES and POSIX_ONLY_TEST_MODULES: {overlap}")

        orphan_skip_keys = sorted(set(max_skipped_map) - win_set)
        self.assertEqual(
            orphan_skip_keys,
            [],
            f"orphan key(s) in MAX_SKIPPED_BY_MODULE not present in WINDOWS_CI_TEST_MODULES: {orphan_skip_keys}",
        )
        for mod_name, cap in sorted(max_skipped_map.items()):
            self.assertIsInstance(cap, int, f"MAX_SKIPPED_BY_MODULE[{mod_name!r}] must be int")
            self.assertNotIsInstance(cap, bool, f"MAX_SKIPPED_BY_MODULE[{mod_name!r}] must not be bool")
            self.assertGreater(
                cap,
                0,
                f"MAX_SKIPPED_BY_MODULE[{mod_name!r}] must be > 0 (default ceiling is already 0)",
            )

        all_discovered = {f"tests.{p.stem}" for p in TESTS_DIR.glob("test_*.py")}
        unclassified = sorted(all_discovered - (win_set | POSIX_ONLY_TEST_MODULES))
        stale = sorted((win_set | POSIX_ONLY_TEST_MODULES) - all_discovered)
        self.assertEqual(
            unclassified,
            [],
            f"unclassified test module(s) — add to scripts/run_windows_ci_tests.py or POSIX_ONLY_TEST_MODULES: {unclassified}",
        )
        self.assertEqual(stale, [], f"stale test module(s) no longer present in tests/: {stale}")

    def test_private_atomic_write_and_replace_file_routing(self) -> None:
        """T1-4: general_history_store, control_ipc, and cli_setup route through _os_compat private atomic/replace APIs."""
        from agent_voice_input import cli_setup, control_ipc, general_history, general_history_store

        with tempfile.TemporaryDirectory(prefix="avi-t14-routing-") as td:
            root = Path(td)
            # 1. general_history_store.save_snapshot -> _os_compat.atomic_write_private_bytes
            store = general_history.GeneralHistoryStore()
            pers = general_history_store.GeneralHistoryPersistence(
                env={"AGENT_VOICE_INPUT_HOME": str(root / "app")}
            )
            try:
                self.assertTrue(
                    pers.startup_after_lock(
                        enabled=True,
                        persist_mode="always",
                        store=store,
                        receiver_fingerprint="fp-1234567890",
                    )
                )
                store.append("hello general history", process="Notes")
                with mock.patch(
                    "agent_voice_input.general_history_store._os_compat.atomic_write_private_bytes",
                    wraps=_os_compat.atomic_write_private_bytes,
                ) as m_aw:
                    ok = pers.save_snapshot(store, receiver_fingerprint="fp-1234567890")
                self.assertTrue(ok)
                self.assertEqual(m_aw.call_count, 1)
                self.assertEqual(m_aw.call_args.args[0], root / "app" / "general" / "history.json")
            finally:
                pers.close_and_release()

            # 2. control_ipc.append_diag_record truncation -> _os_compat.atomic_write_private_bytes
            rt = root / "rt"
            rt.mkdir()
            with mock.patch(
                "agent_voice_input.control_ipc._os_compat.atomic_write_private_bytes",
                wraps=_os_compat.atomic_write_private_bytes,
            ) as m_diag_aw:
                control_ipc.append_diag_record(rt, {"seq_id": 1, "ok": True, "pad": "x" * 200}, max_bytes=128)
            self.assertEqual(m_diag_aw.call_count, 1)
            self.assertEqual(m_diag_aw.call_args.args[0], rt / control_ipc.DIAG_FILENAME)

            # 3. control_ipc daemon.log rotation (managed + standalone) -> _os_compat.replace_file
            log1 = rt / "managed.log"
            stream = control_ipc.ManagedDaemonLogStream(log1)
            try:
                stream.write("a" * 200 + "\n")
                stream.flush()
                with mock.patch(
                    "agent_voice_input.control_ipc._os_compat.replace_file",
                    wraps=_os_compat.replace_file,
                ) as m_rep1:
                    self.assertTrue(stream.rotate_if_needed(max_bytes=64))
                self.assertEqual(m_rep1.call_count, 1)
            finally:
                stream.close()

            log2 = rt / "standalone.log"
            log2.write_text("b" * 200 + "\n", encoding="utf-8")
            with mock.patch(
                "agent_voice_input.control_ipc._os_compat.replace_file",
                wraps=_os_compat.replace_file,
            ) as m_rep2:
                self.assertTrue(control_ipc._rotate_daemon_log_windows_standalone(log2, max_bytes=64))
            self.assertEqual(m_rep2.call_count, 1)

            # 4. cli_setup._write_init_file_0600 -> create_private_exclusive_fd (force=False) & atomic_write_private_bytes (force=True)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            init_target = cfg_dir / "config.toml"
            with mock.patch(
                "agent_voice_input.cli_setup._os_compat.create_private_exclusive_fd",
                wraps=_os_compat.create_private_exclusive_fd,
            ) as m_excl:
                st_new = cli_setup._write_init_file_0600(cfg_dir, init_target, "k = 1\n", force=False)
            self.assertEqual(st_new, "created")
            self.assertEqual(m_excl.call_count, 1)
            self.assertEqual(init_target.read_text(encoding="utf-8"), "k = 1\n")

            with mock.patch(
                "agent_voice_input.cli_setup._os_compat.atomic_write_private_bytes",
                wraps=_os_compat.atomic_write_private_bytes,
            ) as m_force_aw:
                st_ov = cli_setup._write_init_file_0600(cfg_dir, init_target, "k = 2\n", force=True)
            self.assertEqual(st_ov, "overwritten")
            self.assertEqual(m_force_aw.call_count, 1)
            self.assertEqual(init_target.read_text(encoding="utf-8"), "k = 2\n")

            # 5. P2-1: cli_setup._ensure_init_parent_dir rejects Windows junctions via _os_compat.is_reparse_link
            fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch("agent_voice_input.cli_setup.os.lstat", return_value=fake_junc),
            ):
                with self.assertRaises(ConfigError):
                    cli_setup._ensure_init_parent_dir(cfg_dir, preserve_existing_mode=True)


class TestOsCompatPrimitives(unittest.TestCase):
    """Offline unit tests for Layer-4 ``_os_compat`` helpers (POSIX + mocked Windows)."""

    @unittest.skipIf(os.name == "nt", "POSIX host-specific uid/fchmod/symlink checks")
    def test_permissions_and_ownership_posix_host(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oscompat-") as td:
            root = Path(td)
            priv_dir = _os_compat.mkdir_private(root / "sub" / "priv", mode=0o700)
            self.assertTrue(priv_dir.is_dir())
            self.assertEqual(stat.S_IMODE(priv_dir.stat().st_mode), 0o700)

            target_t = priv_dir / "data.txt"
            target_t.write_text("hello", encoding="utf-8")
            st_file = os.lstat(target_t)
            self.assertFalse(_os_compat.is_reparse_link(st_file))
            self.assertTrue(_os_compat.is_owned_by_current_user(st_file))
            self.assertFalse(
                _os_compat.is_owned_by_current_user(st_file, expected_uid=os.getuid() + 1)
            )
            sym = priv_dir / "link.txt"
            sym.symlink_to(target_t)
            self.assertTrue(_os_compat.is_reparse_link(os.lstat(sym)))

            fd = os.open(str(target_t), os.O_RDWR)
            try:
                _os_compat.fchmod_private(fd, 0o600)
            finally:
                os.close(fd)
            self.assertEqual(stat.S_IMODE(target_t.stat().st_mode), 0o600)

    def test_permissions_and_ownership_mocked_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-oscompat-win-") as td:
            target_t = Path(td) / "data.txt"
            target_t.write_text("hello", encoding="utf-8")
            st_file = os.lstat(target_t)
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl") as m_harden,
            ):
                with (
                    mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                    mock.patch.object(_os_compat.os, "chmod", side_effect=AssertionError("no chmod")),
                ):
                    _os_compat.chmod_private(target_t, 0o600)
                m_harden.assert_called_once_with(target_t, is_dir=False)
                with mock.patch.object(
                    _os_compat.os, "fchmod", side_effect=AssertionError("no fchmod"), create=True
                ):
                    _os_compat.fchmod_private(999, 0o600)
                self.assertTrue(_os_compat.is_owned_by_current_user(st_file, expected_uid=999999))
                fake_reg = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=0)
                fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                fake_sym = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_reparse_tag=0xA000000C)
                self.assertFalse(_os_compat.is_reparse_link(fake_reg))  # type: ignore[arg-type]
                self.assertTrue(_os_compat.is_reparse_link(fake_junc))  # type: ignore[arg-type]
                self.assertTrue(_os_compat.is_reparse_link(fake_sym))  # type: ignore[arg-type]

    @unittest.skipIf(os.name == "nt", "POSIX host-specific os.kill(pid, 0) checks")
    def test_pid_liveness_posix_host(self) -> None:
        self.assertEqual(_os_compat.probe_pid_liveness(0), "gone")
        self.assertEqual(_os_compat.probe_pid_liveness(-5), "gone")
        self.assertFalse(_os_compat.pid_is_alive(0))
        with mock.patch.object(_os_compat, "is_windows", return_value=False):
            self.assertEqual(_os_compat.probe_pid_liveness(os.getpid()), "alive")
            self.assertTrue(_os_compat.pid_is_alive(os.getpid()))
            with mock.patch.object(_os_compat.os, "kill", side_effect=ProcessLookupError):
                self.assertEqual(_os_compat.probe_pid_liveness(12345), "gone")
                self.assertFalse(_os_compat.pid_is_alive(12345))
            with mock.patch.object(_os_compat.os, "kill", side_effect=PermissionError):
                self.assertEqual(_os_compat.probe_pid_liveness(12345), "perm")
                self.assertTrue(_os_compat.pid_is_alive(12345, treat_perm_as_alive=True))
                self.assertFalse(_os_compat.pid_is_alive(12345, treat_perm_as_alive=False))
            with mock.patch.object(_os_compat.os, "kill", side_effect=OSError(errno.EINVAL, "bad")):
                self.assertEqual(_os_compat.probe_pid_liveness(12345), "gone")

    def test_pid_liveness_mocked_windows(self) -> None:
        self.assertEqual(_os_compat.probe_pid_liveness(0), "gone")
        self.assertEqual(_os_compat.probe_pid_liveness(-1), "gone")

        closed: list[int] = []
        last_err = [0]

        def _make_api(
            *,
            open_seq: list[tuple[int, int]],
            exit_ok: int = 1,
            exit_code: int = 259,
            exit_err: int = 0,
            wait_rc: int = 0x00000102,
        ):
            calls = iter(open_seq)
            seen_access: list[int] = []
            waited: list[int] = []

            def _open_process(access: int, _inherit: int, _pid: int) -> int:
                seen_access.append(access)
                h, err = next(calls)
                last_err[0] = err
                return h

            def _get_exit(_h: int, out_ptr: object) -> int:
                last_err[0] = exit_err
                if exit_ok:
                    ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = exit_code
                return exit_ok

            def _wait_single(h: int, _ms: int) -> int:
                waited.append(h)
                return wait_rc

            api = _os_compat._Win32ProcessApi(
                open_process=_open_process,
                get_exit_code_process=_get_exit,
                wait_for_single_object=_wait_single,
                close_handle=lambda h: closed.append(h) or 1,
                get_last_error=lambda: last_err[0],
                set_last_error=lambda v: last_err.__setitem__(0, v),
                c_uint32=ctypes.c_uint32,
                byref=ctypes.byref,
            )
            return api, seen_access, waited

        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            # Out-of-range DWORD PID (> 0xFFFFFFFF) must fail fast as "gone" without calling OpenProcess.
            with mock.patch.object(
                _os_compat, "_load_win32_process_api", side_effect=AssertionError("must not call OpenProcess")
            ):
                self.assertEqual(_os_compat.probe_pid_liveness(0x1_0000_0000), "gone")

            # Non-access-denied OpenProcess error -> immediate "gone" (no downgrade retry)
            api, acc, _ = _make_api(open_seq=[(0, 87)])
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "gone")
            self.assertEqual(acc, [_os_compat._PROCESS_QUERY_LIMITED_INFORMATION | _os_compat._SYNCHRONIZE])

            # Access denied on both QUERY_LIMITED|SYNCHRONIZE and downgraded QUERY_LIMITED -> "perm"
            api, acc, _ = _make_api(open_seq=[(0, 5), (0, 5)])
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "perm")
            self.assertEqual(
                acc,
                [
                    _os_compat._PROCESS_QUERY_LIMITED_INFORMATION | _os_compat._SYNCHRONIZE,
                    _os_compat._PROCESS_QUERY_LIMITED_INFORMATION,
                ],
            )

            # Access denied on QUERY_LIMITED|SYNCHRONIZE, gone on downgrade -> "gone"
            api, _, _ = _make_api(open_seq=[(0, 5), (0, 87)])
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "gone")

            # Access denied on SYNCHRONIZE, downgrade succeeds with STILL_ACTIVE -> "alive" without WaitForSingleObject
            api, _, waited = _make_api(open_seq=[(0, 5), (100, 0)], exit_ok=1, exit_code=259)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "alive")
            self.assertEqual(waited, [])

            # STILL_ACTIVE + SYNCHRONIZE + WaitForSingleObject == WAIT_TIMEOUT -> "alive"
            api, _, waited = _make_api(open_seq=[(101, 0)], exit_ok=1, exit_code=259, wait_rc=0x00000102)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "alive")
            self.assertEqual(waited, [101])

            # Process exited with exit code literally 259: WaitForSingleObject == WAIT_OBJECT_0 (0) -> "gone"!
            api, _, waited = _make_api(open_seq=[(102, 0)], exit_ok=1, exit_code=259, wait_rc=0)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "gone")
            self.assertEqual(waited, [102])

            # Non-STILL_ACTIVE exit code -> "gone" without waiting
            api, _, waited = _make_api(open_seq=[(103, 0)], exit_ok=1, exit_code=0)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "gone")
            self.assertEqual(waited, [])

            # GetExitCodeProcess failure -> "perm" on ERROR_ACCESS_DENIED else "gone"
            api, _, _ = _make_api(open_seq=[(104, 0)], exit_ok=0, exit_err=5)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "perm")
            api, _, _ = _make_api(open_seq=[(105, 0)], exit_ok=0, exit_err=6)
            with mock.patch.object(_os_compat, "_load_win32_process_api", return_value=api):
                self.assertEqual(_os_compat.probe_pid_liveness(42), "gone")
        self.assertEqual(closed, [100, 101, 102, 103, 104, 105])

    @unittest.skipIf(os.name == "nt", "POSIX host-specific dir-fd flock & uid checks")
    def test_acquire_dir_lock_posix_host(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-dirlock-") as td:
            d = Path(td)
            with _os_compat.acquire_dir_lock(d, blocking=True, nofollow=True, expected_uid=os.getuid()):
                with self.assertRaises(_zerokit_file_lock.LockBusyError):
                    with _os_compat.acquire_dir_lock(d, blocking=False):
                        pass
            with self.assertRaises(PermissionError):
                with _os_compat.acquire_dir_lock(d, blocking=False, expected_uid=os.getuid() + 1):
                    pass
            reg = d / "not_a_dir.txt"
            reg.write_text("x", encoding="utf-8")
            with mock.patch("os.O_DIRECTORY", 0, create=True):
                with self.assertRaises(NotADirectoryError):
                    with _os_compat.acquire_dir_lock(reg, blocking=False):
                        pass

    def test_acquire_dir_lock_mocked_windows_validation_and_sidecar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-dirlock-win-") as td:
            d = Path(td)
            reg = d / "not_a_dir.txt"
            reg.write_text("x", encoding="utf-8")
            missing = d / "does_not_exist"
            acquired_paths: list[Path] = []

            class _DummyCtx:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: object) -> None:
                    return None

            def _fake_acquire(path: Path, *, blocking: bool, mode: int = 0o600) -> _DummyCtx:
                del blocking, mode
                acquired_paths.append(Path(path))
                return _DummyCtx()

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(_zerokit_file_lock, "acquire", side_effect=_fake_acquire),
            ):
                # Missing dir fails even when sidecar_lock_path is provided
                custom_lock = d / "locks" / "custom.lock"
                with self.assertRaises(FileNotFoundError):
                    with _os_compat.acquire_dir_lock(missing, blocking=True, sidecar_lock_path=custom_lock):
                        pass
                # Non-directory fails with NotADirectoryError even with sidecar_lock_path
                with self.assertRaises(NotADirectoryError):
                    with _os_compat.acquire_dir_lock(reg, blocking=True, sidecar_lock_path=custom_lock):
                        pass
                # nofollow=True rejects reparse link with ELOOP; nofollow=False follows link via os.stat
                fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
                real_lstat = os.lstat

                def _lstat_target_junc(p: object) -> object:
                    if os.fspath(p) == str(d):  # type: ignore[arg-type]
                        return fake_junc
                    return real_lstat(p)  # type: ignore[arg-type]

                with mock.patch.object(_os_compat.os, "lstat", side_effect=_lstat_target_junc):
                    with self.assertRaises(OSError) as cm:
                        with _os_compat.acquire_dir_lock(d, blocking=True, nofollow=True, sidecar_lock_path=custom_lock):
                            pass
                    self.assertEqual(cm.exception.errno, errno.ELOOP)
                    with _os_compat.acquire_dir_lock(d, blocking=True, nofollow=False, sidecar_lock_path=custom_lock):
                        pass
                acquired_paths.clear()
                # open_error_factory transforms validation failure into custom exception
                with self.assertRaises(ConfigError):
                    with _os_compat.acquire_dir_lock(
                        missing,
                        blocking=True,
                        open_error_factory=lambda exc: ConfigError(f"bad dir: {exc}"),
                    ):
                        pass
                # Valid dir with default, explicit Path, and lazy callable sidecar lock
                lazy_calls: list[int] = []

                def _lazy_sidecar() -> Path:
                    lazy_calls.append(1)
                    return custom_lock

                with self.assertRaises(FileNotFoundError):
                    with _os_compat.acquire_dir_lock(missing, blocking=True, sidecar_lock_path=_lazy_sidecar):
                        pass
                self.assertEqual(lazy_calls, [])
                with _os_compat.acquire_dir_lock(d, blocking=True):
                    pass
                with _os_compat.acquire_dir_lock(d, blocking=False, sidecar_lock_path=custom_lock):
                    pass
                with _os_compat.acquire_dir_lock(d, blocking=False, sidecar_lock_path=_lazy_sidecar):
                    pass
                self.assertEqual(lazy_calls, [1])
                self.assertTrue(custom_lock.parent.is_dir())
            self.assertEqual(acquired_paths, [d / ".dir.lock", custom_lock, custom_lock])


class TestM0BRegressionContracts(unittest.TestCase):
    """Regression guards for hotwords sidecar locking, error classification, registry compat, and daemon lock wait."""

    def test_hotwords_edit_lock_external_sidecar_mocked_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-hwlock-win-") as td:
            root = Path(td)
            app_home = root / "app_home"
            (app_home / "hotwords").mkdir(parents=True)
            rt_dir = root / "runtime"
            ext_repo = root / "ext_repo"
            ext_repo.mkdir()
            env = {
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
            }

            acquired_paths: list[Path] = []

            class _DummyCtx:
                def __enter__(self) -> None:
                    return None

                def __exit__(self, *args: object) -> None:
                    return None

            def _fake_acquire(path: Path, *, blocking: bool, mode: int = 0o600) -> _DummyCtx:
                del blocking, mode
                acquired_paths.append(Path(path))
                return _DummyCtx()

            # Isolate _ensure_hotwords_parent_dirs (ensure_app_dir still uses POSIX os.getuid until M1)
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat, "is_owned_by_current_user", return_value=True),
                mock.patch.object(_os_compat, "harden_private_acl"),
                mock.patch.object(hotwords_edit, "_ensure_hotwords_parent_dirs"),
                mock.patch.object(_zerokit_file_lock, "acquire", side_effect=_fake_acquire),
            ):
                internal_target = app_home / "hotwords" / "personal.txt"
                with hotwords_edit.hotwords_edit_lock(internal_target, env=env):
                    pass
                external_target = ext_repo / "personal.txt"
                with hotwords_edit.hotwords_edit_lock(external_target, env=env):
                    pass

                # External dir with only AGENT_VOICE_INPUT_HOME (no runtime hint) MUST raise ConfigError,
                # never silently falling back to ext_repo/.dir.lock.
                with self.assertRaises(ConfigError):
                    with hotwords_edit.hotwords_edit_lock(
                        external_target, env={"AGENT_VOICE_INPUT_HOME": str(app_home)}
                    ):
                        pass
                # External dir with invalid relative runtime dir MUST raise ConfigError (no silent .dir.lock)
                with self.assertRaises(ConfigError):
                    with hotwords_edit.hotwords_edit_lock(
                        external_target,
                        env={"AGENT_VOICE_INPUT_HOME": str(app_home), "AGENT_VOICE_INPUT_RUNTIME_DIR": "rel/rt"},
                    ):
                        pass

            self.assertEqual(len(acquired_paths), 2)
            self.assertEqual(acquired_paths[0].name, ".dir.lock")
            self.assertEqual(acquired_paths[0].parent, Path(os.path.realpath(str(app_home / "hotwords"))))
            self.assertEqual(acquired_paths[1].parent, rt_dir / "locks")
            self.assertTrue(acquired_paths[1].name.startswith("hotwords-"))
            self.assertTrue(acquired_paths[1].name.endswith(".lock"))
            self.assertFalse((ext_repo / ".dir.lock").exists())

            # os.fsencode handles arbitrary paths cleanly (no UnicodeEncodeError on non-UTF-8 surrogates)
            if os.name != "nt":
                non_utf8_parent = os.fsdecode(os.fsencode(str(ext_repo)) + b"/dir_\xff_raw")
                sidecar = hotwords_edit._resolve_hotwords_sidecar_lock_path(non_utf8_parent, env=env)
                self.assertIsNotNone(sidecar)
                assert sidecar is not None
                self.assertEqual(sidecar.parent, rt_dir / "locks")

    @unittest.skipIf(os.name == "nt", "POSIX host-specific dir-fd flock & non-UTF-8 path checks")
    def test_hotwords_edit_lock_posix_skips_sidecar_and_error_classification(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-hwlock-posix-") as td:
            root = Path(td)
            app_home = root / "app_home"
            rt_dir = root / "runtime"
            ext_repo = root / "ext_repo"
            ext_repo.mkdir()
            external_target = ext_repo / "personal.txt"
            env = {
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
            }

            # 1. POSIX hot path MUST NOT invoke _resolve_hotwords_sidecar_lock_path at all
            with mock.patch.object(
                hotwords_edit,
                "_resolve_hotwords_sidecar_lock_path",
                side_effect=AssertionError("POSIX must not compute Windows sidecar lock path"),
            ):
                with hotwords_edit.hotwords_edit_lock(external_target, env=env):
                    pass

            # 2. POSIX non-UTF-8 path bytes MUST enter lock context cleanly without UnicodeEncodeError
            raw_non_utf8_dir = os.fsdecode(os.fsencode(str(ext_repo)) + b"/raw_\xff_dir")
            raw_target = Path(raw_non_utf8_dir) / "personal.txt"
            fake_dir_stat = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=os.getuid())
            locked_fds: list[int] = []

            @contextlib.contextmanager
            def _fake_fd_lock(fd: int, *, blocking: bool = True):
                del blocking
                locked_fds.append(fd)
                yield

            with (
                mock.patch.object(hotwords_edit, "_ensure_hotwords_parent_dirs"),
                mock.patch.object(hotwords_edit.os.path, "realpath", return_value=raw_non_utf8_dir),
                mock.patch.object(_os_compat.os, "open", return_value=42),
                mock.patch.object(_os_compat.os, "set_inheritable"),
                mock.patch.object(_os_compat.os, "fstat", return_value=fake_dir_stat),
                mock.patch.object(_os_compat, "_close_quietly") as m_close,
                mock.patch.object(_zerokit_file_lock, "fd_lock", side_effect=_fake_fd_lock),
            ):
                with hotwords_edit.hotwords_edit_lock(raw_target, env=env):
                    pass
            self.assertEqual(locked_fds, [42])
            m_close.assert_called_once_with(42)

            # 3. POSIX error classification: dir open failure -> ConfigError; flock failure -> raw OSError
            with mock.patch.object(
                _os_compat.os, "open", side_effect=PermissionError(errno.EACCES, "denied")
            ):
                with self.assertRaises(ConfigError):
                    with hotwords_edit.hotwords_edit_lock(external_target, env=env):
                        pass

            with mock.patch.object(
                _zerokit_file_lock,
                "fd_lock",
                side_effect=OSError(errno.ENOLCK, "no locks available"),
            ):
                with self.assertRaises(OSError) as cm:
                    with hotwords_edit.hotwords_edit_lock(external_target, env=env):
                        pass
                self.assertNotIsInstance(cm.exception, ConfigError)
                self.assertEqual(cm.exception.errno, errno.ENOLCK)

    def test_session_registry_windows_compat_and_pid_alive_delegation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-sreg-compat-") as td:
            sdir = Path(td) / "sessions"
            sdir.mkdir()
            ts = 1_700_000_000.0
            # Simulate os.utime not supporting fd (Windows behavior)
            with mock.patch.object(session_registry.os, "supports_fd", set()):
                session_registry._touch_prune_stamp_locked(sdir, ts)
            stamp = sdir / session_registry._REGISTRY_PRUNE_STAMP_FILENAME
            self.assertTrue(stamp.is_file())
            self.assertAlmostEqual(stamp.stat().st_mtime, ts, delta=1.0)

            # _is_prune_throttled must use _os_compat.is_owned_by_current_user (no os.getuid on Windows)
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _os_compat.os, "getuid", side_effect=AssertionError("no getuid on Windows"), create=True
                ),
            ):
                self.assertTrue(session_registry._is_prune_throttled(sdir, ts + 10.0))

            # session_discovery._is_pid_alive delegates to _os_compat.pid_is_alive(treat_perm_as_alive=is_wsl_or_posix_host())
            with mock.patch.object(_os_compat, "probe_pid_liveness", return_value="perm") as m_probe:
                with mock.patch.object(session_discovery._os_compat, "is_wsl_or_posix_host", return_value=True):
                    self.assertTrue(session_discovery._is_pid_alive(9876))
                with mock.patch.object(session_discovery._os_compat, "is_wsl_or_posix_host", return_value=False):
                    self.assertFalse(session_discovery._is_pid_alive(9876))
                self.assertFalse(session_registry._is_same_user_pid_alive(9876))
            self.assertEqual(
                m_probe.call_args_list,
                [mock.call(9876), mock.call(9876), mock.call(9876)],
            )

    def test_wait_daemon_lock_free_unlock_error_still_returns_true(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-dlock-") as td:
            rt = Path(td)
            (rt / "daemon.lock").write_text("", encoding="utf-8")

            @contextlib.contextmanager
            def _lock_then_fail_unlock(_fd: int, *, blocking: bool = False):
                del blocking
                try:
                    yield
                finally:
                    raise OSError(errno.EIO, "unlock failed")

            with mock.patch.object(_zerokit_file_lock, "fd_lock", side_effect=_lock_then_fail_unlock):
                self.assertTrue(cli_run._wait_daemon_lock_free(rt, timeout_sec=0.2))

            with mock.patch.object(
                _zerokit_file_lock, "fd_lock", side_effect=OSError(errno.ENOLCK, "lock failed")
            ):
                self.assertFalse(cli_run._wait_daemon_lock_free(rt, timeout_sec=0.05))

    def test_os_compat_replace_and_open_readonly_windows_sharing_retry(self) -> None:
        class _WinPermError(PermissionError):
            def __init__(self, winerror: int | None, msg: str = "denied") -> None:
                super().__init__(errno.EACCES, msg)
                if winerror is not None:
                    self.winerror = winerror

        with tempfile.TemporaryDirectory(prefix="avi-win-retry-") as td:
            root = Path(td)
            src = root / "src.tmp"
            dst = root / "dst.json"

            # 1. POSIX direct path for replace_file & open_readonly_file
            src.write_bytes(b'{"ok":1}\n')
            with mock.patch.object(_os_compat, "is_windows", return_value=False):
                _os_compat.replace_file(src, dst)
                self.assertEqual(dst.read_bytes(), b'{"ok":1}\n')
                fd = _os_compat.open_readonly_file(dst, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                try:
                    self.assertEqual(os.read(fd, 64), b'{"ok":1}\n')
                finally:
                    os.close(fd)

            # 2. Windows replace_file delegates to py_zerokit.atomic_io.replace_file (WinError 5 & 32 retries)
            src.write_bytes(b'{"ok":2}\n')
            real_replace = os.replace
            replace_calls = 0

            def _flaky_replace(s: str, d: str) -> None:
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 1:
                    raise _WinPermError(5, "Access is denied")
                if replace_calls == 2:
                    raise _WinPermError(32, "Sharing violation")
                real_replace(s, d)

            real_path_cls = type(root)
            with (
                mock.patch.object(_os_compat, "Path", real_path_cls),
                mock.patch.object(sys.modules[__name__], "Path", real_path_cls),
                mock.patch.object(_zerokit_atomic_io.os, "name", "nt"),
                mock.patch.object(os, "replace", side_effect=_flaky_replace),
                mock.patch("time.sleep"),
            ):
                _os_compat.replace_file(src, dst)
            self.assertEqual(replace_calls, 3)
            self.assertEqual(dst.read_bytes(), b'{"ok":2}\n')

            # 3. Windows open_readonly_file retries transient WinError 5/32 & CRT EACCES (winerror=None),
            #    re-raises non-transient & exhaustion
            real_open = os.open
            open_calls = 0

            def _flaky_open(path: str, flags: int) -> int:
                nonlocal open_calls
                open_calls += 1
                if open_calls == 1:
                    raise _WinPermError(5, "Access is denied")
                if open_calls == 2:
                    raise _WinPermError(32, "Sharing violation")
                if open_calls == 3:
                    raise PermissionError(errno.EACCES, "Permission denied")
                return real_open(path, flags)

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat.os, "open", side_effect=_flaky_open),
                mock.patch.object(_os_compat.time, "sleep") as m_sleep,
            ):
                fd2 = _os_compat.open_readonly_file(dst, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                try:
                    self.assertEqual(os.read(fd2, 64), b'{"ok":2}\n')
                finally:
                    os.close(fd2)
            self.assertEqual(open_calls, 4)
            self.assertEqual(m_sleep.call_count, 3)

            # Non-transient PermissionError (other winerror or non-EACCES errno) fails immediately without sleeping
            for non_transient in (
                _WinPermError(19, "Write protected"),
                PermissionError(errno.EPERM, "Operation not permitted"),
            ):
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=True),
                    mock.patch.object(_os_compat.os, "open", side_effect=non_transient),
                    mock.patch.object(_os_compat.time, "sleep") as m_sleep_nt,
                ):
                    with self.assertRaises(PermissionError):
                        _os_compat.open_readonly_file(dst, os.O_RDONLY)
                m_sleep_nt.assert_not_called()

            # Exhausting all retries propagates PermissionError
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_os_compat.os, "open", side_effect=_WinPermError(5, "Still denied")),
                mock.patch.object(_os_compat.time, "sleep") as m_sleep_ex,
            ):
                with self.assertRaises(PermissionError):
                    _os_compat.open_readonly_file(dst, os.O_RDONLY)
            self.assertEqual(
                m_sleep_ex.call_count,
                len(_os_compat._WIN_OPEN_RETRY_DELAYS),
            )

            # 4. session_registry write & read use _os_compat.atomic_write_private_bytes / open_readonly_file
            rt = root / "rt"
            sid = "deadbeef-1111-2222-3333-444455556666"
            with (
                mock.patch.object(
                    session_registry._os_compat,
                    "atomic_write_private_bytes",
                    wraps=_os_compat.atomic_write_private_bytes,
                ) as m_aw,
                mock.patch.object(
                    _zerokit_atomic_io, "replace_file", wraps=_zerokit_atomic_io.replace_file
                ) as m_rep,
                mock.patch.object(
                    session_registry._os_compat,
                    "open_readonly_file",
                    wraps=_os_compat.open_readonly_file,
                ) as m_ropen,
            ):
                out_p = session_registry.write_session_registry_entry(
                    rt,
                    cli="claude",
                    session_id=sid,
                    jsonl_path=str(root / "s.jsonl"),
                    agent_pid=os.getpid(),
                    **({"pid_created_at": 1234567890} if os.name == "nt" else {}),
                )
                rec = session_registry._read_trusted_local_registry_json(out_p)
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["session_id"], sid)
            self.assertGreaterEqual(m_aw.call_count, 1)
            self.assertGreaterEqual(m_rep.call_count, 1)
            self.assertGreaterEqual(m_ropen.call_count, 1)

    @unittest.skipIf(os.name == "nt", "POSIX host-specific inherited flock subprocess check")
    def test_detach_file_lock_keep_child_flock_posix_real_subprocess(self) -> None:
        """G4 POSIX: real child inheriting FileLock fd via pass_fds keeps flock alive after parent detach."""
        td = tempfile.TemporaryDirectory(prefix="avi-detach-flock-")
        self.addCleanup(td.cleanup)

        lock_path = Path(td.name) / "child.lock"
        lock = _zerokit_file_lock.acquire(lock_path, blocking=False, mode=0o600)
        self.addCleanup(lock.release)

        pass_fds = _os_compat.inheritable_lock_fds(lock)
        self.assertEqual(pass_fds, (lock.fileno(),))

        child_script = (
            "import sys; "
            "sys.stdout.buffer.write(b'READY\\n'); "
            "sys.stdout.buffer.flush(); "
            "sys.stdin.buffer.read()"
        )
        tree = _os_compat.spawn_process_tree(
            [sys.executable, "-c", child_script],
            pass_fds=pass_fds,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def _cleanup_tree() -> None:
            proc = tree.proc
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                tree.terminate(hard=False)
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    tree.terminate(hard=True)
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        pass
            tree.close()

        self.addCleanup(_cleanup_tree)

        assert tree.proc.stdout is not None and tree.proc.stdin is not None
        ready_buf = bytearray()
        ready_fd = tree.proc.stdout.fileno()
        deadline = time.monotonic() + 5.0
        with selectors.DefaultSelector() as sel:
            sel.register(ready_fd, selectors.EVENT_READ)
            while b"\n" not in ready_buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                if not sel.select(timeout=remaining):
                    break
                chunk = os.read(ready_fd, 64)
                if not chunk:
                    break
                ready_buf.extend(chunk)
        self.assertEqual(bytes(ready_buf), b"READY\n")

        _os_compat.detach_file_lock_keep_child_flock(lock)
        with self.assertRaises(ValueError):
            lock.fileno()

        with self.assertRaises(_zerokit_file_lock.LockBusyError):
            with _zerokit_file_lock.acquire(lock_path, blocking=True, timeout=0.0, mode=0o600):
                pass

        # Second detach is idempotent and must not disturb the child's held flock.
        _os_compat.detach_file_lock_keep_child_flock(lock)
        with self.assertRaises(_zerokit_file_lock.LockBusyError):
            with _zerokit_file_lock.acquire(lock_path, blocking=True, timeout=0.0, mode=0o600):
                pass

        tree.proc.stdin.close()
        self.assertEqual(tree.proc.wait(timeout=5.0), 0)

        with _zerokit_file_lock.acquire(lock_path, blocking=True, timeout=0.0, mode=0o600) as reacquired:
            self.assertGreaterEqual(reacquired.fileno(), 0)

    def test_detach_file_lock_keep_child_flock_and_open_readonly_mocked_windows(self) -> None:
        """Simulated Windows path: detach calls zero-arg release() and open_readonly_file uses local retries."""
        class _WinPermError(PermissionError):
            def __init__(self, winerror: int | None, msg: str = "denied") -> None:
                super().__init__(errno.EACCES, msg)
                if winerror is not None:
                    self.winerror = winerror

        td = tempfile.TemporaryDirectory(prefix="avi-win-detach-retry-")
        self.addCleanup(td.cleanup)
        root = Path(td.name)

        # 1. Windows detach_file_lock_keep_child_flock calls lock.release() with no arguments
        #    (never passing unlock=False, which raises NotImplementedError on Windows).
        lock_path = root / "win_detach.lock"
        lock = _zerokit_file_lock.acquire(lock_path, blocking=False, mode=0o600)
        self.addCleanup(lock.release)

        with (
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_zerokit_file_lock.os, "name", "nt"),
            mock.patch.object(lock, "release", wraps=lock.release) as m_release,
        ):
            with self.assertRaises(NotImplementedError):
                lock.release(unlock=False)
            self.assertGreaterEqual(lock.fileno(), 0)
            m_release.reset_mock()

            _os_compat.detach_file_lock_keep_child_flock(lock)
            m_release.assert_called_once_with()
            with self.assertRaises(ValueError):
                lock.fileno()

            # Second detach remains idempotent and still invokes zero-arg release().
            _os_compat.detach_file_lock_keep_child_flock(lock)
            self.assertEqual(m_release.call_args_list, [mock.call(), mock.call()])

        with _zerokit_file_lock.acquire(lock_path, blocking=True, timeout=0.0, mode=0o600) as reacquired:
            self.assertGreaterEqual(reacquired.fileno(), 0)

        strict_calls: list[str] = []

        class _StrictZeroArgLock:
            def release(self) -> None:
                strict_calls.append("release")

        with mock.patch.object(_os_compat, "is_windows", return_value=True):
            _os_compat.detach_file_lock_keep_child_flock(_StrictZeroArgLock())  # type: ignore[arg-type]
        self.assertEqual(strict_calls, ["release"])

        # 2. open_readonly_file uses _os_compat local retry constants without touching _zerokit_atomic_io privates.
        self.assertEqual(_os_compat._WIN_OPEN_RETRY_WINERRORS, frozenset({5, 32}))
        self.assertEqual(
            _os_compat._WIN_OPEN_RETRY_DELAYS,
            (0.005, 0.010, 0.020, 0.040, 0.080, 0.160),
        )
        data_file = root / "readonly_retry.txt"
        data_file.write_bytes(b"win-retry-ok\n")
        real_open = os.open
        attempts = 0

        def _flaky_open(path: str, flags: int) -> int:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _WinPermError(5, "Access is denied")
            if attempts == 2:
                raise _WinPermError(32, "Sharing violation")
            if attempts == 3:
                raise PermissionError(errno.EACCES, "CRT EACCES")
            return real_open(path, flags)

        with (
            mock.patch.object(_os_compat, "_zerokit_atomic_io", SimpleNamespace()),
            mock.patch.object(_os_compat, "is_windows", return_value=True),
            mock.patch.object(_os_compat.os, "open", side_effect=_flaky_open),
            mock.patch.object(_os_compat.time, "sleep") as m_sleep,
        ):
            rfd = _os_compat.open_readonly_file(data_file, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            try:
                self.assertEqual(os.read(rfd, 64), b"win-retry-ok\n")
            finally:
                os.close(rfd)
        self.assertEqual(attempts, 4)
        self.assertEqual(
            m_sleep.call_args_list,
            [mock.call(d) for d in _os_compat._WIN_OPEN_RETRY_DELAYS[:3]],
        )

    def test_private_fs_wrapper_delegation_and_contract_bridges(self) -> None:
        """Verify _os_compat thin wrappers delegate to py_zerokit.private_fs and preserve local contracts."""
        with tempfile.TemporaryDirectory(prefix="avi-private-fs-wrap-") as td:
            root = Path(td)

            # 1. Invalid mode rejected before delegating
            for bad_mode in (-1, 0o1000, True, "0600"):
                with self.assertRaises(ValueError):
                    _os_compat.create_private_exclusive_fd(root / "m.tmp", mode=bad_mode)  # type: ignore[arg-type]

            # 2. create_private_exclusive_fd delegates to py_zerokit.private_fs
            target_ok = root / "created.tmp"
            with mock.patch.object(
                _zerokit_private_fs,
                "create_private_exclusive_fd",
                wraps=_zerokit_private_fs.create_private_exclusive_fd,
            ) as m_create:
                fd = _os_compat.create_private_exclusive_fd(target_ok, 0o600)
                os.close(fd)
            m_create.assert_called_once_with(target_ok)
            assert_private_file_mode(self, target_ok, 0o600)

            # 3. POSIX non-0o600 mode applies fchmod and rolls back cleanly on wrapper's 2nd fchmod failure
            if hasattr(os, "fchmod"):
                p_custom = root / "custom_mode.tmp"
                fd_c = _os_compat.create_private_exclusive_fd(p_custom, 0o640)
                os.close(fd_c)
                self.assertEqual(stat.S_IMODE(p_custom.stat().st_mode), 0o640)

                real_fchmod = os.fchmod

                def _make_fail_second_fchmod(msg: str) -> Any:
                    calls = 0

                    def _inner(fd: int, m: int) -> None:
                        nonlocal calls
                        calls += 1
                        if calls == 1:
                            real_fchmod(fd, m)
                            return
                        raise PermissionError(msg)

                    return _inner

                p_fail = root / "posix_fchmod_fail.tmp"
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=False),
                    mock.patch.object(
                        _os_compat.os, "fchmod", side_effect=_make_fail_second_fchmod("fchmod denied")
                    ) as m_fchmod1,
                ):
                    with self.assertRaises(PermissionError):
                        _os_compat.create_private_exclusive_fd(p_fail, 0o640)
                self.assertEqual(m_fchmod1.call_count, 2)
                self.assertFalse(p_fail.exists())

                p_fail2 = root / "posix_fchmod_fail2.tmp"
                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=False),
                    mock.patch.object(
                        _os_compat.os, "fchmod", side_effect=_make_fail_second_fchmod("fchmod denied 2")
                    ) as m_fchmod2,
                    mock.patch.object(_os_compat.os, "unlink", side_effect=OSError("unlink failed")),
                ):
                    with self.assertRaises(PermissionError) as cm_pf2:
                        _os_compat.create_private_exclusive_fd(p_fail2, 0o640)
                self.assertEqual(m_fchmod2.call_count, 2)
                self.assertIn("fchmod denied 2", str(cm_pf2.exception))
                if p_fail2.exists():
                    p_fail2.unlink()

            # 4. mkdir_private tightens existing wide owned dirs & restores 0500 -> 0700 (bridging
            #    private_fs read-only audit), refuses symlinks, and propagates ENOTSUP
            wide_dir = root / "existing_wide"
            wide_dir.mkdir(mode=0o755)
            if os.name != "nt":
                os.chmod(wide_dir, 0o755)
                self.assertFalse(_zerokit_private_fs.is_private_path(wide_dir))
                out_dir = _os_compat.mkdir_private(wide_dir, mode=0o700, exist_ok=True)
                self.assertEqual(out_dir, wide_dir)
                self.assertEqual(stat.S_IMODE(wide_dir.stat().st_mode), 0o700)
                with self.assertRaises(FileExistsError):
                    _os_compat.mkdir_private(wide_dir, mode=0o700, exist_ok=False)

                ro_dir = root / "existing_ro_0500"
                ro_dir.mkdir(mode=0o700)
                os.chmod(ro_dir, 0o500)
                try:
                    self.assertTrue(_zerokit_private_fs.is_private_path(ro_dir))
                    restored = _os_compat.mkdir_private(ro_dir, mode=0o700, exist_ok=True)
                    self.assertEqual(restored, ro_dir)
                    self.assertEqual(stat.S_IMODE(ro_dir.stat().st_mode), 0o700)
                    (ro_dir / "writable_check.txt").write_text("ok", encoding="utf-8")
                finally:
                    os.chmod(ro_dir, 0o700)

                sym_dir = root / "sym_dir"
                os.symlink(wide_dir, sym_dir)
                with self.assertRaises(OSError) as cm_sym_dir:
                    _os_compat.mkdir_private(sym_dir, mode=0o700, exist_ok=True)
                self.assertIn(cm_sym_dir.exception.errno, (errno.ELOOP, errno.ENOTDIR))

                custom_dir = _os_compat.mkdir_private(root / "custom_dir", mode=0o750)
                self.assertEqual(stat.S_IMODE(custom_dir.stat().st_mode), 0o750)

                # chmod_private on POSIX preserves custom mode (e.g. regular file 0o700) and
                # delegates matching type+mode (regular 0o600 / dir 0o700 / symlink rejection)
                exec_file = root / "script.sh"
                exec_file.write_text("#!/bin/sh\n", encoding="utf-8")
                os.chmod(exec_file, 0o644)
                _os_compat.chmod_private(exec_file, 0o700)
                self.assertEqual(stat.S_IMODE(exec_file.stat().st_mode), 0o700)

                with mock.patch.object(
                    _zerokit_private_fs,
                    "chmod_private",
                    wraps=_zerokit_private_fs.chmod_private,
                ) as m_zk_chmod:
                    _os_compat.chmod_private(exec_file, 0o600)
                    self.assertEqual(stat.S_IMODE(exec_file.stat().st_mode), 0o600)
                    _os_compat.chmod_private(wide_dir, 0o700)
                    self.assertEqual(stat.S_IMODE(wide_dir.stat().st_mode), 0o700)
                    sym_file = root / "sym_file"
                    os.symlink(exec_file, sym_file)
                    with self.assertRaises(_zerokit_private_fs.UnsafeTargetError):
                        _os_compat.chmod_private(sym_file, 0o600)
                self.assertEqual(m_zk_chmod.call_count, 3)

            enotsup = getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)
            with mock.patch.object(
                _zerokit_private_fs,
                "mkdir_private",
                side_effect=OSError(enotsup, "no persistent ACLs"),
            ):
                with self.assertRaises(OSError) as cm_notsup:
                    _os_compat.mkdir_private(root / "fat32_dir")
            self.assertEqual(cm_notsup.exception.errno, enotsup)

            # 5. is_owned_by_current_user passes follow_symlinks through on Windows
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _zerokit_private_fs, "is_owned_by_current_user", return_value=True
                ) as m_own,
            ):
                st_ok = os.lstat(target_ok)
                self.assertTrue(_os_compat.is_owned_by_current_user(st_ok, path=target_ok))
                self.assertTrue(
                    _os_compat.is_owned_by_current_user(st_ok, path=target_ok, follow_symlinks=True)
                )
            self.assertEqual(
                m_own.call_args_list,
                [
                    mock.call(target_ok, follow_symlinks=False),
                    mock.call(target_ok, follow_symlinks=True),
                ],
            )

            # 6. harden_private_acl delegates to py_zerokit.private_fs.chmod_private on Windows
            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(_zerokit_private_fs, "chmod_private") as m_chmod,
            ):
                _os_compat.harden_private_acl(target_ok, is_dir=False)
            m_chmod.assert_called_once_with(target_ok)

            # 7. is_private_path delegates to py_zerokit.private_fs.is_private_path
            with mock.patch.object(
                _zerokit_private_fs, "is_private_path", return_value=True
            ) as m_priv:
                self.assertTrue(_os_compat.is_private_path(target_ok))
            m_priv.assert_called_once_with(target_ok)

    def test_atomic_write_private_bytes_prewrite_acl_short_write_and_wide_parent(self) -> None:
        """Verify unified create_private_exclusive_fd & atomic_write_private_bytes: creation-time
        private DACL/fchmod order, short-write loop, BaseException rollback, backup error isolation,
        and real wide-permission parent NTFS creation-time privacy (incl. Win11 NTFS)."""
        import subprocess

        with tempfile.TemporaryDirectory(prefix="avi-atomic-priv-") as td:
            root = Path(td)

            # 1. Input & target validation
            for bad_mode in (-1, 0o1000, True, "0600"):
                with self.assertRaises(ValueError):
                    _os_compat.atomic_write_private_bytes(root / "bad.txt", b"x", mode=bad_mode)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                _os_compat.atomic_write_private_bytes(b"bytes-path", b"x")  # type: ignore[arg-type]
            dir_target = root / "adir"
            dir_target.mkdir()
            with self.assertRaises(_zerokit_atomic_io.UnsafeTargetError):
                _os_compat.atomic_write_private_bytes(dir_target, b"x")
            with self.assertRaises(_zerokit_atomic_io.UnsafeTargetError):
                _os_compat.atomic_write_private_bytes(str(root / "."), b"x")
            if os.name != "nt":
                sym_target = root / "sym.txt"
                sym_target.symlink_to(root / "real.txt")
                with self.assertRaises(_zerokit_atomic_io.UnsafeTargetError):
                    _os_compat.atomic_write_private_bytes(sym_target, b"x")

            # 2. ensure_parent=True creates missing private parent and private file
            nested_dir = root / "nested" / "priv"
            nested_file = nested_dir / "state.json"
            _os_compat.atomic_write_private_bytes(nested_file, b'{"v":1}\n', ensure_parent=True)
            assert_private_dir_mode(self, nested_dir, 0o700)
            assert_private_file_mode(self, nested_file, 0o600)
            self.assertEqual(nested_file.read_bytes(), b'{"v":1}\n')

            # 3. Creation-time private fd order: private_fs.create_private_exclusive_fd runs BEFORE os.write
            win_events: list[tuple[str, int]] = []
            orig_write = os.write
            orig_create_excl = _zerokit_private_fs.create_private_exclusive_fd

            def _spy_create_excl(p: Path | str) -> int:
                win_events.append(("create_private_exclusive_fd", 0))
                return orig_create_excl(p)

            def _spy_short_write(fd: int, buf: object) -> int:
                raw = bytes(buf)  # type: ignore[arg-type]
                chunk = raw[:3]
                win_events.append(("write", len(chunk)))
                return orig_write(fd, chunk)

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _zerokit_private_fs, "create_private_exclusive_fd", side_effect=_spy_create_excl
                ),
                mock.patch.object(_zerokit_atomic_io.os, "write", side_effect=_spy_short_write),
            ):
                _os_compat.atomic_write_private_bytes(nested_file, b"0123456789", mode=0o600)
            self.assertEqual(win_events[0], ("create_private_exclusive_fd", 0))
            self.assertGreaterEqual(sum(1 for k, _ in win_events if k == "write"), 4)
            self.assertEqual(nested_file.read_bytes(), b"0123456789")
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["state.json"])

            # 4. POSIX path calls os.fchmod on empty temp file BEFORE os.write; custom mode delegates to atomic_io
            if hasattr(os, "fchmod"):
                posix_events: list[tuple[str, int]] = []
                orig_fchmod = os.fchmod

                def _spy_fchmod(fd: int, mode: int) -> None:
                    posix_events.append(("fchmod", os.fstat(fd).st_size))
                    orig_fchmod(fd, mode)

                def _spy_pwrite(fd: int, buf: object) -> int:
                    posix_events.append(("write", len(bytes(buf))))  # type: ignore[arg-type]
                    return orig_write(fd, buf)  # type: ignore[arg-type]

                with (
                    mock.patch.object(_os_compat, "is_windows", return_value=False),
                    mock.patch.object(_zerokit_private_fs.os, "fchmod", side_effect=_spy_fchmod),
                    mock.patch.object(_zerokit_atomic_io.os, "write", side_effect=_spy_pwrite),
                ):
                    _os_compat.atomic_write_private_bytes(nested_file, b"posix-ok", mode=0o600)
                self.assertEqual(posix_events[0], ("fchmod", 0))
                self.assertEqual(posix_events[1][0], "write")
                self.assertEqual(nested_file.read_bytes(), b"posix-ok")

                custom_mode_file = nested_dir / "custom_0644.txt"
                _os_compat.atomic_write_private_bytes(custom_mode_file, b"pub\n", mode=0o644)
                self.assertEqual(stat.S_IMODE(custom_mode_file.stat().st_mode), 0o644)
                custom_mode_file.unlink()

            # 5. Zero-byte short write, BaseException (KeyboardInterrupt), and creation failure
            #    all preserve original target and leave zero .tmp files
            before = nested_file.read_bytes()
            with mock.patch.object(_zerokit_atomic_io.os, "write", return_value=0):
                with self.assertRaises(OSError):
                    _os_compat.atomic_write_private_bytes(nested_file, b"never-published")
            self.assertEqual(nested_file.read_bytes(), before)
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["state.json"])

            with mock.patch.object(_zerokit_atomic_io.os, "write", side_effect=KeyboardInterrupt("abort")):
                with self.assertRaises(KeyboardInterrupt):
                    _os_compat.atomic_write_private_bytes(nested_file, b"interrupted")
            self.assertEqual(nested_file.read_bytes(), before)
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["state.json"])

            with (
                mock.patch.object(_os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _zerokit_private_fs,
                    "create_private_exclusive_fd",
                    side_effect=PermissionError("acl denied"),
                ),
            ):
                with self.assertRaises(PermissionError):
                    _os_compat.atomic_write_private_bytes(nested_file, b"acl-fail")
            self.assertEqual(nested_file.read_bytes(), before)
            self.assertEqual([p.name for p in nested_dir.iterdir()], ["state.json"])

            # 6. Real wide-permission external parent directory:
            #    (a) Direct create_private_exclusive_fd is private AT CREATION TIME without any
            #        subsequent chmod_private/harden_private_acl call (real Win11 NTFS DACL check!)
            wide_dir = root / "wide_external_dotfiles"
            wide_dir.mkdir(mode=0o755)
            if os.name == "nt":
                harden_private_path(wide_dir, is_dir=True)
                sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
                icacls_exe = Path(sysroot) / "System32" / "icacls.exe"
                icacls_cmd = str(icacls_exe) if icacls_exe.is_file() else "icacls"
                subprocess.run(
                    [icacls_cmd, str(wide_dir), "/grant", "*S-1-5-11:(OI)(CI)R"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20.0,
                    check=True,
                )
                self.assertFalse(_os_compat.is_private_path(wide_dir))
            else:
                os.chmod(wide_dir, 0o755)
                self.assertFalse(_os_compat.is_private_path(wide_dir))

            direct_created = wide_dir / "direct_private_at_creation.tmp"
            direct_fd = _os_compat.create_private_exclusive_fd(direct_created, 0o600)
            try:
                if os.name == "nt":
                    # dwShareMode=0 blocks concurrent readers even while the empty file is still open
                    with self.assertRaises(PermissionError):
                        with open(direct_created, "rb"):
                            pass
                os.write(direct_fd, b"secret-at-birth\n")
            finally:
                os.close(direct_fd)
            # NO subsequent chmod_private/harden_private_acl called: file MUST already be private!
            assert_private_file_mode(self, direct_created, 0o600)
            self.assertEqual(direct_created.read_bytes(), b"secret-at-birth\n")
            self.assertFalse(_os_compat.is_private_path(wide_dir))
            # Exclusive CREATE_NEW / O_EXCL rejects duplicate creation
            with self.assertRaises(FileExistsError):
                _os_compat.create_private_exclusive_fd(direct_created, 0o600)
            direct_created.unlink()

            #    (b) Replacing a private file via atomic_write_private_bytes, hotwords_edit, and integrate
            #        preserves protected private permissions WITHOUT mutating the parent directory's ACL/mode.
            wide_file = wide_dir / "personal.txt"
            wide_file.write_bytes(b"Alpha\n")
            harden_private_path(wide_file, mode=0o600, is_dir=False)
            assert_private_file_mode(self, wide_file, 0o600)

            _os_compat.atomic_write_private_bytes(wide_file, b"Alpha\nBeta\n", mode=0o600)
            assert_private_file_mode(self, wide_file, 0o600)
            self.assertEqual(wide_file.read_bytes(), b"Alpha\nBeta\n")
            self.assertFalse(_os_compat.is_private_path(wide_dir))

            # hotwords_edit replacement inside the same wide-permission external directory
            rt_dir = root / "rt_for_lock"
            app_home = root / "app_home"
            hw_env = {
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
            }
            changed = hotwords_edit.replace_hotwords_file_if_unchanged(
                wide_file, b"Alpha\nBeta\n", "Alpha\nBeta\nGamma\n", env=hw_env
            )
            self.assertTrue(changed)
            assert_private_file_mode(self, wide_file, 0o600)
            self.assertEqual(wide_file.read_bytes(), b"Alpha\nBeta\nGamma\n")
            self.assertFalse(_os_compat.is_private_path(wide_dir))

            # 7. integrate._atomic_write_bytes inside wide-permission dir + _backup_existing_file
            #    creation-time private fd, collision retry, and cleanup OSError isolation (P2-2)
            cfg_file = wide_dir / "settings.json"
            integrate_mod._atomic_write_bytes(cfg_file, b'{"ok": true}\n', mode=0o600, private_acl=True)
            assert_private_file_mode(self, cfg_file, 0o600)
            self.assertFalse(_os_compat.is_private_path(wide_dir))

            bk_cache = root / "integrate_cache"
            orig_create_excl = _os_compat.create_private_exclusive_fd
            bk_created: list[Path] = []

            def _spy_bk_create(p: Path | str, mode: int = 0o600) -> int:
                bk_created.append(Path(p))
                return orig_create_excl(p, mode)

            with mock.patch.object(
                integrate_mod._os_compat, "create_private_exclusive_fd", side_effect=_spy_bk_create
            ):
                bk_path = integrate_mod._backup_existing_file(cfg_file, cli="claude", cache_dir=bk_cache)
            self.assertEqual(bk_created, [bk_path])
            assert_private_file_mode(self, bk_path, 0o600)
            self.assertEqual(bk_path.read_bytes(), b'{"ok": true}\n')

            with mock.patch.object(
                integrate_mod._os_compat,
                "create_private_exclusive_fd",
                side_effect=PermissionError("backup acl fail"),
            ):
                with self.assertRaises(PermissionError):
                    integrate_mod._backup_existing_file(cfg_file, cli="agy", cache_dir=bk_cache)
            self.assertEqual(list(bk_path.parent.glob("agy-*")), [])

            # P2-2: write/fsync failure + dst.unlink OSError must NOT mask the original exception
            with (
                mock.patch.object(integrate_mod.os, "fsync", side_effect=OSError(errno.ENOSPC, "disk full")),
                mock.patch.object(Path, "unlink", side_effect=PermissionError("sharing violation on unlink")),
            ):
                with self.assertRaises(OSError) as cm_bk_err:
                    integrate_mod._backup_existing_file(cfg_file, cli="codex", cache_dir=bk_cache)
            self.assertEqual(cm_bk_err.exception.errno, errno.ENOSPC)

            # KeyboardInterrupt during fsync + unlink OSError still propagates KeyboardInterrupt
            with (
                mock.patch.object(integrate_mod.os, "fsync", side_effect=KeyboardInterrupt("user cancel")),
                mock.patch.object(Path, "unlink", side_effect=OSError("locked")),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    integrate_mod._backup_existing_file(cfg_file, cli="codex2", cache_dir=bk_cache)

            # os.fdopen failure closes fd and unlinks empty backup file
            with mock.patch.object(integrate_mod.os, "fdopen", side_effect=OSError(errno.EMFILE, "fdopen failed")):
                with self.assertRaises(OSError) as cm_fdopen:
                    integrate_mod._backup_existing_file(cfg_file, cli="codex3", cache_dir=bk_cache)
            self.assertEqual(cm_fdopen.exception.errno, errno.EMFILE)
            self.assertEqual(list(bk_path.parent.glob("codex3-*")), [])


class TestWinShimPlatformBaseContract(unittest.TestCase):
    """Verify ``WinShimPlatformBase`` default pure-WASAPI hooks and thin ``WslPlatform`` subclassing."""

    def test_base_default_hooks_and_lightweight_origin(self) -> None:
        base = WinShimPlatformBase(Config(), env={}, shim_cmd_factory=lambda: ["true"], use_wasapi=True)
        try:
            self.assertEqual(base._hotkey_platform_name(), "windows")
            with self.assertRaises(NotImplementedError):
                base._resolve_shim_launch_prefix()
            self.assertEqual(base._idle_audio_backend_name(), "winmm")
            self.assertFalse(base._is_fallback_capture_mode_locked())
            self.assertFalse(base._can_fallback_from_wasapi_error(RuntimeError("x"), loopback=False))
            self.assertEqual(base._prepare_fallback_capture_locked(seq_id=1), 0)
            with self.assertRaises(RuntimeError):
                base._start_fallback_capture(1, Path("/tmp"))
            self.assertEqual(base._stop_fallback_capture(drain_sec=0.0, next_gen=1), (b"", "winmm"))
            self.assertEqual(base.startup_stats(), {})
            self.assertFalse(base.switch_to_fallback_audio())
            self.assertTrue(base.probe_standalone_foreground_window(timeout_sec=0.1).origin_drifted)

            expected = ForegroundWindow(42, "WindowsTerminal", "codex")
            with mock.patch.object(base, "get_foreground_window", return_value=expected) as m_fg:
                got = base.capture_lightweight_origin(deadline=123.0)
            self.assertEqual(got, expected)
            m_fg.assert_called_once_with(deadline=123.0, cancel_token=None)
        finally:
            base.close()

    def test_inline_hotwords_and_hud_zero_cross_import(self) -> None:
        ih_tree = ast.parse((PKG_DIR / "inline_hotwords.py").read_text(encoding="utf-8"))
        hud_tree = ast.parse((PKG_DIR / "hud.py").read_text(encoding="utf-8"))
        self.assertEqual(_find_module_imports(ih_tree, "hud"), [])
        self.assertEqual(_find_module_imports(ih_tree, "agent_voice_input.hud"), [])
        self.assertEqual(_find_module_imports(hud_tree, "inline_hotwords"), [])
        self.assertEqual(_find_module_imports(hud_tree, "agent_voice_input.inline_hotwords"), [])
        # Also catch relative `from . import hud` / `from . import inline_hotwords`
        for mod_name, forbidden, tree in (
            ("inline_hotwords.py", "hud", ih_tree),
            ("hud.py", "inline_hotwords", hud_tree),
        ):
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "") in ("", "agent_voice_input"):
                    for al in node.names:
                        self.assertNotEqual(
                            al.name,
                            forbidden,
                            f"{mod_name} must never import {forbidden}",
                        )

    def test_wsl_platform_uses_capture_lightweight_origin_protocol(self) -> None:
        plat = WslPlatform(
            Config(),
            env={"PATH": "/usr/bin", "PULSE_SERVER": "unix:/tmp/fake-pulse"},
            shim_cmd_factory=lambda: ["true"],
        )
        try:
            self.assertIsInstance(plat, WinShimPlatformBase)
            self.assertEqual(plat._hotkey_platform_name(), "wsl")
            self.assertTrue(callable(getattr(plat, "capture_lightweight_origin", None)))
            expected = ForegroundWindow(77, "WindowsTerminal", "claude")
            with mock.patch.object(plat, "get_foreground_window", return_value=expected) as m_fg:
                got = plat.capture_lightweight_origin(deadline=99.0)
            self.assertEqual(got, expected)
            m_fg.assert_called_once_with(deadline=99.0, cancel_token=None)
        finally:
            plat.close()


if __name__ == "__main__":
    unittest.main()
