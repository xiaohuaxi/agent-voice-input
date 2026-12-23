#!/usr/bin/env python3
"""AI-native incremental hotwords review cycle orchestrator.

Subcommands:
  prepare          Lock-free incremental scan, dual-source dedup, and B1 batch slicing.
  expand-turns     Phase-2 on-demand lookup of last substantive assistant replies by turn_id.
  verify           Deterministic verbatim-existence, morphology, collision, and 6-provider diff gate.
  commit-dreaming  Lock-safe hotwords-review.json merge (NEVER touches personal.txt / suppress.txt; counts-only stdout).
  show-pending     Live reconciliation, deterministic Chinese rendering, and 6-provider diff for pending proposals.
  set-note         Lock-safe update or clear of the short redacted top-level local_note in hotwords-review.json.
  apply            Four-state human decision application (accept/reject/defer/undecided) in strict lock & write order.
  dormant-scan     60-90 day deterministic dormancy scan with 3 anti-false-kill guardrails.
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from typing import Any, Mapping, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parents[3]
_REPO_SRC = _REPO_ROOT / "src"
if not (_REPO_SRC / "agent_voice_input" / "hotwords.py").is_file():
    raise RuntimeError(f"repository source not found under {_REPO_SRC}")
for _p in (str(_REPO_SRC), str(_SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input.config import ConfigError, resolve_archive_transcripts_dir  # noqa: E402
from agent_voice_input import hotwords as hw  # noqa: E402
from agent_voice_input import hotwords_budget as hwb  # noqa: E402
from agent_voice_input import hotwords_edit as hwe  # noqa: E402
from agent_voice_input.hotwords_edit import replace_hotwords_file_if_unchanged  # noqa: E402

import extract_corpus as ec  # noqa: E402
import review_state as rs  # noqa: E402
import validate_hotwords as vh  # noqa: E402

DEFAULT_BATCH_MIN_CHARS: int = 25_000
DEFAULT_BATCH_TARGET_CHARS: int = 30_000
DEFAULT_BATCH_MAX_CHARS: int = 35_000

TIER1_BEFORE_SECS: float = 120.0   # -2m
TIER1_AFTER_SECS: float = 1800.0   # +30m
TIER2_BEFORE_SECS: float = 120.0   # -2m
TIER2_AFTER_SECS: float = 600.0    # +10m

_NORM_STRIP_RE = re.compile(
    r"[\s，。！？、；：\"'“”‘’（）()【】\[\]《》<>.,!?;:`~@#$%^&*+=\-_—–…·/\\|]+"
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_KEEP_COMMENT_RE = re.compile(r"#.*\bkeep\b", re.I)
_LIFE_COMMENT_RE = re.compile(r"#.*(?:家人|人名|同事|朋友|亲戚|生活|姓氏|配偶|父母|孩子)")
_COMMON_CN_SURNAMES: frozenset[str] = frozenset(
    "王李张刘陈杨黄赵周吴徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔向汤"
)


# ---------------------------------------------------------------------------
# Low-level file & text helpers
# ---------------------------------------------------------------------------

def _resolve_personal_and_suppress(
    personal_override: Path | None,
    suppress_override: Path | None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    if personal_override is not None:
        p_path = personal_override.expanduser()
    else:
        p_resolved = hw.resolve_personal_hotwords_path(env=env)
        if p_resolved is None:
            raise rs.ReviewStateError("cannot resolve personal.txt path (set HOME or AGENT_VOICE_INPUT_HOME)")
        p_path = p_resolved
    if suppress_override is not None:
        s_path = suppress_override.expanduser()
    else:
        s_resolved = hw.resolve_suppress_hotwords_path(env=env, hotwords_path=p_path)
        if s_resolved is None:
            raise rs.ReviewStateError("cannot resolve suppress.txt path")
        s_path = s_resolved
    return p_path, s_path


def _read_optional_regular_bytes(path: Path, max_bytes: int = hw.HOTWORDS_MAX_BYTES) -> bytes | None:
    """Read raw bytes of a regular non-symlink file, returning None if absent; fail-closed on unsafe/oversized."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise rs.ReviewStateError(f"cannot stat {path}: {exc}") from None
    if stat.S_ISLNK(st.st_mode):
        raise rs.ReviewStateError(f"refusing symlink hotwords file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise rs.ReviewStateError(f"unsafe non-regular file: {path}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), os.O_RDONLY | nofollow | binary)
    try:
        raw = hw._read_bounded_fd(fd, max_bytes + 1)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(raw) > max_bytes:
        raise rs.ReviewStateError(f"file exceeds {max_bytes // 1024} KiB limit: {path}")
    return raw


def _load_personal_and_suppress_strict(
    personal_path: Path,
    suppress_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[hw.HotwordsTable, hw.SuppressTable, dict[str, tuple[str, ...]]]:
    """Load personal.txt and suppress.txt; fail-closed if suppress.txt exists with any read error."""
    p_table, p_raw = hw._load_hotwords_core(personal_path, env=env, use_cache=False, strict_encoding=False)
    if p_table.encoding_error or p_table.file_warnings:
        raise rs.ReviewStateError(
            f"cannot reliably read personal.txt ({personal_path}): "
            + "; ".join(p_table.diagnostic_warnings())
        )
    raw_aliases_by_term: dict[str, tuple[str, ...]] = {}
    if p_raw is not None:
        _, _, _, _, raw_aliases_by_term, _, _ = hw._scan_hotwords_raw_text(p_raw, table=p_table)

    s_table = hw.load_suppress_table(suppress_path, env=env)
    if s_table.has_read_error:
        raise rs.ReviewStateError(
            f"fail-closed: suppress.txt ({suppress_path}) exists or is unsafe/unreadable: "
            + "; ".join(s_table.diagnostic_warnings())
        )
    return p_table, s_table, raw_aliases_by_term


def _norm_for_match(text: str) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    return _NORM_STRIP_RE.sub("", s).lower()


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_CHAR_RE.findall(text))
    non_cjk = len(text) - cjk
    return int(round(cjk * 0.65 + non_cjk * 0.28))


def _verbatim_in_text(needle: str, haystack: str) -> bool:
    """Case-insensitive verbatim existence check with word-boundary safety for short ASCII tokens."""
    n = (needle or "").strip()
    h = haystack or ""
    if not n or not h:
        return False
    n_low = n.lower()
    h_low = h.lower()
    if n_low not in h_low:
        return False
    # For short pure-ASCII alphabetic tokens (e.g. 'go', 'ai', 'agy'), avoid matching inside unrelated English words
    if re.fullmatch(r"[A-Za-z0-9]{2,5}", n):
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(n_low)}(?![A-Za-z0-9])", re.I)
        return bool(pat.search(h))
    return True


def _load_json_non_symlink(path: Path) -> Any:
    p = path.expanduser()
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        raise rs.ReviewStateError(f"file not found: {p}") from None
    except OSError as exc:
        raise rs.ReviewStateError(f"cannot stat {p}: {exc}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise rs.ReviewStateError(f"refusing symlink or non-regular JSON file: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Dual-Source Deduplication, Cross-Host Tier 1 / Same-Host Tier 2 Alignment, & Anti-Self-Excitation
# ---------------------------------------------------------------------------

def _existing_alias_lookup(personal_table: hw.HotwordsTable) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for entry in personal_table.entries:
        if entry.aliases:
            out[entry.term.lower()] = {a.lower() for a in entry.aliases}
    return out


def _extract_revert_diffs(draft: str | None, final: str, submitted_user: str) -> list[list[str]]:
    """Extract diffs where the user manually edited ``final`` back or away before sending.

    Handles both multi-token/English edits and single-CJK-char homophone reverts (e.g. 本地竞态 -> 本地静态).
    """
    out: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    # 1. Exact token/word diffs from extract_alignment_diffs
    for w, r, _ in ec.extract_alignment_diffs(final, submitted_user):
        k = (w.lower(), r.lower())
        if k not in seen:
            seen.add(k)
            out.append([w, r])
    # 2. Direct single-CJK-char or phrase reverts against final -> submitted_user (expanded by ±2 CJK context)
    t_f = re.findall(r"[A-Za-z0-9_.\-/+]+|[\u4e00-\u9fff]", final or "")
    t_u = re.findall(r"[A-Za-z0-9_.\-/+]+|[\u4e00-\u9fff]", submitted_user or "")
    if t_f and t_u:
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, t_f, t_u, autojunk=False).get_opcodes():
            if tag != "replace" or (i2 - i1) > 8 or (j2 - j1) > 8:
                continue
            w_raw = "".join(t_f[i1:i2]).strip()
            r_raw = "".join(t_u[j1:j2]).strip()
            if not w_raw or not r_raw or w_raw.lower() == r_raw.lower():
                continue
            # If single CJK char, also capture ±2 surrounding context phrase (e.g. 本地竞态 -> 本地静态)
            if len(w_raw) == 1 and len(r_raw) == 1:
                ctx_f = "".join(t_f[max(0, i1 - 2) : min(len(t_f), i2 + 2)]).strip()
                ctx_u = "".join(t_u[max(0, j1 - 2) : min(len(t_u), j2 + 2)]).strip()
                pair = (ctx_f, ctx_u) if ctx_f != ctx_u else (w_raw, r_raw)
            else:
                pair = (w_raw, r_raw)
            k = (pair[0].lower(), pair[1].lower())
            if k not in seen:
                seen.add(k)
                out.append([pair[0], pair[1]])
    # 3. Also explicitly check if draft had a term that final changed and submitted_user restored
    if draft and final and draft != final:
        t_d = re.findall(r"[A-Za-z0-9_.\-/+]+|[\u4e00-\u9fff]", draft)
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, t_d, t_f, autojunk=False).get_opcodes():
            if tag != "replace" or (i2 - i1) > 6 or (j2 - j1) > 6:
                continue
            d_span = "".join(t_d[max(0, i1 - 1) : min(len(t_d), i2 + 1)]).strip()
            f_span = "".join(t_f[max(0, j1 - 1) : min(len(t_f), j2 + 1)]).strip()
            if d_span and f_span and d_span.lower() != f_span.lower():
                if d_span.lower() in submitted_user.lower() and f_span.lower() not in submitted_user.lower():
                    k = (f_span.lower(), d_span.lower())
                    if k not in seen:
                        seen.add(k)
                        out.append([f_span, d_span])
    return out


def _split_novel_and_existing_diffs(
    draft: str | None,
    final: str | None,
    existing_aliases: Mapping[str, set[str]],
) -> tuple[list[list[str]], list[list[str]], list[list[str]]]:
    """Return ``(all_diffs, novel_diffs, existing_alias_hits)`` as ``[[wrong, right], ...]``."""
    if not draft or not final or draft == final:
        return [], [], []
    raw_diffs = ec.extract_alignment_diffs(draft, final)
    all_d: list[list[str]] = []
    novel_d: list[list[str]] = []
    existing_d: list[list[str]] = []
    for wrong, right, _ctx in raw_diffs:
        pair = [wrong, right]
        all_d.append(pair)
        al_set = existing_aliases.get(right.lower())
        if al_set and wrong.lower() in al_set:
            existing_d.append(pair)
        else:
            novel_d.append(pair)
    return all_d, novel_d, existing_d


def deduplicate_and_align_events(
    hosts_data: Sequence[Mapping[str, Any]],
    *,
    personal_table: hw.HotwordsTable,
    seen_events: Mapping[str, Sequence[str]],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Pair transcripts with agent session turns (1-to-1) and suppress double counting & self-excitation.

    Returns ``(logical_events, readonly_by_session, dedup_stats)``.
    """
    seen_hash_set: set[str] = {h for hs in seen_events.values() for h in hs}
    personal_terms = personal_table.terms
    existing_aliases = _existing_alias_lookup(personal_table)

    stats: dict[str, int] = {
        "raw_transcripts": 0,
        "raw_session_turns": 0,
        "skipped_seen_events": 0,
        "skipped_asr_loop_dirty": 0,
        "tier1_exact_matches": 0,
        "tier1_substring_matches": 0,
        "tier1_user_revert_matches": 0,
        "tier2_matches": 0,
        "uncertain_matches": 0,
        "existing_alias_hits": 0,
    }

    transcripts: list[dict[str, Any]] = []
    session_turns: list[dict[str, Any]] = []
    readonly_by_session: dict[str, list[dict[str, Any]]] = {}

    for hd in hosts_data:
        host = rs.normalize_host_label(str(hd.get("host") or "local"))
        tr_block = hd.get("transcripts") or {}
        for ev in tr_block.get("review_events") or []:
            stats["raw_transcripts"] += 1
            if bool(ev.get("refiner_fallback")):
                continue
            txt = str(ev.get("text") or ev.get("final") or ev.get("draft") or "")
            if ec.is_asr_hotword_loop_dirty(txt, personal_terms):
                stats["skipped_asr_loop_dirty"] += 1
                continue
            eh = rs.make_event_hash(host, "transcripts", str(ev.get("stable_event_id") or ""))
            ev_dt, ev_prec = ec.parse_utc_timestamp(ev.get("ts_iso"))
            transcripts.append({
                **ev,
                "host": host,
                "source": "transcripts",
                "_dt": ev_dt,
                "_prec": str(ev.get("ts_precision") or ev_prec or "date"),
                "_hash": eh,
                "_seen": eh in seen_hash_set,
                "_norm_final": _norm_for_match(str(ev.get("final") or ev.get("text") or "")),
            })

        for src_key in ("claude", "codex", "agy"):
            block = hd.get(src_key) or {}
            for ev in block.get("review_events") or []:
                if ev.get("readonly_context"):
                    sid = str(ev.get("session_id") or "")
                    readonly_by_session.setdefault(sid, []).append({**ev, "host": host})
                    continue
                stats["raw_session_turns"] += 1
                raw_txt = str(ev.get("raw_text") or ev.get("text") or "")
                if ec.is_asr_hotword_loop_dirty(raw_txt, personal_terms):
                    stats["skipped_asr_loop_dirty"] += 1
                    continue
                eh = rs.make_event_hash(host, src_key, str(ev.get("stable_event_id") or ""))
                ev_dt, ev_prec = ec.parse_utc_timestamp(ev.get("ts_iso"))
                norm_u = _norm_for_match(raw_txt)
                session_turns.append({
                    **ev,
                    "host": host,
                    "source": src_key,
                    "agent": str(ev.get("agent") or src_key).lower(),
                    "_dt": ev_dt,
                    "_prec": str(ev.get("ts_precision") or ev_prec or "date"),
                    "_hash": eh,
                    "_seen": eh in seen_hash_set,
                    "_norm_user": norm_u,
                    "_rem_norm_user": norm_u,
                    "_matched_transcripts": [],
                })

    # Index session turns for fast Tier 1 & Tier 2 pairing
    turns_by_agent_sid: dict[tuple[str, str], list[int]] = {}
    turns_by_host: dict[str, list[int]] = {}
    for idx, st_ev in enumerate(session_turns):
        ag = str(st_ev.get("agent") or "").lower()
        rsid = str(st_ev.get("raw_session_id") or "")
        if ag and rsid:
            turns_by_agent_sid.setdefault((ag, rsid), []).append(idx)
        turns_by_host.setdefault(st_ev["host"], []).append(idx)

    # Sort transcripts chronologically for deterministic 1-to-1 greedy pairing (pair BEFORE filtering seen_events)
    transcripts.sort(key=lambda x: (x.get("ts_iso") or "", x.get("stable_event_id") or ""))
    paired_tr_indices: set[int] = set()
    claimed_exact_turn_indices: set[int] = set()

    for t_idx, tr in enumerate(transcripts):
        norm_final = tr["_norm_final"]
        if not norm_final:
            continue
        tr_dt = tr["_dt"]
        tr_prec = tr["_prec"]
        tr_agent = str(tr.get("agent") or "").lower()
        tr_rsid = str(tr.get("raw_session_id") or "")

        # Tier 1: same agent + same raw_session_id (CROSS-HOST ALLOWED!), requires exact timestamps for pairing
        if tr_agent and tr_rsid:
            cand_indices = turns_by_agent_sid.get((tr_agent, tr_rsid), [])
            in_win_cands: list[tuple[float, int]] = []
            has_imprecise_text_hit = False
            for u_idx in cand_indices:
                u_ev = session_turns[u_idx]
                u_dt = u_ev["_dt"]
                if tr_dt is not None and u_dt is not None and tr_prec == "exact" and u_ev["_prec"] == "exact":
                    delta = (u_dt - tr_dt).total_seconds()
                    if -TIER1_BEFORE_SECS <= delta <= TIER1_AFTER_SECS:
                        in_win_cands.append((abs(delta), u_idx))
                elif tr.get("ymd") and u_ev.get("ymd"):
                    # Do NOT force-merge date/mtime imprecise events via ±1d; mark uncertain_match if text matches
                    if norm_final == u_ev["_norm_user"] or (len(norm_final) >= 8 and norm_final in u_ev["_norm_user"]):
                        has_imprecise_text_hit = True

            in_win_cands.sort(key=lambda x: x[0])

            # 1a. Exact normalized match
            exact_hits = [
                (dist, u_idx)
                for dist, u_idx in in_win_cands
                if u_idx not in claimed_exact_turn_indices and session_turns[u_idx]["_norm_user"] == norm_final
            ]
            if exact_hits:
                _, best_u = exact_hits[0]
                claimed_exact_turn_indices.add(best_u)
                session_turns[best_u]["_rem_norm_user"] = ""
                session_turns[best_u]["_matched_transcripts"].append((tr, "tier1_exact", False, []))
                paired_tr_indices.add(t_idx)
                stats["tier1_exact_matches"] += 1
                continue

            # 1b. Substring match (len >= 8) — handles multi-dictation or user typing before/after dictation
            if len(norm_final) >= 8:
                sub_hits = [
                    (dist, u_idx)
                    for dist, u_idx in in_win_cands
                    if norm_final in session_turns[u_idx]["_rem_norm_user"]
                ]
                if sub_hits:
                    _, best_u = sub_hits[0]
                    session_turns[best_u]["_rem_norm_user"] = session_turns[best_u]["_rem_norm_user"].replace(
                        norm_final, "", 1
                    )
                    session_turns[best_u]["_matched_transcripts"].append((tr, "tier1_substring", False, []))
                    paired_tr_indices.add(t_idx)
                    stats["tier1_substring_matches"] += 1
                    continue

            # 1c. Long-sentence user_revert detection (len >= 20, ratio >= 0.90, UNIQUE in window)
            if len(norm_final) >= 20:
                fuzzy_hits: list[tuple[float, float, int]] = []
                for dist, u_idx in in_win_cands:
                    if u_idx in claimed_exact_turn_indices:
                        continue
                    u_norm = session_turns[u_idx]["_norm_user"]
                    if not u_norm:
                        continue
                    ratio = difflib.SequenceMatcher(None, norm_final, u_norm, autojunk=False).ratio()
                    if ratio >= 0.90:
                        fuzzy_hits.append((ratio, dist, u_idx))
                if len(fuzzy_hits) == 1:
                    _, _, best_u = fuzzy_hits[0]
                    claimed_exact_turn_indices.add(best_u)
                    u_raw_txt = str(session_turns[best_u].get("raw_text") or session_turns[best_u].get("text") or "")
                    tr_final_txt = str(tr.get("final") or tr.get("text") or "")
                    rev_diffs = _extract_revert_diffs(tr.get("draft"), tr_final_txt, u_raw_txt)
                    is_rev = bool(rev_diffs)
                    session_turns[best_u]["_matched_transcripts"].append((tr, "tier1_fuzzy_revert", is_rev, rev_diffs))
                    paired_tr_indices.add(t_idx)
                    stats["tier1_user_revert_matches"] += 1
                    continue

            if has_imprecise_text_hit:
                tr["_uncertain_match"] = True
                stats["uncertain_matches"] += 1
            continue

        # Tier 2: No raw_session_id -> SAME HOST ONLY, [-2m, +10m], len >= 12, unique exact/substring match
        if len(norm_final) < 12:
            continue
        same_host_cands = turns_by_host.get(tr["host"], [])
        if tr_prec != "exact" or tr_dt is None:
            # Non-exact timestamp: check if anything matches text to flag uncertain_match without force-merging
            if any(
                norm_final == session_turns[u_idx]["_norm_user"] or norm_final in session_turns[u_idx]["_norm_user"]
                for u_idx in same_host_cands
            ):
                tr["_uncertain_match"] = True
                stats["uncertain_matches"] += 1
            continue

        t2_hits: list[tuple[float, int, bool]] = []
        t2_imprecise = False
        for u_idx in same_host_cands:
            u_ev = session_turns[u_idx]
            if u_ev["_prec"] != "exact" or u_ev["_dt"] is None:
                if norm_final == u_ev["_norm_user"] or norm_final in u_ev["_norm_user"]:
                    t2_imprecise = True
                continue
            delta = (u_ev["_dt"] - tr_dt).total_seconds()
            if not (-TIER2_BEFORE_SECS <= delta <= TIER2_AFTER_SECS):
                continue
            if u_ev["_norm_user"] == norm_final and u_idx not in claimed_exact_turn_indices:
                t2_hits.append((abs(delta), u_idx, True))
            elif norm_final in u_ev["_rem_norm_user"]:
                t2_hits.append((abs(delta), u_idx, False))

        if len(t2_hits) == 1 and not t2_imprecise:
            _, best_u, is_exact = t2_hits[0]
            if is_exact:
                claimed_exact_turn_indices.add(best_u)
                session_turns[best_u]["_rem_norm_user"] = ""
            else:
                session_turns[best_u]["_rem_norm_user"] = session_turns[best_u]["_rem_norm_user"].replace(
                    norm_final, "", 1
                )
            session_turns[best_u]["_matched_transcripts"].append((tr, "tier2_same_host", False, []))
            paired_tr_indices.add(t_idx)
            stats["tier2_matches"] += 1
        elif len(t2_hits) > 1 or t2_imprecise:
            tr["_uncertain_match"] = True
            stats["uncertain_matches"] += 1

    # Assemble single logical events; filter seen_events AFTER pairing (drop only when ALL paired raw sides were already seen)
    logical_events: list[dict[str, Any]] = []
    ev_counter = 0

    for u_ev in session_turns:
        matched_trs = u_ev["_matched_transcripts"]
        all_seen = bool(u_ev["_seen"]) and all(bool(t["_seen"]) for t, _, _, _ in matched_trs)
        if all_seen:
            stats["skipped_seen_events"] += 1 + len(matched_trs)
            continue
        ev_counter += 1
        host_source_pairs = sorted(
            {(u_ev["host"], u_ev["source"]), *((t["host"], "transcripts") for t, _, _, _ in matched_trs)}
        )
        hosts = sorted({h for h, _ in host_source_pairs})
        sources = sorted({s for _, s in host_source_pairs})
        event_hashes: list[list[str]] = [[u_ev["ymd"], u_ev["_hash"]]]
        drafts: list[str] = []
        finals: list[str] = []
        transcript_pairs: list[dict[str, Any]] = []
        all_diffs: list[list[str]] = []
        novel_diffs: list[list[str]] = []
        existing_hits: list[list[str]] = []
        user_revert = False
        revert_diffs: list[list[str]] = []
        match_tiers: list[str] = []

        for tr, tier_lbl, is_rev, rev_d in matched_trs:
            event_hashes.append([tr["ymd"], tr["_hash"]])
            match_tiers.append(tier_lbl)
            tr_draft = str(tr["draft"]) if tr.get("draft") else None
            tr_final = str(tr["final"]) if tr.get("final") else ""
            if tr_draft:
                drafts.append(tr_draft)
            if tr_final:
                finals.append(tr_final)
            transcript_pairs.append({
                "draft": tr_draft,
                "final": tr_final,
                "host": tr["host"],
            })
            ad, nd, eh = _split_novel_and_existing_diffs(tr_draft, tr_final, existing_aliases)
            all_diffs.extend(ad)
            novel_diffs.extend(nd)
            existing_hits.extend(eh)
            stats["existing_alias_hits"] += len(eh)
            if is_rev:
                user_revert = True
                revert_diffs.extend(rev_d)

        eid = f"E{ev_counter:04d}"
        logical_events.append({
            "event_id": eid,
            "event_kind": "paired" if matched_trs else "session_turn",
            "match_tiers": match_tiers,
            "host": u_ev["host"],
            "source": u_ev["source"],
            "hosts": hosts,
            "sources": sources,
            "host_sources": [[h, s] for h, s in host_source_pairs],
            "agent": u_ev["agent"],
            "session_id": u_ev["session_id"],
            "raw_session_id": u_ev["raw_session_id"],
            "turn_id": u_ev["turn_id"],
            "turn_seq": int(u_ev.get("turn_seq") or 0),
            "project": u_ev["project"],
            "ts_iso": u_ev["ts_iso"],
            "ymd": u_ev["ymd"],
            "text": u_ev["text"],
            "submitted_user": u_ev.get("raw_text") or u_ev["text"],
            "draft": " / ".join(drafts) if drafts else None,
            "final": " / ".join(finals) if finals else None,
            "transcript_pairs": transcript_pairs,
            "diffs": all_diffs,
            "novel_diffs": novel_diffs,
            "existing_alias_hits": existing_hits,
            "user_revert": user_revert,
            "revert_diffs": revert_diffs,
            "user_correction_signals": list(u_ev.get("user_correction_signals") or []),
            "assistant_echo_signals": list(u_ev.get("assistant_echo_signals") or []),
            "last_assistant_reply": str(u_ev.get("last_assistant_reply") or ""),
            "uncertain_match": False,
            "evidence_ref": rs.make_evidence_ref(u_ev["source"], u_ev["host"], u_ev["ymd"], u_ev["stable_event_id"]),
            "event_hashes": event_hashes,
        })

    for t_idx, tr in enumerate(transcripts):
        if t_idx in paired_tr_indices:
            continue
        if tr["_seen"]:
            stats["skipped_seen_events"] += 1
            continue
        ev_counter += 1
        tr_draft = str(tr["draft"]) if tr.get("draft") else None
        tr_final = str(tr.get("final") or tr["text"])
        ad, nd, eh = _split_novel_and_existing_diffs(tr_draft, tr_final, existing_aliases)
        stats["existing_alias_hits"] += len(eh)
        eid = f"E{ev_counter:04d}"
        logical_events.append({
            "event_id": eid,
            "event_kind": "transcript",
            "match_tiers": [],
            "host": tr["host"],
            "source": "transcripts",
            "hosts": [tr["host"]],
            "sources": ["transcripts"],
            "host_sources": [[tr["host"], "transcripts"]],
            "agent": tr.get("agent") or "",
            "session_id": tr["session_id"],
            "raw_session_id": tr.get("raw_session_id") or "",
            "turn_id": f"{tr['session_id']}#{tr['stable_event_id']}",
            "turn_seq": 0,
            "project": str(tr.get("project") or ""),
            "ts_iso": tr["ts_iso"],
            "ymd": tr["ymd"],
            "text": tr["text"],
            "submitted_user": None,
            "draft": tr_draft,
            "final": tr_final,
            "transcript_pairs": [{"draft": tr_draft, "final": tr_final, "host": tr["host"]}],
            "diffs": ad,
            "novel_diffs": nd,
            "existing_alias_hits": eh,
            "user_revert": False,
            "revert_diffs": [],
            "user_correction_signals": ec._match_patterns(tr["text"], ec._USER_CORR_PATTERNS, 400)[:3],
            "assistant_echo_signals": [],
            "last_assistant_reply": "",
            "uncertain_match": bool(tr.get("_uncertain_match")),
            "evidence_ref": rs.make_evidence_ref("transcripts", tr["host"], tr["ymd"], tr["stable_event_id"]),
            "event_hashes": [[tr["ymd"], tr["_hash"]]],
        })

    logical_events.sort(key=lambda e: (e.get("ts_iso") or "", e["event_id"]))
    return logical_events, readonly_by_session, stats


# ---------------------------------------------------------------------------
# B1 Slicing: 25K-35K char batches, session boundary packing, turn_id-deduped ±2 assistant
# ---------------------------------------------------------------------------

def _should_trigger_b1_assistant(ev: Mapping[str, Any]) -> bool:
    return bool(
        ev.get("user_correction_signals")
        or ev.get("assistant_echo_signals")
        or ev.get("user_revert")
        or ev.get("novel_diffs")
    )


def _format_event_text_block(
    ev: Mapping[str, Any],
    *,
    include_assistant: bool,
    readonly: bool = False,
) -> str:
    if readonly:
        header = f"[readonly_context {ev.get('turn_id') or ev.get('session_id')} {ev.get('ymd')}]"
        lines = [header, f"USER: {ev.get('text') or ''}"]
        if include_assistant and ev.get("last_assistant_reply"):
            lines.append(f"ASST(last): {ev['last_assistant_reply']}")
        return "\n".join(lines)

    meta_parts = [
        ev["event_id"],
        ev["ymd"],
        "/".join(ev.get("hosts") or [ev["host"]]),
        "/".join(ev.get("sources") or [ev["source"]]),
        ev.get("project") or "unknown",
    ]
    if ev.get("turn_id"):
        meta_parts.append(f"turn={ev['turn_id']}")
    lines = [f"[{' | '.join(meta_parts)}]", f"USER: {ev.get('text') or ''}"]
    if ev.get("novel_diffs"):
        diff_str = "; ".join(f"{w}->{r}" for w, r in ev["novel_diffs"][:8])
        lines.append(f"DIFF: {diff_str}")
    if ev.get("user_revert") and ev.get("revert_diffs"):
        rev_str = "; ".join(f"{w}->{r}" for w, r in ev["revert_diffs"][:6])
        lines.append(f"USER_REVERT: {rev_str}")
    if include_assistant and ev.get("last_assistant_reply"):
        lines.append(f"ASST(last): {ev['last_assistant_reply']}")
    return "\n".join(lines)


def build_b1_batches(
    logical_events: Sequence[dict[str, Any]],
    readonly_by_session: Mapping[str, Sequence[dict[str, Any]]],
    *,
    min_chars: int = DEFAULT_BATCH_MIN_CHARS,
    target_chars: int = DEFAULT_BATCH_TARGET_CHARS,
    max_chars: int = DEFAULT_BATCH_MAX_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Pack denoised user sessions into B1 batches (25K-35K chars) with turn_id-deduped ±2 assistant expansion."""
    by_session: dict[str, list[dict[str, Any]]] = {}
    for ev in logical_events:
        by_session.setdefault(ev["session_id"], []).append(ev)

    turn_assistant_index: dict[str, dict[str, Any]] = {}
    session_blocks: list[dict[str, Any]] = []

    for sid, evs in sorted(by_session.items(), key=lambda kv: (kv[1][-1].get("ts_iso") or "", kv[0])):
        evs.sort(key=lambda e: (e.get("turn_seq", 0), e.get("ts_iso") or "", e["event_id"]))
        ro_turns = sorted(
            readonly_by_session.get(sid, ()),
            key=lambda r: (r.get("turn_seq", 0), r.get("ts_iso") or ""),
        )[-2:]

        # Build unified sequence for ±2 assistant trigger calculation & session-level turn_id dedup
        combined: list[tuple[bool, dict[str, Any]]] = [
            *((True, r) for r in ro_turns),
            *((False, e) for e in evs),
        ]
        triggered_indices: set[int] = set()
        for idx, (is_ro, item) in enumerate(combined):
            tid = str(item.get("turn_id") or "")
            if tid and item.get("last_assistant_reply"):
                turn_assistant_index.setdefault(
                    tid,
                    {
                        "turn_id": tid,
                        "session_id": sid,
                        "turn_seq": int(item.get("turn_seq") or 0),
                        "ymd": item.get("ymd") or "",
                        "last_assistant_reply": item["last_assistant_reply"],
                    },
                )
            if not is_ro and _should_trigger_b1_assistant(item):
                for j in range(max(0, idx - 2), min(len(combined), idx + 3)):
                    triggered_indices.add(j)

        rendered_units: list[dict[str, Any]] = []
        emitted_asst_turn_ids: set[str] = set()
        for idx, (is_ro, item) in enumerate(combined):
            tid = str(item.get("turn_id") or f"{sid}#idx{idx}")
            want_asst = idx in triggered_indices and bool(item.get("last_assistant_reply"))
            include_asst = False
            if want_asst and tid not in emitted_asst_turn_ids:
                emitted_asst_turn_ids.add(tid)
                include_asst = True
            rendered_txt = _format_event_text_block(item, include_assistant=include_asst, readonly=is_ro)
            rendered_no_asst = _format_event_text_block(item, include_assistant=False, readonly=True)
            hs_pairs = (
                [[item["host"], item["source"]]]
                if is_ro
                else list(item.get("host_sources") or [[item["host"], item["source"]]])
            )
            rendered_units.append({
                "readonly": is_ro,
                "event_id": None if is_ro else item["event_id"],
                "turn_id": tid,
                "host_sources": hs_pairs,
                "assistant_included": include_asst,
                "chars": len(rendered_txt),
                "rendered": rendered_txt,
                "rendered_overlap": rendered_no_asst,
            })

        # Split an oversized single session cleanly at turn boundaries with 2-turn readonly overlap (without duplicating ASST)
        total_sess_chars = sum(u["chars"] + 2 for u in rendered_units)
        if total_sess_chars <= max_chars:
            session_blocks.append({
                "session_id": sid,
                "units": rendered_units,
                "chars": total_sess_chars,
            })
        else:
            cur_units: list[dict[str, Any]] = []
            cur_chars = 0
            for u in rendered_units:
                u_len = u["chars"] + 2
                if cur_units and cur_chars + u_len > max_chars:
                    session_blocks.append({
                        "session_id": sid,
                        "units": cur_units,
                        "chars": cur_chars,
                    })
                    # Preserve up to 2 prior turns as readonly overlap without duplicating ASST(last)
                    overlap = []
                    for prev_u in cur_units[-2:]:
                        ov_txt = prev_u["rendered_overlap"]
                        overlap.append({
                            **prev_u,
                            "readonly": True,
                            "event_id": None,
                            "assistant_included": False,
                            "rendered": ov_txt,
                            "chars": len(ov_txt),
                        })
                    cur_units = overlap
                    cur_chars = sum(x["chars"] + 2 for x in cur_units)
                cur_units.append(u)
                cur_chars += u_len
            if cur_units:
                session_blocks.append({
                    "session_id": sid,
                    "units": cur_units,
                    "chars": cur_chars,
                })

    # Pack session blocks into 25K-35K char batches without breaking session boundaries
    batches_raw: list[list[dict[str, Any]]] = []
    cur_batch: list[dict[str, Any]] = []
    cur_chars = 0
    for blk in session_blocks:
        blk_chars = blk["chars"] + 4
        if cur_batch and (
            cur_chars + blk_chars > max_chars
            or (cur_chars >= min_chars and cur_chars + blk_chars > target_chars)
        ):
            batches_raw.append(cur_batch)
            cur_batch = []
            cur_chars = 0
        cur_batch.append(blk)
        cur_chars += blk_chars
    if cur_batch:
        batches_raw.append(cur_batch)

    batches: list[dict[str, Any]] = []
    for b_idx, blks in enumerate(batches_raw, start=1):
        bid = f"batch_{b_idx:03d}"
        text_parts: list[str] = []
        event_ids: list[str] = []
        touched_sources: set[str] = set()
        asst_expanded_count = 0
        readonly_count = 0
        for blk in blks:
            text_parts.append(f"=== SESSION {blk['session_id']} ===")
            for u in blk["units"]:
                text_parts.append(u["rendered"])
                if u["readonly"]:
                    readonly_count += 1
                elif u["event_id"]:
                    event_ids.append(u["event_id"])
                    # Use exact (host, source) pairs instead of hosts x sources Cartesian product
                    for h, s in u["host_sources"]:
                        touched_sources.add(rs.make_cursor_key(h, s))
                if u["assistant_included"]:
                    asst_expanded_count += 1
        full_text = "\n\n".join(text_parts) + "\n"
        batches.append({
            "batch_id": bid,
            "session_count": len(blks),
            "event_ids": event_ids,
            "event_count": len(event_ids),
            "readonly_context_count": readonly_count,
            "assistant_expanded_count": asst_expanded_count,
            "touched_sources": sorted(touched_sources),
            "chars": len(full_text),
            "est_tokens": estimate_tokens(full_text),
            "text": full_text,
        })
    return batches, turn_assistant_index


# ---------------------------------------------------------------------------
# Deterministic personal.txt & suppress.txt Editors (line & comment preserving)
# ---------------------------------------------------------------------------

def _decode_or_empty(raw_bytes: bytes | None, path: Path) -> tuple[str, bool, str]:
    if raw_bytes is None:
        return "", False, "\n"
    text, has_bom = hw._decode_hotwords_bytes(path, raw_bytes)
    lines = hw._split_physical_lines(text, keepends=True)
    eol = hwe._detect_eol(lines) if lines else "\n"
    return text, has_bom, eol


def apply_ops_to_personal_text(
    old_text: str,
    ops: Sequence[Mapping[str, Any]],
    *,
    has_bom: bool = False,
    eol: str = "\n",
) -> str:
    """Deterministically apply accepted operations to ``personal.txt`` while preserving comments & order."""
    lines = hw._split_physical_lines(old_text, keepends=True) if old_text else []

    def _ensure_trailing_eol(seq: list[str]) -> None:
        if seq and not seq[-1].endswith(("\n", "\r\n")):
            seq[-1] = seq[-1] + eol

    def _find_entry_indices(term_low: str) -> list[int]:
        out: list[int] = []
        for idx, raw_ln in enumerate(lines):
            parsed = hwe._parse_valid_edit_line(raw_ln)
            if parsed is not None and parsed[0].lower() == term_low:
                out.append(idx)
        return out

    for item in ops:
        op = str(item.get("op") or "")
        canon = str(item.get("canonical") or "").strip()
        wrong = str(item.get("wrong") or "").strip()
        tier_hint = str(item.get("tier_hint") or "")
        canon_low = canon.lower()

        if op == "add_term":
            idxs = _find_entry_indices(canon_low)
            if idxs:
                if tier_hint == "pinned":
                    lines[idxs[0]] = hwe._pin_raw_line_in_place(lines[idxs[0]])
                continue
            entry = hw.HotwordEntry(term=canon, aliases=(), pinned=(tier_hint == "pinned"))
            new_ln = entry.format_line() + eol
            if entry.pinned:
                # Insert right after the last pinned line, or at top if none
                last_pin = -1
                for idx, raw_ln in enumerate(lines):
                    parsed = hwe._parse_valid_edit_line(raw_ln)
                    if parsed is not None and parsed[2]:
                        last_pin = idx
                if last_pin >= 0:
                    if not lines[last_pin].endswith(("\n", "\r\n")):
                        lines[last_pin] = lines[last_pin] + eol
                    lines.insert(last_pin + 1, new_ln)
                else:
                    lines.insert(0, new_ln)
            else:
                _ensure_trailing_eol(lines)
                lines.append(new_ln)

        elif op == "add_alias":
            if not wrong:
                continue
            idxs = _find_entry_indices(canon_low)
            if idxs:
                first_idx = idxs[0]
                parsed = hwe._parse_valid_edit_line(lines[first_idx])
                assert parsed is not None
                cur_term, cur_als, cur_pin = parsed
                al_lows = {a.lower() for a in cur_als}
                if wrong.lower() not in al_lows:
                    merged = hw.HotwordEntry(
                        term=cur_term,
                        aliases=(*cur_als, wrong),
                        pinned=(cur_pin or tier_hint == "pinned"),
                    )
                    lines[first_idx] = hwe._rewrite_raw_line_with_entry(lines[first_idx], merged)
            else:
                entry = hw.HotwordEntry(term=canon, aliases=(wrong,), pinned=(tier_hint == "pinned"))
                _ensure_trailing_eol(lines)
                lines.append(entry.format_line() + eol)

        elif op == "remove_term":
            idxs = set(_find_entry_indices(canon_low))
            if idxs:
                lines = [ln for i, ln in enumerate(lines) if i not in idxs]

        elif op == "remove_alias":
            if not wrong:
                continue
            w_low = wrong.lower()
            for idx in _find_entry_indices(canon_low):
                parsed = hwe._parse_valid_edit_line(lines[idx])
                if parsed is None:
                    continue
                cur_term, cur_als, cur_pin = parsed
                rem_als = tuple(a for a in cur_als if a.lower() != w_low)
                if len(rem_als) != len(cur_als):
                    updated = hw.HotwordEntry(term=cur_term, aliases=rem_als, pinned=cur_pin)
                    lines[idx] = hwe._rewrite_raw_line_with_entry(lines[idx], updated)

        elif op == "pin":
            idxs = _find_entry_indices(canon_low)
            if idxs:
                lines[idxs[0]] = hwe._pin_raw_line_in_place(lines[idxs[0]])

        elif op == "unpin":
            idxs = _find_entry_indices(canon_low)
            if idxs:
                lines[idxs[0]] = hwe._unpin_raw_line_in_place(lines[idxs[0]])

        elif op == "reposition":
            idxs = _find_entry_indices(canon_low)
            if idxs:
                first_idx = idxs[0]
                moved = lines.pop(first_idx)
                if not moved.endswith(("\n", "\r\n")):
                    moved = moved + eol
                _ensure_trailing_eol(lines)
                lines.append(moved)

    body = "".join(lines)
    if has_bom and not body.startswith("\ufeff"):
        body = "\ufeff" + body
    return body


def apply_rejects_to_suppress_text(
    old_text: str,
    reject_items: Sequence[Mapping[str, Any]],
    *,
    has_bom: bool = False,
    eol: str = "\n",
) -> str:
    """Append rejected terms / targeted aliases to ``suppress.txt`` idempotently."""
    sup = hw.parse_suppress_text(old_text)
    lines = hw._split_physical_lines(old_text, keepends=True) if old_text else []

    def _fmt_sup_term(t: str) -> str:
        return f"\\{t}" if t.startswith("!") else t

    added_whole: set[str] = set()
    added_alias: set[tuple[str, str]] = set()
    new_lines: list[str] = []

    for item in reject_items:
        op = str(item.get("op") or "")
        canon = str(item.get("canonical") or "").strip()
        wrong = str(item.get("wrong") or "").strip()
        if not canon:
            continue
        c_low = canon.lower()
        if op == "add_alias" and wrong:
            w_low = wrong.lower()
            if sup.is_whole_suppressed(canon) or sup.is_alias_suppressed(canon, wrong):
                continue
            if (c_low, w_low) in added_alias:
                continue
            added_alias.add((c_low, w_low))
            new_lines.append(f"{_fmt_sup_term(canon)} <- {wrong}{eol}")
        elif op == "add_term":
            if sup.is_whole_suppressed(canon) or c_low in added_whole:
                continue
            added_whole.add(c_low)
            new_lines.append(f"{_fmt_sup_term(canon)}{eol}")
        # Maintenance ops (pin/unpin/reposition/remove_term/remove_alias) on existing terms NEVER suppress the whole term!

    if not new_lines:
        return ("\ufeff" + old_text) if (has_bom and not old_text.startswith("\ufeff")) else old_text
    if lines and not lines[-1].endswith(("\n", "\r\n")):
        lines[-1] = lines[-1] + eol
    body = "".join([*lines, *new_lines])
    if has_bom and not body.startswith("\ufeff"):
        body = "\ufeff" + body
    return body


def _validate_candidate_texts(
    *,
    baseline_personal_text: str,
    candidate_personal_text: str,
    candidate_suppress_text: str | None,
) -> dict[str, Any]:
    """Run ``validate_hotwords.validate_candidate`` on in-memory texts via an exclusive private tempdir."""
    with tempfile.TemporaryDirectory(prefix="avi-hw-val-") as td:
        root = Path(td)
        _os_compat.chmod_private(root, 0o700, is_dir=True)
        base_p = root / "baseline_personal.txt"
        cand_p = root / "candidate_personal.txt"
        ec._write_private_exclusive(base_p, baseline_personal_text)
        ec._write_private_exclusive(cand_p, candidate_personal_text)
        sup_p: Path | None = None
        if candidate_suppress_text is not None:
            sup_p = root / "candidate_suppress.txt"
            ec._write_private_exclusive(sup_p, candidate_suppress_text)
        return vh.validate_candidate(cand_p, baseline=base_p, suppress=sup_p)


def _preview_ops_against_disk(
    p_path: Path,
    s_path: Path,
    ops: Sequence[Mapping[str, Any]],
) -> tuple[bytes | None, bytes | None, dict[str, Any]]:
    """Shared read-both-files -> apply ops in memory -> validate_candidate helper."""
    old_p_bytes = _read_optional_regular_bytes(p_path)
    old_p_text, has_bom, eol = _decode_or_empty(old_p_bytes, p_path)
    old_s_bytes = _read_optional_regular_bytes(s_path)
    old_s_text, _, _ = _decode_or_empty(old_s_bytes, s_path) if old_s_bytes is not None else ("", False, "\n")
    cand_p_text = apply_ops_to_personal_text(old_p_text, ops, has_bom=has_bom, eol=eol)
    val_res = _validate_candidate_texts(
        baseline_personal_text=old_p_text,
        candidate_personal_text=cand_p_text,
        candidate_suppress_text=old_s_text if old_s_bytes is not None else None,
    )
    return old_p_bytes, old_s_bytes, val_res


def _check_dormant_trigger(
    val_res: Mapping[str, Any],
    *,
    removed_terms_low: set[str] | frozenset[str] = frozenset(),
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    s2 = val_res.get("stage2") or {}
    kept = int(s2.get("kept") or 0)
    max_items = int(s2.get("max_items") or hwb.STAGE2_HOTWORDS_MAX_ITEMS)
    used_chars = int(s2.get("used_chars") or 0)
    max_chars = int(s2.get("max_chars") or hwb.STAGE2_HOTWORDS_MAX_CHARS)
    if max_items > 0 and kept / max_items >= 0.85:
        reasons.append(f"stage2_items_high_watermark ({kept}/{max_items})")
    if max_chars > 0 and used_chars / max_chars >= 0.85:
        reasons.append(f"stage2_chars_high_watermark ({used_chars}/{max_chars})")
    bdiff = val_res.get("baseline_diff") or {}
    for row in bdiff.get("stage1") or []:
        if row.get("provider") in ("dashscope", "doubao"):
            g_drop = [
                w for w in ((row.get("general") or {}).get("newly_dropped") or [])
                if w.lower() not in removed_terms_low
            ]
            if g_drop:
                reasons.append(f"{row['provider']}_general_newly_dropped_personal ({len(g_drop)})")
            a_drop = [
                w for w in ((row.get("agent_20dyn") or {}).get("newly_dropped") or [])
                if w.lower() not in removed_terms_low
            ]
            if a_drop:
                reasons.append(f"{row['provider']}_agent_newly_dropped_personal ({len(a_drop)})")
    return bool(reasons), reasons


# ---------------------------------------------------------------------------
# Subcommand 1: prepare
# ---------------------------------------------------------------------------

def run_prepare(
    *,
    host_label: str = "local",
    merge_json_paths: Sequence[str | Path] = (),
    until_ts: str | None = None,
    since_ts: str | None = None,
    work_dir: Path | None = None,
    batch_min_chars: int = DEFAULT_BATCH_MIN_CHARS,
    batch_target_chars: int = DEFAULT_BATCH_TARGET_CHARS,
    batch_max_chars: int = DEFAULT_BATCH_MAX_CHARS,
    include_eval_runs: bool = False,
    no_agent_sessions: bool = False,
    exclude_patterns: tuple[str, ...] = (),
    archive_patterns: tuple[str, ...] = (),
    transcripts_dir: Path | None = None,
    eval_runs_dir: Path | None = None,
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    reset_corrupt: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    review_path = rs.resolve_review_state_path(eff_env)
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)

    # Lock-free read of state, personal.txt, and suppress.txt (fail-closed on bad state or bad suppress.txt)
    now_dt = rs.utc_now().replace(microsecond=0)
    if until_ts is not None:
        until_dt, _ = ec.parse_utc_timestamp(until_ts, is_end=True)
        if until_dt is None:
            raise rs.ReviewStateError(f"invalid --until timestamp: {until_ts!r}")
        until_dt = until_dt.replace(microsecond=0)
    else:
        until_dt = now_dt
    until_iso = rs.format_iso_utc(until_dt)

    state, _ = rs.load_review_state(review_path, reset_corrupt=reset_corrupt, now=until_dt)
    personal_table, _, _ = _load_personal_and_suppress_strict(p_path, s_path, env=eff_env)

    norm_host = rs.normalize_host_label(host_label)
    cursors = state.get("cursors") or {}
    enabled_local_sources = ("transcripts",) if no_agent_sessions else ("transcripts", "agy", "codex", "claude")

    override_dt: datetime.datetime | None = None
    source_since_map: dict[str, datetime.datetime] = {}
    if since_ts is not None:
        override_dt, _ = ec.parse_utc_timestamp(since_ts, is_end=False)
        if override_dt is None:
            raise rs.ReviewStateError(f"invalid --since timestamp: {since_ts!r}")
        override_dt = override_dt.replace(microsecond=0)
        for src in enabled_local_sources:
            source_since_map[rs.make_cursor_key(norm_host, src)] = override_dt
        local_since_dt = override_dt
    else:
        for src in enabled_local_sources:
            ckey = rs.make_cursor_key(norm_host, src)
            cur_iso = cursors.get(ckey)
            cur_dt = rs.parse_iso_utc(cur_iso) if cur_iso else None
            if cur_dt is not None:
                s_dt = cur_dt - datetime.timedelta(hours=rs.CURSOR_OVERLAP_HOURS)
            else:
                s_dt = until_dt - datetime.timedelta(days=rs.DEFAULT_COLD_RESCAN_DAYS)
            source_since_map[ckey] = s_dt
        local_since_dt = min(source_since_map.values())

    local_since_iso = rs.format_iso_utc(local_since_dt)
    tr_dir = transcripts_dir.expanduser() if transcripts_dir else resolve_archive_transcripts_dir(env=eff_env, create=False)
    ev_dir = eval_runs_dir.expanduser() if eval_runs_dir else (ec.resolve_cache_dir(env=eff_env) / "eval-runs")

    # Prepare exclusive 0700 work directory outside repo & data-source trees
    forbidden_roots = ec._build_forbidden_roots(tr_dir, ev_dir, env=eff_env)
    out_dir = ec._prepare_exclusive_output_dir(work_dir, forbidden_roots)
    try:
        local_payload = ec.collect_local(
            host=norm_host,
            days=max(1, (until_dt.date() - local_since_dt.date()).days + 1),
            transcripts_dir=tr_dir,
            eval_runs_dir=ev_dir,
            include_eval_runs=include_eval_runs,
            no_agent_sessions=no_agent_sessions,
            exclude_patterns=exclude_patterns,
            archive_patterns=archive_patterns,
            since_ts=local_since_iso,
            until_ts=until_iso,
            known_hotwords=personal_table.terms,
            include_review_events=True,
            env=eff_env,
        )

        hosts_data: list[dict[str, Any]] = [local_payload]
        remote_windows: dict[str, tuple[datetime.datetime, datetime.datetime]] = {}
        seen_hosts = {norm_host}
        for mp in merge_json_paths:
            raw_remote = _load_json_non_symlink(Path(mp))
            if not isinstance(raw_remote, dict):
                raise rs.ReviewStateError(f"remote merge payload must be a JSON object: {mp}")
            r_host = rs.normalize_host_label(str(raw_remote.get("host") or ""))
            if not r_host or r_host in seen_hosts:
                raise rs.ReviewStateError(f"missing or duplicate host label {r_host!r} in {mp}")
            r_win = raw_remote.get("window")
            if not isinstance(r_win, dict):
                raise rs.ReviewStateError(f"remote merge payload missing 'window' object: {mp}")
            r_since_raw = r_win.get("since_ts") or r_win.get("from_ts") or r_win.get("start_ymd")
            r_until_raw = r_win.get("until_ts") or r_win.get("to_ts") or r_win.get("end_ymd")
            r_since_dt, _ = ec.parse_utc_timestamp(r_since_raw, is_end=False)
            r_until_dt, _ = ec.parse_utc_timestamp(r_until_raw, is_end=True)
            if r_since_dt is None or r_until_dt is None or r_since_dt > r_until_dt:
                raise rs.ReviewStateError(f"remote merge payload has invalid window bounds: {mp}")
            r_since_dt = r_since_dt.replace(microsecond=0)
            r_until_dt = r_until_dt.replace(microsecond=0)
            for src_name in ("transcripts", "agy", "codex", "claude"):
                blk = raw_remote.get(src_name)
                if blk is not None:
                    if not isinstance(blk, dict):
                        raise rs.ReviewStateError(f"remote merge payload {mp} has non-object {src_name!r} block")
                    revs = blk.get("review_events")
                    if revs is not None and not isinstance(revs, list):
                        raise rs.ReviewStateError(f"remote merge payload {mp} has non-list {src_name}.review_events")
            seen_hosts.add(r_host)
            remote_windows[r_host] = (r_since_dt, r_until_dt)
            hosts_data.append({**raw_remote, "host": r_host})

        def _required_since_for(ckey: str) -> datetime.datetime:
            if override_dt is not None:
                return override_dt
            cur_iso = cursors.get(ckey)
            cur_dt = rs.parse_iso_utc(cur_iso) if cur_iso else None
            if cur_dt is not None:
                return cur_dt - datetime.timedelta(hours=rs.CURSOR_OVERLAP_HOURS)
            return until_dt - datetime.timedelta(days=rs.DEFAULT_COLD_RESCAN_DAYS)

        def _filter_source_events(
            evs: list[dict[str, Any]],
            s_bound: datetime.datetime,
            u_bound: datetime.datetime,
        ) -> list[dict[str, Any]]:
            kept_evs: list[dict[str, Any]] = []
            s_bound_ymd = s_bound.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")
            u_bound_ymd = u_bound.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")
            for ev in evs:
                if not isinstance(ev, dict):
                    continue
                if ev.get("readonly_context"):
                    kept_evs.append(ev)
                    continue
                ev_dt, ev_prec = ec.parse_utc_timestamp(ev.get("ts_iso"))
                if ev_dt is not None and str(ev.get("ts_precision") or ev_prec) == "exact":
                    if s_bound <= ev_dt <= u_bound:
                        kept_evs.append(ev)
                else:
                    ymd = str(ev.get("ymd") or "")
                    if s_bound_ymd <= ymd <= u_bound_ymd:
                        kept_evs.append(ev)
            return kept_evs

        # Collect per-source status, validate remote coverage windows, filter events, & draft cursors
        sources_status: dict[str, dict[str, Any]] = {}
        proposed_cursors: dict[str, str] = {}
        sources_covered: list[str] = []
        sources_incomplete: list[str] = []

        for hd in hosts_data:
            h = rs.normalize_host_label(str(hd.get("host") or "local"))
            is_remote = h in remote_windows
            r_since_dt, r_until_dt = remote_windows.get(h, (local_since_dt, until_dt))
            eff_until_dt = min(r_until_dt, until_dt) if is_remote else until_dt
            eff_until_iso = rs.format_iso_utc(eff_until_dt)
            src_map = hd.get("sources") or {}
            for src_name in ("transcripts", "agy", "codex", "claude"):
                block = hd.get(src_name)
                block_dict = dict(block) if isinstance(block, dict) else {}
                meta = src_map.get(src_name) or {}
                status = str(meta.get("status") or block_dict.get("status") or ("ok" if block_dict.get("exists", False) else "absent"))
                ckey = rs.make_cursor_key(h, src_name)
                req_since_dt = source_since_map.get(ckey) if not is_remote else _required_since_for(ckey)
                if req_since_dt is None:
                    req_since_dt = _required_since_for(ckey)

                err_msg = str(meta.get("error") or block_dict.get("error") or "")
                window_gap = is_remote and status == "ok" and r_since_dt > req_since_dt
                missing_review_events = (
                    is_remote
                    and status == "ok"
                    and not isinstance(block_dict.get("review_events"), list)
                )
                if window_gap and not err_msg:
                    err_msg = f"remote_window_gap: covered from {rs.format_iso_utc(r_since_dt)} > required {rs.format_iso_utc(req_since_dt)}"
                elif missing_review_events and not err_msg:
                    err_msg = "remote_missing_review_events: remote source payload lacks 'review_events' list"

                sources_status[ckey] = {
                    "host": h,
                    "source": src_name,
                    "status": status,
                    "latest_ts": meta.get("latest_ts") or block_dict.get("latest_ts"),
                    "error": err_msg,
                }
                if status == "ok":
                    if window_gap or missing_review_events:
                        sources_incomplete.append(ckey)
                    else:
                        proposed_cursors[ckey] = eff_until_iso
                        sources_covered.append(ckey)
                elif status == "error":
                    sources_incomplete.append(ckey)

                if isinstance(block_dict.get("review_events"), list):
                    block_dict["review_events"] = _filter_source_events(
                        block_dict["review_events"], req_since_dt, eff_until_dt
                    )
                    hd[src_name] = block_dict

        logical_events, readonly_by_session, dedup_stats = deduplicate_and_align_events(
            hosts_data,
            personal_table=personal_table,
            seen_events=state.get("seen_events") or {},
        )

        batches, turn_assistant_index = build_b1_batches(
            logical_events,
            readonly_by_session,
            min_chars=batch_min_chars,
            target_chars=batch_target_chars,
            max_chars=batch_max_chars,
        )

        # Collect seen_events delta for all in-window logical events
        seen_events_delta: dict[str, list[str]] = {}
        seen_sets: dict[str, set[str]] = {}
        for ev in logical_events:
            for ymd, eh in ev.get("event_hashes") or []:
                if ymd and eh:
                    seen_sets.setdefault(ymd, set()).add(eh)
        for ymd, hs in sorted(seen_sets.items()):
            seen_events_delta[ymd] = sorted(hs)

        # Write private 0600 batch files & indices into exclusive work_dir
        batch_meta_list: list[dict[str, Any]] = []
        event_to_batch: dict[str, str] = {}
        for b in batches:
            bid = b["batch_id"]
            txt_path = out_dir / f"{bid}.txt"
            json_path = out_dir / f"{bid}.json"
            ec._write_private_exclusive(txt_path, b["text"])
            batch_json = {k: v for k, v in b.items() if k != "text"}
            batch_json["text_file"] = str(txt_path)
            ec._write_private_exclusive(json_path, json.dumps(batch_json, ensure_ascii=False, indent=2) + "\n")
            for eid in b["event_ids"]:
                event_to_batch[eid] = bid
            batch_meta_list.append({
                **batch_json,
                "json_file": str(json_path),
            })

        events_index: dict[str, dict[str, Any]] = {}
        for ev in logical_events:
            eid = ev["event_id"]
            events_index[eid] = {
                **ev,
                "batch_id": event_to_batch.get(eid, ""),
            }

        events_index_path = out_dir / "events_index.json"
        readonly_index_path = out_dir / "readonly_context.json"
        turn_index_path = out_dir / "turn_assistant_index.json"
        manifest_path = out_dir / "manifest.json"

        ec._write_private_exclusive(events_index_path, json.dumps(events_index, ensure_ascii=False) + "\n")
        ec._write_private_exclusive(readonly_index_path, json.dumps(readonly_by_session, ensure_ascii=False) + "\n")
        ec._write_private_exclusive(turn_index_path, json.dumps(turn_assistant_index, ensure_ascii=False) + "\n")

        local_has_error = any(ck.startswith(f"{norm_host}:") for ck in sources_incomplete)
        all_local_sources_cold_span = bool(source_since_map) and all(
            (until_dt - s_dt) >= datetime.timedelta(days=rs.DEFAULT_COLD_RESCAN_DAYS)
            for s_dt in source_since_map.values()
        )
        reset_corrupt_cold_rescan = bool(
            reset_corrupt
            and all_local_sources_cold_span
            and not local_has_error
        )

        manifest = {
            "schema_version": 1,
            "prepared_at": rs.format_iso_utc(rs.utc_now()),
            "work_dir": str(out_dir),
            "reset_corrupt_cold_rescan": reset_corrupt_cold_rescan,
            "events_index_file": str(events_index_path),
            "readonly_context_file": str(readonly_index_path),
            "turn_assistant_index_file": str(turn_index_path),
            "window": {
                "from_ts": local_since_iso,
                "to_ts": until_iso,
                "hosts": sorted(seen_hosts),
                "sources_covered": sorted(sources_covered),
                "sources_incomplete": sorted(sources_incomplete),
            },
            "sources_status": sources_status,
            "proposed_cursors": proposed_cursors,
            "seen_events_delta": seen_events_delta,
            "dedup_stats": dedup_stats,
            "batch_count": len(batch_meta_list),
            "event_count": len(logical_events),
            "batches": batch_meta_list,
        }
        ec._write_private_exclusive(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise

    return {
        "ok": True,
        "work_dir": str(out_dir),
        "manifest_file": str(manifest_path),
        "batch_count": len(batch_meta_list),
        "event_count": len(logical_events),
        "sources_covered": sorted(sources_covered),
        "sources_incomplete": sorted(sources_incomplete),
        "dedup_stats": dedup_stats,
    }


# ---------------------------------------------------------------------------
# Subcommand 1b: expand-turns (Phase-2 on-demand assistant lookup, turn_id-deduped)
# ---------------------------------------------------------------------------

def run_expand_turns(work_dir: Path, turn_ids: Sequence[str]) -> dict[str, Any]:
    idx_path = work_dir.expanduser() / "turn_assistant_index.json"
    idx_data = _load_json_non_symlink(idx_path)
    if not isinstance(idx_data, dict):
        raise rs.ReviewStateError(f"invalid turn_assistant_index.json: {idx_path}")
    expanded: list[dict[str, Any]] = []
    missing: list[str] = []
    seen_tids: set[str] = set()
    for tid in turn_ids:
        t = tid.strip()
        if not t or t in seen_tids:
            continue
        seen_tids.add(t)
        if t in idx_data:
            expanded.append(idx_data[t])
        else:
            missing.append(t)
    return {"ok": True, "expanded": expanded, "missing": missing}


# ---------------------------------------------------------------------------
# Subcommand 2: verify
# ---------------------------------------------------------------------------

def _iter_transcript_pairs(ev: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return per-transcript ``(draft, final)`` pairs without cross-segment concatenation."""
    pairs = ev.get("transcript_pairs")
    if isinstance(pairs, list) and pairs:
        return [p for p in pairs if isinstance(p, dict)]
    draft = str(ev.get("draft") or "")
    final = str(ev.get("final") or "")
    if draft or final:
        return [{"draft": draft, "final": final}]
    return []


def _scan_all_revert_refs(
    canonical: str,
    wrong: str,
    all_events_index: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Scan the FULL events_index for user_revert counter-evidence on ``(canonical, wrong)``."""
    w_low = wrong.lower()
    c_low = canonical.lower()
    revert_refs: list[str] = []
    for ev in all_events_index.values():
        if not ev.get("user_revert"):
            continue
        for rw, rr in ev.get("revert_diffs") or []:
            c_hit = (
                rw.lower() == c_low
                or _verbatim_in_text(canonical, rw)
                or (len(rw) >= 2 and _verbatim_in_text(rw, canonical))
            )
            w_hit = (
                rr.lower() == w_low
                or _verbatim_in_text(wrong, rr)
                or (len(rr) >= 2 and _verbatim_in_text(rr, wrong))
            )
            if c_hit and w_hit:
                ref = str(ev.get("evidence_ref") or "")
                if ref and ref not in revert_refs:
                    revert_refs.append(ref)
    return revert_refs[: rs.WATCHLIST_MAX_REVERT_REFS]


def _pair_replaces_wrong_with_canonical(wrong: str, canonical: str, draft: str, final: str) -> bool:
    """Return True iff ``(draft, final)`` genuinely replaced ``wrong`` with ``canonical``.

    When token-level alignment diffs exist, requires both sides to match the SAME replacement span
    (preventing cross-pairing two unrelated edits in one sentence or punctuation-only co-occurrence).
    """
    if not (draft and final and draft != final):
        return False
    if not (_verbatim_in_text(wrong, draft) and _verbatim_in_text(canonical, final)):
        return False
    diffs = ec.extract_alignment_diffs(draft, final)
    if diffs:
        w_low = wrong.lower()
        c_low = canonical.lower()
        def _seg_hits(seg: str, target: str, target_low: str) -> bool:
            if seg.lower() == target_low or _verbatim_in_text(target, seg):
                return True
            if len(seg) >= 2 and _verbatim_in_text(seg, target):
                return True
            return len(seg) == 1 and "\u4e00" <= seg <= "\u9fff" and seg in target

        for w_seg, c_seg, _ in diffs:
            if max(len(w_seg), len(c_seg)) < 2:
                continue
            if _seg_hits(w_seg, wrong, w_low) and _seg_hits(c_seg, canonical, c_low):
                return True
        return False
    # Single-CJK-char replacements are skipped by extract_alignment_diffs; allow only clean disappearance/appearance
    return not _verbatim_in_text(wrong, final) and not _verbatim_in_text(canonical, draft)


def _verify_alias_correction_chain(
    wrong: str,
    canonical: str,
    cited_events: Sequence[Mapping[str, Any]],
    all_events_by_session: Mapping[str, list[dict[str, Any]]],
    all_events_index: Mapping[str, Mapping[str, Any]],
    existing_aliases: Mapping[str, set[str]],
) -> tuple[list[dict[str, Any]], list[str], str, bool]:
    """Verify ``wrong`` and ``canonical`` appear verbatim on opposite sides of the same correction chain.

    Returns ``(verified_events, revert_refs, reject_reason, chain_b_matched)``.
    """
    w_low = wrong.lower()
    c_low = canonical.lower()
    existing_al_set = existing_aliases.get(c_low, set())

    verified_events: list[dict[str, Any]] = []
    only_existing_alias_hit = False
    chain_b_matched = False
    revert_refs = _scan_all_revert_refs(canonical, wrong, all_events_index)

    for ev in cited_events:
        ev_matched = False

        # Chain A: single transcript pair with genuine replacement of wrong -> canonical
        for pair in _iter_transcript_pairs(ev):
            draft = str(pair.get("draft") or "")
            final = str(pair.get("final") or "")
            if _pair_replaces_wrong_with_canonical(wrong, canonical, draft, final):
                if w_low in existing_al_set:
                    only_existing_alias_hit = True
                else:
                    ev_matched = True

        # Chain B: user self-correction within the same turn or immediately preceding turn in same session
        # Checked independently so single-day user_correction bypass is granted ONLY on genuine Chain B hits!
        user_txt = str(ev.get("submitted_user") or ev.get("text") or "")
        ev_chain_b = False
        if ev.get("user_correction_signals") and user_txt:
            if _verbatim_in_text(wrong, user_txt) and _verbatim_in_text(canonical, user_txt):
                ev_chain_b = True
            else:
                sess_evs = all_events_by_session.get(str(ev.get("session_id") or ""), [])
                cur_seq = int(ev.get("turn_seq") or 0)
                prev_evs = [pe for pe in sess_evs if int(pe.get("turn_seq") or 0) == cur_seq - 1]
                for pe in prev_evs:
                    pe_txt = str(pe.get("submitted_user") or pe.get("text") or "")
                    if _verbatim_in_text(wrong, pe_txt) and _verbatim_in_text(canonical, user_txt):
                        ev_chain_b = True
                        break
        if ev_chain_b:
            ev_matched = True
            chain_b_matched = True

        # Chain C: user misheard form + assistant echo alignment confirming canonical
        asst_txt = str(ev.get("last_assistant_reply") or "")
        if (
            not ev_matched
            and ev.get("assistant_echo_signals")
            and user_txt
            and asst_txt
            and _verbatim_in_text(wrong, user_txt)
            and _verbatim_in_text(canonical, asst_txt)
        ):
            ev_matched = True

        if ev_matched:
            verified_events.append(dict(ev))

    if verified_events:
        return verified_events, revert_refs, "", chain_b_matched
    if only_existing_alias_hit:
        return [], revert_refs, "existing_alias_self_excitation", False
    return [], revert_refs, "alias_correction_chain_not_verified", False


def _effective_vote_stats(
    verified_events: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str], list[str], set[str], list[str], int]:
    """Compute days/hosts/sources/sessions/evidence_refs/independent_events from verified events ONLY.

    Caps ``uncertain_match=True`` transcripts so they never double-count with a same-host session
    turn on the same day or within the ``[-2m, +10m]`` window (including across UTC midnight).
    """
    session_evs = [ev for ev in verified_events if ev.get("event_kind") != "transcript"]

    def _is_shadowed_uncertain_transcript(ev: Mapping[str, Any]) -> bool:
        if not ev.get("uncertain_match") or ev.get("event_kind") != "transcript":
            return False
        ev_host = str(ev.get("host") or "")
        ev_ymd = str(ev.get("ymd") or "")
        ev_dt, ev_prec = ec.parse_utc_timestamp(ev.get("ts_iso"))
        ev_exact = ev_dt is not None and str(ev.get("ts_precision") or ev_prec) == "exact"
        for sev in session_evs:
            if str(sev.get("host") or "") != ev_host:
                continue
            if ev_ymd and str(sev.get("ymd") or "") == ev_ymd:
                return True
            if ev_exact:
                s_dt, s_prec = ec.parse_utc_timestamp(sev.get("ts_iso"))
                if s_dt is not None and str(sev.get("ts_precision") or s_prec) == "exact":
                    delta = (s_dt - ev_dt).total_seconds()
                    if -TIER2_BEFORE_SECS <= delta <= TIER2_AFTER_SECS:
                        return True
        return False

    counted_evs = [ev for ev in verified_events if not _is_shadowed_uncertain_transcript(ev)]
    stats_evs = counted_evs or list(verified_events)
    days = sorted({str(ev["ymd"]) for ev in stats_evs if ev.get("ymd")})
    hosts = sorted({h for ev in stats_evs for h in (ev.get("hosts") or ([ev["host"]] if ev.get("host") else []))})
    sources = sorted({s for ev in stats_evs for s in (ev.get("sources") or ([ev["source"]] if ev.get("source") else []))})
    sessions = {str(ev.get("session_id") or "") for ev in counted_evs if ev.get("session_id")}
    ev_refs = list(dict.fromkeys(str(ev["evidence_ref"]) for ev in stats_evs if ev.get("evidence_ref")))[
        : rs.WATCHLIST_MAX_EVIDENCE_REFS
    ]
    independent = max(len(counted_evs), len(days), 1) if verified_events else 1
    return days, hosts, sources, sessions, ev_refs, independent


def run_verify(
    *,
    manifest_path: Path,
    candidate_paths: Sequence[Path],
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    out_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)
    review_path = rs.resolve_review_state_path(eff_env)

    manifest = _load_json_non_symlink(manifest_path)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("batches"), list):
        raise rs.ReviewStateError(f"invalid manifest file: {manifest_path}")
    events_index = _load_json_non_symlink(Path(manifest["events_index_file"]))
    if not isinstance(events_index, dict):
        raise rs.ReviewStateError("invalid events_index.json")

    personal_table, suppress_table, raw_aliases_by_term = _load_personal_and_suppress_strict(
        p_path, s_path, env=eff_env
    )
    old_p_bytes_for_guard = _read_optional_regular_bytes(p_path)
    old_p_text_for_guard, _, _ = _decode_or_empty(old_p_bytes_for_guard, p_path)
    keep_lows, _ = _extract_personal_line_comments(old_p_text_for_guard)
    pinned_lows = {e.term.lower() for e in personal_table.entries if e.pinned}

    # Read term_first_known for dormant-removal age guardrail (allow reset_corrupt recovery flow)
    state_for_guard, _ = rs.load_review_state(
        review_path,
        reset_corrupt=bool(manifest.get("reset_corrupt_cold_rescan")),
    )
    tfk_map = state_for_guard.get("term_first_known") or {}
    win_to_dt, _ = ec.parse_utc_timestamp((manifest.get("window") or {}).get("to_ts"))
    ref_date = win_to_dt.date() if win_to_dt is not None else rs.utc_now().date()

    existing_aliases = _existing_alias_lookup(personal_table)
    accepted_aliases_by_canon: dict[str, set[str]] = {k: set(v) for k, v in existing_aliases.items()}
    all_personal_lows = {e.term.lower() for e in personal_table.entries}
    all_alias_owners: dict[str, set[str]] = {}
    for e in personal_table.entries:
        for al in (*e.aliases, *raw_aliases_by_term.get(e.term.lower(), ())):
            all_alias_owners.setdefault(al.lower(), set()).add(e.term.lower())

    events_by_session: dict[str, list[dict[str, Any]]] = {}
    for ev in events_index.values():
        events_by_session.setdefault(str(ev.get("session_id") or ""), []).append(ev)
    ro_file = manifest.get("readonly_context_file")
    if isinstance(ro_file, str) and Path(ro_file).is_file():
        ro_map = _load_json_non_symlink(Path(ro_file))
        if isinstance(ro_map, dict):
            for sid, ro_list in ro_map.items():
                if isinstance(ro_list, list):
                    events_by_session.setdefault(str(sid), []).extend(
                        r for r in ro_list if isinstance(r, dict)
                    )

    raw_candidates: list[tuple[str, dict[str, Any]]] = []
    completed_batches: set[str] = set()
    for cp in candidate_paths:
        payload = _load_json_non_symlink(cp)
        if isinstance(payload, list):
            for c in payload:
                if isinstance(c, dict):
                    raw_candidates.append(("", c))
        elif isinstance(payload, dict):
            rs._assert_no_freetext_keys(payload, f"candidates payload ({cp})")
            bid = str(payload.get("batch_id") or "").strip()
            if bid:
                completed_batches.add(bid)
            for bdone in payload.get("batches_completed") or []:
                if isinstance(bdone, str) and bdone.strip():
                    completed_batches.add(bdone.strip())
            cands = payload.get("candidates")
            if not isinstance(cands, list):
                raise rs.ReviewStateError(f"candidates file missing 'candidates' list: {cp}")
            for c in cands:
                if isinstance(c, dict):
                    raw_candidates.append((bid, c))
        else:
            raise rs.ReviewStateError(f"invalid candidates JSON structure: {cp}")

    # Determine which batches & sources completed verification
    manifest_batches = {b["batch_id"]: b for b in manifest.get("batches") or []}
    if manifest_batches:
        unverified_batches = sorted(set(manifest_batches) - completed_batches)
    else:
        unverified_batches = []

    sources_status = manifest.get("sources_status") or {}
    proposed_cursors = manifest.get("proposed_cursors") or {}
    verified_cursors: dict[str, str] = {}
    for ckey, c_ts in proposed_cursors.items():
        if (sources_status.get(ckey) or {}).get("status") != "ok":
            continue
        touching = [bid for bid, bm in manifest_batches.items() if ckey in (bm.get("touched_sources") or [])]
        if all(bid in completed_batches for bid in touching):
            verified_cursors[ckey] = c_ts

    proposal_items: list[dict[str, Any]] = []
    watchlist_updates: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []

    # Track intra-batch alias collisions so two candidates don't claim the same wrong form
    pending_alias_claims: dict[str, str] = {}

    for src_batch_id, cand in raw_candidates:
        def _reject(reason_code: str) -> None:
            rejected_candidates.append({
                "op": cand.get("op"),
                "canonical": cand.get("canonical"),
                "wrong": cand.get("wrong", ""),
                "reason": reason_code,
            })

        # 1. Privacy red line: reject free-text reason fields
        if any(k in cand and cand[k] not in (None, "", []) for k in rs._FORBIDDEN_FREETEXT_KEYS):
            _reject("forbidden_freetext_reason")
            continue

        op = cand.get("op")
        if not isinstance(op, str) or op not in rs.ALLOWED_OPS:
            _reject("invalid_op")
            continue

        rcodes = cand.get("reason_codes")
        if (
            not isinstance(rcodes, list)
            or not rcodes
            or any(not isinstance(c, str) or c not in rs.ALLOWED_REASON_CODES for c in rcodes)
        ):
            _reject("invalid_reason_codes")
            continue
        clean_rcodes = list(dict.fromkeys(rcodes))

        tier_hint = str(cand.get("tier_hint") or "")
        if tier_hint not in rs.ALLOWED_TIER_HINTS:
            _reject("invalid_tier_hint")
            continue

        raw_canon = cand.get("canonical")
        if not isinstance(raw_canon, str):
            _reject("invalid_canonical")
            continue
        try:
            canonical = hw.validate_hotword_term(raw_canon)
        except ValueError:
            _reject("invalid_canonical_morphology")
            continue
        canon_low = canonical.lower()

        wrong = ""
        if op in ("add_alias", "remove_alias"):
            raw_wrong = cand.get("wrong")
            if not isinstance(raw_wrong, str):
                _reject("invalid_wrong")
                continue
            try:
                wrong = hw.validate_hotword_alias(raw_wrong)
            except ValueError:
                _reject("invalid_wrong_morphology")
                continue
            if wrong.lower() == canon_low:
                _reject("self_referential_alias")
                continue

        # 2. suppress.txt conflict check
        if op == "add_term" and suppress_table.is_whole_suppressed(canonical):
            _reject("suppressed_whole_term")
            continue
        if op == "add_alias" and (
            suppress_table.is_whole_suppressed(canonical)
            or suppress_table.is_alias_suppressed(canonical, wrong)
        ):
            _reject("suppressed_alias")
            continue

        # 3. Write-side zero-collision, 2-char red line & cumulative intra-batch 5-alias cap
        if op == "add_alias":
            w_low = wrong.lower()
            if len(wrong) <= 2:
                _reject("two_char_alias_rejected")
                continue
            if w_low in (all_personal_lows - {canon_low}):
                _reject("alias_collides_with_canonical")
                continue
            owners = all_alias_owners.get(w_low, set()) - {canon_low}
            if owners:
                _reject("alias_claimed_by_other_entry")
                continue
            if w_low in pending_alias_claims and pending_alias_claims[w_low] != canon_low:
                _reject("alias_claimed_by_other_candidate")
                continue
            existing_for_canon = set(accepted_aliases_by_canon.get(canon_low, set()))
            if w_low not in existing_for_canon and len(existing_for_canon) >= hw.MAX_HOTWORD_ALIASES:
                _reject("alias_limit_exceeded")
                continue
            try:
                _, w_warns = hw.validate_hotword_aliases(
                    canonical,
                    (*existing_for_canon, wrong) if w_low not in existing_for_canon else tuple(existing_for_canon),
                    existing_canonical_lows=(all_personal_lows - {canon_low}),
                )
            except ValueError:
                _reject("alias_write_side_error")
                continue
            if w_warns:
                _reject("alias_write_side_warning")
                continue

        # 4. Cited events & verbatim existence hard check
        cited_ids_raw = cand.get("cited_event_ids") or []
        if not isinstance(cited_ids_raw, list) or any(not isinstance(x, str) for x in cited_ids_raw):
            _reject("invalid_cited_event_ids")
            continue

        cited_events: list[dict[str, Any]] = []
        bad_cite = False
        for cid in dict.fromkeys(cited_ids_raw):
            ev = events_index.get(cid)
            if ev is None:
                bad_cite = True
                break
            if src_batch_id and ev.get("batch_id") and ev["batch_id"] != src_batch_id:
                bad_cite = True
                break
            cited_events.append(ev)
        if bad_cite:
            _reject("unknown_or_cross_batch_event_id")
            continue

        if op in ("add_term", "add_alias"):
            if not cited_events:
                _reject("missing_cited_event_ids")
                continue

        verified_events: list[dict[str, Any]] = list(cited_events)
        revert_refs: list[str] = []
        alias_chain_b_matched = False

        if op == "add_term":
            # Canonical MUST appear verbatim in pure user text (submitted_user or final), NOT solely assistant reply!
            user_hit_events = [
                ev
                for ev in cited_events
                if _verbatim_in_text(canonical, str(ev.get("submitted_user") or ""))
                or _verbatim_in_text(canonical, str(ev.get("final") or ""))
                or _verbatim_in_text(canonical, str(ev.get("text") or ""))
            ]
            if not user_hit_events:
                _reject("canonical_not_verbatim_in_user_text")
                continue
            if canon_low in all_alias_owners and (all_alias_owners[canon_low] - {canon_low}):
                _reject("canonical_collides_with_existing_alias")
                continue
            verified_events = user_hit_events

        elif op == "add_alias":
            matched_events, revert_refs, chain_err, alias_chain_b_matched = _verify_alias_correction_chain(
                wrong, canonical, cited_events, events_by_session, events_index, existing_aliases
            )
            if not matched_events:
                _reject(chain_err)
                continue
            verified_events = matched_events
            pending_alias_claims[wrong.lower()] = canon_low

        elif op in ("remove_term", "pin", "unpin", "reposition"):
            if canon_low not in all_personal_lows:
                _reject("target_term_not_in_personal")
                continue
            # Three anti-false-kill guardrails on dormant removals/repositions
            if op in ("remove_term", "reposition") and "budget_pressure_dormant" in clean_rcodes:
                if canon_low in keep_lows:
                    _reject("protected_by_inline_keep")
                    continue
                fk = tfk_map.get(canon_low)
                age_days = (
                    (ref_date - datetime.date.fromisoformat(fk)).days
                    if isinstance(fk, str) and rs._is_valid_ymd(fk)
                    else None
                )
                if age_days is None or age_days < 60:
                    _reject("protected_by_new_term_age")
                    continue
                if op == "remove_term" and canon_low in pinned_lows:
                    _reject("pinned_term_cannot_auto_remove")
                    continue

        elif op == "remove_alias":
            if canon_low not in existing_aliases or wrong.lower() not in existing_aliases[canon_low]:
                _reject("target_alias_not_in_personal")
                continue

        days, hosts, sources, sessions, ev_refs, independent_events = _effective_vote_stats(verified_events)

        # Deterministic signal derivation: AI cannot self-declare user_correction to bypass 2-day gate.
        # For add_alias, single-day user_correction bypass is granted ONLY for genuine Chain B hits!
        has_verified_user_corr = (
            alias_chain_b_matched
            if op == "add_alias"
            else any(bool(ev.get("user_correction_signals")) for ev in verified_events)
        )
        if op in ("add_term", "add_alias") and "user_correction" in clean_rcodes and not has_verified_user_corr:
            clean_rcodes = [c for c in clean_rcodes if c != "user_correction"]
            if not clean_rcodes:
                clean_rcodes = ["draft_final_diff" if op == "add_alias" else "semantic_domain_term"]

        has_verified_draft_final_diff = any(
            any(
                str(p.get("draft") or "")
                and str(p.get("final") or "")
                and str(p.get("draft")) != str(p.get("final"))
                and _verbatim_in_text(canonical, str(p.get("final")))
                for p in _iter_transcript_pairs(ev)
            )
            for ev in verified_events
        )
        if op == "add_term" and "draft_final_diff" in clean_rcodes and not has_verified_draft_final_diff:
            clean_rcodes = [c for c in clean_rcodes if c != "draft_final_diff"]
            if not clean_rcodes:
                clean_rcodes = ["semantic_domain_term"]

        if len(days) >= 2 and "multi_day" not in clean_rcodes:
            clean_rcodes.append("multi_day")
        if len(hosts) >= 2 and "cross_host" not in clean_rcodes:
            clean_rcodes.append("cross_host")
        if revert_refs and "user_revert" not in clean_rcodes:
            clean_rcodes.append("user_revert")

        # 5. Route strong items to proposal_items vs weak / counter-evidenced items to watchlist_updates
        is_alias_strong = (
            op == "add_alias"
            and not revert_refs
            and (len(days) >= 2 or has_verified_user_corr)
        )
        is_term_strong = (
            op == "add_term"
            and (
                len(days) >= 2
                or len(sessions) >= 2
                or has_verified_user_corr
                or has_verified_draft_final_diff
            )
        )

        record_common = {
            "op": op,
            "canonical": canonical,
            "wrong": wrong,
            "tier_hint": tier_hint or ("aliased" if op == "add_alias" else "plain"),
            "reason_codes": clean_rcodes,
            "days": days,
            "hosts": hosts,
            "sources": sources,
            "evidence_refs": ev_refs,
            "revert_refs": revert_refs,
            "independent_events": independent_events,
        }

        if op == "add_alias" and not is_alias_strong:
            watchlist_updates.append({"kind": "alias", **record_common})
        elif op == "add_term" and not is_term_strong:
            watchlist_updates.append({"kind": "term", **record_common})
        else:
            if op == "add_alias":
                accepted_aliases_by_canon.setdefault(canon_low, set()).add(wrong.lower())
            proposal_items.append(record_common)

    # 6. Compute exact 6-provider projection diff via validate_hotwords.py on accepted proposal_items
    _, _, val_res = _preview_ops_against_disk(p_path, s_path, proposal_items)
    removed_terms_low = {
        str(it.get("canonical") or "").lower() for it in proposal_items if it.get("op") == "remove_term"
    }
    dormant_rec, dormant_reasons = _check_dormant_trigger(val_res, removed_terms_low=removed_terms_low)

    verified_delta = {
        "schema_version": 1,
        "verified_at": rs.format_iso_utc(rs.utc_now()),
        "manifest_file": str(manifest_path),
        "reset_corrupt_cold_rescan": bool(manifest.get("reset_corrupt_cold_rescan")),
        "ok": bool(val_res.get("ok")) and len(unverified_batches) == 0,
        "projection_ok": bool(val_res.get("ok")),
        "unverified_batches": unverified_batches,
        "completed_batches": sorted(completed_batches),
        "window": manifest.get("window") or {},
        "verified_cursors": verified_cursors,
        "seen_events_delta": manifest.get("seen_events_delta") or {},
        "proposal_items": proposal_items,
        "watchlist_updates": watchlist_updates,
        "rejected_candidates": rejected_candidates,
        "validation": val_res,
        "dormant_scan_recommended": dormant_rec,
        "dormant_trigger_reasons": dormant_reasons,
    }

    target_out = out_path.expanduser() if out_path else (Path(manifest["work_dir"]) / "verified_delta.json")
    if target_out.is_symlink():
        raise rs.ReviewStateError(f"refusing symlink verified output: {target_out}")
    if out_path is not None:
        tr_forb = resolve_archive_transcripts_dir(env=eff_env, create=False)
        ev_forb = ec.resolve_cache_dir(env=eff_env) / "eval-runs"
        forb_roots = ec._build_forbidden_roots(tr_forb, ev_forb, env=eff_env)
        ec._assert_outside_forbidden(Path(os.path.realpath(str(target_out))), forb_roots)
    target_out.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp_out = target_out.parent / f".{target_out.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    try:
        ec._write_private_exclusive(tmp_out, json.dumps(verified_delta, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_out, target_out)
    except Exception:
        try:
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "ok": verified_delta["ok"],
        "verified_file": str(target_out),
        "proposal_count": len(proposal_items),
        "watchlist_update_count": len(watchlist_updates),
        "rejected_count": len(rejected_candidates),
        "unverified_batches": unverified_batches,
        "verified_sources": sorted(verified_cursors.keys()),
        "projection_ok": verified_delta["projection_ok"],
        "dormant_scan_recommended": dormant_rec,
    }


# ---------------------------------------------------------------------------
# Shared Commit / Lock / Half-Write Helpers
# ---------------------------------------------------------------------------

def _validate_verified_delta_for_commit(vdata: Any, verified_path: Path) -> dict[str, Any]:
    if not isinstance(vdata, dict):
        raise rs.ReviewStateError(f"invalid verified_delta.json: {verified_path}")
    if vdata.get("unverified_batches"):
        raise rs.ReviewStateError(
            f"refusing commit with unverified batches: {vdata['unverified_batches']}"
        )
    if vdata.get("ok") is not True or vdata.get("projection_ok") is not True:
        raise rs.ReviewStateError(
            f"refusing commit with failed verified_delta (ok={vdata.get('ok')!r}, "
            f"projection_ok={vdata.get('projection_ok')!r}): {verified_path}"
        )
    return vdata


def _load_review_state_for_commit(
    review_path: Path,
    *,
    reset_corrupt: bool,
    cold_rescan_ok: bool,
    now: datetime.datetime,
) -> tuple[dict[str, Any], bool]:
    """Load review state for write paths; ``--reset-corrupt`` requires a full 30-day cold-rescan verified_delta."""
    try:
        return rs.load_review_state(review_path, reset_corrupt=False, now=now)
    except rs.ReviewStateCorruptError:
        if not reset_corrupt:
            raise
        if not cold_rescan_ok:
            raise rs.ReviewStateCorruptError(
                "refusing --reset-corrupt commit without a full 30-day cold-rescan verified_delta "
                "(re-run prepare --reset-corrupt -> verify first)"
            ) from None
        return rs.empty_review_state(now=now), True


def _same_dir_inode(dir_a: Path, dir_b: Path) -> bool:
    try:
        ra = os.path.realpath(str(dir_a))
        rb = os.path.realpath(str(dir_b))
        if ra == rb:
            return True
        sa = os.stat(ra)
        sb = os.stat(rb)
        return sa.st_dev == sb.st_dev and sa.st_ino == sb.st_ino
    except OSError:
        return False


def _bytes_match_expected_sha(data: bytes | None, expected: Any, *, allow_missing_as_empty: bool) -> bool:
    if expected is None or expected == "":
        return data is None
    if data is None:
        if not allow_missing_as_empty:
            return False
        return hashlib.sha256(b"").hexdigest() == str(expected)
    return hashlib.sha256(data).hexdigest() == str(expected)


def _item_apply_identity(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Full lock-time item identity including ``tier_hint`` so concurrent plain->pinned upgrades never slip through."""
    op, canon_low, wrong_low = rs._item_merge_key(item)
    return (op, canon_low, wrong_low, str(item.get("tier_hint") or ""))


def _filter_promoted_by_alias_cap(
    promoted: Sequence[dict[str, Any]],
    *,
    personal_table: hw.HotwordsTable,
    raw_aliases_by_term: Mapping[str, Sequence[str]],
    existing_pending: Mapping[str, Any] | None,
    incoming_proposals: Sequence[Mapping[str, Any]],
    suppress_table: hw.SuppressTable | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Enforce ``hw.MAX_HOTWORD_ALIASES`` (5) across personal + pending + incoming + watchlist promotions.

    Returns ``(kept_combined, overflow_incoming)`` where ``incoming_proposals`` have priority over
    ``promoted`` watchlist entries, and any ``incoming_proposals`` exceeding the 5-alias cap flow
    back into ``watchlist``.
    """
    _, alias_map, _ = rs._personal_alias_map(personal_table, raw_aliases_by_term)
    aliases_by_canon: dict[str, set[str]] = {k: set(v) for k, v in alias_map.items()}

    if existing_pending and isinstance(existing_pending.get("items"), list):
        for raw_it in existing_pending["items"]:
            rec_it, _ = rs.reconcile_proposal_item(
                raw_it, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
            )
            if rec_it is not None and str(rec_it.get("op") or "") == "add_alias":
                c_low = str(rec_it.get("canonical") or "").strip().lower()
                w_low = str(rec_it.get("wrong") or "").strip().lower()
                if c_low and w_low:
                    aliases_by_canon.setdefault(c_low, set()).add(w_low)

    kept: list[dict[str, Any]] = []
    overflow_incoming: list[dict[str, Any]] = []

    def _admit(it: Mapping[str, Any], *, is_incoming: bool) -> None:
        if str(it.get("op") or "") != "add_alias":
            kept.append(dict(it))
            return
        rec_it, _ = rs.reconcile_proposal_item(
            it, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
        )
        if rec_it is None:
            return
        c_low = str(rec_it.get("canonical") or "").strip().lower()
        w_low = str(rec_it.get("wrong") or "").strip().lower()
        cur_set = aliases_by_canon.setdefault(c_low, set())
        if w_low in cur_set:
            kept.append(dict(it))
        elif len(cur_set) < hw.MAX_HOTWORD_ALIASES:
            cur_set.add(w_low)
            kept.append(dict(it))
        elif is_incoming:
            overflow_incoming.append(dict(it))

    for inc in incoming_proposals:
        _admit(inc, is_incoming=True)

    # Sort deterministically so strongest watchlist aliases take remaining slots first
    ordered = sorted(
        promoted,
        key=lambda x: (
            len(x.get("days") or ()),
            len(x.get("evidence_refs") or ()),
            str(x.get("canonical") or "").lower(),
            str(x.get("wrong") or "").lower(),
        ),
        reverse=True,
    )
    for pr in ordered:
        _admit(pr, is_incoming=False)

    return kept, overflow_incoming


# ---------------------------------------------------------------------------
# Subcommand 3: commit-dreaming (NEVER touches personal.txt or suppress.txt; counts-only stdout)
# ---------------------------------------------------------------------------

def run_commit_dreaming(
    *,
    verified_path: Path,
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    reset_corrupt: bool = False,
    now: datetime.datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    review_path = rs.resolve_review_state_path(eff_env)
    app_home = review_path.parent
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)

    vdata = _validate_verified_delta_for_commit(_load_json_non_symlink(verified_path), verified_path)

    now_dt = now or rs.utc_now()
    today_ymd = now_dt.date().isoformat()
    cold_rescan_ok = bool(vdata.get("reset_corrupt_cold_rescan") is True)

    with rs.review_and_hotwords_lock(app_home, p_path, env=eff_env):
        # Re-read latest personal.txt, suppress.txt (fail-closed if unreadable), and hotwords-review.json inside lock
        personal_table, suppress_table, raw_aliases_by_term = _load_personal_and_suppress_strict(
            p_path, s_path, env=eff_env
        )
        state, _ = _load_review_state_for_commit(
            review_path,
            reset_corrupt=reset_corrupt,
            cold_rescan_ok=cold_rescan_ok,
            now=now_dt,
        )

        # 1. Advance cursors ONLY for verified sources with status == "ok"
        new_cursors = rs.advance_cursors(
            state.get("cursors") or {},
            vdata.get("verified_cursors") or {},
        )
        # 2. Merge & prune seen_events (45d TTL, 20,000 hard cap, protect recent 3d)
        new_seen, seen_warnings = rs.merge_and_prune_seen_events(
            state.get("seen_events") or {},
            vdata.get("seen_events_delta") or {},
            today_ymd=today_ymd,
        )
        # 3. Sync term_first_known with current personal.txt
        new_tfk = rs.sync_term_first_known(
            state.get("term_first_known") or {},
            personal_table.terms,
            today_ymd=today_ymd,
        )
        # 4. Merge watchlist updates & evaluate cross-night promotion (respecting revert_refs & 5-alias cap)
        watchlist = {k: dict(v) for k, v in (state.get("watchlist") or {}).items()}
        for wu in vdata.get("watchlist_updates") or []:
            rs.upsert_watchlist_from_record(watchlist, wu, today_ymd=today_ymd)
        incoming_proposals = list(vdata.get("proposal_items") or ())
        raw_promoted = rs.promote_eligible_watchlist_entries(watchlist, today_ymd=today_ymd)
        combined_proposals, overflow_incoming = _filter_promoted_by_alias_cap(
            raw_promoted,
            personal_table=personal_table,
            raw_aliases_by_term=raw_aliases_by_term,
            existing_pending=state.get("pending_proposal"),
            incoming_proposals=incoming_proposals,
            suppress_table=suppress_table,
        )
        for ov in overflow_incoming:
            rs.upsert_watchlist_from_record(watchlist, ov, today_ymd=today_ymd)

        # 5. Merge pending_proposal (preserves proposal_id, side-by-side conflicts, cap 40 -> overflow to watchlist)
        new_pending, watchlist = rs.merge_pending_proposals(
            state.get("pending_proposal"),
            combined_proposals,
            window_info=vdata.get("window") or {},
            personal_table=personal_table,
            suppress_table=suppress_table,
            watchlist=watchlist,
            now_dt=now_dt,
            today_ymd=today_ymd,
            raw_aliases_by_term=raw_aliases_by_term,
        )
        # 6. Reconcile & prune watchlist (<= 400, 60d decay, protect active defers)
        watchlist = rs.reconcile_and_prune_watchlist(
            watchlist,
            personal_table,
            suppress_table,
            today_ymd=today_ymd,
            raw_aliases_by_term=raw_aliases_by_term,
        )

        new_state = {
            "schema_version": rs.REVIEW_SCHEMA_VERSION,
            "updated_at": rs.format_iso_utc(now_dt),
            "cursors": new_cursors,
            "seen_events": new_seen,
            "term_first_known": new_tfk,
            "watchlist": watchlist,
            "pending_proposal": new_pending,
        }
        prev_local_note = rs.get_local_note(state)
        if prev_local_note:
            new_state["local_note"] = prev_local_note
        rs.atomic_write_review_state(review_path, new_state)

    # Privacy red line: counts-only summary! ZERO terms, aliases, or utterances!
    return {
        "ok": True,
        "proposal_id": new_pending["proposal_id"] if new_pending else None,
        "pending_count": len(new_pending["items"]) if new_pending else 0,
        "watchlist_count": len(watchlist),
        "cursors_count": len(new_cursors),
        "cursors_advanced": len(vdata.get("verified_cursors") or {}),
        "seen_events_total": sum(len(v) for v in new_seen.values()),
        "warnings_count": len(seen_warnings),
    }


# ---------------------------------------------------------------------------
# Subcommand 4: show-pending
# ---------------------------------------------------------------------------

def run_show_pending(
    *,
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    review_path = rs.resolve_review_state_path(eff_env)
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)

    state, existed = rs.load_review_state(review_path, reset_corrupt=False)
    local_note = rs.get_local_note(state)
    personal_table, suppress_table, raw_aliases_by_term = _load_personal_and_suppress_strict(
        p_path, s_path, env=eff_env
    )
    pending = state.get("pending_proposal")
    if not pending or not pending.get("items"):
        return {
            "ok": True,
            "state_exists": existed,
            "local_note": local_note,
            "has_pending": False,
            "proposal_id": None,
            "items": [],
            "reconciled_skipped": [],
            "watchlist_count": len(state.get("watchlist") or {}),
        }

    active_items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for raw_it in pending["items"]:
        rec_it, skip_reason = rs.reconcile_proposal_item(
            raw_it, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
        )
        if rec_it is None:
            skipped.append({
                "id": raw_it.get("id"),
                "op": raw_it.get("op"),
                "canonical": raw_it.get("canonical"),
                "wrong": raw_it.get("wrong", ""),
                "skip_reason": skip_reason,
            })
        else:
            active_items.append({
                **rec_it,
                "rendered_reason": rs.render_reason_summary(rec_it),
            })

    # Recompute live 6-provider dual-mode + Stage 2 projection diff on non-conflicting active items
    non_conflict_ops = [it for it in active_items if not it.get("conflict")]
    old_p_bytes, old_s_bytes, val_res = _preview_ops_against_disk(p_path, s_path, non_conflict_ops)
    removed_terms_low = {
        str(it.get("canonical") or "").lower() for it in non_conflict_ops if it.get("op") == "remove_term"
    }
    dormant_rec, dormant_reasons = _check_dormant_trigger(val_res, removed_terms_low=removed_terms_low)

    return {
        "ok": True,
        "state_exists": existed,
        "local_note": local_note,
        "has_pending": bool(active_items),
        "proposal_id": pending.get("proposal_id"),
        "created_at": pending.get("created_at"),
        "updated_at": pending.get("updated_at"),
        "window": pending.get("window"),
        "items": active_items,
        "reconciled_skipped": skipped,
        "watchlist_count": len(state.get("watchlist") or {}),
        "personal_sha256": hashlib.sha256(old_p_bytes or b"").hexdigest(),
        "suppress_sha256": hashlib.sha256(old_s_bytes).hexdigest() if old_s_bytes is not None else None,
        "validation": val_res,
        "dormant_scan_recommended": dormant_rec,
        "dormant_trigger_reasons": dormant_reasons,
    }


def _print_pending_human(res: Mapping[str, Any]) -> None:
    if res.get("local_note"):
        print(f"[本机偏好] {res['local_note']}")
    if not res.get("has_pending"):
        print(f"[INFO] 暂无待审热词提案（watchlist 当前 {res.get('watchlist_count', 0)} 条）。")
        if res.get("reconciled_skipped"):
            print(f"  已自动对账跳过 {len(res['reconciled_skipped'])} 条外部已生效或已被屏蔽的旧项。")
        return
    print(f"=== 待审热词提案 {res['proposal_id']}（共 {len(res['items'])} 条待裁决）===")
    win = res.get("window") or {}
    print(
        f"  覆盖窗口：{win.get('from_ts', '?')} -> {win.get('to_ts', '?')} "
        f"| 主机：{', '.join(win.get('hosts') or [])}"
    )
    if win.get("sources_incomplete"):
        print(f"  [注意] 本轮不完整来源：{', '.join(win['sources_incomplete'])}")
    for it in res["items"]:
        target = f"{it['canonical']} <- {it['wrong']}" if it.get("wrong") else it["canonical"]
        flag = " [CONFLICT]" if it.get("conflict") else ""
        print(f"  [{it['id']}] {it['op']} | {target}{flag}")
        print(f"       依据：{it['rendered_reason']}")
    if res.get("reconciled_skipped"):
        print(f"  已自动对账跳过 {len(res['reconciled_skipped'])} 条（已生效或已屏蔽）：")
        for sk in res["reconciled_skipped"]:
            print(f"    - [{sk['id']}] {sk['op']} {sk['canonical']} ({sk['skip_reason']})")
    val = res.get("validation")
    if isinstance(val, dict):
        print("--- 6 渠道投影与 Stage 2 预算预览 ---")
        vh._print_human(val)
    if res.get("dormant_scan_recommended"):
        print(
            f"  [建议执行 dormant-scan] 触发原因：{', '.join(res.get('dormant_trigger_reasons') or [])}"
        )


# ---------------------------------------------------------------------------
# Subcommand 4b: set-note (lock-safe top-level local_note update/clear)
# ---------------------------------------------------------------------------

def run_set_note(
    *,
    note: str | None = None,
    clear: bool = False,
    now: datetime.datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if clear and note is not None:
        raise ValueError("specify either --note or --clear, not both")
    if not clear and note is None:
        raise ValueError("must specify --note or --clear")

    eff_env = os.environ if env is None else env
    target_note = "" if clear else rs.sanitize_local_note(note, env=eff_env)
    review_path = rs.resolve_review_state_path(eff_env)
    app_home = review_path.parent
    now_dt = now or rs.utc_now()

    written = False
    with rs.app_home_lock(app_home):
        state, existed = rs.load_review_state(review_path, reset_corrupt=False, now=now_dt)
        if not target_note and not existed:
            return {
                "ok": True,
                "state_existed": False,
                "written": False,
                "cleared": True,
                "local_note": "",
                "chars": 0,
            }
        if target_note:
            state["local_note"] = target_note
        else:
            state.pop("local_note", None)
        state["updated_at"] = rs.format_iso_utc(now_dt)
        rs.atomic_write_review_state(review_path, state)
        written = True

    return {
        "ok": True,
        "state_existed": existed,
        "written": written,
        "cleared": not bool(target_note),
        "local_note": target_note,
        "chars": len(target_note),
    }


# ---------------------------------------------------------------------------
# Subcommand 5: apply (four-state decisions + partial-subset diff + strict lock & write order)
# ---------------------------------------------------------------------------

_DECISION_ALIASES: dict[str, str] = {
    "accept": "accept",
    "approve": "accept",
    "reject": "reject",
    "suppress": "reject",
    "defer": "defer",
    "undecided": "undecided",
    "keep_pending": "undecided",
    "skip": "undecided",
}


def _parse_decisions_payload(raw: Any) -> tuple[dict[str, str], dict[str, Any]]:
    if not isinstance(raw, dict):
        raise rs.ReviewStateError("decisions payload must be a JSON object")
    dec_raw = raw.get("decisions")
    out: dict[str, str] = {}
    if isinstance(dec_raw, dict):
        for k, v in dec_raw.items():
            norm = _DECISION_ALIASES.get(str(v).strip().lower())
            if norm is None:
                raise rs.ReviewStateError(f"invalid decision {v!r} for item {k!r}")
            out[str(k)] = norm
    elif isinstance(dec_raw, list):
        for row in dec_raw:
            if not isinstance(row, dict) or not row.get("id"):
                raise rs.ReviewStateError("each list entry in decisions must be an object with 'id'")
            norm = _DECISION_ALIASES.get(str(row.get("decision") or "").strip().lower())
            if norm is None:
                raise rs.ReviewStateError(f"invalid decision {row.get('decision')!r} for {row.get('id')!r}")
            out[str(row["id"])] = norm
    else:
        raise rs.ReviewStateError("decisions payload missing 'decisions' map or list")
    return out, raw


def run_apply(
    *,
    decisions_payload: Mapping[str, Any],
    verified_path: Path | None = None,
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    reset_corrupt: bool = False,
    dry_run: bool = False,
    now: datetime.datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    eff_env = os.environ if env is None else env
    review_path = rs.resolve_review_state_path(eff_env)
    app_home = review_path.parent
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)

    decisions_map, raw_meta = _parse_decisions_payload(decisions_payload)
    if bool(raw_meta.get("cancel")):
        return {"ok": True, "cancelled": True, "applied_personal": False, "applied_suppress": False}

    vdata: dict[str, Any] | None = None
    if verified_path is not None:
        vdata = _validate_verified_delta_for_commit(_load_json_non_symlink(verified_path), verified_path)

    now_dt = now or rs.utc_now()
    today_ymd = now_dt.date().isoformat()
    defer_until_ymd = (now_dt.date() + datetime.timedelta(days=rs.DEFER_COOLDOWN_DAYS)).isoformat()
    cold_rescan_ok = bool(vdata is not None and vdata.get("reset_corrupt_cold_rescan") is True)

    # Step A (outside lock): load state, resolve target items (never cross-target!), check CAS hashes, validate subset
    pre_state, _ = _load_review_state_for_commit(
        review_path,
        reset_corrupt=reset_corrupt,
        cold_rescan_ok=cold_rescan_ok,
        now=now_dt,
    )
    pre_pending = pre_state.get("pending_proposal")
    has_disk_pending = bool(
        isinstance(pre_pending, dict)
        and isinstance(pre_pending.get("items"), list)
        and pre_pending["items"]
    )
    if vdata is not None and has_disk_pending:
        raise rs.ReviewStateError(
            "refusing apply --verified while an unreviewed pending_proposal exists on disk "
            "(review/apply the existing pending_proposal first, or merge via commit-dreaming)"
        )

    expected_proposal_id: str | None = None
    source_items: list[dict[str, Any]] = []
    if has_disk_pending:
        assert isinstance(pre_pending, dict)
        expected_proposal_id = str(pre_pending.get("proposal_id") or "")
        if raw_meta.get("proposal_id") is not None and str(raw_meta["proposal_id"]) != expected_proposal_id:
            raise hwe.HotwordsConcurrentEditError(
                f"proposal_id changed on disk (expected {raw_meta['proposal_id']!r}, got {expected_proposal_id!r}); re-run show-pending"
            )
        source_items = list(pre_pending["items"])
    elif vdata is not None:
        for idx, it in enumerate(vdata.get("proposal_items") or [], start=1):
            source_items.append({"id": it.get("id") or f"p{idx}", **it})

    items_by_id = {str(it["id"]): it for it in source_items if isinstance(it, dict) and it.get("id")}
    unknown_ids = sorted(set(decisions_map) - set(items_by_id))
    if unknown_ids:
        raise rs.ReviewStateError(f"unknown proposal item id(s) in decisions: {unknown_ids}")

    raw_accept_items: list[dict[str, Any]] = []
    reject_items: list[dict[str, Any]] = []
    defer_items: list[dict[str, Any]] = []
    decided_ids: set[str] = set()
    for item_id, dec in decisions_map.items():
        it = items_by_id[item_id]
        if dec == "undecided":
            continue
        decided_ids.add(item_id)
        if dec == "accept":
            raw_accept_items.append(it)
        elif dec == "reject":
            reject_items.append(it)
        elif dec == "defer":
            defer_items.append(it)

    old_p_bytes = _read_optional_regular_bytes(p_path)
    old_s_bytes = _read_optional_regular_bytes(s_path)
    old_p_text, p_bom, p_eol = _decode_or_empty(old_p_bytes, p_path)
    old_s_text, s_bom, s_eol = _decode_or_empty(old_s_bytes, s_path)
    personal_table, suppress_table, raw_aliases_by_term = _load_personal_and_suppress_strict(
        p_path, s_path, env=eff_env
    )

    accept_items: list[dict[str, Any]] = []
    skipped_already_applied: list[str] = []
    for it in raw_accept_items:
        item_id = str(it["id"])
        rec_it, skip_reason = rs.reconcile_proposal_item(
            it, personal_table, suppress_table, raw_aliases_by_term=raw_aliases_by_term
        )
        if rec_it is None:
            if skip_reason == "suppressed":
                raise rs.ReviewStateError(
                    f"cannot accept item {item_id} ({it.get('canonical')}): blocked by suppress.txt"
                )
            skipped_already_applied.append(item_id)
        else:
            accept_items.append(rec_it)

    # Guard against simultaneously accepting mutually exclusive items (e.g. add_term + remove_term)
    accept_copy = [dict(x) for x in accept_items]
    rs._mark_mutually_exclusive_conflicts(accept_copy)
    if any(x.get("conflict") for x in accept_copy):
        raise rs.ReviewStateError("cannot accept mutually exclusive operations on the same term/alias together")

    new_p_text = apply_ops_to_personal_text(old_p_text, accept_items, has_bom=p_bom, eol=p_eol)
    new_s_text = apply_rejects_to_suppress_text(old_s_text, reject_items, has_bom=s_bom, eol=s_eol)

    cur_p_sha = hashlib.sha256(old_p_bytes or b"").hexdigest()
    cur_s_sha = hashlib.sha256(old_s_bytes).hexdigest() if old_s_bytes is not None else None
    target_p_bytes = new_p_text.encode("utf-8") if (new_p_text or old_p_bytes is not None) else None
    target_s_bytes = new_s_text.encode("utf-8") if (new_s_text or old_s_bytes is not None) else None
    target_p_sha = hashlib.sha256(target_p_bytes or b"").hexdigest()
    target_s_sha = hashlib.sha256(target_s_bytes).hexdigest() if target_s_bytes is not None else None

    # Pre-check CAS hashes: accept exact expected_*_sha256 (pre-write) OR exact target_*_sha256 (idempotent half-write retry)
    if "expected_personal_sha256" in raw_meta:
        exp_p_sha = raw_meta["expected_personal_sha256"]
        if not _bytes_match_expected_sha(old_p_bytes, exp_p_sha, allow_missing_as_empty=True):
            is_exact_half_write = (
                bool(raw_accept_items)
                and "target_personal_sha256" in raw_meta
                and _bytes_match_expected_sha(
                    old_p_bytes, raw_meta["target_personal_sha256"], allow_missing_as_empty=True
                )
                and target_p_bytes == old_p_bytes
            )
            if not is_exact_half_write:
                raise hwe.HotwordsConcurrentEditError(
                    "personal.txt changed on disk before apply; re-run show-pending"
                )

    if "expected_suppress_sha256" in raw_meta:
        exp_s_sha = raw_meta["expected_suppress_sha256"]
        if not _bytes_match_expected_sha(old_s_bytes, exp_s_sha, allow_missing_as_empty=False):
            has_sup_writes = any(it.get("op") in ("add_term", "add_alias") for it in reject_items)
            is_exact_half_write = (
                has_sup_writes
                and "target_suppress_sha256" in raw_meta
                and _bytes_match_expected_sha(
                    old_s_bytes, raw_meta["target_suppress_sha256"], allow_missing_as_empty=False
                )
                and target_s_bytes == old_s_bytes
            )
            if not is_exact_half_write:
                raise hwe.HotwordsConcurrentEditError(
                    "suppress.txt changed on disk before apply; re-run show-pending"
                )

    # Recompute exact 6-provider projection diff on the ACTUAL selected subset before acquiring lock
    subset_sup_text = new_s_text if (old_s_bytes is not None or new_s_text) else None
    val_res = _validate_candidate_texts(
        baseline_personal_text=old_p_text,
        candidate_personal_text=new_p_text,
        candidate_suppress_text=subset_sup_text,
    )
    if dry_run:
        return {
            "ok": bool(val_res.get("ok")),
            "dry_run": True,
            "cancelled": False,
            "proposal_id": expected_proposal_id,
            "applied_personal": False,
            "applied_suppress": False,
            "personal_would_change": target_p_bytes != old_p_bytes,
            "suppress_would_change": target_s_bytes != old_s_bytes,
            "expected_personal_sha256": cur_p_sha,
            "expected_suppress_sha256": cur_s_sha,
            "target_personal_sha256": target_p_sha,
            "target_suppress_sha256": target_s_sha,
            "accepted_count": len(accept_items),
            "rejected_count": len(reject_items),
            "deferred_count": len(defer_items),
            "skipped_already_applied": skipped_already_applied,
            "validation": val_res,
        }

    if not val_res.get("ok"):
        raise rs.ReviewStateError(
            "selected subset failed validate_hotwords gate: "
            + json.dumps(
                {
                    "parser_warnings": val_res.get("parser_warnings"),
                    "cli_errors": val_res.get("cli_errors"),
                    "cli_warnings": val_res.get("cli_warnings"),
                    "suppress": val_res.get("suppress"),
                },
                ensure_ascii=False,
            )
        )

    # Step B (inside strict outer <app_home> -> inner realpath(hotwords/) lock):
    # Re-read latest hotwords-review.json, verify proposal_id + item identity + CAS bytes, then write in order:
    #   1. personal.txt -> 2. suppress.txt -> 3. hotwords-review.json
    wrote_personal = False
    wrote_suppress = False
    with rs.review_and_hotwords_lock(app_home, p_path, env=eff_env):
        # Verify both files are still unchanged before touching either (fail-early CAS check)
        cur_p_bytes = _read_optional_regular_bytes(p_path)
        cur_s_bytes = _read_optional_regular_bytes(s_path)
        if cur_p_bytes != old_p_bytes:
            raise hwe.HotwordsConcurrentEditError(
                f"personal.txt ({p_path}) changed on disk before commit; re-read and retry"
            )
        if cur_s_bytes != old_s_bytes:
            raise hwe.HotwordsConcurrentEditError(
                f"suppress.txt ({s_path}) changed on disk before commit; re-read and retry"
            )

        # Re-read latest review state inside lock and verify proposal_id & full decided item identities (incl. tier_hint)
        latest_state, _ = _load_review_state_for_commit(
            review_path,
            reset_corrupt=reset_corrupt,
            cold_rescan_ok=cold_rescan_ok,
            now=now_dt,
        )
        latest_pending = latest_state.get("pending_proposal")
        if has_disk_pending:
            if (
                not isinstance(latest_pending, dict)
                or str(latest_pending.get("proposal_id") or "") != expected_proposal_id
            ):
                raise hwe.HotwordsConcurrentEditError(
                    "pending_proposal changed or cleared concurrently before commit; re-run show-pending"
                )
            latest_by_id = {
                str(it.get("id") or ""): it
                for it in (latest_pending.get("items") or [])
                if isinstance(it, dict)
            }
            for item_id in decided_ids:
                if item_id not in latest_by_id or _item_apply_identity(latest_by_id[item_id]) != _item_apply_identity(items_by_id[item_id]):
                    raise hwe.HotwordsConcurrentEditError(
                        f"pending_proposal item {item_id!r} changed concurrently before commit; re-run show-pending"
                    )
        elif vdata is not None and isinstance(latest_pending, dict) and latest_pending.get("items"):
            raise hwe.HotwordsConcurrentEditError(
                "pending_proposal was populated concurrently while applying --verified; re-run show-pending"
            )

        # 1. personal.txt
        if target_p_bytes != old_p_bytes:
            wrote_personal = replace_hotwords_file_if_unchanged(
                p_path,
                old_p_bytes,
                new_p_text,
                env=eff_env,
                already_locked=True,
            )

        # 2. suppress.txt (skip re-locking when suppress.txt lives in either already-locked dir: hotwords/ or app_home)
        if target_s_bytes != old_s_bytes:
            same_locked_dir = _same_dir_inode(p_path.parent, s_path.parent) or _same_dir_inode(app_home, s_path.parent)
            wrote_suppress = replace_hotwords_file_if_unchanged(
                s_path,
                old_s_bytes,
                new_s_text,
                env=eff_env,
                already_locked=same_locked_dir,
            )

        # 3. hotwords-review.json
        post_personal = hw.parse_hotwords_text(new_p_text, path=p_path, exists=bool(new_p_text or old_p_bytes is not None))
        post_suppress = hw.parse_suppress_text(new_s_text, path=s_path, exists=bool(new_s_text or old_s_bytes is not None))

        watchlist = {k: dict(v) for k, v in (latest_state.get("watchlist") or {}).items()}
        for it in [*raw_accept_items, *reject_items]:
            wkind = rs.watchlist_kind_for_op(str(it.get("op") or ""))
            wkey = rs.make_watchlist_key(
                wkind,
                str(it.get("canonical") or ""),
                str(it.get("wrong") or "") if wkind in ("alias", "remove_alias") else "",
            )
            watchlist.pop(wkey, None)

        for it in defer_items:
            rs.upsert_watchlist_from_record(
                watchlist,
                it,
                today_ymd=today_ymd,
                deferred_at=today_ymd,
                deferred_until=defer_until_ymd,
            )

        # Update pending_proposal: remove only decided IDs; preserve undecided, next_item_seq & concurrently added items
        new_pending: dict[str, Any] | None = None
        if latest_pending and isinstance(latest_pending.get("items"), list):
            remaining_items: list[dict[str, Any]] = []
            for raw_it in latest_pending["items"]:
                if str(raw_it.get("id") or "") in decided_ids:
                    continue
                rec_it, _ = rs.reconcile_proposal_item(raw_it, post_personal, post_suppress)
                if rec_it is not None:
                    remaining_items.append(rec_it)
            if remaining_items:
                rs._mark_mutually_exclusive_conflicts(remaining_items)
                prev_seq = latest_pending.get("next_item_seq")
                next_seq = max(
                    int(prev_seq) if isinstance(prev_seq, int) and not isinstance(prev_seq, bool) else 1,
                    rs._max_numeric_item_id(latest_pending["items"]) + 1,
                )
                new_pending = {
                    **latest_pending,
                    "updated_at": rs.format_iso_utc(now_dt),
                    "next_item_seq": next_seq,
                    "items": remaining_items,
                }
        elif vdata is not None:
            # Manual mode with partial undecided items: keep undecided items in pending_proposal
            undecided_items = [
                it for it in source_items if str(it.get("id") or "") not in decided_ids
            ]
            if undecided_items:
                new_pending, watchlist = rs.merge_pending_proposals(
                    None,
                    undecided_items,
                    window_info=vdata.get("window") or {},
                    personal_table=post_personal,
                    suppress_table=post_suppress,
                    watchlist=watchlist,
                    now_dt=now_dt,
                    today_ymd=today_ymd,
                )

        new_cursors = dict(latest_state.get("cursors") or {})
        new_seen = dict(latest_state.get("seen_events") or {})
        if vdata is not None:
            new_cursors = rs.advance_cursors(new_cursors, vdata.get("verified_cursors") or {})
            new_seen, _ = rs.merge_and_prune_seen_events(
                new_seen, vdata.get("seen_events_delta") or {}, today_ymd=today_ymd
            )
            for wu in vdata.get("watchlist_updates") or []:
                rs.upsert_watchlist_from_record(watchlist, wu, today_ymd=today_ymd)

        new_tfk = rs.sync_term_first_known(
            latest_state.get("term_first_known") or {},
            post_personal.terms,
            today_ymd=today_ymd,
        )
        watchlist = rs.reconcile_and_prune_watchlist(
            watchlist, post_personal, post_suppress, today_ymd=today_ymd
        )

        updated_state = {
            "schema_version": rs.REVIEW_SCHEMA_VERSION,
            "updated_at": rs.format_iso_utc(now_dt),
            "cursors": new_cursors,
            "seen_events": new_seen,
            "term_first_known": new_tfk,
            "watchlist": watchlist,
            "pending_proposal": new_pending,
        }
        prev_local_note = rs.get_local_note(latest_state)
        if prev_local_note:
            updated_state["local_note"] = prev_local_note
        rs.atomic_write_review_state(review_path, updated_state)

    return {
        "ok": True,
        "dry_run": False,
        "cancelled": False,
        "applied_personal": wrote_personal,
        "applied_suppress": wrote_suppress,
        "expected_personal_sha256": cur_p_sha,
        "expected_suppress_sha256": cur_s_sha,
        "target_personal_sha256": target_p_sha,
        "target_suppress_sha256": target_s_sha,
        "accepted_count": len(accept_items),
        "rejected_count": len(reject_items),
        "deferred_count": len(defer_items),
        "skipped_already_applied": skipped_already_applied,
        "remaining_pending_count": len(new_pending["items"]) if new_pending else 0,
        "validation": val_res,
    }


# ---------------------------------------------------------------------------
# Subcommand 6: dormant-scan (60-90d deterministic scan + 3 anti-false-kill guardrails)
# ---------------------------------------------------------------------------

def _extract_personal_line_comments(raw_text: str) -> tuple[set[str], set[str]]:
    """Return ``(keep_terms_low, life_comment_terms_low)`` parsed from inline comments in ``personal.txt``."""
    keep_lows: set[str] = set()
    life_lows: set[str] = set()
    for raw_ln in hw._split_physical_lines(raw_text, keepends=False):
        parsed = hwe._parse_valid_edit_line(raw_ln)
        if parsed is None:
            continue
        term_low = parsed[0].lower()
        m = hw._INLINE_COMMENT_RE.search(raw_ln)
        if m is not None:
            comment = raw_ln[m.start() :]
            if _KEEP_COMMENT_RE.search(comment):
                keep_lows.add(term_low)
            if _LIFE_COMMENT_RE.search(comment):
                life_lows.add(term_low)
    return keep_lows, life_lows


def _is_suspected_person_or_life_term(term: str, life_comment_lows: set[str]) -> bool:
    t = term.strip()
    if t.lower() in life_comment_lows:
        return True
    # 2-3 char pure CJK starting with a common Chinese surname (conservative guardrail -> confirm_only)
    if re.fullmatch(r"[\u4e00-\u9fff]{2,3}", t) and t[0] in _COMMON_CN_SURNAMES:
        # Exclude obvious tech/domain suffixes so technical words like 王者/高频 aren't misclassified unnecessarily
        if not any(ch in t for ch in "器机端库表码词流帧锁窗栏键"):
            return True
    return False


def run_dormant_scan(
    *,
    days: int = 90,
    min_age_days: int = 60,
    host_label: str = "local",
    merge_json_paths: Sequence[str | Path] = (),
    expected_hosts: Sequence[str] = (),
    no_agent_sessions: bool = False,
    transcripts_dir: Path | None = None,
    eval_runs_dir: Path | None = None,
    personal_path: Path | None = None,
    suppress_path: Path | None = None,
    today_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if days < 1:
        raise ValueError(f"--days must be >= 1 (got {days})")
    if min_age_days < 30:
        raise ValueError(f"--min-age-days must be >= 30 to protect new terms (got {min_age_days})")

    eff_env = os.environ if env is None else env
    review_path = rs.resolve_review_state_path(eff_env)
    p_path, s_path = _resolve_personal_and_suppress(personal_path, suppress_path, env=eff_env)

    state, _ = rs.load_review_state(review_path, reset_corrupt=False)
    personal_table, _, _ = _load_personal_and_suppress_strict(p_path, s_path, env=eff_env)
    old_p_bytes = _read_optional_regular_bytes(p_path)
    old_p_text, _, _ = _decode_or_empty(old_p_bytes, p_path)
    keep_lows, life_lows = _extract_personal_line_comments(old_p_text)

    now_dt = rs.utc_now()
    today_date = datetime.date.fromisoformat(today_override) if today_override else now_dt.date()
    until_dt = datetime.datetime.combine(today_date, datetime.time(23, 59, 59), tzinfo=datetime.timezone.utc)
    since_dt = until_dt - datetime.timedelta(days=days)

    norm_host = rs.normalize_host_label(host_label)
    tr_dir = transcripts_dir.expanduser() if transcripts_dir else resolve_archive_transcripts_dir(env=eff_env, create=False)
    ev_dir = eval_runs_dir.expanduser() if eval_runs_dir else (ec.resolve_cache_dir(env=eff_env) / "eval-runs")

    local_payload = ec.collect_local(
        host=norm_host,
        days=days,
        transcripts_dir=tr_dir,
        eval_runs_dir=ev_dir,
        include_eval_runs=False,
        no_agent_sessions=no_agent_sessions,
        exclude_patterns=(),
        archive_patterns=(),
        since_ts=rs.format_iso_utc(since_dt),
        until_ts=rs.format_iso_utc(until_dt),
        known_hotwords=personal_table.terms,
        include_review_events=True,
        env=eff_env,
    )

    hosts_data: list[dict[str, Any]] = [local_payload]
    seen_hosts = {norm_host}
    remote_hosts: set[str] = set()
    coverage_gaps: list[str] = []
    for mp in merge_json_paths:
        raw_r = _load_json_non_symlink(Path(mp))
        if isinstance(raw_r, dict):
            rh = rs.normalize_host_label(str(raw_r.get("host") or ""))
            if rh and rh not in seen_hosts:
                seen_hosts.add(rh)
                remote_hosts.add(rh)
                r_win = raw_r.get("window")
                r_since_raw = (
                    (r_win.get("since_ts") or r_win.get("from_ts") or r_win.get("start_ymd"))
                    if isinstance(r_win, dict)
                    else None
                )
                r_until_raw = (
                    (r_win.get("until_ts") or r_win.get("to_ts") or r_win.get("end_ymd"))
                    if isinstance(r_win, dict)
                    else None
                )
                r_since_dt, _ = ec.parse_utc_timestamp(r_since_raw, is_end=False)
                r_until_dt, _ = ec.parse_utc_timestamp(r_until_raw, is_end=True)
                if (
                    r_since_dt is None
                    or r_since_dt > since_dt + datetime.timedelta(days=1)
                    or r_until_dt is None
                    or r_until_dt < until_dt - datetime.timedelta(days=1)
                ):
                    coverage_gaps.append(f"remote_window_too_short:{rh}")
                hosts_data.append({**raw_r, "host": rh})

    # Assess source coverage completeness
    ok_sources_count = 0
    for exp_h in expected_hosts:
        nh = rs.normalize_host_label(exp_h)
        if nh not in seen_hosts:
            coverage_gaps.append(f"missing_host:{nh}")
    for hd in hosts_data:
        h = rs.normalize_host_label(str(hd.get("host") or "local"))
        is_rem = h in remote_hosts
        for src_name, meta in (hd.get("sources") or {}).items():
            st = (meta or {}).get("status")
            if st == "ok":
                blk = hd.get(src_name)
                if is_rem and not (isinstance(blk, dict) and isinstance(blk.get("review_events"), list)):
                    coverage_gaps.append(f"remote_missing_review_events:{h}:{src_name}")
                else:
                    ok_sources_count += 1
            elif st == "error":
                coverage_gaps.append(f"source_error:{h}:{src_name}")
    if ok_sources_count == 0:
        coverage_gaps.append("no_ok_sources")

    # Deduplicate across dual sources first so paired transcript + session counts once (filtering ASR dirty loops)
    logical_events, _, _ = deduplicate_and_align_events(
        hosts_data, personal_table=personal_table, seen_events={}
    )
    corpus_texts: list[str] = []
    for ev in logical_events:
        parts: list[str] = []
        for field_k in ("submitted_user", "final", "draft", "text"):
            val = str(ev.get(field_k) or "")
            if val and not ec.is_asr_hotword_loop_dirty(val, personal_table.terms):
                parts.append(val)
        if parts:
            corpus_texts.append("\n".join(dict.fromkeys(parts)))

    if not corpus_texts:
        coverage_gaps.append("empty_corpus")
    coverage_insufficient = bool(coverage_gaps)

    # Deterministically match every personal.txt entry (canonical + all aliases)
    tfk = state.get("term_first_known") or {}
    active_terms: list[dict[str, Any]] = []
    protected_new: list[dict[str, Any]] = []
    protected_keep: list[dict[str, Any]] = []
    confirm_only_pinned: list[dict[str, Any]] = []
    confirm_only_personal_life: list[dict[str, Any]] = []
    dormant_candidates: list[dict[str, Any]] = []

    for entry in personal_table.entries:
        low = entry.term.lower()
        match_forms = (entry.term, *entry.aliases)
        hit_count = sum(1 for txt in corpus_texts if any(_verbatim_in_text(f, txt) for f in match_forms))
        first_known_s = tfk.get(low)
        age_days: int | None = None
        if isinstance(first_known_s, str) and rs._is_valid_ymd(first_known_s):
            age_days = (today_date - datetime.date.fromisoformat(first_known_s)).days

        row = {
            "term": entry.term,
            "pinned": entry.pinned,
            "aliases": list(entry.aliases),
            "hits": hit_count,
            "first_known": first_known_s,
            "age_days": age_days,
        }
        if hit_count > 0:
            active_terms.append(row)
            continue

        # Guardrail 2: inline `# keep` comment -> permanently exempt
        if low in keep_lows:
            protected_keep.append({**row, "guardrail": "inline_keep", "suggested_action": "keep"})
            continue

        # Guardrail 1: term_first_known age < min_age_days (default 60) -> protected new term
        if age_days is None or age_days < min_age_days:
            protected_new.append({**row, "guardrail": "new_term_age_protection", "suggested_action": "keep"})
            continue

        # Guardrail 3a: `!` pinned terms -> confirm_only, NEVER auto-delete
        if entry.pinned:
            confirm_only_pinned.append({**row, "guardrail": "pinned_confirm_only", "suggested_action": "confirm_only"})
            continue

        # Guardrail 3b: suspected person / family / life terms -> confirm_only, NEVER auto-delete
        if _is_suspected_person_or_life_term(entry.term, life_lows):
            confirm_only_personal_life.append({
                **row,
                "guardrail": "person_or_life_confirm_only",
                "suggested_action": "confirm_only",
            })
            continue

        dormant_candidates.append({
            **row,
            "guardrail": "insufficient_coverage_hold" if coverage_insufficient else "none",
            "suggested_action": "insufficient_coverage_hold" if coverage_insufficient else "reposition_or_remove",
        })

    return {
        "ok": True,
        "window_days": days,
        "min_age_days": min_age_days,
        "hosts_scanned": sorted(seen_hosts),
        "corpus_texts_scanned": len(corpus_texts),
        "coverage_insufficient": coverage_insufficient,
        "coverage_gaps": coverage_gaps,
        "counts": {
            "total_personal_terms": len(personal_table.entries),
            "active": len(active_terms),
            "protected_new": len(protected_new),
            "protected_keep": len(protected_keep),
            "confirm_only_pinned": len(confirm_only_pinned),
            "confirm_only_personal_life": len(confirm_only_personal_life),
            "dormant_candidates": len(dormant_candidates),
        },
        "protected_new": protected_new,
        "protected_keep": protected_keep,
        "confirm_only_pinned": confirm_only_pinned,
        "confirm_only_personal_life": confirm_only_personal_life,
        "dormant_candidates": dormant_candidates,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI-native hotwords incremental review cycle orchestrator.")
    sub = parser.add_subparsers(dest="command", required=True)

    # prepare
    p_prep = sub.add_parser("prepare", help="Incremental scan, dual-source dedup, and B1 batch slicing (lock-free).")
    p_prep.add_argument("--host-label", default="local")
    p_prep.add_argument("--merge-json", action="append", default=[])
    p_prep.add_argument("--since", type=str, default=None)
    p_prep.add_argument("--until", type=str, default=None)
    p_prep.add_argument("--work-dir", type=Path, default=None)
    p_prep.add_argument("--batch-min-chars", type=int, default=DEFAULT_BATCH_MIN_CHARS)
    p_prep.add_argument("--batch-target-chars", type=int, default=DEFAULT_BATCH_TARGET_CHARS)
    p_prep.add_argument("--batch-max-chars", type=int, default=DEFAULT_BATCH_MAX_CHARS)
    p_prep.add_argument("--include-eval-runs", action="store_true")
    p_prep.add_argument("--no-agent-sessions", action="store_true")
    p_prep.add_argument("--exclude-project", action="append", default=[])
    p_prep.add_argument("--archive-project", action="append", default=[])
    p_prep.add_argument("--transcripts-dir", type=Path, default=None)
    p_prep.add_argument("--eval-runs-dir", type=Path, default=None)
    p_prep.add_argument("--personal-path", type=Path, default=None)
    p_prep.add_argument("--suppress-path", type=Path, default=None)
    p_prep.add_argument("--reset-corrupt", action="store_true")
    p_prep.add_argument("--json", action="store_true")

    # expand-turns
    p_exp = sub.add_parser("expand-turns", help="Phase-2 on-demand assistant lookup deduplicated by turn_id.")
    p_exp.add_argument("--work-dir", type=Path, required=True)
    p_exp.add_argument("--turn-id", action="append", required=True)

    # verify
    p_ver = sub.add_parser("verify", help="Deterministic hard verification & 6-provider projection diff gate.")
    p_ver.add_argument("--manifest", type=Path, required=True)
    p_ver.add_argument("--candidates", type=Path, action="append", required=True)
    p_ver.add_argument("--personal-path", type=Path, default=None)
    p_ver.add_argument("--suppress-path", type=Path, default=None)
    p_ver.add_argument("--out", type=Path, default=None)
    p_ver.add_argument("--json", action="store_true")

    # commit-dreaming
    p_com = sub.add_parser("commit-dreaming", help="Lock-safe hotwords-review.json update (counts-only stdout).")
    p_com.add_argument("--verified", type=Path, required=True)
    p_com.add_argument("--personal-path", type=Path, default=None)
    p_com.add_argument("--suppress-path", type=Path, default=None)
    p_com.add_argument("--reset-corrupt", action="store_true")
    p_com.add_argument("--json", action="store_true")

    # show-pending
    p_show = sub.add_parser("show-pending", help="Render reconciled pending_proposal with live 6-provider diff.")
    p_show.add_argument("--personal-path", type=Path, default=None)
    p_show.add_argument("--suppress-path", type=Path, default=None)
    p_show.add_argument("--json", action="store_true")

    # set-note
    p_note = sub.add_parser("set-note", help="Lock-safe update or clear of top-level local_note preference.")
    p_note_grp = p_note.add_mutually_exclusive_group(required=True)
    p_note_grp.add_argument("--note", type=str, default=None, help="Short local preference text (<= 500 chars)")
    p_note_grp.add_argument("--note-stdin", action="store_true", help="Read local preference text from stdin (avoids process argv exposure)")
    p_note_grp.add_argument("--clear", action="store_true", help="Clear existing local_note")
    p_note.add_argument("--json", action="store_true")

    # apply
    p_app = sub.add_parser("apply", help="Apply four-state human decisions atomically in strict lock & write order.")
    p_app.add_argument("--decisions", type=str, required=True, help="Path to decisions JSON file or '-' for stdin")
    p_app.add_argument("--verified", type=Path, default=None)
    p_app.add_argument("--personal-path", type=Path, default=None)
    p_app.add_argument("--suppress-path", type=Path, default=None)
    p_app.add_argument("--reset-corrupt", action="store_true")
    p_app.add_argument("--dry-run", action="store_true", help="Preview 6-provider projection diff for selected subset without writing files")
    p_app.add_argument("--json", action="store_true")

    # dormant-scan
    p_dor = sub.add_parser("dormant-scan", help="60-90d deterministic dormancy scan with 3 anti-false-kill guardrails.")
    p_dor.add_argument("--days", type=int, default=90)
    p_dor.add_argument("--min-age-days", type=int, default=60)
    p_dor.add_argument("--host-label", default="local")
    p_dor.add_argument("--merge-json", action="append", default=[])
    p_dor.add_argument("--expected-hosts", type=str, default="")
    p_dor.add_argument("--no-agent-sessions", action="store_true")
    p_dor.add_argument("--transcripts-dir", type=Path, default=None)
    p_dor.add_argument("--eval-runs-dir", type=Path, default=None)
    p_dor.add_argument("--personal-path", type=Path, default=None)
    p_dor.add_argument("--suppress-path", type=Path, default=None)
    p_dor.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            res = run_prepare(
                host_label=args.host_label,
                merge_json_paths=args.merge_json,
                until_ts=args.until,
                since_ts=args.since,
                work_dir=args.work_dir,
                batch_min_chars=args.batch_min_chars,
                batch_target_chars=args.batch_target_chars,
                batch_max_chars=args.batch_max_chars,
                include_eval_runs=args.include_eval_runs,
                no_agent_sessions=args.no_agent_sessions,
                exclude_patterns=tuple(p.strip() for p in args.exclude_project if p and p.strip()),
                archive_patterns=tuple(p.strip() for p in args.archive_project if p and p.strip()),
                transcripts_dir=args.transcripts_dir,
                eval_runs_dir=args.eval_runs_dir,
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
                reset_corrupt=args.reset_corrupt,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "expand-turns":
            res = run_expand_turns(args.work_dir, args.turn_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "verify":
            res = run_verify(
                manifest_path=args.manifest,
                candidate_paths=args.candidates,
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
                out_path=args.out,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        if args.command == "commit-dreaming":
            res = run_commit_dreaming(
                verified_path=args.verified,
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
                reset_corrupt=args.reset_corrupt,
            )
            # Privacy red line: stdout emits ONLY counts summary, never terms or utterances
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "show-pending":
            res = run_show_pending(
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                _print_pending_human(res)
            return 0

        if args.command == "set-note":
            note_val = sys.stdin.read() if args.note_stdin else args.note
            res = run_set_note(note=note_val, clear=args.clear)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res.get("cleared"):
                print("[OK] 已清除 hotwords-review.json 的 local_note。")
            else:
                print(f"[OK] 已更新 hotwords-review.json 的 local_note（{res['chars']} 字符）。")
            return 0

        if args.command == "apply":
            dec_raw = json.loads(sys.stdin.read()) if args.decisions == "-" else _load_json_non_symlink(Path(args.decisions))
            res = run_apply(
                decisions_payload=dec_raw,
                verified_path=args.verified,
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
                reset_corrupt=args.reset_corrupt,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        if args.command == "dormant-scan":
            exp_hosts = [h.strip() for h in args.expected_hosts.split(",") if h.strip()]
            res = run_dormant_scan(
                days=args.days,
                min_age_days=args.min_age_days,
                host_label=args.host_label,
                merge_json_paths=args.merge_json,
                expected_hosts=exp_hosts,
                no_agent_sessions=args.no_agent_sessions,
                transcripts_dir=args.transcripts_dir,
                eval_runs_dir=args.eval_runs_dir,
                personal_path=args.personal_path,
                suppress_path=args.suppress_path,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except (rs.ReviewStateError, ConfigError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
