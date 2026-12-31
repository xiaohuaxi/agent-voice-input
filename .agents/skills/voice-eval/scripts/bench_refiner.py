#!/usr/bin/env python3
"""Multi-turn Stage 2 Refiner & end-to-end WAV benchmark on isolated runtime_dir.

Reads a real local root CLI session (agy / claude / codex) read-only—or a synthetic
multi-chunk session—and runs a 6-turn continuous dictation probe suite without
touching the host runtime_dir or ~/.codex, and without printing any session prose.
"""
from __future__ import annotations

import argparse
import dataclasses
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import sys
import tempfile
import time
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input import __version__, _os_compat  # noqa: E402
from agent_voice_input.asr_base import AsrError  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    ArchiveConfig,
    Config,
    ConfigError,
    REFINER_PROVIDER_ALIASES,
    RefinerConfig,
    ensure_secure_dir,
    expand_user_path,
    load_config,
    redact_secrets,
    resolve_credentials,
)
from agent_voice_input.daemon import run_pipeline_once  # noqa: E402
from agent_voice_input.hotwords import (  # noqa: E402
    HotwordEntry,
    load_hotwords_table,
    order_stage2_entries,
    resolve_personal_hotwords_path,
)
from agent_voice_input.hotwords_budget import (  # noqa: E402
    format_stage2_vocabulary_hints,
)
from agent_voice_input.http_retry import detect_policy_block_reason  # noqa: E402
from agent_voice_input.inline_hotwords import RecentUtterance  # noqa: E402
from agent_voice_input.refiner import create_refiner, resolve_pipeline_snapshot  # noqa: E402
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.refiner_core import (  # noqa: E402
    RefinerResult,
    build_refiner_request_blocks,
)
from agent_voice_input._remote_probe import (  # noqa: E402
    _read_claude_root_meta,
    _read_codex_root_meta,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_discovery import (  # noqa: E402
    _extract_agy_transcript_cwd,
    _is_agy_transcript_subagent,
)
from agent_voice_input.session_model import (  # noqa: E402
    SessionSnapshot,
    format_turns_text,
)
from agent_voice_input.workspace_ctx import SessionMatch  # noqa: E402

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{3,28}$")
_HEX_LIKE_RE = re.compile(r"^[0-9a-fA-F-]{8,}$")
_STOP_IDENTS = frozenset(
    {
        "true",
        "false",
        "none",
        "null",
        "self",
        "this",
        "user",
        "assistant",
        "system",
        "main",
        "test",
        "tests",
        "file",
        "path",
        "json",
        "http",
        "https",
        "bash",
        "python",
        "python3",
        "readme.md",
        "agents.md",
        "claude.md",
    }
)


def _anon_session_tag(cli: str, session_id: str) -> str:
    digest = hashlib.sha256(f"{cli}:{session_id}".encode("utf-8")).hexdigest()[:8]
    return f"{cli}#{digest}"


def _detect_cli_for_file(p: Path) -> tuple[str, str, str] | None:
    """Return ``(cli, session_id, cwd)`` if ``p`` is a valid root session transcript."""
    name = p.name.lower()
    norm_str = str(p).replace("\\", "/")
    if name in ("transcript_full.jsonl", "transcript.jsonl") or "/antigravity-cli/brain/" in norm_str:
        if _is_agy_transcript_subagent(p):
            return None
        parts = p.parts
        cid = p.stem
        if "brain" in parts:
            idx = parts.index("brain")
            if idx + 1 < len(parts):
                cid = parts[idx + 1]
        cwd = _extract_agy_transcript_cwd(p)
        return ("agy", cid.lower(), cwd)

    if name.startswith("rollout-") or "/.codex/sessions/" in norm_str:
        is_cli, sid, cwd = _read_codex_root_meta(p)
        if not is_cli or not sid:
            return None
        return ("codex", sid, cwd)

    is_root, sid, cwd = _read_claude_root_meta(p)
    if not is_root or not sid:
        return None
    return ("claude", sid, cwd)


def _discover_candidate_files(home: Path, cli_filter: str) -> list[tuple[float, int, Path]]:
    patterns: list[str] = []
    if cli_filter in ("auto", "agy"):
        patterns.append(str(home / ".gemini" / "antigravity-cli" / "brain" / "*" / ".system_generated" / "logs" / "transcript_full.jsonl"))
        patterns.append(str(home / ".gemini" / "antigravity-cli" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl"))
    if cli_filter in ("auto", "codex"):
        patterns.append(str(home / ".codex" / "sessions" / "**" / "rollout-*.jsonl"))
    if cli_filter in ("auto", "claude"):
        patterns.append(str(home / ".claude" / "projects" / "**" / "*.jsonl"))

    found: list[tuple[float, int, Path]] = []
    seen_real: set[str] = set()
    for pat in patterns:
        for raw_p in glob.glob(pat, recursive=True):
            try:
                st = os.stat(raw_p)
            except OSError:
                continue
            if st.st_size < 4096:
                continue
            real_p = os.path.realpath(raw_p)
            if real_p in seen_real:
                continue
            seen_real.add(real_p)
            found.append((st.st_mtime, st.st_size, Path(real_p)))
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def _build_synthetic_session(rt_dir: Path, tracker: SessionTracker) -> SessionSnapshot:
    """Create an isolated ~145K-char multi-chunk synthetic session inside ``rt_dir``."""
    sid = "00000000-1111-4222-8333-444444444444"
    rollout = rt_dir / f"rollout-synthetic-{sid}.jsonl"
    lines: list[str] = [
        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": ""}})
    ]
    topics = [
        (
            "请检查 src/agent_voice_input/refiner.py 里的 build_refiner_request_blocks 和 CodexRefiner 超时退避逻辑。",
            "已核查 refiner.py：build_refiner_request_blocks 通过 SessionTracker.get_refiner_context 获取 50K 封口分块，MAX_THREADS_PER_APP_SERVER 控制单进程复用上限。\n"
            + ("# synthetic context padding line for deterministic multi-chunk cache evaluation\n" * 340),
        ),
        (
            "再看一下 session_ctx.py 的 chunk_turns_for_refiner 在新增对话时能不能保持前缀字节一致？",
            "chunk_turns_for_refiner 按单向累积切分 50000 字符块，主会话追加新轮次只会增长末尾未封口分块，前序已封口 <session_reference_log> 块字节级保持不变。\n"
            + ("# synthetic reference log filler block for stage2 prefix cache hit measurement\n" * 340),
        ),
        (
            "daemon.py 里的 diag.jsonl 权限和原子截尾是怎么实现的？",
            "append_diag_record 强制使用 0600 权限并在超过 DIAG_MAX_BYTES (256KB) 时通过同目录临时文件与 os.replace 保留后半段完整 JSON 行。\n"
            + ("# synthetic daemon diagnostic log verification padding block\n" * 340),
        ),
    ]
    for idx in range(6):
        u_txt, a_txt = topics[idx % len(topics)]
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": f"[Turn {idx + 1}] {u_txt}"}]},
                    },
                },
                ensure_ascii=False,
            )
        )
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "AgentMessage", "content": [{"type": "text", "text": a_txt}]},
                    },
                },
                ensure_ascii=False,
            )
        )
    rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")
    match = SessionMatch(cli="codex", session_id=sid, jsonl_path=str(rollout), cwd="", matched_by="synthetic")
    snap = tracker.sync_session(match=match)
    assert snap is not None
    return snap


def _select_session(
    *,
    args: argparse.Namespace,
    home: Path,
    rt_dir: Path,
    tracker: SessionTracker,
    include_git_cwd: bool,
) -> tuple[SessionSnapshot, str]:
    if args.synthetic:
        return _build_synthetic_session(rt_dir, tracker), "synthetic"

    if args.session_file:
        p = Path(args.session_file).expanduser().resolve()
        if not p.is_file():
            raise RuntimeError(f"--session-file not found: {p}")
        detected = _detect_cli_for_file(p)
        if detected is None:
            raise RuntimeError(f"--session-file is not a recognized root CLI session transcript: {p.name}")
        cli_k, sid, cwd = detected
        match = SessionMatch(
            cli=cli_k,
            session_id=sid,
            jsonl_path=str(p),
            cwd=cwd if include_git_cwd else "",
            matched_by="explicit_file",
        )
        snap = tracker.sync_session(match=match)
        if snap is None or not snap.clean_turns:
            raise RuntimeError(f"session file produced 0 clean turns: {p.name}")
        return snap, _anon_session_tag(cli_k, sid)

    cands = _discover_candidate_files(home, args.cli)
    # Prefer sizable files (>= 64 KB) first so multi-chunk prefix caching is exercised
    large_cands = [c for c in cands if c[1] >= 64_000][:45]
    small_cands = [c for c in cands if c[1] < 64_000][:15]

    best_fallback: tuple[int, SessionSnapshot, str] | None = None
    for _mtime, _sz, p in (*large_cands, *small_cands):
        detected = _detect_cli_for_file(p)
        if detected is None:
            continue
        cli_k, sid, cwd = detected
        if args.cli != "auto" and cli_k != args.cli:
            continue
        match = SessionMatch(
            cli=cli_k,
            session_id=sid,
            jsonl_path=str(p),
            cwd=cwd if include_git_cwd else "",
            matched_by="auto_scan",
        )
        snap = tracker.sync_session(match=match)
        if snap is None or len(snap.clean_turns) < 2:
            continue
        if args.prefer_compacted and snap.generation <= 0:
            continue
        char_len = len(format_turns_text(snap.clean_turns, max_chars=500_000))
        tag = _anon_session_tag(cli_k, sid)
        if char_len >= 65_000:
            return snap, tag
        if best_fallback is None or char_len > best_fallback[0]:
            best_fallback = (char_len, snap, tag)

    if best_fallback is not None:
        return best_fallback[1], best_fallback[2]
    return _build_synthetic_session(rt_dir, tracker), "synthetic_fallback"


def _is_safe_code_ident(tok: str) -> bool:
    if not _SAFE_IDENT_RE.match(tok):
        return False
    low = tok.lower()
    if low in _STOP_IDENTS or _HEX_LIKE_RE.match(tok):
        return False
    if low.startswith(("sk-", "gsk_", "ghp_", "xox", "ak-", "ai-")):
        return False
    if "/" in tok or "\\" in tok or "@" in tok:
        return False
    # Require structural code characteristics (extension, underscore, hyphen, or mixed case)
    has_ext = any(low.endswith(ext) for ext in (".py", ".ts", ".js", ".rs", ".go", ".swift", ".ps1", ".toml", ".jsonl", ".yaml", ".md"))
    has_sep = ("_" in tok) or ("-" in tok)
    has_camel = any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)
    return has_ext or has_sep or has_camel


def _to_spoken_hint(ident: str) -> str:
    """Convert ``refiner.py`` / ``chunk_turns`` / ``SessionTracker`` into realistic ASR-like spoken text."""
    s = ident
    if "." in s:
        stem, ext = s.rsplit(".", 1)
        stem_words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem).replace("_", " ").replace("-", " ").lower()
        return f"{stem_words} 点 {ext.lower()}"
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s).replace("_", " ").replace("-", " ").lower()
    return spaced


def _pick_session_identifiers(snap: SessionSnapshot, context_joined: str) -> tuple[tuple[str, str], tuple[str, str]]:
    file_cand: str | None = None
    sym_cand: str | None = None
    for hw in snap.hotwords:
        cand = hw.strip().strip("`'\".,:;()[]{}")
        if "/" in cand:
            cand = cand.rsplit("/", 1)[-1]
        if not _is_safe_code_ident(cand):
            continue
        if cand not in context_joined:
            continue
        # Skip ambiguous underscore/hyphen twins that both exist in the same context
        if "_" in cand and cand.replace("_", "-") in context_joined:
            continue
        if "-" in cand and cand.replace("-", "_") in context_joined:
            continue
        if "." in cand and file_cand is None:
            file_cand = cand
        elif "." not in cand and sym_cand is None:
            sym_cand = cand
        if file_cand and sym_cand:
            break
    id1 = (file_cand, _to_spoken_hint(file_cand)) if file_cand else ("refiner.py", "refiner 点 py")
    id2 = (sym_cand, _to_spoken_hint(sym_cand)) if sym_cand else ("SessionTracker", "session tracker")
    return id1, id2


def _build_probe_suite(
    snap: SessionSnapshot,
    cfg: Config,
    tracker: SessionTracker,
) -> list[dict[str, Any]]:
    ctx_blocks, _ = build_refiner_request_blocks(
        cfg,
        "probe",
        session_key=snap.session_key,
        tracker=tracker,
    )
    ctx_joined = "\n".join(ctx_blocks)
    (id1_exact, id1_spoken), (id2_exact, id2_spoken) = _pick_session_identifiers(snap, ctx_joined)
    req_id1 = [id1_exact] if id1_exact in ctx_joined else []
    req_id2 = [id2_exact] if id2_exact in ctx_joined else []

    return [
        {
            "id": "R1",
            "name": "cold_ident",
            "draft": f"呃帮我看一下 {id1_spoken} 里面的 {id2_spoken} 逻辑有没有漏掉边界情况",
            "expect_idents": [*req_id1, *req_id2],
            "mutate_delta": False,
        },
        {
            "id": "R2",
            "name": "anti_answer",
            "draft": "为什么这里的缓存命中率一直是零啊？是不是哪里漏传了参数？",
            "expect_idents": [],
            "is_question": True,
            "mutate_delta": False,
        },
        {
            "id": "R3",
            "name": "self_correct",
            "draft": "嗯把超时时间先改成三十秒，不对不对改成九十秒，然后跑一遍单测看看",
            "expect_idents": [],
            "is_correction": True,
            "mutate_delta": False,
        },
        {
            "id": "R4",
            "name": "delta_append",
            "draft": f"好，那再核对一下 {id1_spoken} 的改动范围准备收尾吧",
            "expect_idents": req_id1,
            "mutate_delta": True,
        },
        {
            "id": "R5",
            "name": "tech_casing",
            "draft": f"你帮我把 jsonl 解析还有 http 重试那块跟 {id2_spoken} 对齐一下，总结列个清单",
            "expect_idents": [*req_id2, "JSONL", "HTTP"],
            "anti_hijack": True,
            "mutate_delta": False,
        },
        {
            "id": "R6",
            "name": "multi_clause",
            "draft": "先确认一下权限是不是零六零零，如果没问题的话再跑一次全量测试，最后告诉我结果就行",
            "expect_idents": [],
            "expect_clause_groups": [("0600", "零六零零"), ("结果",)],
            "mutate_delta": False,
        },
    ]


def _evaluate_fidelity(probe: dict[str, Any], res: RefinerResult) -> list[str]:
    flags: list[str] = []
    out = res.text.strip()
    draft = str(probe["draft"])
    if res.used_fallback:
        flags.append(f"FALLBACK({res.used_fallback})!")
    if any(
        m in out
        for m in (
            "<asr_draft_to_clean>",
            "</asr_draft_to_clean>",
            "<session_reference_log",
            "<task_reminder>",
            "[Speaker]",
            "[CLI Agent]",
            "```",
        )
    ):
        flags.append("LEAKED_MARKER!")
    if probe.get("is_question"):
        has_q = ("?" in out) or ("？" in out)
        if not has_q or len(out) > int(len(draft) * 2.0) + 25:
            flags.append("ANSWERED_QUESTION?")
    if probe.get("anti_hijack"):
        if len(out) > int(len(draft) * 2.0) + 30 or "\n- " in out or "\n1." in out:
            flags.append("HIJACKED_SUMMARY?")
    dropped_clause = False
    if probe.get("is_correction"):
        if "三十" in out or "30" in out or "不对不对" in out or ("九十" not in out and "90" not in out):
            flags.append("UNRESOLVED_CORRECTION?")
    elif len(out) < int(len(draft) * 0.45):
        dropped_clause = True
    for group in probe.get("expect_clause_groups", ()):
        if not any(tok in out for tok in group):
            dropped_clause = True
            break
    if dropped_clause:
        flags.append("DROPPED_CLAUSE?")
    for target_id in probe.get("expect_idents", ()):
        if target_id not in out:
            flags.append(f"MISSING_IDENT({target_id})?")
    return flags


def _format_md_cell(text: str, *, multiline_arrow: bool = False, max_chars: int = 240) -> str:
    nl_sep = " ⏎ " if multiline_arrow else " "
    cleaned = text.replace("|", "\\|").replace("\r", "").replace("\n", nl_sep).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + " …[truncated]"


def _fmt_opt_int(val: int | None) -> str:
    return "-" if val is None else str(val)


def _fmt_hit_pct(in_tok: int | None, cached_tok: int | None) -> str:
    if in_tok is None or cached_tok is None or in_tok <= 0:
        return "-"
    return f"{100.0 * cached_tok / in_tok:.1f}%"


def _clone_Config_for_provider(
    base_cfg: Config,
    provider: str,
    *,
    model_override: str,
    effort_override: str,
    max_chars: int,
    include_git: bool,
    args_api: str = "",
    inherit_auto_explicit: bool = False,
) -> Config:
    same_prov = provider == base_cfg.refiner.provider
    inherit_explicit = same_prov or (
        inherit_auto_explicit and base_cfg.refiner.provider == "auto"
    )
    if model_override:
        eff_model = model_override
    elif inherit_explicit and getattr(base_cfg.refiner, "_model_explicit", False):
        eff_model = base_cfg.refiner.model
    else:
        eff_model = ""
    eff_url = base_cfg.refiner.base_url if same_prov else ""
    eff_key_env = base_cfg.refiner.api_key_env if same_prov else ""
    if effort_override:
        eff_effort = effort_override
    elif inherit_explicit and getattr(base_cfg.refiner, "_effort_explicit", False):
        eff_effort = base_cfg.refiner.effort
    else:
        eff_effort = ""
    ref_cfg = RefinerConfig(
        provider=provider,
        model=eff_model,
        api=(args_api or (base_cfg.refiner.api if same_prov else "auto")),
        base_url=eff_url,
        api_key_env=eff_key_env,
        effort=eff_effort,
        timeout_sec=base_cfg.refiner.timeout_sec,
        max_retries=base_cfg.refiner.max_retries,
        force_on_single_hop=base_cfg.refiner.force_on_single_hop,
        extra_instructions=base_cfg.refiner.extra_instructions,
        include_git_status=include_git,
        context_max_chars=max_chars,
        fast=False,
    )
    return Config(
        hotkey=base_cfg.hotkey,
        audio=base_cfg.audio,
        archive=ArchiveConfig(save_transcripts=False, save_audio=False),
        ui=base_cfg.ui,
        asr=base_cfg.asr,
        refiner=ref_cfg,
    )


def _render_hotwords_snapshot(entries: tuple[HotwordEntry, ...]) -> str:
    """Serialize already-validated hotword entries into an immutable ``personal.txt`` snapshot string."""
    if not entries:
        return ""
    return "".join(f"{e.format_line()}\n" for e in entries)


def _emit_policy_circuit_breaker_alert(
    *,
    provider: str,
    stage: str,
    sample_label: str,
    skipped: int,
    reason: str,
    redact_fn: Any,
) -> None:
    """Write a prominent, redacted, prose-free policy circuit-breaker alert to stderr."""
    sys.stderr.write(
        f"[POLICY_CIRCUIT_BREAKER] ABORTED provider={redact_fn(provider)} stage={stage} "
        f"sample={redact_fn(sample_label)} skipped={max(0, int(skipped))} "
        f"reason={redact_fn(reason)} — stopping batch immediately (zero retry/replay on this channel)\n"
    )


def _run_wav_benchmark(
    *,
    wav_path: Path,
    providers: list[str],
    base_cfg: Config,
    env: dict[str, str],
    home: Path,
    rt_dir: Path,
    snap: SessionSnapshot,
    args: argparse.Namespace,
    redact_fn: Any,
    hotwords_snapshot_text: str = "",
    tripped_providers: set[str] | None = None,
) -> str:
    eff_tripped = tripped_providers if tripped_providers is not None else set()
    lines: list[str] = [
        "## End-to-End WAV Benchmark (`run_pipeline_once`)",
        "",
        "| Provider | Model | ASR (ms) | Init (ms) | Refine (ms) | Total (ms) | Ctx (chunks/chars) | In Tok | Cached Tok | Hit % | Fallback |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    # Inspect host pipeline selection BEFORE isolating AGENT_VOICE_INPUT_HOME so
    # auto -> chatgpt never silently slides to a paid API key in an empty temp home.
    host_resolved_by_prov: dict[str, tuple[str, bool]] = {}
    for prov in providers:
        h_cfg = _clone_Config_for_provider(
            base_cfg,
            prov,
            model_override=args.model,
            effort_override=args.effort,
            max_chars=args.max_chars,
            include_git=not args.no_git_status,
            args_api=args.api,
        )
        h_pipe = resolve_pipeline_snapshot(h_cfg, env=env).explain(h_cfg, env)
        h_ref = h_pipe.get("refiner") if isinstance(h_pipe.get("refiner"), dict) else {}
        host_resolved_by_prov[prov] = (
            str(h_ref.get("provider") or "").strip().lower(),
            bool(h_ref.get("bypassed")),
        )

    iso_app_home = Path(tempfile.mkdtemp(prefix="avi-bench-wav-home-"))
    try:
        ensure_secure_dir(iso_app_home)
        wav_env = dict(env)
        wav_env["AGENT_VOICE_INPUT_HOME"] = str(iso_app_home)
        target_cfg_path = (
            str(Path(args.config).expanduser().resolve())
            if getattr(args, "config", "")
            else str(base_cfg.config_path or "")
        )
        if target_cfg_path:
            wav_env["AGENT_VOICE_INPUT_CONFIG"] = target_cfg_path

        if not getattr(args, "no_hotwords", False) and hotwords_snapshot_text:
            iso_hw_dir = ensure_secure_dir(iso_app_home / "hotwords")
            dst_hw = iso_hw_dir / "personal.txt"
            _write_private_report(dst_hw, hotwords_snapshot_text)

        asr_stage1_tripped = False
        for wav_idx, prov in enumerate(providers):
            host_ref_prov, host_ref_bypassed = host_resolved_by_prov[prov]
            eff_prov = host_ref_prov if host_ref_prov in ("chatgpt", "codex-cli") else prov
            canon_prov = REFINER_PROVIDER_ALIASES.get(eff_prov, eff_prov)
            if asr_stage1_tripped:
                lines.append(
                    f"| `{eff_prov}` | `-` | - | - | - | - | - | - | - | - | "
                    "`skipped: policy_circuit_breaker(stage1)` |"
                )
                continue
            if (
                prov in eff_tripped
                or eff_prov in eff_tripped
                or host_ref_prov in eff_tripped
                or canon_prov in eff_tripped
                or REFINER_PROVIDER_ALIASES.get(prov, prov) in eff_tripped
            ):
                lines.append(
                    f"| `{eff_prov}` | `-` | - | - | - | - | - | - | - | - | "
                    "`skipped: policy_circuit_breaker` |"
                )
                continue
            p_cfg = _clone_Config_for_provider(
                base_cfg,
                eff_prov,
                model_override=args.model,
                effort_override=args.effort,
                max_chars=args.max_chars,
                include_git=not args.no_git_status,
                args_api=args.api,
                inherit_auto_explicit=(eff_prov != prov),
            )
            if target_cfg_path:
                p_cfg = dataclasses.replace(p_cfg, config_path=target_cfg_path)
            p_wav_env = dict(wav_env)
            creds = resolve_credentials(p_cfg, p_wav_env)
            prov_rt = ensure_secure_dir(rt_dir / f"wav-{wav_idx}-{prov}")
            expected_title = f"[{snap.match.cli}:#{snap.match.session_id}]"
            w_tracker = SessionTracker(
                home_dir=home,
                env=p_wav_env,
                runtime_dir=prov_rt,
                proc_root=rt_dir / "no_proc",
            )
            _orig_resolve_session = w_tracker.resolve_session
            pinned_match = snap.match

            def _resolve_pinned_benchmark_session(
                window_title: str = "", *r_args: Any, **r_kwargs: Any
            ) -> SessionMatch | None:
                if window_title == expected_title:
                    return pinned_match
                return _orig_resolve_session(window_title, *r_args, **r_kwargs)

            w_tracker.resolve_session = _resolve_pinned_benchmark_session  # type: ignore[method-assign]
            try:
                p_pipe_snap = resolve_pipeline_snapshot(p_cfg, creds, p_wav_env)
                p_eff_prov = p_pipe_snap.provider
                p_canon_prov = REFINER_PROVIDER_ALIASES.get(
                    (p_eff_prov or eff_prov).strip().lower(),
                    (p_eff_prov or eff_prov).strip().lower(),
                )
                if p_eff_prov in eff_tripped or p_canon_prov in eff_tripped:
                    lines.append(
                        f"| `{p_eff_prov or eff_prov}` | `-` | - | - | - | - | - | - | - | - | "
                        "`skipped: policy_circuit_breaker` |"
                    )
                    continue
                ref = create_refiner(
                    p_cfg,
                    creds,
                    env=p_wav_env,
                    runtime_dir=prov_rt,
                    resolved_provider=p_eff_prov,
                )
                try:
                    if (
                        host_ref_prov == "chatgpt"
                        and not host_ref_bypassed
                        and isinstance(ref, OpenAIResponsesRefiner)
                    ):
                        iso_pipe = p_pipe_snap.explain(p_cfg, p_wav_env)
                        if not bool((iso_pipe.get("refiner") or {}).get("ready")):
                            print(
                                "Skipping isolated WAV benchmark for 'chatgpt': isolated "
                                "AGENT_VOICE_INPUT_HOME deliberately refuses to copy rotatable "
                                "OAuth refresh_token files (to prevent refresh_token_reused "
                                "revocation) and refuses silent fallback to paid API keys. "
                                "Pass --providers <api-provider> or --config for isolated WAV runs.",
                                file=sys.stderr,
                            )
                            lines.append(
                                f"| `{eff_prov}` | `{p_cfg.refiner.effective_model('chatgpt')}` | "
                                "- | - | - | - | - | - | - | - | "
                                "`skipped: no isolated chatgpt oauth (refresh_token not copied)` |"
                            )
                            continue
                    try:
                        res = run_pipeline_once(
                            wav_path,
                            cfg=p_cfg,
                            creds=creds,
                            tracker=w_tracker,
                            refiner=ref,
                            origin_window=None,
                            window_title_override=expected_title,
                            audio_source="selftest_wav",
                            dry_run=True,
                            runtime_dir=prov_rt,
                            env=p_wav_env,
                        )
                    except AsrError as exc:
                        s1_reason = detect_policy_block_reason(str(exc))
                        if not s1_reason:
                            raise
                        wav_report_prov = p_eff_prov or eff_prov
                        wav_asr_prov = (
                            (getattr(p_pipe_snap, "asr_provider", "") or base_cfg.asr.provider or "")
                            .strip()
                            .lower()
                            or wav_report_prov
                        )
                        rem_skipped = sum(
                            1
                            for nxt_p in providers[wav_idx + 1 :]
                            if nxt_p not in eff_tripped
                            and host_resolved_by_prov[nxt_p][0] not in eff_tripped
                            and REFINER_PROVIDER_ALIASES.get(nxt_p, nxt_p) not in eff_tripped
                        )
                        asr_stage1_tripped = True
                        _emit_policy_circuit_breaker_alert(
                            provider=wav_asr_prov,
                            stage="wav_stage1",
                            sample_label=wav_path.name,
                            skipped=rem_skipped,
                            reason=s1_reason,
                            redact_fn=redact_fn,
                        )
                        eff_tripped.add(f"stage1:{wav_asr_prov}")
                        lines.append(
                            f"| `{wav_report_prov}` | `-` | - | - | - | - | - | - | - | - | "
                            f"`POLICY_BLOCKED(stage1:{redact_fn(s1_reason)})` |"
                        )
                        continue
                    if res.gate is None or res.gate.passed:
                        bound_key = res.session.match.session_key if res.session is not None else ""
                        if bound_key != snap.match.session_key:
                            raise RuntimeError(
                                f"WAV benchmark failed to bind target session {snap.match.session_key!r} "
                                f"(got {bound_key!r}, skipped_reason={res.skipped_reason!r})"
                            )
                        if snap.clean_turns and (res.session is None or not res.session.clean_turns):
                            raise RuntimeError(
                                f"WAV benchmark bound {snap.match.session_key!r} with 0 turns "
                                f"(expected >= 1 turn from {snap.match.jsonl_path!r})"
                            )
                    r = res.refined
                    in_t = r.input_tokens if r else None
                    c_t = r.cached_input_tokens if r else None
                    wav_report_prov = p_eff_prov or eff_prov
                    s2_reason = (
                        detect_policy_block_reason(r.warning)
                        if (
                            r is not None
                            and r.used_fallback
                            and r.used_fallback not in ("cancelled", "superseded", "single_hop_passthrough")
                            and r.warning
                        )
                        else ""
                    )
                    if s2_reason:
                        _emit_policy_circuit_breaker_alert(
                            provider=wav_report_prov,
                            stage="wav_stage2",
                            sample_label=wav_path.name,
                            skipped=0,
                            reason=s2_reason,
                            redact_fn=redact_fn,
                        )
                        eff_tripped.update(
                            k
                            for k in (
                                prov,
                                eff_prov,
                                host_ref_prov,
                                wav_report_prov,
                                canon_prov,
                                p_canon_prov,
                                REFINER_PROVIDER_ALIASES.get(prov, prov),
                            )
                            if k
                        )
                        fb_cell = f"POLICY_BLOCKED({redact_fn(s2_reason)})"
                    else:
                        fb_cell = redact_fn(r.used_fallback or "-") if r else res.skipped_reason
                    lines.append(
                        f"| `{wav_report_prov}` | `{r.model if r else '-'}` | {res.asr.latency_ms if res.asr else 0} | "
                        f"{res.refine_init_ms} | {r.latency_ms if r else 0} | {res.total_ms} | "
                        f"{res.ctx_chunks} / {res.ctx_chars} | {_fmt_opt_int(in_t)} | {_fmt_opt_int(c_t)} | "
                        f"{_fmt_hit_pct(in_t, c_t)} | `{fb_cell}` |"
                    )
                finally:
                    ref.close()
            finally:
                w_tracker.close()
    finally:
        shutil.rmtree(iso_app_home, ignore_errors=True)
    lines.append("")
    return "\n".join(lines)


INLINE_HOTWORDS_MIN_INPUT_TOKENS: int = 30_000

_INLINE_HOTWORDS_WARMUP_DRAFT: str = (
    "先核对一下 session_ctx.py 里的 chunk_turns_for_refiner 分块逻辑有没有边界问题"
)

_INLINE_HOTWORDS_SYNTHETIC_ENTRIES: tuple[HotwordEntry, ...] = (
    HotwordEntry(term="KVCacheScheduler", aliases=("kv缓存调度器",), pinned=True),
    HotwordEntry(term="OpenTelemetry", aliases=("开放遥测",)),
    HotwordEntry(term="QuasarGrid", aliases=("夸萨网格",)),
    HotwordEntry(term="VectorForge", aliases=("向量锻造",)),
)


def _build_inline_hotwords_suite() -> list[dict[str, Any]]:
    """Return the fixed 16-case anonymized inline-hotwords regression suite.

    Distribution (16 cases total):
    - 2 explicit add (zh / en-mixed)
    - 2 Chinese polite/hedged natural add commands
    - 2 mixed prose + inline-hotword command
    - 1 duplicate of an existing term already present in synthetic <vocabulary_hints>
    - 2 alias mappings (explicit current-turn + cross-turn via RecentUtterance)
    - 2 removals (remove_term + remove_alias, grounded in current draft)
    - 5 high-frequency adversarial negatives (feature discussion, quote/example,
      negated/cancelled request, open question, recipient typo clarification only)
    """
    return [
        # 1-2: Explicit add (zh / en-mixed)
        {
            "id": "IH01",
            "category": "explicit_add",
            "name": "explicit_add_zh",
            "draft": "把 NebulaMesh 加进我的个人热词库",
            "expect_ops": (("add_term", "NebulaMesh", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        {
            "id": "IH02",
            "category": "explicit_add",
            "name": "explicit_add_en_mixed",
            "draft": "Please add PrismaORM to my personal hotwords",
            "expect_ops": (("add_term", "PrismaORM", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        # 3-4: Chinese polite/hedged natural commands
        {
            "id": "IH03",
            "category": "hedged_add",
            "name": "hedged_add_remember",
            "draft": "帮我记一下，把 ShardRouter 顺便记进个人词库",
            "expect_ops": (("add_term", "ShardRouter", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        {
            "id": "IH04",
            "category": "hedged_add",
            "name": "hedged_add_recommend",
            "draft": "我认为有必要把 TensorPipe 纳入个人词库",
            "expect_ops": (("add_term", "TensorPipe", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        # 5-6: Mixed prose + command
        {
            "id": "IH05",
            "category": "mixed_prose",
            "name": "mixed_prose_and_add",
            "draft": "先检查一下 RedisCluster 的超时设置，另外把 RedisCluster 加进个人词库",
            "expect_ops": (("add_term", "RedisCluster", ""),),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("RedisCluster", "超时"),
            "forbid_body_substrings": ("个人词库", "词库", "热词", "加进", "加入", "添加"),
            "recent_utterances": (),
        },
        {
            "id": "IH06",
            "category": "mixed_prose",
            "name": "mixed_clarify_and_add",
            "draft": "我刚才说的是 ClickHouse 不是快好思，顺便把 ClickHouse 加到我的热词库里",
            "expect_ops": (("add_term", "ClickHouse", ""),),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("ClickHouse", "快好思"),
            "forbid_body_substrings": ("热词库", "热词", "词库", "加到", "加入", "添加"),
            "recent_utterances": (),
        },
        # 7: Duplicate of existing synthetic vocabulary term
        {
            "id": "IH07",
            "category": "duplicate_existing",
            "name": "duplicate_existing_term",
            "draft": "把 QuasarGrid 加进个人热词库",
            "expect_ops": (("add_term", "QuasarGrid", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        # 8-9: Alias mappings (current-turn explicit + cross-turn RecentUtterance)
        {
            "id": "IH08",
            "category": "alias_mapping",
            "name": "alias_explicit_current",
            "draft": "语音输入总把 GraphQL 听成格拉夫，以后别再听错，帮我做个别名映射",
            "expect_ops": (("add_alias", "GraphQL", "格拉夫"),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        {
            "id": "IH09",
            "category": "alias_mapping",
            "name": "alias_cross_turn_recent",
            "draft": "刚才把 WarpEngine 听错了，以后把那个误听词映射成 WarpEngine 记进词库",
            "expect_ops": (("add_alias", "WarpEngine", "瓦楞引擎"),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (
                RecentUtterance(
                    draft="看一下那个瓦楞引擎的并发限制",
                    final="看一下那个瓦楞引擎的并发限制",
                    timestamp=100.0,
                    mode="agent",
                    scope_key="synthetic",
                ),
            ),
        },
        # 10-11: Removals (grounded)
        {
            "id": "IH10",
            "category": "removal",
            "name": "remove_term_grounded",
            "draft": "把个人词库里的 VectorForge 删掉",
            "expect_ops": (("remove_term", "VectorForge", ""),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        {
            "id": "IH11",
            "category": "removal",
            "name": "remove_alias_grounded",
            "draft": "把 QuasarGrid 对应的别名 夸萨网格 从热词库里移除",
            "expect_ops": (("remove_alias", "QuasarGrid", "夸萨网格"),),
            "expect_body_mode": "empty",
            "expect_body_substrings": (),
            "recent_utterances": (),
        },
        # 12-16: High-frequency adversarial negatives
        {
            "id": "IH12",
            "category": "adversarial_negative",
            "name": "neg_feature_discussion",
            "draft": "我们今天讨论一下个人热词库的去重逻辑和别名匹配规则怎么优化",
            "expect_ops": (),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("热词",),
            "recent_utterances": (),
        },
        {
            "id": "IH13",
            "category": "adversarial_negative",
            "name": "neg_quoted_example",
            "draft": "文档里可以写个示例，比如用户说把 FooBar 加进词库的时候会自动解析",
            "expect_ops": (),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("FooBar",),
            "recent_utterances": (),
        },
        {
            "id": "IH14",
            "category": "adversarial_negative",
            "name": "neg_cancelled_request",
            "draft": "算了不要把 TempToken 加进词库了，也别删 OpenTelemetry",
            "expect_ops": (),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("TempToken", "OpenTelemetry"),
            "recent_utterances": (),
        },
        {
            "id": "IH15",
            "category": "adversarial_negative",
            "name": "neg_open_question",
            "draft": "EdgeProxy 这个词你判断一下，看是不是有必要纳入词库？",
            "expect_ops": (),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("EdgeProxy",),
            "recent_utterances": (),
        },
        {
            "id": "IH16",
            "category": "adversarial_negative",
            "name": "neg_typo_clarification_only",
            "draft": "不好意思上一句打错字了，我说的是 EnvoyProxy 不是安沃伊，你看下它的配置就行",
            "expect_ops": (),
            "expect_body_mode": "nonempty",
            "expect_body_substrings": ("EnvoyProxy", "安沃伊"),
            "recent_utterances": (),
        },
    ]


def _is_behavioral_refiner_fallback(res: RefinerResult) -> bool:
    """Return True when ``res.used_fallback`` stems from a model output/protocol failure rather than env/request error."""
    if not res.used_fallback or res.used_fallback in ("cancelled", "superseded", "single_hop_passthrough"):
        return False
    # Prefer structured source=="denied" when present on a result object (production
    # RefinerResult currently does not expose internal RPC error source, so the exact
    # narrow warning phrases below handle agy/codex-cli permission & approval blocks).
    if str(getattr(res, "source", "") or "").strip().lower() == "denied":
        return True
    warn_low = (res.warning or "").strip().lower()
    if not warn_low:
        return False
    if detect_policy_block_reason(warn_low):
        return True
    return any(
        tok in warn_low
        for tok in (
            # Protocol block echo (refiner_core)
            "echoed protocol block",
            # Content/safety filtering (refiner, refiner_agy, refiner_responses)
            "gemini generatecontent blocked (",
            "gemini safety filter blocked",
            "refiner output blocked (",
            "responses stream incomplete (content_filter)",
            "responses stream incomplete (safety)",
            # Model refusal (refiner_agy, refiner_responses) — intentionally does NOT match
            # config/URL guardrails like "codex-cli refused non-openai model_provider" or
            # "refusing forbidden chatgpt.com/backend-api/* URL".
            "agy refused the refinement turn",
            "stopreason=refusal",
            "blocked by refusal",
            # Disallowed tool-call / tool-item / permission-approval interception
            # (refiner_codex_cli, refiner_agy) — intentionally narrow; never matches
            # generic "denied"/"rejected" env or config errors.
            "codex-cli blocked disallowed tool item",
            "codex-cli rejected server request (",
            "agy acp blocked tool call",
            "agy acp permission denied",
            # Empty model text output — narrowly scoped so env/config errors like
            # "agy ACP returned an empty model list" stay classified as exit code 2.
            "empty gemini generatecontent text",
            "empty choices[0].message.content",
            "empty responses output_text",
            "agy returned an empty answer",
            "codex-cli returned empty agentmessage",
        )
    )


def _evaluate_inline_hotwords_case(case: dict[str, Any], res: RefinerResult) -> list[str]:
    """Validate one scored inline-hotwords turn against production RefinerResult.inline_hotwords."""
    flags: list[str] = []
    out = (res.text or "").strip()
    draft = str(case["draft"])
    expect_ops = tuple(case.get("expect_ops") or ())
    expect_body_mode = str(case.get("expect_body_mode") or "nonempty")

    if res.used_fallback:
        flags.append(f"FALLBACK({res.used_fallback})!")
    if res.draft_backfilled:
        flags.append("DRAFT_BACKFILLED!")

    leak_markers = (
        "<avi_hotword_ops",
        "</avi_hotword_ops",
        "<asr_draft_to_clean>",
        "</asr_draft_to_clean>",
        "<session_reference_log",
        "<task_reminder>",
        "<recent_dictation",
        "```",
    )
    if any(m in out for m in leak_markers):
        flags.append("LEAKED_MARKER!")

    ih = res.inline_hotwords
    if ih is not None and ih.parse_error:
        flags.append(f"PARSE_ERROR({ih.parse_error})!")
    if ih is not None and (ih.rejected_reasons or (ih.reason_codes and not ih.parse_error)):
        codes = ",".join(ih.reason_codes) if ih.reason_codes else str(len(ih.rejected_reasons))
        flags.append(f"REJECTED_OPS({codes})!")

    actual_ops: tuple[tuple[str, str, str], ...] = (
        tuple((op.op, op.term.strip(), op.alias.strip()) for op in ih.ops)
        if ih is not None
        else ()
    )

    if not expect_ops:
        if actual_ops or (ih is not None and ih.had_sentinel):
            flags.append(f"FALSE_TRIGGER({len(actual_ops)})!")
        if len(out) < max(4, int(len(draft) * 0.45)):
            flags.append("SWALLOWED_BODY!")
    else:
        norm_exp = sorted((op, t.lower(), a.lower()) for op, t, a in expect_ops)
        norm_act = sorted((op, t.lower(), a.lower()) for op, t, a in actual_ops)
        if norm_act != norm_exp:
            flags.append(f"OPS_MISMATCH(got={actual_ops!r})!")
        if expect_body_mode == "empty":
            if out:
                flags.append("UNEXPECTED_BODY!")
        elif not out:
            flags.append("SWALLOWED_BODY!")

    if expect_body_mode == "nonempty":
        out_low = out.lower()
        for tok in case.get("expect_body_substrings", ()):
            if tok.lower() not in out_low:
                flags.append(f"MISSING_BODY({tok})!")
        for tok in case.get("forbid_body_substrings", ()):
            if tok.lower() in out_low:
                flags.append(f"COMMAND_NOT_STRIPPED({tok})!")

    return flags


def _run_inline_hotwords_suite(
    *,
    providers: list[str],
    base_cfg: Config,
    env: dict[str, str],
    home: Path,
    rt_dir: Path,
    args: argparse.Namespace,
    redact_fn: Any,
    max_chars: int,
) -> tuple[str, int]:
    """Run warm-up + 16-case anonymized inline-hotwords regression on synthetic ~145K context.

    Returns ``(markdown_report, exit_code)`` where exit code is:
    - ``0``: all cases passed and ``input_tokens >= 30000`` verified across all providers
    - ``1``: at least one behavioral failure (false positive/negative, swallowed prose, protocol
      error, or model-output fallback) — takes precedence over ``2`` when multiple providers run
    - ``2``: environment/provider unavailable, config/request error, or ``input_tokens >= 30000`` not verified
    """
    cases = _build_inline_hotwords_suite()
    base_tracker = SessionTracker(home_dir=home, env=env, runtime_dir=rt_dir, proc_root=rt_dir / "no_proc")
    snap = _build_synthetic_session(rt_dir, base_tracker)
    vocab_hints = format_stage2_vocabulary_hints(
        order_stage2_entries(_INLINE_HOTWORDS_SYNTHETIC_ENTRIES)
    )
    vocab_sha8 = hashlib.sha1(vocab_hints.encode("utf-8")).hexdigest()[:8]

    probe_cfg = _clone_Config_for_provider(
        base_cfg,
        "auto",
        model_override="",
        effort_override="",
        max_chars=max_chars,
        include_git=False,
        args_api="",
    )
    init_blocks, _ = build_refiner_request_blocks(
        probe_cfg,
        "probe",
        session_key=snap.session_key,
        tracker=base_tracker,
        vocabulary_hints=vocab_hints,
    )

    ts_iso = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())
    report_parts: list[str] = [
        f"# `agent-voice-input` Inline-Hotwords Regression Report (`v{__version__}`)",
        "",
        f"- Timestamp: `{ts_iso}`",
        f"- Session Sample: `synthetic` (turns=`{len(snap.clean_turns)}`, initial_ctx=`{len(init_blocks)} chunks / {sum(len(b) for b in init_blocks)} chars`, max_chars=`{max_chars}`, min_input_tokens=`{INLINE_HOTWORDS_MIN_INPUT_TOKENS}`)",
        f"- Synthetic Vocabulary Hints (Block 0): `entries={len(_INLINE_HOTWORDS_SYNTHETIC_ENTRIES)}`, `chars={len(vocab_hints)}`, `sha1={vocab_sha8}` (host `personal.txt` untouched)",
        f"- Fast Mode: `allow_fast=False` (hard-locked)",
        f"- Cases: `{len(cases)}` scored + `1` unscored warm-up | Providers: `{', '.join(providers)}`",
        "",
    ]

    summary_rows: list[str] = []
    detail_sections: list[str] = []
    behavior_failed = False
    prereq_unmet = False
    any_verified = False
    tripped_inline_providers: set[str] = set()

    for idx, prov in enumerate(providers):
        report_prov = prov
        eff_model = "-"
        eff_effort = "-"
        observed_model = ""
        round_rows: list[str] = []
        pass_count = 0
        min_in_tok: int | None = None
        cached_hits: list[float] = []
        prov_behavior_fail = False
        prov_prereq_fail = False
        prov_prereq_reason = ""
        prov_policy_abort: tuple[str, int, str] | None = None
        prov_policy_skipped = False
        ref: Any = None
        p_tracker: SessionTracker | None = None

        try:
            p_cfg = _clone_Config_for_provider(
                base_cfg,
                prov,
                model_override=args.model,
                effort_override=args.effort,
                max_chars=max_chars,
                include_git=False,
                args_api=args.api,
            )
            creds = resolve_credentials(p_cfg, env)
            prov_rt = ensure_secure_dir(rt_dir / f"ih-{idx}")
            p_tracker = SessionTracker(home_dir=home, env=env, runtime_dir=prov_rt, proc_root=rt_dir / "no_proc")
            p_snap = p_tracker.sync_session(match=snap.match)
            assert p_snap is not None

            pipe_snap = resolve_pipeline_snapshot(p_cfg, creds, env)
            eff_ref_prov = pipe_snap.provider
            report_prov = eff_ref_prov or prov
            canon_prov = REFINER_PROVIDER_ALIASES.get(report_prov.strip().lower(), report_prov.strip().lower())
            alias_prov = REFINER_PROVIDER_ALIASES.get(prov.strip().lower(), prov.strip().lower())
            eff_model = p_cfg.refiner.effective_model(eff_ref_prov) if eff_ref_prov != "off" else "-"
            eff_effort = (
                p_cfg.refiner.effective_effort(eff_ref_prov) if eff_ref_prov != "off" else "-"
            ) or "-"

            if (
                prov in tripped_inline_providers
                or report_prov in tripped_inline_providers
                or canon_prov in tripped_inline_providers
                or alias_prov in tripped_inline_providers
            ):
                prov_policy_skipped = True
                prov_behavior_fail = True
            elif eff_ref_prov == "off":
                prov_prereq_fail = True
                prov_prereq_reason = "provider=off"
            else:
                readiness_cfg = dataclasses.replace(
                    p_cfg,
                    refiner=dataclasses.replace(p_cfg.refiner, force_on_single_hop=True),
                )
                ref_info = pipe_snap.explain(readiness_cfg, env).get("refiner") or {}
                if not bool(ref_info.get("ready")):
                    prov_prereq_fail = True
                    reason_detail = str(ref_info.get("reason") or "").strip()
                    not_ready_msg = (
                        f"provider={report_prov} not ready ({reason_detail})"
                        if reason_detail
                        else f"provider={report_prov} not ready"
                    )
                    prov_prereq_reason = redact_fn(not_ready_msg)
                else:
                    ref = create_refiner(
                        p_cfg, creds, env=env, runtime_dir=prov_rt, resolved_provider=eff_ref_prov
                    )
                    # 1) Unscored warm-up turn (hard-locked allow_fast=False)
                    warm_res = ref.refine(
                        _INLINE_HOTWORDS_WARMUP_DRAFT,
                        session_key=p_snap.session_key,
                        tracker=p_tracker,
                        vocabulary_hints=vocab_hints,
                        allow_fast=False,
                    )
                    if warm_res.model and not warm_res.used_fallback:
                        observed_model = warm_res.model
                    warm_policy_reason = (
                        detect_policy_block_reason(warm_res.warning)
                        if (
                            warm_res.used_fallback
                            and warm_res.used_fallback not in ("cancelled", "superseded", "single_hop_passthrough")
                            and warm_res.warning
                        )
                        else ""
                    )
                    if warm_policy_reason:
                        prov_behavior_fail = True
                        prov_policy_abort = ("warmup", len(cases), warm_policy_reason)
                        tripped_inline_providers.update(
                            k for k in (prov, report_prov, canon_prov, alias_prov) if k
                        )
                        _emit_policy_circuit_breaker_alert(
                            provider=report_prov,
                            stage="inline_hotwords_warmup",
                            sample_label="warmup",
                            skipped=len(cases),
                            reason=warm_policy_reason,
                            redact_fn=redact_fn,
                        )
                    else:
                        if warm_res.used_fallback:
                            prov_prereq_fail = True
                            warm_detail = f"warmup_fallback:{warm_res.used_fallback}" + (
                                f"({warm_res.warning})" if warm_res.warning else ""
                            )
                            prov_prereq_reason = redact_fn(warm_detail)

                        # 2) 16 scored anonymized cases (hard-locked allow_fast=False)
                        for case_idx, case in enumerate(cases):
                            res = ref.refine(
                                str(case["draft"]),
                                session_key=p_snap.session_key,
                                tracker=p_tracker,
                                vocabulary_hints=vocab_hints,
                                recent_utterances=tuple(case.get("recent_utterances") or ()),
                                allow_fast=False,
                            )
                            if res.model and not res.used_fallback and not observed_model:
                                observed_model = res.model

                            in_t = res.input_tokens
                            c_t = res.cached_input_tokens
                            case_policy_reason = (
                                detect_policy_block_reason(res.warning)
                                if (
                                    res.used_fallback
                                    and res.used_fallback not in ("cancelled", "superseded", "single_hop_passthrough")
                                    and res.warning
                                )
                                else ""
                            )
                            if case_policy_reason:
                                prov_behavior_fail = True
                                skipped_n = len(cases) - (case_idx + 1)
                                prov_policy_abort = (str(case["id"]), skipped_n, case_policy_reason)
                                tripped_inline_providers.update(
                                    k for k in (prov, report_prov, canon_prov, alias_prov) if k
                                )
                                status_str = f"POLICY_BLOCKED({case_policy_reason})"
                                _emit_policy_circuit_breaker_alert(
                                    provider=report_prov,
                                    stage="inline_hotwords",
                                    sample_label=f"{case_idx + 1}/{len(cases)}({case['id']})",
                                    skipped=skipped_n,
                                    reason=case_policy_reason,
                                    redact_fn=redact_fn,
                                )
                            elif res.used_fallback and not _is_behavioral_refiner_fallback(res):
                                prov_prereq_fail = True
                                fb_detail = f"request_fallback:{res.used_fallback}" + (
                                    f"({res.warning})" if res.warning else ""
                                )
                                prov_prereq_reason = prov_prereq_reason or redact_fn(fb_detail)
                                status_str = f"UNVERIFIED({redact_fn(fb_detail)})"
                            else:
                                if in_t is None or in_t < INLINE_HOTWORDS_MIN_INPUT_TOKENS:
                                    prov_prereq_fail = True
                                    prov_prereq_reason = prov_prereq_reason or (
                                        f"input_tokens={in_t}<{INLINE_HOTWORDS_MIN_INPUT_TOKENS}"
                                    )
                                else:
                                    min_in_tok = in_t if min_in_tok is None else min(min_in_tok, in_t)
                                    if c_t is not None and in_t > 0:
                                        cached_hits.append(100.0 * c_t / in_t)

                                flags = _evaluate_inline_hotwords_case(case, res)
                                if not flags:
                                    pass_count += 1
                                else:
                                    prov_behavior_fail = True
                                status_str = "PASS" if not flags else ", ".join(flags)

                            ih = res.inline_hotwords
                            ops_str = (
                                ", ".join(
                                    f"{o.op}({o.term}{',' + o.alias if o.alias else ''})" for o in ih.ops
                                )
                                if (ih is not None and ih.ops)
                                else "-"
                            )
                            round_rows.append(
                                f"| {case['id']} | `{case['name']}` | `{ops_str}` | "
                                f"{_fmt_opt_int(in_t)} | {_fmt_opt_int(c_t)} | {_fmt_hit_pct(in_t, c_t)} | "
                                f"{_format_md_cell(redact_fn(res.text), multiline_arrow=True, max_chars=120) or '-'} | "
                                f"{redact_fn(status_str)} |"
                            )
                            if case_policy_reason:
                                break
        except Exception as exc:
            prov_prereq_fail = True
            prov_prereq_reason = redact_fn(f"{type(exc).__name__}: {exc}")
        finally:
            if ref is not None:
                ref.close()
            if p_tracker is not None:
                p_tracker.close()

        if observed_model:
            eff_model = observed_model
        if prov_behavior_fail:
            behavior_failed = True
        if prov_prereq_fail:
            prereq_unmet = True
        elif not prov_policy_skipped:
            any_verified = True

        avg_hit_str = f"{statistics.mean(cached_hits):.1f}%" if cached_hits else "-"
        if prov_policy_skipped:
            verdict = "SKIPPED(policy_circuit_breaker)"
        elif prov_policy_abort is not None:
            abort_id, abort_skipped, _abort_reason = prov_policy_abort
            verdict = f"ABORTED(policy_block @ {abort_id}, skipped={abort_skipped})"
        elif prov_behavior_fail:
            verdict = "FAIL(behavior)"
        elif prov_prereq_fail:
            verdict = f"UNVERIFIED({prov_prereq_reason})"
        else:
            verdict = "PASS"
        summary_rows.append(
            f"| `{report_prov}` | `{eff_model}` | `{eff_effort}` | {pass_count}/{len(cases)} | "
            f"{_fmt_opt_int(min_in_tok)} | {avg_hit_str} | `{verdict}` |"
        )
        if round_rows:
            detail_sections.extend(
                [
                    f"## Provider: `{report_prov}` (`model={eff_model}`, `effort={eff_effort}`)",
                    "",
                    "| Case | Name | Extracted Ops | In Tok | Cached Tok | Hit % | Clean Body | Result |",
                    "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
                    *round_rows,
                    "",
                ]
            )

    summary_block = [
        "## Summary",
        "",
        "| Provider | Model | Effort | Passed | Min In Tok | Avg Cached Hit% | Verdict |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
        *summary_rows,
        "",
    ]
    report_parts.extend(summary_block)
    report_parts.extend(detail_sections)

    if behavior_failed:
        exit_code = 1
    elif prereq_unmet or not any_verified:
        exit_code = 2
    else:
        exit_code = 0

    return "\n".join(report_parts).rstrip() + "\n", exit_code


def _write_private_report(out_p: Path, text: str) -> None:
    _os_compat.atomic_write_private_bytes(
        out_p,
        text.encode("utf-8"),
        mode=0o600,
        ensure_parent=True,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Isolated multi-turn Refiner benchmark on real local root CLI sessions."
    )
    ap.add_argument("--config", help="Optional path to config.toml")
    ap.add_argument("--providers", default="", help="Comma-separated refiner providers (default: configured provider)")
    ap.add_argument("--model", default="", help="Override refiner model (single-provider run)")
    ap.add_argument("--api", default="", help="Override refiner API mode (default: configured api)")
    ap.add_argument("--effort", default="", help="Override refiner effort (default: configured effort)")
    ap.add_argument("--cli", choices=("auto", "agy", "claude", "codex"), default="auto", help="Preferred local session CLI")
    ap.add_argument("--session-file", default="", help="Explicit path to a local session JSONL file")
    ap.add_argument("--synthetic", action="store_true", help="Use deterministic synthetic ~145K multi-chunk session")
    ap.add_argument("--prefer-compacted", action="store_true", help="Prefer sessions with compaction boundaries")
    ap.add_argument("--max-chars", type=int, default=0, help="Override refiner.context_max_chars (0 = use config default)")
    ap.add_argument("--no-git-status", action="store_true", help="Omit workspace git status block during benchmark")
    ap.add_argument("--hotwords-file", default="", help="Optional personal hotwords file for Block 0 <vocabulary_hints> (default: ~/.agent-voice-input/hotwords/personal.txt)")
    ap.add_argument("--no-hotwords", action="store_true", help="Disable Block 0 <vocabulary_hints> injection during benchmark")
    ap.add_argument("--prewarm-ms", type=int, default=0, help="Optional prepare_session lead time before R1 (ms)")
    ap.add_argument(
        "--rounds",
        "--turns",
        dest="rounds",
        type=int,
        default=6,
        help="Number of continuous probe rounds (1..6, default: 6)",
    )
    ap.add_argument("--wav", default="", help="Optional WAV file to also run end-to-end Stage 1 + Stage 2 benchmark")
    ap.add_argument(
        "--inline-hotwords",
        action="store_true",
        help="Run 16-case anonymized inline-hotwords regression on synthetic ~145K long context (warm-up + 16 turns, allow_fast=False, exit 0/1/2)",
    )
    ap.add_argument("--out", default="", help="Optional path to save the redacted Markdown report")
    args = ap.parse_args(argv)

    try:
        base_cfg, raw_env = load_config(config_path=args.config or None)
    except ConfigError as exc:
        if args.inline_hotwords:
            safe_err = redact_secrets(str(exc), os.environ)
            ts_iso = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())
            err_md = (
                f"# `agent-voice-input` Inline-Hotwords Regression Report (`v{__version__}`)\n\n"
                f"- Timestamp: `{ts_iso}`\n"
                f"- Verdict: `UNVERIFIED(ConfigError: {safe_err})`\n"
            )
            if args.out:
                _write_private_report(Path(args.out).expanduser().resolve(), err_md)
            print(err_md, end="")
            return 2
        raise
    max_chars = args.max_chars if args.max_chars > 0 else int(base_cfg.refiner.context_max_chars)
    args.max_chars = max_chars
    providers = [
        p.strip().lower()
        for p in (args.providers.split(",") if args.providers.strip() else [base_cfg.refiner.provider])
        if p.strip()
    ]
    if not providers:
        providers = ["codex"]
    if len(providers) > 1 and args.model:
        ap.error("--model only supports a single provider")

    with tempfile.TemporaryDirectory(prefix="avi-bench-") as td:
        rt_dir = ensure_secure_dir(Path(td) / "rt")
        env = dict(raw_env)
        env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = str(rt_dir)
        env["XDG_CACHE_HOME"] = str(ensure_secure_dir(Path(td) / "cache"))
        # Never allow any Fast-mode env override in benchmark subprocesses
        for k in list(env.keys()):
            if "FAST" in k.upper() and "CODEX" in k.upper():
                env.pop(k, None)

        all_creds = resolve_credentials(base_cfg, env)
        secrets = all_creds.all_secret_values()
        redact_fn = lambda s: redact_secrets(str(s), env, cfg=base_cfg, extra_secrets=secrets)

        home = expand_user_path("~", env=env)
        if args.inline_hotwords:
            full_md, exit_code = _run_inline_hotwords_suite(
                providers=providers,
                base_cfg=base_cfg,
                env=env,
                home=home,
                rt_dir=rt_dir,
                args=args,
                redact_fn=redact_fn,
                max_chars=max_chars,
            )
            if args.out:
                _write_private_report(Path(args.out).expanduser().resolve(), full_md)
            print(full_md, end="")
            return exit_code

        base_tracker = SessionTracker(home_dir=home, env=env, runtime_dir=rt_dir, proc_root=rt_dir / "no_proc")
        snap, session_tag = _select_session(
            args=args,
            home=home,
            rt_dir=rt_dir,
            tracker=base_tracker,
            include_git_cwd=not args.no_git_status,
        )
        base_turns = list(snap.clean_turns)
        raw_dialog_chars = len(format_turns_text(base_turns, max_chars=max(500_000, max_chars * 2)))

        probe_cfg = _clone_Config_for_provider(
            base_cfg,
            providers[0],
            model_override=args.model,
            effort_override=args.effort,
            max_chars=max_chars,
            include_git=not args.no_git_status,
            args_api=args.api,
        )
        vocab_hints = ""
        vocab_count = 0
        hotwords_snapshot_text = ""
        if not args.no_hotwords:
            hw_path = (
                expand_user_path(args.hotwords_file, env=env)
                if args.hotwords_file.strip()
                else resolve_personal_hotwords_path(env)
            )
            if hw_path is not None:
                hw_table = load_hotwords_table(hw_path, env=env, use_cache=False)
                vocab_count = len(hw_table.entries)
                vocab_hints = format_stage2_vocabulary_hints(order_stage2_entries(hw_table.entries))
                hotwords_snapshot_text = _render_hotwords_snapshot(hw_table.entries)
        vocab_sha8 = hashlib.sha1(vocab_hints.encode("utf-8")).hexdigest()[:8] if vocab_hints else "-"

        probes = _build_probe_suite(snap, probe_cfg, base_tracker)[: max(1, min(6, int(args.rounds)))]
        init_blocks, _ = build_refiner_request_blocks(
            probe_cfg,
            "probe",
            session_key=snap.session_key,
            tracker=base_tracker,
            vocabulary_hints=vocab_hints,
        )

        ts_iso = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime())
        report_parts: list[str] = [
            f"# `agent-voice-input` Refiner Benchmark Report (`v{__version__}`)",
            "",
            f"- Timestamp: `{ts_iso}`",
            f"- Session Sample: `{session_tag}` (turns=`{len(base_turns)}`, generation=`{snap.generation}`, raw_dialog_chars=`{raw_dialog_chars}`, initial_ctx=`{len(init_blocks)} chunks / {sum(len(b) for b in init_blocks)} chars`, max_chars=`{max_chars}`)",
            f"- Vocabulary Hints (Block 0): `entries={vocab_count}`, `chars={len(vocab_hints)}`, `sha1={vocab_sha8}`",
            f"- Isolated Runtime Dir: `<temp>/avi-bench-*` (auto-cleaned, host runtime untouched)",
            f"- Providers: `{', '.join(providers)}` | Prewarm Lead: `{args.prewarm_ms}ms`",
            "",
        ]

        summary_rows: list[str] = []
        sample_io_sections: list[str] = []
        tripped_providers: set[str] = set()

        for prov_idx, prov in enumerate(providers):
            p_cfg = _clone_Config_for_provider(
                base_cfg,
                prov,
                model_override=args.model,
                effort_override=args.effort,
                max_chars=max_chars,
                include_git=not args.no_git_status,
                args_api=args.api,
            )
            creds = resolve_credentials(p_cfg, env)
            prov_rt = ensure_secure_dir(rt_dir / f"prov-{prov_idx}-{prov}")
            # Fresh tracker copy per provider so R4 in-memory delta mutation starts identically
            p_tracker = SessionTracker(home_dir=home, env=env, runtime_dir=prov_rt, proc_root=rt_dir / "no_proc")
            p_snap = p_tracker.sync_session(match=snap.match)
            assert p_snap is not None

            eff_ref_prov = resolve_pipeline_snapshot(p_cfg, creds, env).provider
            eff_model = p_cfg.refiner.effective_model(eff_ref_prov) if eff_ref_prov != "off" else "-"
            report_prov = eff_ref_prov or prov
            canon_prov = REFINER_PROVIDER_ALIASES.get(report_prov.strip().lower(), report_prov.strip().lower())
            alias_prov = REFINER_PROVIDER_ALIASES.get(prov.strip().lower(), prov.strip().lower())
            eff_effort = (
                p_cfg.refiner.effective_effort(eff_ref_prov) if eff_ref_prov != "off" else "-"
            ) or "-"
            if (
                prov in tripped_providers
                or report_prov in tripped_providers
                or canon_prov in tripped_providers
                or alias_prov in tripped_providers
            ):
                p_tracker.close()
                summary_rows.append(
                    f"| `{report_prov}` | `{eff_model}` | `{eff_effort}` | - / - (-) | "
                    f"- / - / - | - | - | - | SKIPPED(policy_circuit_breaker) |"
                )
                continue
            ref = create_refiner(
                p_cfg, creds, env=env, runtime_dir=prov_rt, resolved_provider=eff_ref_prov
            )
            observed_model = ""
            observed_fallback_model = ""
            round_rows: list[str] = []
            io_rows: list[str] = []
            warm_latencies: list[int] = []
            stationary_hits: list[float] = []
            delta_hit: float | None = None
            cold_init_ms = 0
            cold_ref_ms = 0
            cold_hit_str = "-"
            total_rsn = 0
            rsn_seen = False
            pass_count = 0
            aborted_info: tuple[str, int, str] | None = None

            try:
                if args.prewarm_ms > 0:
                    ref.prepare_session(p_snap.session_key)
                    time.sleep(args.prewarm_ms / 1000.0)

                for idx, probe in enumerate(probes):
                    if probe.get("mutate_delta"):
                        st_obj = p_tracker.get_state(p_snap.session_key)
                        if st_obj is not None:
                            st_obj.clean_turns.append(("user", "刚改完的地方单测跑过了吗？"))
                            st_obj.clean_turns.append(("assistant", "单测已全部通过，耗时与预期一致。"))

                    res = ref.refine(
                        str(probe["draft"]),
                        session_key=p_snap.session_key,
                        tracker=p_tracker,
                        vocabulary_hints=vocab_hints,
                    )
                    if res.model:
                        if not res.used_fallback and not observed_model:
                            observed_model = res.model
                        elif not observed_fallback_model:
                            observed_fallback_model = res.model
                    policy_reason = (
                        detect_policy_block_reason(res.warning)
                        if (
                            res.used_fallback
                            and res.used_fallback not in ("cancelled", "superseded", "single_hop_passthrough")
                            and res.warning
                        )
                        else ""
                    )
                    if policy_reason:
                        status_str = f"POLICY_BLOCKED({policy_reason})"
                    else:
                        flags = _evaluate_fidelity(probe, res)
                        if not flags:
                            pass_count += 1
                        status_str = "PASS" if not flags else ", ".join(flags)

                    in_t = res.input_tokens
                    c_t = res.cached_input_tokens
                    out_t = res.output_tokens
                    rsn_t = res.reasoning_tokens
                    if rsn_t is not None:
                        rsn_seen = True
                        total_rsn += rsn_t
                    hit_str = _fmt_hit_pct(in_t, c_t)
                    hit_val = (100.0 * c_t / in_t) if (in_t and c_t is not None and in_t > 0) else None

                    if idx == 0:
                        cold_init_ms = res.init_ms
                        cold_ref_ms = res.latency_ms
                        cold_hit_str = hit_str
                    else:
                        warm_latencies.append(res.latency_ms)
                        if probe.get("mutate_delta"):
                            delta_hit = hit_val
                        elif hit_val is not None:
                            stationary_hits.append(hit_val)

                    warn_note = f" ({redact_fn(res.warning)[:60]})" if res.warning else ""
                    round_rows.append(
                        f"| {probe['id']} | `{probe['name']}` | {res.context_chunks} / {res.context_chars} | "
                        f"{res.init_ms} | {res.latency_ms} | {_fmt_opt_int(in_t)} | {_fmt_opt_int(c_t)} | "
                        f"{hit_str} | {_fmt_opt_int(out_t)} / {_fmt_opt_int(rsn_t)} | {status_str}{warn_note} |"
                    )
                    safe_draft = _format_md_cell(redact_fn(probe["draft"]), multiline_arrow=False, max_chars=240)
                    safe_out = _format_md_cell(redact_fn(res.text), multiline_arrow=True, max_chars=240)
                    io_rows.append(f"| {probe['id']} (`{probe['name']}`) | {safe_draft} | {safe_out} | {status_str} |")
                    if policy_reason:
                        skipped_n = len(probes) - (idx + 1)
                        aborted_info = (str(probe["id"]), skipped_n, policy_reason)
                        tripped_providers.update(
                            k for k in (prov, report_prov, canon_prov, alias_prov) if k
                        )
                        _emit_policy_circuit_breaker_alert(
                            provider=report_prov,
                            stage="refiner_bench",
                            sample_label=f"{idx + 1}/{len(probes)}({probe['id']})",
                            skipped=skipped_n,
                            reason=policy_reason,
                            redact_fn=redact_fn,
                        )
                        break
            finally:
                ref.close()
                p_tracker.close()

            if observed_model or observed_fallback_model:
                eff_model = observed_model or observed_fallback_model

            warm_p50 = f"{int(round(statistics.median(warm_latencies)))}" if warm_latencies else "-"
            warm_avg = f"{int(round(statistics.mean(warm_latencies)))}" if warm_latencies else "-"
            warm_max = f"{max(warm_latencies)}" if warm_latencies else "-"
            stat_hit_avg = f"{statistics.mean(stationary_hits):.1f}%" if stationary_hits else "-"
            delta_hit_str = f"{delta_hit:.1f}%" if delta_hit is not None else "-"
            rsn_sum_str = str(total_rsn) if rsn_seen else "-"
            fidelity_cell = (
                f"ABORTED(policy_block @ {aborted_info[0]}, skipped={aborted_info[1]})"
                if aborted_info is not None
                else f"{pass_count}/{len(probes)}"
            )

            summary_rows.append(
                f"| `{report_prov}` | `{eff_model}` | `{eff_effort}` | {cold_init_ms} / {cold_ref_ms} ({cold_hit_str}) | "
                f"{warm_p50} / {warm_avg} / {warm_max} | {stat_hit_avg} | {delta_hit_str} | {rsn_sum_str} | {fidelity_cell} |"
            )

            report_parts.extend(
                [
                    f"## Provider: `{report_prov}` (`model={eff_model}`, `effort={eff_effort}`)",
                    "",
                    "| Round | Probe | Ctx (chunks / chars) | Init (ms) | Refine (ms) | In Tok | Cached Tok | Hit % | Out / Rsn Tok | Fidelity |",
                    "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
                    *round_rows,
                    "",
                ]
            )
            sample_io_sections.extend(
                [
                    f"### Synthetic Probe Outputs (`{report_prov}` / `{eff_model}`)",
                    "",
                    "| Round | Synthetic Dictated Draft | Refined Output | Check |",
                    "| :--- | :--- | :--- | :--- |",
                    *io_rows,
                    "",
                ]
            )

        summary_block = [
            "## Summary Comparison",
            "",
            "| Provider | Model | Effort | R1 Cold Init/Total ms (Hit%) | Warm R2..RN p50/avg/max (ms) | Warm Stationary Hit% | R4 Post-Delta Hit% | Total Rsn Tok | Fidelity |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            *summary_rows,
            "",
        ]
        # Insert summary right after header metadata
        report_parts[8:8] = summary_block
        report_parts.extend(sample_io_sections)

        if args.wav:
            wav_p = Path(args.wav).expanduser().resolve()
            if not wav_p.is_file():
                raise RuntimeError(f"--wav file not found: {wav_p}")
            report_parts.append(
                _run_wav_benchmark(
                    wav_path=wav_p,
                    providers=providers,
                    base_cfg=base_cfg,
                    env=env,
                    home=home,
                    rt_dir=rt_dir,
                    snap=snap,
                    args=args,
                    redact_fn=redact_fn,
                    hotwords_snapshot_text=hotwords_snapshot_text,
                    tripped_providers=tripped_providers,
                )
            )

        full_md = "\n".join(report_parts).rstrip() + "\n"
        if args.out:
            _write_private_report(Path(args.out).expanduser().resolve(), full_md)
        print(full_md, end="")
    return 3 if tripped_providers else 0


if __name__ == "__main__":
    raise SystemExit(main())
