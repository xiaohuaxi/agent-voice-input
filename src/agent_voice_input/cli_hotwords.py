"""CLI hotwords subcommand family (list, add, remove, check, path, quota, review)."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .cli_common import (
    _inspect_hotwords_path_info,
    _json_dumps_stdout,
    _recover_utf8_surrogates,
)

if TYPE_CHECKING:
    from .config import Config


def _hotword_selection_report(
    table: Any,
    asr_info: Mapping[str, Any],
    refiner_info: Mapping[str, Any],
    *,
    asr_base_url: str,
) -> dict[str, Any]:
    """Compute Stage 1 (general 100% + agent 70%/30% sim) & Stage 2 selection shared by list/add/check."""
    from .hotwords import (
        dedupe_hotwords_ci,
        normalize_hotword_key,
        order_stage2_entries,
    )
    from .hotwords_budget import (
        _normalize_stage1_candidate,
        budget_hotwords_for_provider,
        budget_stage2_hotwords,
        project_stage1_hotwords,
        resolve_hotwords_quota_spec,
        summarize_stage2_hotwords_budget,
    )
    from .llm_common import AsrContext

    eff_asr = str(asr_info["provider"])
    eff_asr_model = str(asr_info["model"])
    eff_asr_api = str(asr_info["api"])
    asr_is_single_hop = bool(asr_info.get("single_hop", False))

    ordered_entries = order_stage2_entries(table.entries)
    stage1_terms = table.stage1_terms

    ctx_general = AsrContext(
        mode="general",
        personal_hotwords=stage1_terms,
        hotwords_bucketed=True,
    )
    active_general = project_stage1_hotwords(
        ctx_general,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
    )
    spec = resolve_hotwords_quota_spec(
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
    )
    dyn_reserve = 0 if spec.max_terms < 3 else (spec.max_terms * 3 + 9) // 10
    p_term_cap = max(0, spec.max_terms - dyn_reserve)
    p_char_cap = int(spec.max_chars * 0.70) if spec.max_chars is not None else None
    active_agent_sim = budget_hotwords_for_provider(
        stage1_terms,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
        max_terms=p_term_cap,
        max_chars=p_char_cap,
    )

    stage2_kept, stage2_dropped, _ = budget_stage2_hotwords(ordered_entries)
    stage2_summary = summarize_stage2_hotwords_budget(table)

    ref_prov = str(refiner_info.get("provider", "off") or "off").strip().lower()
    if asr_is_single_hop:
        stage2_status = "single_hop"
    elif ref_prov == "off":
        stage2_status = "off"
    else:
        stage2_status = "active"

    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in dedupe_hotwords_ci(stage1_terms):
            canonical_by_low.setdefault(normalize_hotword_key(w), w)

    entry_rank_by_low = {normalize_hotword_key(e.term): (idx, e) for idx, e in enumerate(ordered_entries, start=1)}
    s1_gen_rank = {normalize_hotword_key(w): idx for idx, w in enumerate(active_general.kept, start=1)}
    s1_ag_rank = {normalize_hotword_key(w): idx for idx, w in enumerate(active_agent_sim.kept, start=1)}
    s2_rank_map = {normalize_hotword_key(e.term): idx for idx, e in enumerate(stage2_kept, start=1)}

    def describe_term(term: str) -> dict[str, Any] | None:
        low = normalize_hotword_key(term)
        found = entry_rank_by_low.get(low)
        if found is None:
            return None
        priority_rank, entry = found
        tier = "pinned" if entry.pinned else ("aliased" if entry.aliases else "plain")
        s2_r = s2_rank_map.get(low) if stage2_status != "off" else None
        if stage2_status == "single_hop":
            s1_supported = True
            gen_rank = s2_r
            ag_rank = s2_r
            s1_gen_max = stage2_summary.max_items
            s1_ag_cap = stage2_summary.max_items
            both_dropped = s2_r is None
        else:
            norm_s1 = _normalize_stage1_candidate(entry.term, spec, canonical_by_low)
            norm_key = normalize_hotword_key(norm_s1) if norm_s1 else low
            s1_supported = spec.max_terms > 0
            gen_rank = s1_gen_rank.get(norm_key) if s1_supported else None
            ag_rank = s1_ag_rank.get(norm_key) if s1_supported else None
            s1_gen_max = spec.max_terms
            s1_ag_cap = p_term_cap
            both_dropped = (gen_rank is None) and (ag_rank is None) and (s2_r is None)
        return {
            "term": entry.term,
            "tier": tier,
            "priority_rank": priority_rank,
            "total_entries": len(ordered_entries),
            "stage1_supported": s1_supported,
            "stage1_general_selected": gen_rank is not None,
            "stage1_general_rank": gen_rank,
            "stage1_general_max_terms": s1_gen_max,
            "stage1_agent_selected": ag_rank is not None,
            "stage1_agent_rank": ag_rank,
            "stage1_agent_term_cap": s1_ag_cap,
            "stage2_status": stage2_status,
            "stage2_selected": s2_r is not None,
            "stage2_rank": s2_r,
            "stage2_max_items": stage2_summary.max_items,
            "stage2_max_chars": stage2_summary.max_chars,
            "both_dropped": both_dropped,
        }

    return {
        "ordered_entries": ordered_entries,
        "stage1_terms": stage1_terms,
        "spec": spec,
        "active_general": active_general,
        "active_agent_sim": active_agent_sim,
        "dyn_reserve": dyn_reserve,
        "p_term_cap": p_term_cap,
        "p_char_cap": p_char_cap,
        "stage2_kept": stage2_kept,
        "stage2_dropped": stage2_dropped,
        "stage2_summary": stage2_summary,
        "stage2_status": stage2_status,
        "describe_term": describe_term,
    }


def _format_term_selection_summary(sel: Mapping[str, Any], *, asr_label: str) -> str:
    """Format a compact per-term Stage 1 + Stage 2 selection string for CLI output."""
    s2_status = sel["stage2_status"]
    if s2_status == "single_hop":
        if sel["stage2_selected"]:
            s1_txt = f"Stage 1 ({asr_label}, single-hop): IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
            s2_txt = f"Stage 2 (shared single-hop): IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
        else:
            max_chars = sel.get("stage2_max_chars", 3000)
            s1_txt = (
                f"Stage 1 ({asr_label}, single-hop): OUT "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, "
                f"cap {sel['stage2_max_items']} items / {max_chars} chars)"
            )
            s2_txt = (
                f"Stage 2 (shared single-hop): OUT "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage2_max_items']})"
            )
        return f"{sel['term']} [{sel['tier']} #{sel['priority_rank']}]: {s1_txt} | {s2_txt}"

    if not sel["stage1_supported"]:
        s1_txt = f"Stage 1 ({asr_label}): n/a"
    elif sel["stage1_general_selected"] and sel["stage1_agent_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN "
            f"(#{sel['stage1_general_rank']}/{sel['stage1_general_max_terms']} general, "
            f"#{sel['stage1_agent_rank']}/{sel['stage1_agent_term_cap']} agent 70%)"
        )
    elif sel["stage1_general_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN general "
            f"(#{sel['stage1_general_rank']}/{sel['stage1_general_max_terms']}; "
            f"agent 70% overflow, backfill-eligible)"
        )
    elif sel["stage1_agent_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN agent 70% "
            f"(#{sel['stage1_agent_rank']}/{sel['stage1_agent_term_cap']}; "
            f"general 100% overflow)"
        )
    else:
        s1_txt = (
            f"Stage 1 ({asr_label}): OUT "
            f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage1_general_max_terms']})"
        )

    if s2_status == "off":
        s2_txt = "Stage 2: n/a (refiner off)"
    else:
        if sel["stage2_selected"]:
            s2_txt = f"Stage 2: IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
        else:
            s2_txt = (
                f"Stage 2: OUT of static block "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage2_max_items']}; "
                "may still be dynamically recalled on draft hit if eligible)"
            )

    return f"{sel['term']} [{sel['tier']} #{sel['priority_rank']}]: {s1_txt} | {s2_txt}"


def _cmd_hotwords(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    from .config import ConfigError
    from .refiner import resolve_pipeline_snapshot
    from .hotwords import (
        MAX_HOTWORD_ALIASES,
        check_hotwords_file,
        load_hotwords_table,
        normalize_hotword_key,
        resolve_personal_hotwords_path,
    )
    from .hotwords_budget import (
        MAINSTREAM_QUOTA_PROVIDERS,
        budget_hotwords_for_provider,
        format_budget_line,
        format_stage2_budget_line,
    )
    from .hotwords_edit import (
        add_hotwords,
        remove_hotwords,
    )

    action = str(getattr(args, "hotwords_action", "") or "").strip().lower()
    as_json = bool(getattr(args, "as_json", False))
    hw_path = resolve_personal_hotwords_path(env=env)
    if hw_path is None:
        raise ConfigError(
            "cannot resolve personal hotwords path: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )

    if action == "path":
        path_info = _inspect_hotwords_path_info(hw_path)
        if as_json:
            print(_json_dumps_stdout(path_info, indent=2))
            return 0
        print(path_info["path"])
        if path_info["dir_is_symlink"]:
            print(f"hotwords/ symlink -> {path_info['dir_realpath']}")
        elif path_info["realpath"] != path_info["path"]:
            print(f"realpath -> {path_info['realpath']}")
        return 0

    pipe_sel = resolve_pipeline_snapshot(cfg, env=env).explain(cfg, env)
    asr_info = pipe_sel["asr"]
    refiner_info = pipe_sel["refiner"]
    eff_asr = str(asr_info["provider"])
    eff_asr_model = str(asr_info["model"])
    eff_asr_api = str(asr_info["api"])
    eff_asr_url = cfg.asr.effective_base_url(eff_asr)

    if action == "list":
        path_info = _inspect_hotwords_path_info(hw_path)
        table = load_hotwords_table(hw_path, env=env, use_cache=False, strict_encoding=True)
        report = _hotword_selection_report(table, asr_info, refiner_info, asr_base_url=eff_asr_url)
        ordered_entries = report["ordered_entries"]
        stage1_terms = report["stage1_terms"]
        pinned_count = sum(1 for e in ordered_entries if e.pinned)
        aliased_count = sum(1 for e in ordered_entries if e.aliases)
        active_general = report["active_general"]
        active_agent_sim = report["active_agent_sim"]
        dyn_reserve = report["dyn_reserve"]
        p_term_cap = report["p_term_cap"]
        p_char_cap = report["p_char_cap"]
        provider_budgets = {
            prov: budget_hotwords_for_provider(stage1_terms, prov)
            for prov in MAINSTREAM_QUOTA_PROVIDERS
        }
        stage2_summary = report["stage2_summary"]
        diag_warnings = table.diagnostic_warnings()

        if as_json:
            payload: dict[str, Any] = {
                "path": path_info["path"],
                "realpath": path_info["realpath"],
                "exists": table.exists,
                "dir_is_symlink": path_info["dir_is_symlink"],
                "dir_realpath": path_info["dir_realpath"],
                "active_asr": {
                    "provider": eff_asr,
                    "model": eff_asr_model,
                    "api": eff_asr_api,
                },
                "counts": {
                    "total": len(ordered_entries),
                    "pinned": pinned_count,
                    "with_aliases": aliased_count,
                    "warnings": table.warnings_count,
                },
                "terms": [e.term for e in ordered_entries],
                "stage1_terms": list(stage1_terms),
                "entries": [
                    {"term": e.term, "aliases": list(e.aliases), "pinned": e.pinned}
                    for e in ordered_entries
                ],
                "stage1_budgets": {
                    "active_general": active_general.as_dict(),
                    "active_agent_70_30": {
                        **active_agent_sim.as_dict(),
                        "dynamic_reserve_terms": dyn_reserve,
                        "personal_term_cap": p_term_cap,
                        "personal_char_cap": p_char_cap,
                    },
                    "providers": {prov: res.as_dict() for prov, res in provider_budgets.items()},
                },
                "stage2_budget": stage2_summary.as_dict(),
                "diagnostics": {
                    "warnings_count": table.warnings_count,
                    "warnings": diag_warnings,
                    "conflict_lines": list(table.conflict_lines),
                    "legacy_sections": list(table.legacy_sections),
                    "ambiguous_aliases": [a.as_dict() for a in table.ambiguous_aliases],
                    "invalid_lines": [i.as_dict() for i in table.invalid_lines],
                    "alias_warnings": list(table.alias_warnings),
                    "file_warnings": list(table.file_warnings),
                    "size_limit_exceeded": table.size_limit_exceeded,
                    "entry_limit_exceeded": table.entry_limit_exceeded,
                    "total_valid_entries": table.total_valid_entries,
                },
            }
            print(_json_dumps_stdout(payload, indent=2))
            return 0

        status_lbl = "exists" if table.exists else "not created yet"
        print(f"Hotwords file: {path_info['path']} ({status_lbl})")
        if path_info["dir_is_symlink"]:
            print(f"Hotwords dir:  {path_info['dir']} -> {path_info['dir_realpath']}")
        elif path_info["realpath"] != path_info["path"]:
            print(f"Resolved path: {path_info['realpath']}")
        print(f"Active ASR:    {eff_asr}/{eff_asr_model} (api={eff_asr_api})")
        print(
            f"\nPersonal hotwords ({len(ordered_entries)} total, "
            f"{pinned_count} pinned, {aliased_count} with aliases):"
        )
        if ordered_entries:
            for entry in ordered_entries:
                print(f"  {entry.format_line()}")
        else:
            print("  (empty)")

        print(f"\nStage 1 ASR quotas (active route: {eff_asr}/{eff_asr_model}, api={eff_asr_api}):")
        print(f"  [general 100% personal] {format_budget_line(active_general, name=eff_asr)}")
        print(
            f"  [agent 70%/30% sim]     {format_budget_line(active_agent_sim, name=eff_asr)} "
            f"(dynamic reserve={dyn_reserve} terms; unused slots backfill personal)"
        )
        print(f"  Mainstream reference ({len(stage1_terms)} personal terms):")
        for prov in MAINSTREAM_QUOTA_PROVIDERS:
            print(f"    {format_budget_line(provider_budgets[prov], name=prov)}")

        print(
            "\nStage 2 / Single-hop wide vocabulary budget "
            "(static block, includes '<-' aliases; two-stage overflow tail-recalled on draft hit):"
        )
        print(f"  {format_stage2_budget_line(stage2_summary)}")

        if diag_warnings:
            print(f"\n[Diagnostics] ({len(diag_warnings)} warning(s)):")
            for warn_msg in diag_warnings:
                print(f"  WARN {warn_msg}")

        print()
        if not table.exists:
            print(
                "Tip: run 'agent-voice-input hotwords add <term> [--pin] [--alias a1,a2]' to create it."
            )
        if not ordered_entries:
            print(
                "Agent tip: paste into Claude Code / Codex / AGY -> "
                '"Read my recent projects & README/specs, draft a clean hotwords list for '
                f'{path_info["path"]}, show the diff first, and write after I confirm."'
            )
        else:
            print(
                "Tip: ask your coding agent to bootstrap, pin (!), add aliases (<-), or tidy your hotwords (see README -> Hotwords)."
            )
        ref_prov = str(refiner_info.get("provider", "off") or "off").strip().lower()
        ref_ready = bool(refiner_info.get("ready", False))
        s2_route_enabled = (
            ref_prov != "off"
            and not bool(refiner_info.get("bypassed", False))
            and report["stage2_status"] != "off"
            and (report["stage2_status"] != "single_hop" or bool(cfg.refiner.force_on_single_hop))
        )
        if not cfg.hotwords.inline_commands:
            print(
                "Voice tip: inline voice hotword commands are off (set [hotwords] inline_commands = true in config.toml to enable)."
            )
        elif not s2_route_enabled:
            why = "single-hop ASR" if report["stage2_status"] == "single_hop" else "refiner.provider = off"
            print(
                f"Voice tip: inline voice hotword commands require Stage 2 text refinement (inactive under {why})."
            )
        elif not ref_ready:
            print(
                f"Voice tip: inline voice hotword commands require a ready Stage 2 refiner (current refiner {ref_prov!r} is not ready; run 'agent-voice-input doctor')."
            )
        else:
            print(
                'Voice tip: manage by voice anytime (e.g. "add KestrelDB to hotwords", "change FooBar to lowercase in hotwords").'
            )
        return 0

    if action == "check":
        path_info = _inspect_hotwords_path_info(hw_path)
        query_terms = [t for t in (getattr(args, "terms", ()) or ()) if str(t).strip()]
        chk = check_hotwords_file(hw_path, env=env)
        table = chk.table
        report = _hotword_selection_report(table, asr_info, refiner_info, asr_base_url=eff_asr_url)
        ordered_entries = report["ordered_entries"]
        pinned_count = sum(1 for e in ordered_entries if e.pinned)
        aliased_count = sum(1 for e in ordered_entries if e.aliases)
        active_general = report["active_general"]
        active_agent_sim = report["active_agent_sim"]
        stage2_summary = report["stage2_summary"]
        suppress_block: dict[str, Any] = {
            "path": str(chk.suppress_path) if chk.suppress_path is not None else None,
            "exists": chk.suppress_exists,
            "warnings": list(chk.suppress_warnings),
            "conflicts": [c.as_dict() for c in chk.suppress_conflicts],
        }

        if not query_terms:
            if as_json:
                chk_payload: dict[str, Any] = {
                    "action": "check",
                    "ok": chk.ok,
                    "path": path_info["path"],
                    "realpath": path_info["realpath"],
                    "exists": table.exists,
                    "active_asr": {
                        "provider": eff_asr,
                        "model": eff_asr_model,
                        "api": eff_asr_api,
                    },
                    "stage2_status": report["stage2_status"],
                    "counts": {
                        "total": len(ordered_entries),
                        "pinned": pinned_count,
                        "with_aliases": aliased_count,
                        "parser_warnings": len(chk.parser_warnings),
                        "write_errors": len(chk.write_errors),
                        "write_warnings": len(chk.write_warnings),
                    },
                    "parser_warnings": list(chk.parser_warnings),
                    "write_errors": list(chk.write_errors),
                    "write_warnings": list(chk.write_warnings),
                    "suppress": suppress_block,
                    "stage1_budgets": {
                        "active_general": active_general.as_dict(),
                        "active_agent_70_30": {
                            **active_agent_sim.as_dict(),
                            "dynamic_reserve_terms": report["dyn_reserve"],
                            "personal_term_cap": report["p_term_cap"],
                            "personal_char_cap": report["p_char_cap"],
                        },
                    },
                    "stage2_budget": stage2_summary.as_dict(),
                }
                print(_json_dumps_stdout(chk_payload, indent=2))
                return 0 if chk.ok else 1

            status_badge = "OK" if chk.ok else "FAIL"
            exists_lbl = "exists" if table.exists else "not created yet"
            print(f"[{status_badge}] Hotwords check: {path_info['path']} ({exists_lbl})")
            print(
                f"Entries: {len(ordered_entries)} total ({pinned_count} pinned, {aliased_count} with aliases) | "
                f"parser_warnings={len(chk.parser_warnings)}, "
                f"write_errors={len(chk.write_errors)}, "
                f"write_warnings={len(chk.write_warnings)}"
            )
            for msg in chk.parser_warnings:
                print(f"  [PARSER WARN] {msg}")
            for msg in chk.write_errors:
                print(f"  [WRITE ERROR] {msg}")
            for msg in chk.write_warnings:
                print(f"  [WRITE WARN]  {msg}")
            for msg in chk.suppress_warnings:
                print(f"  [SUPPRESS WARN] {msg}")
            for sc in chk.suppress_conflicts:
                print(f"  [SUPPRESS WARN] {sc.message}")
            print(f"Active ASR quota (general 100%): {format_budget_line(active_general, name=eff_asr)}")
            print(
                f"Active ASR quota (agent 70%):    {format_budget_line(active_agent_sim, name=eff_asr)} "
                f"(dynamic reserve={report['dyn_reserve']} terms)"
            )
            if report["stage2_status"] == "off":
                s2_suffix = " (refiner off)"
            elif report["stage2_status"] == "active" and stage2_summary.truncated:
                s2_suffix = " (static block; overflow tail-recalled on draft hit)"
            else:
                s2_suffix = ""
            print(f"Stage 2 budget: {format_stage2_budget_line(stage2_summary)}{s2_suffix}")
            return 0 if chk.ok else 1

        entries_by_low = {normalize_hotword_key(e.term): e for e in table.entries}
        amb_by_low = {normalize_hotword_key(a.alias): a.terms for a in table.ambiguous_aliases}
        invalid_lines_by_no = {issue.line_no: issue.reason for issue in table.invalid_lines}
        queries_out: list[dict[str, Any]] = []

        def _add_conflict(bucket: list[str], msg: str) -> None:
            if msg and msg not in bucket:
                bucket.append(msg)

        for raw_q in query_terms:
            q_clean = str(raw_q).strip()
            q_low = normalize_hotword_key(q_clean)
            canon_entry = entries_by_low.get(q_low)
            canon_lines = list(chk.term_lines.get(q_low, ()))
            has_canon_hit = (canon_entry is not None) or bool(canon_lines)
            canon_term_disp = (
                canon_entry.term
                if canon_entry is not None
                else chk.canonical_display.get(q_low, q_clean)
            )
            alias_hits = chk.alias_lines.get(q_low, ())
            owners = sorted(
                {owner for owner, _ in alias_hits},
                key=lambda s: (normalize_hotword_key(s), s),
            )
            conflicts: list[str] = []

            if has_canon_hit and alias_hits:
                _add_conflict(
                    conflicts,
                    f"canonical term {canon_term_disp!r} is also declared as an alias on: {', '.join(owners)}",
                )
            if len(canon_lines) > 1:
                _add_conflict(
                    conflicts,
                    f"duplicate canonical definition on lines {', '.join(str(ln) for ln in canon_lines)}",
                )
            if has_canon_hit:
                for ln in canon_lines:
                    if ln in invalid_lines_by_no:
                        _add_conflict(conflicts, f"line {ln} skipped by parser: {invalid_lines_by_no[ln]}")
                for t_err in chk.term_errors.get(q_low, ()):
                    _add_conflict(conflicts, t_err)
                if canon_entry is None and table.entry_limit_exceeded and not any(
                    ln in invalid_lines_by_no for ln in canon_lines
                ):
                    _add_conflict(conflicts, "entry ignored on read side (exceeds 2000-entry limit)")
            if canon_entry is not None:
                raw_als = chk.raw_aliases_by_term.get(q_low, ())
                if len(raw_als) > MAX_HOTWORD_ALIASES:
                    _add_conflict(
                        conflicts,
                        f"entry declares {len(raw_als)} aliases (exceeds max {MAX_HOTWORD_ALIASES}; trailing aliases hidden)",
                    )
                for al in raw_als:
                    al_low = normalize_hotword_key(al)
                    if al_low in amb_by_low:
                        _add_conflict(
                            conflicts,
                            f"alias {al!r} is ambiguous across: {', '.join(amb_by_low[al_low])}",
                        )
                    elif al_low in entries_by_low and al_low != q_low:
                        _add_conflict(
                            conflicts,
                            f"alias {al!r} conflicts with canonical term {entries_by_low[al_low].term!r}",
                        )
            if len(owners) >= 2:
                _add_conflict(
                    conflicts,
                    f"ambiguous alias {q_clean!r} claimed by multiple terms: {', '.join(owners)}",
                )
            alias_matches: list[dict[str, Any]] = []
            for owner in owners:
                o_low = normalize_hotword_key(owner)
                o_lines = [ln for o, ln in alias_hits if normalize_hotword_key(o) == o_low]
                o_entry = entries_by_low.get(o_low)
                is_eff = bool(
                    o_entry is not None and any(normalize_hotword_key(a) == q_low for a in o_entry.aliases)
                )
                if not is_eff and len(owners) < 2 and not has_canon_hit:
                    line_errs = [
                        f"line {ln} skipped by parser: {invalid_lines_by_no[ln]}"
                        for ln in o_lines
                        if ln in invalid_lines_by_no
                    ]
                    if line_errs:
                        for le in line_errs:
                            _add_conflict(conflicts, le)
                    elif o_entry is None:
                        o_errs = chk.term_errors.get(o_low, ())
                        if o_errs:
                            for oe in o_errs:
                                _add_conflict(conflicts, oe)
                        elif table.entry_limit_exceeded:
                            _add_conflict(
                                conflicts,
                                f"alias {q_clean!r} on {owner!r} is hidden (owner exceeds 2000-entry limit)",
                            )
                        else:  # pragma: no cover - defensive fallback
                            _add_conflict(
                                conflicts,
                                f"alias {q_clean!r} on {owner!r} is hidden (owner inactive on read side)",
                            )
                    elif (
                        len(o_entry.aliases) >= MAX_HOTWORD_ALIASES
                        and len(chk.raw_aliases_by_term.get(o_low, ())) > MAX_HOTWORD_ALIASES
                    ):
                        _add_conflict(
                            conflicts,
                            f"alias {q_clean!r} on {owner!r} is hidden on read side (exceeds max {MAX_HOTWORD_ALIASES} aliases)",
                        )
                    else:  # pragma: no cover - defensive fallback
                        for oe in chk.term_errors.get(o_low, ()) or (
                            f"alias {q_clean!r} on {owner!r} is hidden on read side",
                        ):
                            _add_conflict(conflicts, oe)
                alias_matches.append(
                    {
                        "owner": owner,
                        "lines": o_lines,
                        "effective": is_eff,
                        "selection": report["describe_term"](owner),
                    }
                )

            if has_canon_hit and alias_hits:
                match_type = "canonical+alias"
            elif has_canon_hit:
                match_type = "canonical"
            elif alias_hits:
                match_type = "alias"
            else:
                match_type = "none"

            sup_table = chk.suppress_table
            suppressed_whole = bool(sup_table is not None and sup_table.is_whole_suppressed(q_clean))
            suppressed_aliases = (
                list(sup_table.suppressed_aliases_for(q_clean)) if sup_table is not None else []
            )
            queries_out.append(
                {
                    "query": q_clean,
                    "found": match_type != "none",
                    "match_type": match_type,
                    "canonical": (
                        {
                            "term": canon_term_disp,
                            "lines": canon_lines,
                            "active": canon_entry is not None,
                            "pinned": canon_entry.pinned if canon_entry is not None else False,
                            "aliases": list(canon_entry.aliases) if canon_entry is not None else [],
                            "raw_aliases": list(chk.raw_aliases_by_term.get(q_low, ())),
                            "selection": (
                                report["describe_term"](canon_entry.term)
                                if canon_entry is not None
                                else None
                            ),
                        }
                        if has_canon_hit
                        else None
                    ),
                    "alias_matches": alias_matches,
                    "has_conflict": bool(conflicts),
                    "conflicts": conflicts,
                    "suppressed_whole": suppressed_whole,
                    "suppressed_aliases": suppressed_aliases,
                }
            )

        if as_json:
            q_payload: dict[str, Any] = {
                "action": "check",
                "ok": not chk.has_read_error,
                "file_ok": chk.ok,
                "path": path_info["path"],
                "realpath": path_info["realpath"],
                "exists": table.exists,
                "active_asr": {
                    "provider": eff_asr,
                    "model": eff_asr_model,
                    "api": eff_asr_api,
                },
                "stage2_status": report["stage2_status"],
                "parser_warnings": list(chk.parser_warnings) if chk.has_read_error else [],
                "suppress": suppress_block,
                "queries": queries_out,
            }
            print(_json_dumps_stdout(q_payload, indent=2))
            return 1 if chk.has_read_error else 0

        print(f"Hotwords lookup: {path_info['path']} (active ASR: {eff_asr}/{eff_asr_model})")
        if chk.has_read_error:
            for msg in chk.parser_warnings:
                print(f"  [READ ERROR] {msg}")
        for msg in chk.suppress_warnings:
            print(f"  [SUPPRESS WARN] {msg}")
        for q_item in queries_out:
            if not q_item["found"]:
                print(f"  {q_item['query']}: not found")
            else:
                c_info = q_item["canonical"]
                if c_info is not None:
                    lines_s = ", ".join(str(ln) for ln in c_info["lines"]) or "?"
                    if c_info["active"]:
                        pin_s = "pinned" if c_info["pinned"] else "unpinned"
                        al_s = f", aliases={', '.join(c_info['aliases'])}" if c_info["aliases"] else ""
                        print(f"  {q_item['query']} -> canonical {c_info['term']!r} (line {lines_s}, {pin_s}{al_s})")
                        if c_info["selection"] is not None:
                            print(f"    {_format_term_selection_summary(c_info['selection'], asr_label=eff_asr)}")
                    else:
                        print(f"  {q_item['query']} -> canonical {c_info['term']!r} (line {lines_s}, inactive on read side)")
                for am in q_item["alias_matches"]:
                    lines_s = ", ".join(str(ln) for ln in am["lines"]) or "?"
                    eff_s = "effective" if am["effective"] else "hidden"
                    print(f"  {q_item['query']} -> alias of {am['owner']!r} (line {lines_s}, {eff_s})")
                    if am["selection"] is not None:
                        print(f"    {_format_term_selection_summary(am['selection'], asr_label=eff_asr)}")
                for c_msg in q_item["conflicts"]:
                    print(f"    [CONFLICT] {c_msg}")
            if q_item["suppressed_whole"]:
                print("    [SUPPRESS WARN] suppressed as a whole term in suppress.txt")
            if q_item["suppressed_aliases"]:
                print(
                    f"    [SUPPRESS WARN] suppressed aliases in suppress.txt: "
                    f"{', '.join(q_item['suppressed_aliases'])}"
                )
        return 1 if chk.has_read_error else 0

    raw_terms = list(getattr(args, "terms", ()) or ())
    raw_aliases = list(getattr(args, "alias", ()) or ())
    pin = bool(getattr(args, "pin", False))
    top = bool(getattr(args, "top", False))
    if action == "add" and raw_aliases and len(raw_terms) != 1:
        raise ConfigError(
            "--alias can only be used when adding a single canonical hotword term "
            f"(got {len(raw_terms)} terms)"
        )
    if action == "remove" and raw_aliases and len(raw_terms) != 1:
        raise ConfigError(
            "--alias can only be used when removing aliases from a single canonical hotword term "
            f"(got {len(raw_terms)} terms)"
        )
    try:
        if action == "add":
            edit_res = add_hotwords(hw_path, raw_terms, aliases=raw_aliases, pin=pin, top=top, env=env)
        elif action == "remove":
            edit_res = remove_hotwords(hw_path, raw_terms, pin=pin, aliases=raw_aliases, env=env)
        else:  # pragma: no cover - guarded by argparse required subparser
            raise ConfigError(f"unsupported hotwords action: {action!r}")
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    table_after = load_hotwords_table(hw_path, env=env, use_cache=False)
    report_after = _hotword_selection_report(table_after, asr_info, refiner_info, asr_base_url=eff_asr_url)
    active_budget = budget_hotwords_for_provider(
        table_after.stage1_terms,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=eff_asr_url,
    )
    stage2_after = report_after["stage2_summary"]

    selection_items: list[dict[str, Any]] = []
    if action == "add":
        seen_sel_low: set[str] = set()
        for status_lbl, group in (
            ("added", edit_res.added),
            ("updated", edit_res.updated),
            ("skipped", edit_res.skipped),
        ):
            for term in group:
                t_low = normalize_hotword_key(term)
                if t_low in seen_sel_low:
                    continue
                seen_sel_low.add(t_low)
                sel = report_after["describe_term"](term)
                if sel is not None:
                    selection_items.append({"status": status_lbl, **sel})

    display_edit_path = _recover_utf8_surrogates(str(edit_res.path))
    if as_json:
        out_obj: dict[str, Any] = {
            "action": action,
            "path": display_edit_path,
            "changed": edit_res.changed,
            "added": list(edit_res.added),
            "updated": list(edit_res.updated),
            "pinned": list(edit_res.pinned),
            "aliases_added": list(edit_res.aliases_added),
            "skipped": list(edit_res.skipped),
            "removed": list(edit_res.removed),
            "not_found": list(edit_res.not_found),
            "warnings": list(edit_res.warnings),
            "active_asr": {
                "provider": eff_asr,
                "model": eff_asr_model,
                "api": eff_asr_api,
                "budget": active_budget.as_dict(),
            },
            "stage2_budget": stage2_after.as_dict(),
        }
        if action == "remove":
            out_obj["unpinned"] = list(edit_res.unpinned)
            out_obj["aliases_removed"] = list(edit_res.aliases_removed)
        if action == "add":
            out_obj["selection"] = {
                "stage2_status": report_after["stage2_status"],
                "terms": selection_items,
            }
        print(_json_dumps_stdout(out_obj, indent=2))
        return 0

    print(f"Hotwords file: {display_edit_path}")
    if action == "add":
        if edit_res.added:
            pin_tag = " (pinned)" if pin else ""
            if edit_res.aliases_added:
                print(
                    f"Added ({len(edit_res.added)}):   {', '.join(edit_res.added)} "
                    f"<- {', '.join(edit_res.aliases_added)}{pin_tag}"
                )
            else:
                print(f"Added ({len(edit_res.added)}):   {', '.join(edit_res.added)}{pin_tag}")
        if edit_res.updated:
            upd_parts: list[str] = []
            if edit_res.pinned:
                upd_parts.append("+pinned")
            if edit_res.aliases_added:
                upd_parts.append(f"+aliases: {', '.join(edit_res.aliases_added)}")
            upd_note = f" ({', '.join(upd_parts)})" if upd_parts else ""
            print(f"Updated ({len(edit_res.updated)}): {', '.join(edit_res.updated)}{upd_note}")
        if edit_res.skipped:
            print(f"Skipped ({len(edit_res.skipped)}): {', '.join(edit_res.skipped)} (already present)")
        if top and (edit_res.updated or edit_res.skipped):
            existing_kept = list(edit_res.updated) + [t for t in edit_res.skipped if t not in edit_res.updated]
            print(
                f"Note: --top only inserts newly added entries; existing entries kept their current position "
                f"(edit {display_edit_path} directly to reorder): {', '.join(existing_kept)}"
            )
        for warn in edit_res.warnings:
            print(f"Warning: {warn}")
        if selection_items:
            print(f"Selection (active route: {eff_asr}/{eff_asr_model}):")
            both_dropped_terms: list[str] = []
            for sel in selection_items:
                print(f"  {_format_term_selection_summary(sel, asr_label=eff_asr)}")
                if sel["both_dropped"]:
                    both_dropped_terms.append(sel["term"])
            if both_dropped_terms:
                if report_after["stage2_status"] == "active":
                    print(
                        f"Notice: {', '.join(both_dropped_terms)} currently outside Stage 1 and Stage 2 static "
                        "budgets (may still be dynamically recalled on draft hit if eligible); consider adding "
                        "with --top or --pin (or trimming earlier entries) for static inclusion."
                    )
                else:
                    print(
                        f"Notice: {', '.join(both_dropped_terms)} currently dropped by both Stage 1 and Stage 2 "
                        "budgets; consider adding with --top or --pin (or trimming earlier entries)."
                    )
    else:
        if edit_res.removed:
            print(f"Removed ({len(edit_res.removed)}):   {', '.join(edit_res.removed)}")
        if edit_res.updated:
            rm_parts: list[str] = []
            if edit_res.unpinned:
                rm_parts.append("-pinned")
            if edit_res.aliases_removed:
                rm_parts.append(f"-aliases: {', '.join(edit_res.aliases_removed)}")
            rm_note = f" ({', '.join(rm_parts)})" if rm_parts else ""
            print(f"Updated ({len(edit_res.updated)}): {', '.join(edit_res.updated)}{rm_note}")
        if edit_res.skipped:
            print(
                f"Skipped ({len(edit_res.skipped)}): {', '.join(edit_res.skipped)} "
                "(no matching pin/alias to remove)"
            )
        if edit_res.not_found:
            print(f"Not found ({len(edit_res.not_found)}): {', '.join(edit_res.not_found)}")
    print(f"Active ASR quota (general 100%): {format_budget_line(active_budget, name=eff_asr)}")
    s2_after_suffix = (
        " (static block; overflow tail-recalled on draft hit)"
        if report_after["stage2_status"] == "active" and stage2_after.truncated
        else ""
    )
    print(f"Stage 2 budget: {format_stage2_budget_line(stage2_after)}{s2_after_suffix}")
    return 0
