#!/usr/bin/env python3
"""Dry-run validator for candidate personal.txt hotwords files.

Always imports agent_voice_input from this repository's src/ first (failing
loudly if unavailable), runs both the real parser and an untruncated raw-line
write-side validator (catching >5 aliases, empty aliases, self-referential
aliases, 2-char alias warnings, and cross-entry bidirectional collisions),
then prints Stage 1 multi-provider projections (including OpenRouter keyterms)
and Stage 2 budget summary.

Exits 0 only when parser errors/warnings and write-side errors/warnings are all 0.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[4]
_REPO_SRC = _REPO_ROOT / "src"


def _import_repo_modules() -> tuple[Any, Any, tuple[str, ...]]:
    if not (_REPO_SRC / "agent_voice_input" / "hotwords.py").is_file():
        raise RuntimeError(f"repository source not found under {_REPO_SRC}")
    if not (_REPO_SRC / "agent_voice_input" / "hotwords_budget.py").is_file():
        raise RuntimeError(f"repository hotwords_budget.py not found under {_REPO_SRC}")
    if not (_REPO_SRC / "agent_voice_input" / "workspace_ctx.py").is_file():
        raise RuntimeError(f"repository workspace_ctx.py not found under {_REPO_SRC}")
    src_str = str(_REPO_SRC)
    if not sys.path or sys.path[0] != src_str:
        sys.path.insert(0, src_str)
    from agent_voice_input import hotwords, hotwords_budget, workspace_ctx  # type: ignore
    from agent_voice_input.workspace_ctx import BUILTIN_AGENT_HOTWORDS  # type: ignore

    repo_src_resolved = _REPO_SRC.resolve()
    for mod_name, mod in (
        ("hotwords.py", hotwords),
        ("hotwords_budget.py", hotwords_budget),
        ("workspace_ctx.py", workspace_ctx),
    ):
        mod_path = Path(mod.__file__).resolve()
        if repo_src_resolved not in mod_path.parents:
            raise RuntimeError(f"expected repo {mod_name} under {_REPO_SRC}, got {mod_path}")
    return hotwords, hotwords_budget, tuple(BUILTIN_AGENT_HOTWORDS)


SAMPLE_DYNAMIC_TERMS: tuple[str, ...] = tuple(f"workspace_sym_{i:02d}" for i in range(1, 21))
PROJECTION_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("doubao", ""),
    ("openai", "gpt-transcribe"),
    ("openrouter", "openai/gpt-transcribe"),
    ("whisper", "whisper-1"),
    ("dashscope", "qwen3-asr-flash"),
    ("single_hop", ""),
)


def _read_bounded_regular(hw: Any, target: Path) -> tuple[str | None, int, str]:
    """Single-pass bounded read of a non-symlink regular UTF-8 file; any failure aborts immediately."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None, 0, f"file not found: {target}"
    except OSError as exc:
        return None, 0, f"cannot stat file {target}: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return (
            None,
            0,
            f"refusing to read hotwords through symlink {target}; symlink the hotwords/ directory instead",
        )
    if not stat.S_ISREG(st.st_mode):
        return None, 0, f"unsafe hotwords target (not a regular file): {target}"

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), os.O_RDONLY | nofollow)
    except OSError as exc:
        return None, 0, f"cannot open hotwords file {target}: {exc}"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, 0, f"unsafe hotwords target (not a regular file): {target}"
        raw_bytes = hw._read_bounded_fd(fd, hw.HOTWORDS_MAX_BYTES + 1)
    except OSError as exc:
        return None, 0, f"cannot read hotwords file {target}: {exc}"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(raw_bytes) > hw.HOTWORDS_MAX_BYTES:
        return (
            None,
            int(fst.st_size),
            f"hotwords file {target} exceeds the {hw.HOTWORDS_MAX_BYTES // 1024} KiB limit",
        )
    try:
        decoded, _ = hw._decode_hotwords_bytes(target, raw_bytes)
    except Exception as exc:
        return None, len(raw_bytes), str(exc)
    return decoded, len(raw_bytes), ""


def _validate_raw_untruncated(
    hw: Any,
    raw_text: str,
    table: Any,
) -> tuple[list[str], list[str], dict[str, tuple[str, ...]]]:
    """Validate raw untruncated lines with write-side rules before read-side drops/truncation."""
    cli_errors, cli_warnings, _, _, raw_aliases_by_term, _, _ = hw._scan_hotwords_raw_text(
        raw_text, table=table
    )
    return list(cli_errors), list(cli_warnings), raw_aliases_by_term


def _normalized_personal_maps(
    hwb: Any,
    spec: Any,
    personal_terms: tuple[str, ...],
    pinned_terms: tuple[str, ...],
    extra_terms: tuple[str, ...],
) -> tuple[set[str], list[str]]:
    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in (*personal_terms, *extra_terms):
            canonical_by_low.setdefault(w.lower(), w)
    personal_lows: set[str] = set()
    for raw_w in personal_terms:
        w = hwb._normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w:
            personal_lows.add(w.lower())
    pinned_norm: list[str] = []
    seen_pin: set[str] = set()
    for raw_w in pinned_terms:
        w = hwb._normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w and w.lower() not in seen_pin:
            seen_pin.add(w.lower())
            pinned_norm.append(w)
    return personal_lows, pinned_norm


def _track_agent_personal_outcomes(
    hw: Any,
    hwb: Any,
    spec: Any,
    ra: Any,
    personal_terms: tuple[str, ...],
    dynamic_terms: tuple[str, ...],
    builtin_terms: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Mirror project_stage1_hotwords (agent mode) to attribute exact personal kept/dropped terms."""
    p_clean = hw.dedupe_hotwords_ci(personal_terms)
    d_clean = hw.dedupe_hotwords_ci(dynamic_terms)
    b_clean = hw.dedupe_hotwords_ci(builtin_terms)
    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in (*p_clean, *d_clean, *b_clean):
            canonical_by_low.setdefault(w.lower(), w)

    eff_max_terms = ra.max_terms
    eff_max_chars = ra.max_chars
    dyn_reserve = 0 if eff_max_terms < 3 else (eff_max_terms * 3 + 9) // 10
    p_term_cap = max(0, eff_max_terms - dyn_reserve)
    p_char_cap = int(eff_max_chars * 0.70) if eff_max_chars is not None else None
    sep_len = len(spec.separator)

    kept: list[str] = []
    personal_kept_terms: list[str] = []
    personal_dropped_terms: list[str] = []
    used_chars = 0
    seen_out_low: set[str] = set()
    dynamic_kept = 0

    def _hard_reject(w: str) -> bool:
        if eff_max_terms <= 0 or (eff_max_chars is not None and eff_max_chars <= 0):
            return True
        return spec.max_term_chars is not None and len(w) > spec.max_term_chars

    personal_overflow: list[str] = []
    p_overflow_low: set[str] = set()
    for raw_w in p_clean:
        w = hwb._normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w is None:
            personal_dropped_terms.append(raw_w)
            continue
        w_low = w.lower()
        if w_low in seen_out_low or w_low in p_overflow_low:
            continue
        if _hard_reject(w):
            seen_out_low.add(w_low)
            personal_dropped_terms.append(w)
            continue
        add_len = len(w) + (sep_len if kept else 0)
        fits_terms = len(personal_kept_terms) < p_term_cap and len(kept) < eff_max_terms
        fits_chars = p_char_cap is None or used_chars + add_len <= p_char_cap
        if fits_terms and fits_chars:
            kept.append(w)
            personal_kept_terms.append(w)
            used_chars += add_len
            seen_out_low.add(w_low)
        else:
            p_overflow_low.add(w_low)
            personal_overflow.append(w)

    for raw_w in d_clean:
        w = hwb._normalize_stage1_candidate(raw_w, spec, canonical_by_low)
        if w is None:
            continue
        w_low = w.lower()
        if w_low in seen_out_low:
            continue
        if _hard_reject(w):
            seen_out_low.add(w_low)
            continue
        add_len = len(w) + (sep_len if kept else 0)
        fits_terms = dynamic_kept < dyn_reserve and len(kept) < eff_max_terms
        fits_chars = eff_max_chars is None or used_chars + add_len <= eff_max_chars
        if fits_terms and fits_chars:
            kept.append(w)
            used_chars += add_len
            seen_out_low.add(w_low)
            dynamic_kept += 1

    for w in personal_overflow:
        w_low = w.lower()
        if w_low in seen_out_low:
            continue
        seen_out_low.add(w_low)
        add_len = len(w) + (sep_len if kept else 0)
        if (
            _hard_reject(w)
            or len(kept) >= eff_max_terms
            or (eff_max_chars is not None and used_chars + add_len > eff_max_chars)
        ):
            personal_dropped_terms.append(w)
            continue
        kept.append(w)
        personal_kept_terms.append(w)
        used_chars += add_len

    if len(personal_kept_terms) == ra.personal_kept and len(personal_dropped_terms) == ra.personal_dropped:
        return personal_kept_terms, personal_dropped_terms

    personal_lows, _ = _normalized_personal_maps(hwb, spec, personal_terms, (), (*dynamic_terms, *builtin_terms))
    fallback_kept = [w for w in ra.kept if w.lower() in personal_lows][: ra.personal_kept]
    fallback_dropped = [w for w in ra.dropped if w.lower() in personal_lows][: ra.personal_dropped]
    return fallback_kept, fallback_dropped


def _ordered_ci_diff(old_seq: list[str] | tuple[str, ...], new_seq: list[str] | tuple[str, ...]) -> tuple[list[str], list[str]]:
    old_lows = {w.lower() for w in old_seq}
    new_lows = {w.lower() for w in new_seq}
    newly_kept = [w for w in new_seq if w.lower() not in old_lows]
    newly_dropped = [w for w in old_seq if w.lower() not in new_lows]
    return newly_kept, newly_dropped


def _compute_projections(
    hw: Any,
    hwb: Any,
    builtin_terms: tuple[str, ...],
    table: Any,
) -> dict[str, Any]:
    pinned_entries = [e for e in table.entries if e.pinned]
    aliased_only = [e for e in table.entries if (not e.pinned and e.aliases)]
    plain_entries = [e for e in table.entries if (not e.pinned and not e.aliases)]
    total_aliases = sum(len(e.aliases) for e in table.entries)

    stage1_terms = table.stage1_terms
    pinned_terms = tuple(e.term for e in pinned_entries)
    top35_whisper_chars = len("、".join(stage1_terms[:35]))

    ctx_general = SimpleNamespace(
        hotwords_bucketed=True,
        mode="general",
        personal_hotwords=stage1_terms,
        dynamic_hotwords=(),
        builtin_hotwords=(),
    )
    ctx_agent = SimpleNamespace(
        hotwords_bucketed=True,
        mode="agent",
        personal_hotwords=stage1_terms,
        dynamic_hotwords=SAMPLE_DYNAMIC_TERMS,
        builtin_hotwords=builtin_terms,
    )

    stage1_report: list[dict[str, Any]] = []
    stage1_full: list[dict[str, Any]] = []
    for prov, model in PROJECTION_PROVIDERS:
        spec = hwb.resolve_hotwords_quota_spec(prov, model=model)
        rg = hwb.project_stage1_hotwords(ctx_general, prov, model=model)
        ra = hwb.project_stage1_hotwords(ctx_agent, prov, model=model)

        _, pinned_norm_g = _normalized_personal_maps(hwb, spec, stage1_terms, pinned_terms, ())
        _, pinned_norm_a = _normalized_personal_maps(
            hwb, spec, stage1_terms, pinned_terms, (*SAMPLE_DYNAMIC_TERMS, *builtin_terms)
        )

        g_kept_lows = {w.lower() for w in rg.kept}
        g_pinned_dropped = [w for w in pinned_norm_g if w.lower() not in g_kept_lows]
        g_pinned_kept_count = len(pinned_norm_g) - len(g_pinned_dropped)

        a_kept_lows = {w.lower() for w in ra.kept}
        a_pinned_dropped = [w for w in pinned_norm_a if w.lower() not in a_kept_lows]
        a_pinned_kept_count = len(pinned_norm_a) - len(a_pinned_dropped)

        personal_kept_a, personal_dropped_a = _track_agent_personal_outcomes(
            hw, hwb, spec, ra, stage1_terms, SAMPLE_DYNAMIC_TERMS, builtin_terms
        )
        last_personal_a = personal_kept_a[-1] if personal_kept_a else ""
        first_personal_dropped_a = personal_dropped_a[0] if personal_dropped_a else ""

        stage1_report.append({
            "provider": rg.label,
            "model": model,
            "max_terms": rg.max_terms,
            "max_chars": rg.max_chars,
            "general": {
                "kept": rg.kept_count,
                "used_chars": rg.used_chars,
                "last_kept": rg.kept[-1] if rg.kept else "",
                "first_dropped": rg.dropped[0] if rg.dropped else "",
                "pinned_kept": g_pinned_kept_count,
                "pinned_kept_count": g_pinned_kept_count,
                "pinned_dropped_count": len(g_pinned_dropped),
                "pinned_dropped": g_pinned_dropped,
            },
            "agent_20dyn": {
                "personal_kept": ra.personal_kept,
                "personal_dropped": ra.personal_dropped,
                "dynamic_kept": ra.dynamic_kept,
                "builtin_kept": ra.builtin_kept,
                "used_chars": ra.used_chars,
                "last_personal_kept": last_personal_a,
                "first_personal_dropped": first_personal_dropped_a,
                "pinned_kept": a_pinned_kept_count,
                "pinned_kept_count": a_pinned_kept_count,
                "pinned_dropped_count": len(a_pinned_dropped),
                "pinned_dropped": a_pinned_dropped,
            },
        })
        stage1_full.append({
            "provider": rg.label,
            "model": model,
            "general_kept": list(rg.kept),
            "general_used_chars": rg.used_chars,
            "general_pinned_kept_count": g_pinned_kept_count,
            "general_pinned_dropped": g_pinned_dropped,
            "agent_kept": list(ra.kept),
            "agent_personal_kept": list(personal_kept_a),
            "agent_used_chars": ra.used_chars,
            "agent_pinned_kept_count": a_pinned_kept_count,
            "agent_pinned_dropped": a_pinned_dropped,
        })

    ordered_s2 = hw.order_stage2_entries(table.entries)
    s2_kept, s2_dropped, s2_used_chars = hwb.budget_stage2_hotwords(ordered_s2)
    s2_kept_pinned = [e for e in s2_kept if e.pinned]
    return {
        "tiers": {
            "pinned": len(pinned_entries),
            "aliased_only": len(aliased_only),
            "plain": len(plain_entries),
            "total_aliased_entries": sum(1 for e in table.entries if e.aliases),
            "total_aliases": total_aliases,
        },
        "pinned_terms": list(pinned_terms),
        "top35_whisper_chars": top35_whisper_chars,
        "stage1": stage1_report,
        "stage1_full": stage1_full,
        "stage2": {
            "kept": len(s2_kept),
            "dropped": len(s2_dropped),
            "used_chars": s2_used_chars,
            "max_items": hwb.STAGE2_HOTWORDS_MAX_ITEMS,
            "max_chars": hwb.STAGE2_HOTWORDS_MAX_CHARS,
            "first_dropped": [e.term for e in s2_dropped[:5]],
        },
        "stage2_full": {
            "kept_terms": [e.term for e in s2_kept],
            "dropped_terms": [e.term for e in s2_dropped],
            "used_chars": s2_used_chars,
            "kept_aliases": sum(len(e.aliases) for e in s2_kept),
            "kept_pinned_terms": [e.term for e in s2_kept_pinned],
            "kept_pinned_rendered": [e.format_line() for e in s2_kept_pinned],
        },
    }


def _compute_baseline_diff(
    baseline_path: Path,
    base_table: Any,
    base_proj: dict[str, Any],
    cand_table: Any,
    cand_proj: dict[str, Any],
) -> dict[str, Any]:
    old_s2_pins = base_proj["stage2_full"]["kept_pinned_terms"]
    new_s2_pins = cand_proj["stage2_full"]["kept_pinned_terms"]
    old_s2_pin_rendered = base_proj["stage2_full"]["kept_pinned_rendered"]
    new_s2_pin_rendered = cand_proj["stage2_full"]["kept_pinned_rendered"]
    pinned_added, pinned_removed = _ordered_ci_diff(old_s2_pins, new_s2_pins)
    old_pin_lows = {w.lower() for w in old_s2_pins}
    new_pin_lows = {w.lower() for w in new_s2_pins}
    common_old = [w.lower() for w in old_s2_pins if w.lower() in new_pin_lows]
    common_new = [w.lower() for w in new_s2_pins if w.lower() in old_pin_lows]
    pinned_reordered = common_old != common_new
    old_render_by_low = {t.lower(): r for t, r in zip(old_s2_pins, old_s2_pin_rendered)}
    pinned_modified = [
        t
        for t, r in zip(new_s2_pins, new_s2_pin_rendered)
        if t.lower() in old_render_by_low and old_render_by_low[t.lower()] != r
    ]
    pinned_changed = old_s2_pin_rendered != new_s2_pin_rendered

    stage1_diffs: list[dict[str, Any]] = []
    for old_row, new_row in zip(base_proj["stage1_full"], cand_proj["stage1_full"]):
        g_in, g_out = _ordered_ci_diff(old_row["general_kept"], new_row["general_kept"])
        g_pin_in, _ = _ordered_ci_diff(old_row["general_pinned_dropped"], new_row["general_pinned_dropped"])
        a_in, a_out = _ordered_ci_diff(old_row["agent_kept"], new_row["agent_kept"])
        a_pin_in, _ = _ordered_ci_diff(old_row["agent_pinned_dropped"], new_row["agent_pinned_dropped"])
        stage1_diffs.append({
            "provider": new_row["provider"],
            "model": new_row["model"],
            "general": {
                "kept_delta": len(new_row["general_kept"]) - len(old_row["general_kept"]),
                "used_chars_delta": new_row["general_used_chars"] - old_row["general_used_chars"],
                "pinned_kept_delta": (
                    new_row["general_pinned_kept_count"] - old_row["general_pinned_kept_count"]
                ),
                "newly_kept": g_in,
                "newly_dropped": g_out,
                "pinned_dropped": list(new_row["general_pinned_dropped"]),
                "newly_pinned_dropped": g_pin_in,
            },
            "agent_20dyn": {
                "kept_delta": len(new_row["agent_kept"]) - len(old_row["agent_kept"]),
                "personal_kept_delta": (
                    len(new_row["agent_personal_kept"]) - len(old_row["agent_personal_kept"])
                ),
                "used_chars_delta": new_row["agent_used_chars"] - old_row["agent_used_chars"],
                "pinned_kept_delta": (
                    new_row["agent_pinned_kept_count"] - old_row["agent_pinned_kept_count"]
                ),
                "newly_kept": a_in,
                "newly_dropped": a_out,
                "pinned_dropped": list(new_row["agent_pinned_dropped"]),
                "newly_pinned_dropped": a_pin_in,
            },
        })

    s2_in, s2_out = _ordered_ci_diff(
        base_proj["stage2_full"]["kept_terms"], cand_proj["stage2_full"]["kept_terms"]
    )
    total_aliases_delta = (
        cand_proj["tiers"]["total_aliases"] - base_proj["tiers"]["total_aliases"]
    )
    s2_aliases_delta = (
        cand_proj["stage2_full"]["kept_aliases"] - base_proj["stage2_full"]["kept_aliases"]
    )
    return {
        "baseline_path": str(baseline_path),
        "entries_delta": len(cand_table.entries) - len(base_table.entries),
        "total_aliases_delta": total_aliases_delta,
        "pinned": {
            "changed": pinned_changed,
            "added": pinned_added,
            "removed": pinned_removed,
            "modified": pinned_modified,
            "reordered": pinned_reordered,
        },
        "stage1": stage1_diffs,
        "stage2": {
            "kept_delta": (
                len(cand_proj["stage2_full"]["kept_terms"])
                - len(base_proj["stage2_full"]["kept_terms"])
            ),
            "used_chars_delta": (
                cand_proj["stage2_full"]["used_chars"] - base_proj["stage2_full"]["used_chars"]
            ),
            "aliases_delta": s2_aliases_delta,
            "newly_kept": s2_in,
            "newly_dropped": s2_out,
            "pinned_changed": pinned_changed,
            "pinned_added": pinned_added,
            "pinned_removed": pinned_removed,
            "pinned_modified": pinned_modified,
            "pinned_reordered": pinned_reordered,
        },
    }


def validate_candidate(
    path: Path,
    *,
    allow_2char_warnings: bool = False,
    baseline: Path | None = None,
    suppress: Path | None = None,
) -> dict[str, Any]:
    hw, hwb, builtin_terms = _import_repo_modules()
    target = path.expanduser()
    raw_text, file_bytes, read_err = _read_bounded_regular(hw, target)
    if read_err or raw_text is None:
        return {"ok": False, "error": read_err or f"failed to read hotwords file: {target}"}

    table = hw.parse_hotwords_text(raw_text, path=target, exists=True, size_limit_exceeded=False)
    cli_errors, cli_warnings, raw_aliases_by_term = _validate_raw_untruncated(hw, raw_text, table)
    cand_proj = _compute_projections(hw, hwb, builtin_terms, table)

    baseline_diff: dict[str, Any] | None = None
    if baseline is not None:
        base_target = baseline.expanduser()
        base_raw, _, base_err = _read_bounded_regular(hw, base_target)
        if base_err or base_raw is None:
            return {"ok": False, "error": f"baseline: {base_err or f'failed to read {base_target}'}"}
        base_table = hw.parse_hotwords_text(
            base_raw, path=base_target, exists=True, size_limit_exceeded=False
        )
        base_proj = _compute_projections(hw, hwb, builtin_terms, base_table)
        baseline_diff = _compute_baseline_diff(base_target, base_table, base_proj, table, cand_proj)

    suppress_report: dict[str, Any] | None = None
    suppress_ok = True
    if suppress is not None:
        sup_target = suppress.expanduser()
        sup_table = hw.load_suppress_table(sup_target)
        if not sup_table.exists and not sup_table.has_read_error:
            sup_warnings = [f"suppress file not found: {sup_target}"]
            sup_conflicts: tuple[Any, ...] = ()
            suppress_ok = False
        else:
            sup_warnings = sup_table.diagnostic_warnings()
            sup_conflicts = (
                hw.find_suppress_conflicts(table, sup_table, raw_aliases_by_term=raw_aliases_by_term)
                if not sup_table.has_read_error
                else ()
            )
            suppress_ok = (len(sup_warnings) == 0 and len(sup_conflicts) == 0)
        suppress_report = {
            "path": str(sup_target),
            "exists": sup_table.exists,
            "ok": suppress_ok,
            "whole_terms": len(sup_table.whole_terms),
            "alias_rules": sum(len(v) for v in sup_table.suppressed_aliases.values()),
            "warnings": sup_warnings,
            "conflicts": [c.as_dict() for c in sup_conflicts],
        }

    parser_warnings = table.diagnostic_warnings()
    blocking_cli_warnings = [] if allow_2char_warnings else cli_warnings
    ok = (
        table.exists
        and not table.encoding_error
        and table.warnings_count == 0
        and not cli_errors
        and not blocking_cli_warnings
        and suppress_ok
    )

    result: dict[str, Any] = {
        "ok": ok,
        "path": str(target),
        "bytes": file_bytes,
        "max_bytes": hw.HOTWORDS_MAX_BYTES,
        "entries": len(table.entries),
        "max_entries": hw.HOTWORDS_MAX_ENTRIES,
        "tiers": cand_proj["tiers"],
        "top35_whisper_chars": cand_proj["top35_whisper_chars"],
        "parser_warnings_count": table.warnings_count,
        "parser_warnings": parser_warnings,
        "cli_errors": cli_errors,
        "cli_warnings": cli_warnings,
        "stage1": cand_proj["stage1"],
        "stage2": cand_proj["stage2"],
    }
    if suppress_report is not None:
        result["suppress"] = suppress_report
    if baseline_diff is not None:
        result["baseline_diff"] = baseline_diff
    return result


def _fmt_signed(n: int) -> str:
    return f"+{n}" if n > 0 else str(n)


def _fmt_terms_preview(items: list[str], limit: int = 8) -> str:
    if not items:
        return "[]"
    head = items[:limit]
    tail = f", +{len(items) - limit} more" if len(items) > limit else ""
    return f"{head}{tail}"


def _print_human(res: dict[str, Any]) -> None:
    if "error" in res:
        print(f"[FAIL] {res['error']}")
        return
    status = "PASS" if res["ok"] else "FAIL"
    t = res["tiers"]
    print(
        f"[{status}] {res['path']} — {res['entries']}/{res['max_entries']} entries, "
        f"{res['bytes']}/{res['max_bytes']} bytes ({res['bytes'] * 100.0 / res['max_bytes']:.2f}%)"
    )
    print(
        f"  Tiers: pinned={t['pinned']}, aliased_only={t['aliased_only']}, plain={t['plain']} "
        f"(total aliased entries={t['total_aliased_entries']}, aliases={t['total_aliases']})"
    )
    print(f"  Top-35 Whisper chars (with '、'): {res['top35_whisper_chars']}/353")
    print(
        f"  Diagnostics: parser_warnings={res['parser_warnings_count']}, "
        f"cli_errors={len(res['cli_errors'])}, cli_warnings={len(res['cli_warnings'])}"
    )
    for w in res["parser_warnings"]:
        print(f"    [PARSER WARN] {w}")
    for e in res["cli_errors"]:
        print(f"    [CLI ERROR] {e}")
    for w in res["cli_warnings"]:
        print(f"    [CLI WARN] {w}")
    sup = res.get("suppress")
    if sup is not None:
        sup_status = "PASS" if sup["ok"] else "FAIL"
        print(
            f"  Suppress [{sup_status}]: {sup['path']} "
            f"(whole={sup['whole_terms']}, aliases={sup['alias_rules']}, "
            f"warnings={len(sup['warnings'])}, conflicts={len(sup['conflicts'])})"
        )
        for w in sup["warnings"]:
            print(f"    [SUPPRESS ERROR] {w}")
        for c in sup["conflicts"]:
            print(f"    [SUPPRESS CONFLICT] {c['message']}")
    print("  Stage 1 projections (agent mode uses 20 sample dynamic terms + builtin backfill):")
    for row in res["stage1"]:
        cap = f"{row['max_terms']} terms" + (f" / {row['max_chars']} chars" if row["max_chars"] else "")
        g = row["general"]
        a = row["agent_20dyn"]
        pin_g = f", pinned_kept={g['pinned_kept_count']}"
        if g["pinned_dropped_count"]:
            preview_g = g["pinned_dropped"][:5]
            more_g = f", +{g['pinned_dropped_count'] - len(preview_g)} more" if g["pinned_dropped_count"] > len(preview_g) else ""
            pin_g += f", pinned_dropped={g['pinned_dropped_count']} ({preview_g}{more_g})"
        pin_a = f", pinned_kept={a['pinned_kept_count']}"
        if a["pinned_dropped_count"]:
            preview_a = a["pinned_dropped"][:5]
            more_a = f", +{a['pinned_dropped_count'] - len(preview_a)} more" if a["pinned_dropped_count"] > len(preview_a) else ""
            pin_a += f", pinned_dropped={a['pinned_dropped_count']} ({preview_a}{more_a})"
        bi_a = f"+builtin {a['builtin_kept']}" if a["builtin_kept"] else ""
        print(
            f"    - {row['provider']} ({cap}): "
            f"general={g['kept']} ({g['used_chars']}c, last={g['last_kept']!r}{pin_g}); "
            f"agent+20dyn=personal {a['personal_kept']}+dyn {a['dynamic_kept']}{bi_a} "
            f"({a['used_chars']}c, last_p={a['last_personal_kept']!r}{pin_a})"
        )
    s2 = res["stage2"]
    tail = f", first_dropped={s2['first_dropped']}" if s2["dropped"] else ""
    print(
        f"  Stage 2 budget: {s2['kept']}/{s2['max_items']} items, "
        f"{s2['used_chars']}/{s2['max_chars']} chars (dropped={s2['dropped']}{tail})"
    )
    bdiff = res.get("baseline_diff")
    if bdiff is not None:
        print(
            f"  Baseline diff (vs {bdiff['baseline_path']}): "
            f"entries={_fmt_signed(bdiff['entries_delta'])}, aliases={_fmt_signed(bdiff['total_aliases_delta'])}"
        )
        pinfo = bdiff["pinned"]
        if pinfo["changed"]:
            print(
                f"    [PINNED CHANGED — invalidates Stage 2 Block 0 prefix cache] "
                f"added={pinfo['added']}, removed={pinfo['removed']}, "
                f"modified={pinfo['modified']}, reordered={pinfo['reordered']}"
            )
        for row in bdiff["stage1"]:
            gd = row["general"]
            ad = row["agent_20dyn"]
            if (
                gd["newly_kept"]
                or gd["newly_dropped"]
                or ad["newly_kept"]
                or ad["newly_dropped"]
                or gd["used_chars_delta"]
                or ad["used_chars_delta"]
                or gd["pinned_kept_delta"]
                or gd["newly_pinned_dropped"]
                or ad["pinned_kept_delta"]
                or ad["newly_pinned_dropped"]
            ):
                g_pin_s = ""
                if gd["pinned_kept_delta"]:
                    g_pin_s += f", pin={_fmt_signed(gd['pinned_kept_delta'])}"
                if gd["newly_pinned_dropped"]:
                    g_pin_s += f", pin_drop={_fmt_terms_preview(gd['newly_pinned_dropped'])}"
                a_pin_s = ""
                if ad["pinned_kept_delta"]:
                    a_pin_s += f", pin={_fmt_signed(ad['pinned_kept_delta'])}"
                if ad["newly_pinned_dropped"]:
                    a_pin_s += f", pin_drop={_fmt_terms_preview(ad['newly_pinned_dropped'])}"
                print(
                    f"    - {row['provider']}: "
                    f"general({_fmt_signed(gd['kept_delta'])}t/{_fmt_signed(gd['used_chars_delta'])}c{g_pin_s}, "
                    f"+{_fmt_terms_preview(gd['newly_kept'])}, -{_fmt_terms_preview(gd['newly_dropped'])}); "
                    f"agent+20dyn({_fmt_signed(ad['personal_kept_delta'])}p/{_fmt_signed(ad['used_chars_delta'])}c{a_pin_s}, "
                    f"+{_fmt_terms_preview(ad['newly_kept'])}, -{_fmt_terms_preview(ad['newly_dropped'])})"
                )
        s2d = bdiff["stage2"]
        print(
            f"    - stage2: {_fmt_signed(s2d['kept_delta'])} items / "
            f"{_fmt_signed(s2d['used_chars_delta'])} chars / {_fmt_signed(s2d['aliases_delta'])} aliases "
            f"(+{_fmt_terms_preview(s2d['newly_kept'])}, -{_fmt_terms_preview(s2d['newly_dropped'])})"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate a candidate personal.txt hotwords file.")
    parser.add_argument("path", type=Path, help="Path to candidate personal.txt")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--allow-2char-warnings",
        action="store_true",
        help="Do not fail exit code on 2-character alias warnings",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Path to baseline personal.txt for exact 6-provider Stage 1 & Stage 2 projection diff",
    )
    parser.add_argument(
        "--suppress",
        type=Path,
        default=None,
        help="Path to suppress.txt (strict gate: fails exit code on read/parse errors or conflicts)",
    )
    args = parser.parse_args(argv)
    res = validate_candidate(
        args.path,
        allow_2char_warnings=args.allow_2char_warnings,
        baseline=args.baseline,
        suppress=args.suppress,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_human(res)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
