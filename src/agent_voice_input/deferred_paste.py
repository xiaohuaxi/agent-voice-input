"""Cross-platform in-memory per-target pending delivery mailbox (single leaf lock, lazy thread)."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import os
import re
import threading
import time
from typing import Any, Callable, Iterable

from ._remote_probe import (
    _is_uuid_or_trunc_token,
    session_tokens_equivalent_for_guard,
    session_tokens_match,
)
from .app_scope import (
    GHOSTTY_BUNDLE_ID, GROKBOT_BUNDLE_ID, MACOS_TERMINAL_BUNDLE_IDS, MACOS_TERMINALS,
    is_dedicated_ssh_client_window, is_windows_terminal_process, normalize_app_token,
)
from .cancel import CancelToken
from .platform_common import DeferredProbeResult, ForegroundWindow, normalize_terminal_title_for_drift
from .remote_foreground import is_explicit_windows_shell_title, parse_window_host_tag
from .session_model import TitleHint, extract_effective_title_cli, parse_window_title_hint

TargetKey = tuple[Any, ...]
DesktopSessionAnchor = tuple[str, str, str]
# Deliberate exception: normalize full & truncated UUIDs to an immutable 20-char slot anchor
# (matching the parser's minimum accepted truncated length `8-4-4-` + 1 hex). Under a single-user
# desktop boundary, >=20-char UUID prefix collisions within the same window/pane are out of contract
# (UUIDv7 encodes a 48-bit ms timestamp + 14-bit random field before char 20), while final paste
# guards still compare each item's full raw origin token via mutual-prefix matching.
UUID_SLOT_ANCHOR_LEN = 20
ALLOWED_DEFERRED_PASTE_DETAILS: frozenset[str] = frozenset({
    # Common / pre-commit / probe / target eligibility
    "empty_text",
    "pre_commit_aborted",
    "ineligible_target",
    "deadline_exceeded",
    "probe_failed",
    "consumed_fallback",
    "transient_busy",
    "key_count_unavailable",
    "multi_instance",
    "not_frontmost",
    "input_held",
    "key_held",
    "key_activity",
    "mouse_activity",
    "session_conflict",
    # macOS tmux, osascript/JXA & desktop clipboard paste_cmd_v
    "tmux_missing",
    "fg_probe_failed",
    "target_ambiguous",
    "origin_drifted",
    "tmux_target_changed",
    "tmux_delivery_failed",
    "osascript_failed",
    "permission_denied",
    "osascript_unexpected",
    "restore_pending",
    "accessibility_denied",
    "cgevent_failed",
    "clipboard_failed",
    # Windows / WSL2 shim
    "shim_unavailable",
    "rpc_not_sent",
    "rpc_partial_timeout",
    "rpc_failed",
    "shim_error",
    "paste_shortcut_activity",
    "send_input_partial",
    "focus_changed",
    "hotkey_held",
    "unrestorable_snapshot",
    "clipboard_open_failed",
    "paste_deadline_exceeded",
    "clipboard_changed",
    "shim_rejected",
})


def _normalize_desktop_session_anchor(raw: Any) -> DesktopSessionAnchor | None:
    if not isinstance(raw, tuple) or len(raw) != 3:
        return None
    kind, acct_scope, agent_id = raw
    if kind != "grokbot" or not isinstance(acct_scope, str) or not isinstance(agent_id, str):
        return None
    clean_acct = acct_scope.strip().lower()
    clean_aid = agent_id.strip().lower()
    if not clean_acct or not clean_aid:
        return None
    return ("grokbot", clean_acct, clean_aid)


def extract_desktop_session_anchor(verifier: Any) -> DesktopSessionAnchor | None:
    """Extract validated ``('grokbot', acct_scope, agent_id)`` metadata attached to a desktop verifier."""
    if verifier is None:
        return None
    return _normalize_desktop_session_anchor(getattr(verifier, "_deferred_session_anchor", None))


def _is_clipboard_channel(channel: str) -> bool:
    return channel in ("win_clipboard", "macos_clipboard")


def _sanitize_detail_code(raw: Any) -> str:
    clean = str(raw or "").strip().lower()
    return clean if clean in ALLOWED_DEFERRED_PASTE_DETAILS else ""


def _slot_token(tok: str) -> str:
    """Return immutable slot anchor token (20-char prefix for UUID/trunc UUID, verbatim otherwise)."""
    clean = (tok or "").strip().lower()
    return clean[:UUID_SLOT_ANCHOR_LEN] if _is_uuid_or_trunc_token(clean) else clean


def _slot_cli(hint: TitleHint) -> str:
    """Return CLI anchor component; omit inferred CLI for bare (non-explicit) UUID tokens."""
    if (hint.is_full_uuid or hint.is_truncated_uuid) and not hint.explicit_cli:
        return ""
    return (hint.cli or "").strip().lower()


def _title_token_and_cli(raw: str) -> tuple[str, str, str]:
    if raw and (hint := parse_window_title_hint(raw)) is not None:
        return hint.session_token.strip().lower(), _slot_cli(hint), extract_effective_title_cli(raw)
    return "", "", ""


def _origin_token_and_cli(win: ForegroundWindow | None) -> tuple[str, str, str]:
    if win is None:
        return "", "", ""
    for raw in (win.title, win.raw_ax_title):
        tok, slot_cli, eff_cli = _title_token_and_cli(raw)
        if tok:
            return tok, slot_cli, eff_cli
    return "", "", ""


def _guard_tokens_and_cli_compatible(
    tok_a: str,
    tok_b: str,
    slot_cli_a: str,
    slot_cli_b: str,
    eff_cli_a: str,
    eff_cli_b: str,
) -> bool:
    if session_tokens_match(tok_a, tok_b):
        return slot_cli_a == slot_cli_b
    return session_tokens_equivalent_for_guard(tok_a, tok_b) and not (
        eff_cli_a and eff_cli_b and eff_cli_a != eff_cli_b
    )


def _is_tokenized_target_key(key: TargetKey) -> bool:
    if not key or not isinstance(key[-1], tuple) or len(key[-1]) != 3:
        return False
    kind = key[0]
    if kind == "win_term":
        return len(key) == 6 and key[4] == "tok"
    return kind in ("macos_tmux", "macos_ghostty")


def _slot_live_items_compatible(
    live_items: Iterable[_PendingItem],
    slot_key: TargetKey,
    target_tok: str,
    target_slot_cli: str,
    target_eff_cli: str,
) -> bool:
    """Return True iff every live item in a tokenized slot is compatible with the target identity."""
    has_anchor = _is_tokenized_target_key(slot_key)
    fallback_tok = slot_key[-1][0] if has_anchor else ""
    fallback_cli = slot_key[-1][2] if has_anchor else ""
    matched_any = False
    for it in live_items:
        matched_any = True
        it_tok, it_slot_cli, it_eff_cli = _origin_token_and_cli(it.origin_win)
        if not it_tok:
            it_tok, it_slot_cli, it_eff_cli = fallback_tok, fallback_cli, fallback_cli
        if not _guard_tokens_and_cli_compatible(
            it_tok, target_tok, it_slot_cli, target_slot_cli, it_eff_cli, target_eff_cli
        ):
            return False
    return matched_any


def _windows_slot_anchor(anchor: tuple[str, Any] | None) -> tuple[str, Any] | None:
    if anchor is not None and anchor[0] == "tok":
        tok, host, cli = anchor[1]
        return ("tok", (_slot_token(tok), host, cli))
    return anchor


def _deferred_target_label(origin_win: ForegroundWindow, channel: str = "") -> str:
    if channel == "win_clipboard":
        return "win_term"
    if channel == "macos_clipboard":
        return "GrokBot"
    return "tmux" if (origin_win.tmux_pane or "").strip() else "Ghostty"


def _normalize_external_reason(reason: str, default: str) -> str:
    clean = (reason or "").strip()
    return default if not clean else ("manual_cancel" if clean == "cancel" else clean)


def normalize_explicit_windows_shell_title(window_title: str) -> str:
    """Return normalized explicit Windows shell prompt title preserving tab/tmux indices, or ``''``."""
    return normalize_terminal_title_for_drift(window_title).replace("\\", "/").lower() if is_explicit_windows_shell_title(window_title) else ""


_GENERIC_BARE_WINDOWS_SHELL_TITLES = frozenset({
    "windows powershell", "powershell", "pwsh",
    "command prompt", "cmd", "命令提示符",
    "bash", "zsh", "fish", "sh", "dash", "ash", "ksh", "tcsh", "csh", "nu", "nushell", "elvish", "xonsh",
    "wsl", "ubuntu", "debian", "fedora", "arch", "archlinux", "alpine", "kali", "kali-linux",
    "opensuse", "suse", "oraclelinux", "rocky", "almalinux", "pengwin",
    "windows terminal", "windows terminal preview", "terminal", "windows 终端", "终端",
    "console", "conhost", "openconsole", "mintty", "git bash",
    "mingw64", "mingw32", "msys", "msys2", "cygwin", "ucrt64", "clang64",
    "wezterm", "alacritty", "kitty", "tabby", "hyper", "rio", "warp",
    "putty", "mobaxterm", "windterm", "securecrt", "xshell", "termius",
})
_GENERIC_BARE_WINDOWS_SHELL_RE = re.compile(
    r"^(?:"
    r"(?:windows\s+)?(?:powershell|pwsh)(?:\s+\d+(?:\.\d+)*)?"
    r"|(?:ubuntu|debian|fedora|opensuse|suse|kali|oraclelinux|rocky|almalinux|arch|alpine)"
    r"(?:[-_\s]?(?:linux|leap|tumbleweed|wsl))?(?:[-_\s]?\d+(?:\.\d+)*)?(?:\s+lts)?"
    r")$"
)


def _is_generic_bare_windows_shell_title(norm_title: str) -> bool:
    """Return True for unindexed generic shell/distro/terminal titles lacking session/project identity."""
    low = (norm_title or "").strip().lower()
    if not low:
        return True
    base = low[:-4] if low.endswith(".exe") else low
    return (base in _GENERIC_BARE_WINDOWS_SHELL_TITLES) or bool(_GENERIC_BARE_WINDOWS_SHELL_RE.match(base))


def extract_windows_title_anchor(window_title: str) -> tuple[str, Any] | None:
    """Extract canonical Windows/WSL2 terminal title anchor ``(kind, value)`` or ``None`` (fail-closed)."""
    _, host_ambiguous, host_malformed = parse_window_host_tag(window_title)
    if host_ambiguous or host_malformed:
        return None
    if (hint := parse_window_title_hint(window_title)) is not None:
        return ("tok", (hint.session_token.strip().lower(), (hint.host_tag or "").strip().lower(), _slot_cli(hint)))
    if shell := normalize_explicit_windows_shell_title(window_title):
        return ("shell", shell)
    norm = normalize_terminal_title_for_drift(window_title)
    return ("title", norm) if (norm and not _is_generic_bare_windows_shell_title(norm)) else None


def is_deferred_target_multi_instance(
    origin_win: ForegroundWindow, *, current_bundle_id: str = "", current_app_instances: int = 0
) -> bool:
    """Return True iff the deferred target app is known to have multiple running instances."""
    if origin_win.app_instances > 1:
        return True
    orig_b = (origin_win.bundle_id or "").strip().lower()
    return bool(orig_b and (current_bundle_id or "").strip().lower() == orig_b and current_app_instances > 1)


def _macos_session_anchor(origin_win: ForegroundWindow) -> tuple[str, str, str] | str:
    for raw in (origin_win.title, origin_win.raw_ax_title):
        if (hint := parse_window_title_hint(raw or "")) is not None:
            host_part = "__ambiguous__" if hint.host_tag_ambiguous else (hint.host_tag or "").strip().lower()
            return (_slot_token(hint.session_token), host_part, _slot_cli(hint))
    return ""


def _canonical_socket_path(sock: str) -> str:
    clean = (sock or "").strip()
    return "" if not clean else (os.path.realpath(clean) if os.path.exists(clean) else os.path.normpath(clean))


def macos_deferred_target_key(
    origin_win: ForegroundWindow,
    *,
    desktop_session_anchor: DesktopSessionAnchor | None = None,
) -> TargetKey | None:
    """Return immutable TargetKey for eligible macOS single-instance Ghostty / tmux / Grok Bot origins."""
    if origin_win.origin_drifted or origin_win.hwnd <= 0 or is_deferred_target_multi_instance(origin_win):
        return None
    bid = (origin_win.bundle_id or "").strip().lower()
    proc = (origin_win.process or "").strip().lower().removesuffix(".app")
    if not bid:
        return None
    if bid == GROKBOT_BUNDLE_ID:
        norm_anchor = _normalize_desktop_session_anchor(desktop_session_anchor)
        if norm_anchor is None or origin_win.pid <= 0 or origin_win.app_instances != 1:
            return None
        _, acct_scope, agent_id = norm_anchor
        return (
            "macos_desktop_clip",
            GROKBOT_BUNDLE_ID,
            int(origin_win.hwnd),
            int(origin_win.pid),
            acct_scope,
            agent_id,
        )
    if origin_win.tty_ambiguous or origin_win.ghostty_window_fallback:
        return None
    if bid not in MACOS_TERMINAL_BUNDLE_IDS and proc not in MACOS_TERMINALS:
        return None
    pane, sock, anchor = (origin_win.tmux_pane or "").strip(), (origin_win.tmux_socket or "").strip(), _macos_session_anchor(origin_win)
    if pane:
        return ("macos_tmux", bid, int(origin_win.hwnd), _canonical_socket_path(sock), pane, anchor) if sock else None
    surf = (origin_win.surface_id or "").strip()
    return ("macos_ghostty", GHOSTTY_BUNDLE_ID, int(origin_win.hwnd), surf, anchor) if (surf and (bid == GHOSTTY_BUNDLE_ID or proc == "ghostty")) else None


def windows_deferred_target_key(origin_win: ForegroundWindow) -> TargetKey | None:
    """Return immutable TargetKey for eligible Windows/WSL2 terminal & dedicated SSH origins."""
    if origin_win.origin_drifted or origin_win.hwnd <= 0 or origin_win.pid <= 0:
        return None
    proc = normalize_app_token(origin_win.process)
    if not (is_windows_terminal_process(proc) or is_dedicated_ssh_client_window(origin_win, is_windows=True)):
        return None
    anchor = _windows_slot_anchor(extract_windows_title_anchor(origin_win.title))
    return None if anchor is None else ("win_term", int(origin_win.pid), int(origin_win.hwnd), proc, anchor[0], anchor[1])


def build_deferred_target_key(
    origin_win: ForegroundWindow,
    *,
    platform_kind: str,
    desktop_session_anchor: DesktopSessionAnchor | None = None,
) -> TargetKey | None:
    kind = (platform_kind or "").strip().lower()
    if kind == "macos":
        return macos_deferred_target_key(origin_win, desktop_session_anchor=desktop_session_anchor)
    return windows_deferred_target_key(origin_win) if kind in ("windows", "wsl") else None


def is_deferred_paste_eligible(
    origin_win: ForegroundWindow,
    *,
    platform_kind: str,
    desktop_session_anchor: DesktopSessionAnchor | None = None,
) -> bool:
    """Return True iff ``origin_win`` is eligible for in-memory pending delivery on ``platform_kind``."""
    return build_deferred_target_key(
        origin_win, platform_kind=platform_kind, desktop_session_anchor=desktop_session_anchor
    ) is not None


def _windows_exact_head_match(
    probe_title: str, key: TargetKey, head_win: ForegroundWindow
) -> bool:
    cur_anchor = _windows_slot_anchor(extract_windows_title_anchor(probe_title))
    return (
        cur_anchor == (key[4], key[5])
        and _windows_slot_anchor(extract_windows_title_anchor(head_win.title)) == cur_anchor
    )


def windows_probe_matches_target_key(
    probe: DeferredProbeResult,
    key: TargetKey,
    *,
    origin_win: ForegroundWindow | None = None,
    origin_wins: Iterable[ForegroundWindow] | None = None,
) -> bool:
    """Return True iff a live Windows ``deferred_probe`` matches ``("win_term", ...)`` strictly."""
    if len(key) != 6 or key[0] != "win_term":
        return False
    _, pid, hwnd, proc_norm, anchor_kind, anchor_val = key
    if probe.app_pid != pid or probe.hwnd != hwnd or (probe.process and normalize_app_token(probe.process) != proc_norm):
        return False
    raw_anchor = extract_windows_title_anchor(probe.title)
    if anchor_kind != "tok":
        return _windows_slot_anchor(raw_anchor) == (anchor_kind, anchor_val)
    if raw_anchor is None or raw_anchor[0] != "tok":
        return False
    cur_raw_tok, cur_host, cur_slot_cli = raw_anchor[1]
    a_tok, a_host, a_cli = anchor_val
    if cur_host != a_host:
        return False
    cur_eff_cli = extract_effective_title_cli(probe.title)
    wins = (
        [w for w in origin_wins if w is not None]
        if origin_wins is not None
        else ([origin_win] if origin_win is not None else [])
    )
    if wins:
        for w in wins:
            orig_tok, orig_slot_cli, orig_eff_cli = _origin_token_and_cli(w)
            if not orig_tok:
                orig_tok, orig_slot_cli, orig_eff_cli = a_tok, a_cli, a_cli
            if not _guard_tokens_and_cli_compatible(
                cur_raw_tok, orig_tok, cur_slot_cli, orig_slot_cli, cur_eff_cli, orig_eff_cli
            ):
                return False
        return True
    return _guard_tokens_and_cli_compatible(cur_raw_tok, a_tok, cur_slot_cli, a_cli, cur_eff_cli, a_cli)


@dataclass(frozen=True, slots=True)
class _PendingItem:
    seq_id: int; origin_win: ForegroundWindow; text: str; fallback_id: int; shim_instance_id: int
    mono_deadline: float; wall_deadline: float; armed_mono: float
    origin_key: TargetKey | None = None
    desktop_session_anchor: DesktopSessionAnchor | None = None
    same_window_verifier: Callable[..., bool] | None = None


@dataclass(slots=True)
class _TargetSlot:
    key: TargetKey; channel: str; items: deque[_PendingItem] = field(default_factory=deque)
    mode: str = "away"; away_title: str = ""; wrong_target_count: int = 0
    backoff_until: float = 0.0; last_retry_key: tuple[int, str] | None = None


class PendingDeliveryMailbox:
    """Per-target in-memory FIFO mailbox for deferred auto-paste across macOS & Windows/WSL2."""

    MAX_TARGETS, MAX_ITEMS_PER_TARGET, MAX_TOTAL_ITEMS = 4, 4, 8
    POLL_INTERVAL_SEC, INPUT_RELEASE_STEP_SEC, INPUT_RELEASE_MAX_SEC = 0.40, 0.10, 0.80
    SETTLE_QUIET_SEC, DELIVER_BUDGET_SEC, WIN_DELIVER_BUDGET_SEC = 0.35, 2.50, 8.00
    MAX_WRONG_TARGET_TITLE_RETRIES = 8
    SEND_INPUT_BACKOFF_SEC = 5.0

    def __init__(
        self, *, platform_kind: str, deliver_lock: threading.Lock,
        probe_fn: Callable[..., DeferredProbeResult | None], deliver_fn: Callable[..., Any],
        root_cancel_token: CancelToken, is_paused_fn: Callable[[], bool] | None = None,
        clipboard_busy_until_fn: Callable[[], float] | None = None,
        on_pasted_locked: Callable[[bool], None] | None = None,
        on_clipboard_busy_locked: Callable[[], None] | None = None,
        on_pasted_after: Callable[[int, ForegroundWindow], None] | None = None,
        log_fn: Callable[[str], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic, wall_clock_fn: Callable[[], float] = time.time,
        poll_interval_sec: float = POLL_INTERVAL_SEC, input_release_step_sec: float = INPUT_RELEASE_STEP_SEC,
        input_release_max_sec: float = INPUT_RELEASE_MAX_SEC, settle_sec: float = SETTLE_QUIET_SEC,
        deliver_budget_sec: float | None = None,
        send_input_backoff_sec: float = SEND_INPUT_BACKOFF_SEC,
    ) -> None:
        self._platform_kind = (platform_kind or "").strip().lower()
        self._deliver_lock, self._probe_fn, self._deliver_fn = deliver_lock, probe_fn, deliver_fn
        self._root_cancel_token = root_cancel_token
        self._is_paused_fn, self._clipboard_busy_until_fn = is_paused_fn, clipboard_busy_until_fn
        self._on_pasted_locked, self._on_pasted_after, self._log_fn = on_pasted_locked, on_pasted_after, log_fn
        self._on_clipboard_busy_locked = on_clipboard_busy_locked
        self._clock_fn, self._wall_clock_fn = clock_fn, wall_clock_fn
        self._poll_interval_sec = max(0.005, float(poll_interval_sec))
        self._input_release_step_sec = max(0.002, float(input_release_step_sec))
        self._input_release_max_sec, self._settle_sec = max(0.0, float(input_release_max_sec)), max(0.0, float(settle_sec))
        self._send_input_backoff_sec = max(0.0, float(send_input_backoff_sec))
        default_budget = self.WIN_DELIVER_BUDGET_SEC if self._platform_kind in ("windows", "wsl") else self.DELIVER_BUDGET_SEC
        self._deliver_budget_override = deliver_budget_sec
        self._deliver_budget_sec = max(0.2, float(default_budget if deliver_budget_sec is None else deliver_budget_sec))
        # Leaf lock (strictly below _deliver_lock / _hud_lock / _lock): never hold across RPC/I/O/callbacks.
        self._dp_lock = threading.Lock()
        self._dp_cv = threading.Condition(self._dp_lock)
        self._slots: OrderedDict[TargetKey, _TargetSlot] = OrderedDict()
        self._invalid_through_seq = 0
        self._inflight_item: _PendingItem | None = None
        self._inflight_key: TargetKey | None = None
        self._inflight_cancelled, self._inflight_cancel_reason = False, ""
        self._wake_immediate, self._closed = False, False
        self._thread: threading.Thread | None = None

    def _log(self, message: str) -> None:
        if self._log_fn is not None:
            try: self._log_fn(message)
            except Exception: pass

    def emit_disarmed_logs(self, pairs: Iterable[tuple[int, str]]) -> None:
        for seq_id, reason in pairs:
            self._log(f"deferred_paste disarmed (seq={seq_id}, reason={reason})")

    def _emit_or_collect_disarmed(
        self, pairs: list[tuple[int, str]], disarmed_out: list[tuple[int, str]] | None
    ) -> None:
        if disarmed_out is not None:
            disarmed_out.extend(pairs)
        else:
            self.emit_disarmed_logs(pairs)

    def resolve_target_key(
        self,
        origin_win: ForegroundWindow,
        *,
        desktop_session_anchor: DesktopSessionAnchor | None = None,
    ) -> TargetKey | None:
        return build_deferred_target_key(
            origin_win,
            platform_kind=self._platform_kind,
            desktop_session_anchor=desktop_session_anchor,
        )

    @staticmethod
    def _build_probe_kwargs(*, bundles: Iterable[str] = (), title_hwnds: Iterable[int] = (), win_hwnds: Iterable[int] = ()) -> dict[str, Any]:
        b_tup, t_tup, w_tup = tuple(bundles), tuple(title_hwnds), tuple(win_hwnds)
        if w_tup and not b_tup and not t_tup:
            return {"want_hwnds": w_tup}
        kw: dict[str, Any] = {
            "want_bundle_id": b_tup[0] if len(b_tup) == 1 else "", "want_bundle_ids": b_tup,
            "want_title_for_hwnd": t_tup[0] if len(t_tup) == 1 else 0, "want_title_for_hwnds": t_tup,
        }
        return {**kw, "want_hwnds": w_tup} if w_tup else kw

    def _remaining_sec(self, item: _PendingItem) -> float:
        return min(item.mono_deadline - self._clock_fn(), item.wall_deadline - self._wall_clock_fn())

    def _is_expired(self, item: _PendingItem) -> bool:
        return self._remaining_sec(item) <= 0.0

    def _live_items_locked(self, slot: _TargetSlot) -> list[_PendingItem]:
        return [it for it in slot.items if it is not self._inflight_item or not self._inflight_cancelled]

    def _rekey_slot_to_head_locked(self, slot: _TargetSlot) -> TargetKey:
        old_key = slot.key
        if not slot.items or slot.items[0] is self._inflight_item or self._slots.get(old_key) is not slot:
            return old_key
        head = slot.items[0]
        new_key = (
            head.origin_key
            if head.origin_key is not None
            else self.resolve_target_key(head.origin_win, desktop_session_anchor=head.desktop_session_anchor)
        )
        if new_key is None or new_key == old_key or new_key in self._slots:
            return old_key
        rebuilt: OrderedDict[TargetKey, _TargetSlot] = OrderedDict()
        for k, s in self._slots.items():
            rebuilt[new_key if k == old_key else k] = s
        self._slots = rebuilt
        slot.key = new_key
        return new_key

    def _pop_head_locked(self, key: TargetKey, item: _PendingItem) -> bool:
        slot = self._slots.get(key)
        if not (slot and slot.items and slot.items[0] is item):
            return False
        slot.items.popleft()
        if not slot.items:
            del self._slots[key]
        else:
            self._rekey_slot_to_head_locked(slot)
        return True

    def _filter_items_locked(
        self, pred: Callable[[_PendingItem], bool], reason: str, *, cancel_inflight: bool = False, only_key: TargetKey | None = None
    ) -> tuple[list[tuple[int, str]], bool]:
        hit_inflight = False
        if cancel_inflight and self._inflight_item is not None and pred(self._inflight_item) and not self._inflight_cancelled:
            hit_inflight, self._inflight_cancelled = True, True
            self._inflight_cancel_reason = self._inflight_cancel_reason or reason
        removed: list[tuple[int, str]] = []
        rekey_slots: list[_TargetSlot] = []
        keys = [only_key] if (only_key is not None and only_key in self._slots) else ([] if only_key is not None else list(self._slots))
        for k in keys:
            slot = self._slots[k]
            old_head = slot.items[0] if slot.items else None
            kept = deque(it for it in slot.items if it is self._inflight_item or not pred(it))
            removed.extend((it.seq_id, reason) for it in slot.items if it is not self._inflight_item and pred(it))
            if kept:
                slot.items = kept
                if kept[0] is not old_head:
                    rekey_slots.append(slot)
            else:
                del self._slots[k]
        for slot in rekey_slots:
            self._rekey_slot_to_head_locked(slot)
        return removed, hit_inflight

    def _prune_expired_locked(self) -> list[tuple[int, str]]:
        return self._filter_items_locked(self._is_expired, "expired")[0]

    def is_armed(self) -> bool:
        with self._dp_lock:
            return (not self._closed) and any(it is not self._inflight_item and not self._is_expired(it) for s in self._slots.values() for it in s.items)

    def pending_count(self) -> int:
        with self._dp_lock:
            return 0 if self._closed else sum(1 for s in self._slots.values() for it in s.items if it is not self._inflight_item or not self._inflight_cancelled)

    def _find_compatible_slot_key_locked(
        self, exact_key: TargetKey, origin_win: ForegroundWindow | None = None
    ) -> TargetKey | None:
        if not _is_tokenized_target_key(exact_key):
            slot = self._slots.get(exact_key)
            return exact_key if (slot is not None and self._live_items_locked(slot)) else None
        e_key_tok, e_host, e_key_cli = exact_key[-1]
        orig_tok, orig_slot_cli, orig_eff_cli = _origin_token_and_cli(origin_win)
        if orig_tok:
            e_tok, e_slot_cli, e_eff_cli = orig_tok, orig_slot_cli, orig_eff_cli
        else:
            e_tok, e_slot_cli, e_eff_cli = e_key_tok, e_key_cli, e_key_cli
        if (exact_slot := self._slots.get(exact_key)) is not None:
            exact_live = self._live_items_locked(exact_slot)
            if exact_live and _slot_live_items_compatible(exact_live, exact_key, e_tok, e_slot_cli, e_eff_cli):
                return exact_key
        matches: list[TargetKey] = []
        for k, s in self._slots.items():
            if k == exact_key or k[:-1] != exact_key[:-1] or not _is_tokenized_target_key(k) or k[-1][1] != e_host:
                continue
            live_items = self._live_items_locked(s)
            if live_items and _slot_live_items_compatible(live_items, k, e_tok, e_slot_cli, e_eff_cli):
                matches.append(k)
        return matches[0] if len(matches) == 1 else None

    def has_live_items(self, key: TargetKey | None, *, origin_win: ForegroundWindow | None = None) -> bool:
        if key is None:
            return False
        expired_logs, live = [], False
        with self._dp_lock:
            if not self._closed:
                expired_logs = self._prune_expired_locked()
                slot_key = self._find_compatible_slot_key_locked(key, origin_win=origin_win)
                slot = self._slots.get(slot_key) if slot_key is not None else None
                live = bool(slot and any(it is not self._inflight_item or not self._inflight_cancelled for it in slot.items))
        self.emit_disarmed_logs(expired_logs)
        return live

    def has_worker_thread(self) -> bool:
        with self._dp_lock:
            return self._thread is not None

    def max_shim_instance_id(self) -> int:
        with self._dp_lock:
            if self._closed:
                return 0
            return max((it.shim_instance_id for s in self._slots.values() for it in s.items), default=0)

    def disarm_shim_through(
        self, shim_instance_id: int, *, reason: str = "", disarmed_out: list[tuple[int, str]] | None = None
    ) -> bool:
        """Clear waiting/in-flight items belonging to ``shim_instance_id`` or older without fencing newer shims."""
        if shim_instance_id <= 0:
            return False
        eff_reason = _normalize_external_reason(reason, "shim_disconnected")
        with self._dp_lock:
            disarmed, hit_inflight = self._filter_items_locked(
                lambda it: it.shim_instance_id <= shim_instance_id, eff_reason, cancel_inflight=True
            )
            had_any = bool(disarmed) or hit_inflight
            if had_any:
                self._dp_cv.notify_all()
        self._emit_or_collect_disarmed(disarmed, disarmed_out)
        return had_any

    def _invalidate(
        self,
        seq_id: int | None,
        *,
        reason: str,
        close: bool = False,
        max_shim_instance_id: int | None = None,
        disarmed_out: list[tuple[int, str]] | None = None,
    ) -> tuple[bool, threading.Thread | None]:
        pred = (
            (lambda it: it.shim_instance_id <= max_shim_instance_id)
            if (max_shim_instance_id is not None and max_shim_instance_id > 0)
            else (lambda _it: True)
        )
        with self._dp_lock:
            if close:
                self._closed = True
            if seq_id is not None and seq_id > self._invalid_through_seq:
                self._invalid_through_seq = int(seq_id)
            disarmed, hit_inflight = self._filter_items_locked(pred, reason, cancel_inflight=True)
            had_any, th = bool(disarmed) or hit_inflight or (max_shim_instance_id is None and self._inflight_item is not None), self._thread
            self._dp_cv.notify_all()
        self._emit_or_collect_disarmed(disarmed, disarmed_out)
        return had_any, th

    def invalidate_through(
        self,
        seq_id: int,
        *,
        reason: str = "",
        max_shim_instance_id: int | None = None,
        disarmed_out: list[tuple[int, str]] | None = None,
    ) -> bool:
        """Clear waiting slots (optionally scoped to ``<= max_shim_instance_id``) and reject late items ``<= seq_id``."""
        return self._invalidate(
            seq_id,
            reason=_normalize_external_reason(reason, "invalidated"),
            max_shim_instance_id=max_shim_instance_id,
            disarmed_out=disarmed_out,
        )[0]

    def cancel_matching(
        self,
        seq_id: int | None = None,
        *,
        reason: str = "",
        through_seq: int | None = None,
        disarmed_out: list[tuple[int, str]] | None = None,
    ) -> bool:
        """Cancel a specific ``seq_id`` (leaving other slots untouched) or clear all when ``seq_id is None``."""
        eff_reason = _normalize_external_reason(reason, "manual_cancel")
        if seq_id is None:
            return self.invalidate_through(
                self._invalid_through_seq if through_seq is None else int(through_seq),
                reason=eff_reason,
                disarmed_out=disarmed_out,
            )
        with self._dp_lock:
            disarmed, hit_inflight = self._filter_items_locked(lambda it: it.seq_id == seq_id, eff_reason, cancel_inflight=True)
            if matched := bool(disarmed) or hit_inflight:
                self._dp_cv.notify_all()
        self._emit_or_collect_disarmed(disarmed, disarmed_out)
        return matched

    def note_consumed_fallback_ids(self, consumed_ids: Iterable[int], *, shim_instance_id: int = 0) -> int:
        """Revoke any mailbox item whose ``fallback_id`` was manually pasted by the user."""
        id_set = {int(x) for x in consumed_ids if isinstance(x, int) and not isinstance(x, bool) and x > 0}
        if not id_set:
            return 0
        with self._dp_lock:
            disarmed, hit_inflight = self._filter_items_locked(
                lambda it: it.fallback_id in id_set and (shim_instance_id <= 0 or it.shim_instance_id == shim_instance_id),
                "paste_shortcut", cancel_inflight=True,
            )
            if disarmed or hit_inflight:
                self._dp_cv.notify_all()
        self.emit_disarmed_logs(disarmed)
        return len(disarmed)

    def wake(self) -> None:
        with self._dp_lock:
            if not self._closed and self._slots:
                self._wake_immediate = True
                self._dp_cv.notify_all()

    def shutdown(
        self, *, through_seq: int | None = None, disarmed_out: list[tuple[int, str]] | None = None
    ) -> threading.Thread | None:
        return self._invalidate(through_seq, reason="close", close=True, disarmed_out=disarmed_out)[1]

    def close(self, timeout_sec: float = 2.0) -> None:
        if (th := self.shutdown()) is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.05, float(timeout_sec)))

    def _safe_probe(self, shim_id: int, **kwargs: Any) -> DeferredProbeResult | None:
        try: return self._probe_fn(shim_id, timeout_sec=0.35, cancel_token=self._root_cancel_token, **kwargs)
        except Exception: return None

    def _classify_macos_window_state(
        self,
        origin_win: ForegroundWindow,
        shim_id: int,
        *,
        fallback_id: int = 0,
        wrong_target_count: int | None = None,
        allow_same_window_away: bool = True,
    ) -> tuple[str, str, str, str]:
        """Probe macOS foreground and return ``(mode, away_title, parked_reason, fatal_reason)``."""
        orig_bundle = origin_win.bundle_id.strip().lower()
        probe = self._safe_probe(
            shim_id,
            **self._build_probe_kwargs(
                bundles=(orig_bundle,),
                title_hwnds=(origin_win.hwnd,) if allow_same_window_away else (),
            ),
        )
        if probe is not None and probe.consumed_fallback_ids:
            self.note_consumed_fallback_ids(probe.consumed_fallback_ids, shim_instance_id=shim_id)
            if fallback_id > 0 and fallback_id in probe.consumed_fallback_ids:
                return "", "", "", "paste_shortcut"
        if probe is None:
            return "", "", "", "probe_failed"
        if probe.transient_busy:
            return ("away", "", "", "") if wrong_target_count is not None else ("", "", "", "probe_failed")
        if not probe.key_count_available or probe.key_down_count is None:
            return "", "", "", "key_count_unavailable"
        if is_deferred_target_multi_instance(origin_win, current_bundle_id=probe.bundle_id, current_app_instances=probe.app_instances):
            return "", "", "", "multi_instance"
        if not allow_same_window_away:
            cur_bundle = (probe.bundle_id or "").strip().lower()
            cur_pid = int(probe.app_pid or 0)
            cur_hwnd = int(probe.hwnd or 0)
            diff_app = bool(cur_bundle and orig_bundle and cur_bundle != orig_bundle)
            diff_pid = bool(origin_win.pid > 0 and cur_pid > 0 and cur_pid != origin_win.pid)
            same_app_or_pid = (
                (bool(cur_bundle) and cur_bundle == orig_bundle)
                or (origin_win.pid > 0 and cur_pid == origin_win.pid)
            )
            diff_win = bool(
                same_app_or_pid and origin_win.hwnd > 0 and cur_hwnd > 0 and cur_hwnd != origin_win.hwnd
            )
            if diff_app or diff_pid or diff_win:
                return "away", "", "", ""
            if (
                cur_bundle == orig_bundle
                and cur_hwnd == origin_win.hwnd
                and (origin_win.pid <= 0 or cur_pid == origin_win.pid)
            ):
                return "", "", "", "same_window"
            return "", "", "", "fg_probe_failed"
        if probe.bundle_id.lower() != orig_bundle or probe.hwnd != origin_win.hwnd:
            return "away", "", "", ""
        orig_ax, cur_t = normalize_terminal_title_for_drift(origin_win.raw_ax_title or ""), normalize_terminal_title_for_drift(probe.title or "")
        if wrong_target_count is None:
            if orig_ax and cur_t and cur_t != orig_ax:
                orig_tok, orig_slot_cli, orig_eff_cli = _origin_token_and_cli(origin_win)
                cur_tok, cur_slot_cli, cur_eff_cli = _title_token_and_cli(probe.title or "")
                if orig_tok and cur_tok and _guard_tokens_and_cli_compatible(
                    orig_tok, cur_tok, orig_slot_cli, cur_slot_cli, orig_eff_cli, cur_eff_cli
                ):
                    return "", "", "", "same_window"
                return "same_window_away", cur_t, "", ""
            return "", "", "", "same_window"
        if wrong_target_count >= self.MAX_WRONG_TARGET_TITLE_RETRIES:
            return "same_window_away", "", "retry_limit", ""
        if not cur_t:
            return "same_window_away", "", "empty_title", ""
        return ("same_window_away", "", "title_indistinguishable", "") if (orig_ax and cur_t == orig_ax) else ("same_window_away", cur_t, "", "")

    def enqueue(
        self, *, origin_win: ForegroundWindow, text: str, seq_id: int,
        fallback_id: int | None, shim_instance_id: int | None, timeout_sec: int,
        origin_shim_instance_id: int = 0,
        force_same_slot: bool = False, consumed_fallback_ids: Iterable[int] = (),
        desktop_session_anchor: DesktopSessionAnchor | None = None,
        same_window_verifier: Callable[..., bool] | None = None,
    ) -> bool:
        """Enqueue a pending dictation item into its per-target FIFO slot."""
        fb_id = int(fallback_id) if (isinstance(fallback_id, int) and not isinstance(fallback_id, bool) and fallback_id > 0) else 0
        sid = int(shim_instance_id) if (isinstance(shim_instance_id, int) and not isinstance(shim_instance_id, bool)) else 0
        origin_sid = (
            int(origin_shim_instance_id)
            if (isinstance(origin_shim_instance_id, int) and not isinstance(origin_shim_instance_id, bool) and origin_shim_instance_id > 0)
            else 0
        )
        if consumed_fallback_ids:
            self.note_consumed_fallback_ids(consumed_fallback_ids, shim_instance_id=sid)
            if fb_id > 0 and fb_id in set(consumed_fallback_ids):
                return False
        if origin_sid > 0 and sid > 0 and origin_sid != sid:
            self._log(
                f"deferred_paste skipped (seq={seq_id}, reason=origin_shim_changed, "
                f"origin_shim={origin_sid}, outcome_shim={sid})"
            )
            return False
        if timeout_sec <= 0 or not text or sid <= 0 or seq_id <= 0:
            return False
        norm_desktop_anchor = _normalize_desktop_session_anchor(desktop_session_anchor)
        key = self.resolve_target_key(origin_win, desktop_session_anchor=norm_desktop_anchor)
        if key is None or (key[0] == "macos_desktop_clip" and (not callable(same_window_verifier) or fb_id <= 0)):
            self._log(f"deferred_paste skipped (seq={seq_id}, reason=ineligible_target)")
            return False
        if key[0] == "macos_desktop_clip" and origin_sid != sid:
            self._log(
                f"deferred_paste skipped (seq={seq_id}, reason=origin_shim_changed, "
                f"origin_shim={origin_sid}, outcome_shim={sid})"
            )
            return False
        with self._dp_lock:
            if self._closed or seq_id <= self._invalid_through_seq:
                return False
        channel = (
            "win_clipboard"
            if key[0] == "win_term"
            else ("macos_clipboard" if key[0] == "macos_desktop_clip" else "macos_direct")
        )
        mode, away_title = "away", ""
        verified_away = False
        if channel == "macos_direct" and not force_same_slot:
            mode, away_title, _, fatal = self._classify_macos_window_state(origin_win, sid, fallback_id=fb_id)
            if fatal:
                return False
            verified_away = True
        elif channel == "macos_clipboard":
            need_away_probe = True
            if force_same_slot:
                with self._dp_lock:
                    if self._closed or seq_id <= self._invalid_through_seq:
                        return False
                    slot_chk = self._slots.get(key)
                    if slot_chk is not None and any(
                        (it is not self._inflight_item or not self._inflight_cancelled)
                        and not self._is_expired(it)
                        and it.shim_instance_id == sid
                        for it in slot_chk.items
                    ):
                        need_away_probe = False
            if need_away_probe:
                mode, away_title, _, fatal = self._classify_macos_window_state(
                    origin_win, sid, fallback_id=fb_id, allow_same_window_away=False
                )
                if fatal:
                    self._log(f"deferred_paste skipped (seq={seq_id}, reason={fatal})")
                    return False
                verified_away = True

        item_desktop_anchor = norm_desktop_anchor if channel == "macos_clipboard" else None
        item_verifier = same_window_verifier if channel == "macos_clipboard" else None
        while True:
            now_mono = self._clock_fn()
            item = _PendingItem(
                seq_id, origin_win, text, fb_id, sid,
                now_mono + float(timeout_sec), self._wall_clock_fn() + float(timeout_sec), now_mono,
                origin_key=key,
                desktop_session_anchor=item_desktop_anchor,
                same_window_verifier=item_verifier,
            )
            evicted_logs: list[tuple[int, str]] = []
            thread_to_start: threading.Thread | None = None
            prev_slot_state: tuple[str, str] | None = None
            prev_wake_immediate = False
            skip_conflict = False
            need_reprobe_away = False
            with self._dp_lock:
                if self._closed or seq_id <= self._invalid_through_seq:
                    return False
                evicted_logs.extend(self._prune_expired_locked())
                evicted_logs.extend(self._filter_items_locked(lambda it: it.shim_instance_id != sid, "shim_restarted")[0])
                exact_key = key
                compat_key = self._find_compatible_slot_key_locked(exact_key, origin_win=origin_win)
                if channel == "macos_clipboard" and force_same_slot and not verified_away and compat_key is None:
                    need_reprobe_away = True
                else:
                    if compat_key is not None:
                        key = compat_key
                    elif exact_key in self._slots and self._live_items_locked(self._slots[exact_key]):
                        skip_conflict = True
                    if not skip_conflict:
                        if key in self._slots:
                            slot = self._slots[key]
                            prev_slot_state = (slot.mode, slot.away_title)
                            self._slots.move_to_end(key)
                            head_evicted = False
                            while len(slot.items) >= self.MAX_ITEMS_PER_TARGET:
                                di = 1 if (slot.items[0] is self._inflight_item and len(slot.items) > 1) else 0
                                if slot.items[di] is self._inflight_item:
                                    break
                                evicted_logs.append((slot.items[di].seq_id, "evicted"))
                                del slot.items[di]
                                if di == 0:
                                    head_evicted = True
                            if not force_same_slot and channel == "macos_direct":
                                slot.mode, slot.away_title = mode, away_title
                            slot.items.append(item)
                            if head_evicted:
                                key = self._rekey_slot_to_head_locked(slot)
                        else:
                            while len(self._slots) >= self.MAX_TARGETS and (lru_k := next((k for k in self._slots if k != self._inflight_key), None)) is not None:
                                evicted_logs.extend((it.seq_id, "evicted") for it in self._slots.pop(lru_k).items)
                            slot = self._slots[key] = _TargetSlot(key, channel, mode=mode, away_title=away_title)
                            slot.items.append(item)
                        while sum(len(s.items) for s in self._slots.values()) > self.MAX_TOTAL_ITEMS:
                            victim = min(((c.armed_mono, c.seq_id, k, i) for k, s in self._slots.items() for i, c in enumerate(s.items) if c is not item and c is not self._inflight_item), key=lambda x: (x[0], x[1]), default=None)
                            if victim is None:
                                break
                            _, _, vk, vi = victim
                            v_slot = self._slots[vk]
                            evicted_logs.append((v_slot.items[vi].seq_id, "evicted"))
                            del v_slot.items[vi]
                            if not v_slot.items:
                                del self._slots[vk]
                            elif vi == 0:
                                new_vk = self._rekey_slot_to_head_locked(v_slot)
                                if vk == key:
                                    key = new_vk
                        prev_wake_immediate = self._wake_immediate
                        self._wake_immediate = self._wake_immediate or (force_same_slot and not verified_away)
                        if self._thread is None:
                            thread_to_start = threading.Thread(target=self._worker_loop, name="avi-deferred-paste", daemon=True)
                            self._thread = thread_to_start
                        self._dp_cv.notify_all()
            if need_reprobe_away:
                self.emit_disarmed_logs(evicted_logs)
                mode, away_title, _, fatal = self._classify_macos_window_state(
                    origin_win, sid, fallback_id=fb_id, allow_same_window_away=False
                )
                if fatal:
                    self._log(f"deferred_paste skipped (seq={seq_id}, reason={fatal})")
                    return False
                verified_away = True
                continue
            break
        if skip_conflict:
            self.emit_disarmed_logs(evicted_logs)
            self._log(f"deferred_paste skipped (seq={seq_id}, reason=slot_key_conflict)")
            return False
        if thread_to_start is not None:
            try:
                thread_to_start.start()
            except BaseException as exc:
                with self._dp_lock:
                    if self._thread is thread_to_start:
                        self._thread = None
                    cur_slot = self._slots.get(key)
                    if cur_slot is not None:
                        removed_idx = -1
                        for idx, queued in enumerate(cur_slot.items):
                            if queued is item:
                                del cur_slot.items[idx]
                                removed_idx = idx
                                break
                        if not cur_slot.items:
                            del self._slots[key]
                        else:
                            if removed_idx == 0:
                                self._rekey_slot_to_head_locked(cur_slot)
                            if prev_slot_state is not None:
                                cur_slot.mode, cur_slot.away_title = prev_slot_state
                    if not prev_wake_immediate and not self._slots:
                        self._wake_immediate = False
                self.emit_disarmed_logs(evicted_logs)
                if isinstance(exc, Exception):
                    self._log(f"deferred_paste worker start failed (seq={seq_id}): {exc}")
                    return False
                raise

        self.emit_disarmed_logs(evicted_logs)
        self._log(f"deferred_paste armed (seq={seq_id}, target={_deferred_target_label(origin_win, channel)}, timeout_sec={timeout_sec}, mode={mode})")
        return True

    def _is_paused(self) -> bool:
        try: return bool(self._is_paused_fn()) if self._is_paused_fn is not None else False
        except Exception: return False

    def _clipboard_busy_remaining(self) -> float:
        try: return max(0.0, float(self._clipboard_busy_until_fn()) - self._clock_fn()) if self._clipboard_busy_until_fn is not None else 0.0
        except Exception: return 0.0

    def _wait_interruptible_item(self, key: TargetKey, item: _PendingItem, duration_sec: float) -> bool:
        end_ts, expired_logs = self._clock_fn() + duration_sec, []
        with self._dp_lock:
            while True:
                slot = self._slots.get(key)
                if self._closed or not (slot and slot.items and slot.items[0] is item):
                    return False
                if self._is_expired(item):
                    expired_logs = self._prune_expired_locked()
                    break
                if (rem := end_ts - self._clock_fn()) <= 0.0:
                    return True
                self._dp_cv.wait(timeout=min(rem, max(0.005, self._remaining_sec(item))))
        self.emit_disarmed_logs(expired_logs)
        return False

    def _disarm_where(self, pred: Callable[[_PendingItem], bool], reason: str, *, only_key: TargetKey | None = None) -> None:
        with self._dp_lock:
            disarmed = self._filter_items_locked(pred, reason, only_key=only_key)[0]
        self.emit_disarmed_logs(disarmed)

    def _snapshot_shim_items(self, shim_id: int) -> tuple[_PendingItem, ...]:
        with self._dp_lock:
            return tuple(it for s in self._slots.values() for it in s.items if it.shim_instance_id == shim_id)

    def _probe_kwargs_for_slot(self, key: TargetKey, slot_mode: str, slot_away_title: str, origin_win: ForegroundWindow) -> dict[str, Any]:
        if key[0] == "win_term":
            return self._build_probe_kwargs(win_hwnds=(origin_win.hwnd,))
        if key[0] == "macos_desktop_clip":
            return self._build_probe_kwargs(bundles=(origin_win.bundle_id.strip().lower(),))
        want_t = (origin_win.hwnd,) if (slot_mode == "same_window_away" and slot_away_title) else ()
        return self._build_probe_kwargs(bundles=(origin_win.bundle_id.strip().lower(),), title_hwnds=want_t)

    def _probe_matches_slot(
        self, probe: DeferredProbeResult | None, key: TargetKey, item: _PendingItem, slot_mode: str, slot_away_title: str
    ) -> tuple[bool, str]:
        if probe is None:
            return False, "probe_failed"
        if probe.transient_busy:
            return False, "transient_busy"
        if probe.consumed_fallback_ids:
            self.note_consumed_fallback_ids(probe.consumed_fallback_ids, shim_instance_id=item.shim_instance_id)
            if item.fallback_id > 0 and item.fallback_id in probe.consumed_fallback_ids:
                return False, "paste_shortcut"
        if not probe.key_count_available or probe.key_down_count is None:
            return False, "key_count_unavailable"
        if key[0] == "win_term":
            with self._dp_lock:
                slot = self._slots.get(key)
                slot_wins = tuple(it.origin_win for it in self._live_items_locked(slot)) if slot is not None else ()
            if not slot_wins:
                return False, ""
            return windows_probe_matches_target_key(probe, key, origin_wins=slot_wins), ""
        if is_deferred_target_multi_instance(item.origin_win, current_bundle_id=probe.bundle_id, current_app_instances=probe.app_instances):
            return False, "multi_instance"
        if key[0] == "macos_desktop_clip":
            if (
                probe.bundle_id.lower() != item.origin_win.bundle_id.strip().lower()
                or probe.hwnd != item.origin_win.hwnd
                or (item.origin_win.pid > 0 and probe.app_pid != item.origin_win.pid)
                or probe.app_instances != 1
            ):
                return False, ""
            return True, ""
        if probe.bundle_id.lower() != item.origin_win.bundle_id.strip().lower() or probe.hwnd != item.origin_win.hwnd:
            return False, ""
        if slot_mode == "same_window_away" and slot_away_title and (normalize_terminal_title_for_drift(probe.title) in ("", slot_away_title)):
            return False, ""
        # Deliberate tradeoff: re-check outer AXTitle only when probe.title is already fetched
        # (never add extra AX probes for single-slot away); exempt macos_tmux where outer AXTitle can lag.
        if key[0] != "macos_tmux" and probe.title:
            cur_raw_tok, cur_slot_cli, cur_eff_cli = _title_token_and_cli(probe.title)
            if cur_raw_tok:
                with self._dp_lock:
                    slot = self._slots.get(key)
                    slot_wins = tuple(it.origin_win for it in self._live_items_locked(slot)) if slot is not None else ()
                if slot_wins:
                    tok_triples = [tri for w in slot_wins if (tri := _origin_token_and_cli(w))[0]]
                    if tok_triples and not all(
                        _guard_tokens_and_cli_compatible(t, cur_raw_tok, sc, cur_slot_cli, ec, cur_eff_cli)
                        for t, sc, ec in tok_triples
                    ):
                        return False, ""
        return True, ""

    def _has_windows_alias_conflict(
        self, probe: DeferredProbeResult, key: TargetKey, origin_win: ForegroundWindow
    ) -> bool:
        if _windows_exact_head_match(probe.title, key, origin_win):
            return False
        with self._dp_lock:
            for ok, s in self._slots.items():
                if ok == key or ok[0] != "win_term":
                    continue
                other_wins = tuple(it.origin_win for it in self._live_items_locked(s))
                if other_wins and windows_probe_matches_target_key(probe, ok, origin_wins=other_wins):
                    return True
            return False

    def _check_probe_or_disarm(
        self, probe: DeferredProbeResult | None, key: TargetKey, item: _PendingItem, slot_mode: str, slot_away_title: str,
        probe_items: tuple[_PendingItem, ...],
    ) -> bool:
        ok, fatal = self._probe_matches_slot(probe, key, item, slot_mode, slot_away_title)
        if fatal in ("probe_failed", "key_count_unavailable"):
            self._disarm_where(lambda it: it.shim_instance_id == item.shim_instance_id and any(it is p for p in probe_items), fatal)
        elif fatal == "multi_instance":
            self._disarm_where(lambda it: any(it is p for p in probe_items), fatal, only_key=key)
        if not ok or fatal:
            return False
        assert probe is not None
        if key[0] == "win_term" and self._has_windows_alias_conflict(probe, key, item.origin_win):
            return False
        return True

    def _attempt_deliver_slot(
        self, key: TargetKey, initial_probe: DeferredProbeResult, initial_probe_items: tuple[_PendingItem, ...]
    ) -> None:
        with self._dp_lock:
            slot = self._slots.get(key)
            if self._closed or not (slot and slot.items):
                return
            item, channel, slot_mode, slot_away_title = slot.items[0], slot.channel, slot.mode, slot.away_title

        if self._is_paused():
            return
        if _is_clipboard_channel(channel) and ((busy_rem := self._clipboard_busy_remaining()) > 0.0 or initial_probe.restore_pending):
            if self._wait_interruptible_item(key, item, busy_rem if busy_rem > 0.0 else min(self._poll_interval_sec, 0.05)):
                with self._dp_lock:
                    self._wake_immediate = True
            return

        probe_kw, cur, cur_items = self._probe_kwargs_for_slot(key, slot_mode, slot_away_title, item.origin_win), initial_probe, initial_probe_items
        if cur.mouse_buttons_down or cur.modifiers_down:
            rel_dl = self._clock_fn() + self._input_release_max_sec
            while True:
                if self._is_paused() or (rem := rel_dl - self._clock_fn()) <= 0.0 or not self._wait_interruptible_item(key, item, min(self._input_release_step_sec, rem)):
                    return
                cur_items = self._snapshot_shim_items(item.shim_instance_id)
                cur = self._safe_probe(item.shim_instance_id, **probe_kw)
                if self._clock_fn() >= rel_dl or not self._check_probe_or_disarm(cur, key, item, slot_mode, slot_away_title, cur_items):
                    return
                assert cur is not None
                if not cur.mouse_buttons_down and not cur.modifiers_down:
                    break

        if (base_key := cur.key_down_count) is None or not cur.key_count_available:
            self._disarm_where(lambda it: it.shim_instance_id == item.shim_instance_id and any(it is p for p in cur_items), "key_count_unavailable")
            return
        base_mouse = cur.mouse_down_count
        if not self._wait_interruptible_item(key, item, self._settle_sec) or self._is_paused():
            return
        post_items = self._snapshot_shim_items(item.shim_instance_id)
        post = self._safe_probe(item.shim_instance_id, **probe_kw)
        if not self._check_probe_or_disarm(post, key, item, slot_mode, slot_away_title, post_items):
            return
        assert post is not None
        if (
            post.key_down_count != base_key
            or (base_mouse is not None and post.mouse_down_count != base_mouse)
            or post.mouse_buttons_down
            or post.modifiers_down
        ):
            return
        if (_is_clipboard_channel(channel) and (post.restore_pending or self._clipboard_busy_remaining() > 0.0)) or not self._deliver_lock.acquire(blocking=False):
            return
        if self._is_paused():
            self._deliver_lock.release()
            return
        if _is_clipboard_channel(channel) and (busy_rem := self._clipboard_busy_remaining()) > 0.0:
            self._deliver_lock.release()
            if self._wait_interruptible_item(key, item, busy_rem):
                with self._dp_lock:
                    self._wake_immediate = True
            return

        status, used_clipboard_paste, elapsed_ms, wrong_target_log, retry_log, emit_disarm_reason = "aborted", False, 0, "", "", ""
        deliver_detail = ""
        paused_pre_commit = False
        extra_disarmed: list[tuple[int, str]] = []
        revoke_candidates: tuple[_PendingItem, ...] = ()
        deliver_lock_held = True
        try:
            with self._dp_lock:
                slot_now, rem_sec = self._slots.get(key), self._remaining_sec(item)
                if (self._closed or not (slot_now and slot_now.items and slot_now.items[0] is item)
                        or item.seq_id <= self._invalid_through_seq or rem_sec <= 0.0):
                    if rem_sec <= 0.0 and self._pop_head_locked(key, item):
                        emit_disarm_reason = "expired"
                    return
                revoke_candidates = tuple(slot_now.items)
                self._inflight_item, self._inflight_key, self._inflight_cancelled, self._inflight_cancel_reason = item, key, False, ""

            def _pre_commit_ok() -> bool:
                nonlocal paused_pre_commit
                if self._is_paused():
                    paused_pre_commit = True
                    return False
                with self._dp_lock:
                    if self._closed or self._inflight_cancelled or item.seq_id <= self._invalid_through_seq:
                        return False
                return (not self._root_cancel_token.is_cancelled()) and (self._remaining_sec(item) > 0.0)

            def _note_detail(code: str) -> None:
                nonlocal deliver_detail
                if clean_code := _sanitize_detail_code(code):
                    deliver_detail = clean_code

            eff_deliver_budget = (
                self._deliver_budget_sec
                if self._deliver_budget_override is not None
                else (self.WIN_DELIVER_BUDGET_SEC if _is_clipboard_channel(channel) else self.DELIVER_BUDGET_SEC)
            )
            extra_deliver_kw: dict[str, Any] = {}
            if base_mouse is not None:
                extra_deliver_kw["expected_mouse_down_count"] = base_mouse
            if item.desktop_session_anchor is not None:
                extra_deliver_kw["desktop_session_anchor"] = item.desktop_session_anchor
            if item.same_window_verifier is not None:
                extra_deliver_kw["same_window_verifier"] = item.same_window_verifier

            try:
                raw_res = self._deliver_fn(
                    item.text, item.origin_win, seq_id=item.seq_id, expected_fallback_id=item.fallback_id,
                    shim_instance_id=item.shim_instance_id, expected_key_down_count=base_key,
                    expected_paste_shortcut_seq=post.paste_shortcut_seq, pre_commit_check=_pre_commit_ok,
                    on_consumed_fallback_ids=lambda ids: self.note_consumed_fallback_ids(ids, shim_instance_id=item.shim_instance_id),
                    on_detail=_note_detail,
                    cancel_token=self._root_cancel_token, deadline=time.monotonic() + min(eff_deliver_budget, rem_sec),
                    **extra_deliver_kw,
                )
            except Exception:
                raw_res = ("aborted", False)

            if isinstance(raw_res, tuple) and len(raw_res) == 2:
                raw_st, used_clipboard_paste = raw_res[0], bool(raw_res[1])
            else:
                raw_st, used_clipboard_paste = raw_res, (_is_clipboard_channel(channel) and (raw_res is True or raw_res == "pasted"))
            if raw_st is True or raw_st == "pasted":
                status, elapsed_ms = "pasted", max(0, int(round((self._clock_fn() - item.armed_mono) * 1000.0)))
                if self._on_pasted_locked is not None:
                    try: self._on_pasted_locked(used_clipboard_paste)
                    except Exception: pass
            elif raw_st in ("wrong_target", "retry_later", "retry_backoff"):
                status = raw_st
            elif paused_pre_commit:
                status, deliver_detail = "retry_later", ""
            elif used_clipboard_paste and self._on_clipboard_busy_locked is not None:
                try: self._on_clipboard_busy_locked()
                except Exception: pass
        finally:
            next_mode, next_away_title, parked_reason = "away", "", ""
            if status == "wrong_target" and channel == "macos_direct":
                self._deliver_lock.release()
                deliver_lock_held = False
                with self._dp_lock:
                    wt_cnt = self._slots[key].wrong_target_count if key in self._slots else 0
                next_mode, next_away_title, parked_reason, fatal_re = self._classify_macos_window_state(
                    item.origin_win, item.shim_instance_id, fallback_id=item.fallback_id, wrong_target_count=wt_cnt
                )
                if fatal_re:
                    status, emit_disarm_reason = "aborted", fatal_re

            try:
                with self._dp_lock:
                    was_inflight, inflight_cancelled, inflight_reason = self._inflight_item is item, self._inflight_cancelled, self._inflight_cancel_reason
                    if was_inflight:
                        self._inflight_item, self._inflight_key, self._inflight_cancelled, self._inflight_cancel_reason = None, None, False, ""
                    slot_fin = self._slots.get(key)
                    still_head = bool(slot_fin and slot_fin.items and slot_fin.items[0] is item)
                    if status == "pasted":
                        if self._pop_head_locked(key, item) and slot_fin is not None and slot_fin.items:
                            slot_fin.wrong_target_count = 0
                            slot_fin.backoff_until = 0.0
                            slot_fin.last_retry_key = None
                            self._wake_immediate = True
                            self._dp_cv.notify_all()
                    elif status == "wrong_target" and not inflight_cancelled and not self._closed and still_head and slot_fin is not None and not self._is_expired(item):
                        emit_wt = (slot_fin.wrong_target_count == 0) or (next_mode != slot_fin.mode) or (bool(parked_reason) and not (slot_fin.mode == "same_window_away" and not slot_fin.away_title))
                        slot_fin.mode, slot_fin.away_title, slot_fin.wrong_target_count = next_mode, next_away_title, slot_fin.wrong_target_count + 1
                        slot_fin.last_retry_key = None
                        if emit_wt:
                            reason_sfx = f", reason={parked_reason}" if parked_reason else ""
                            wrong_target_log = (
                                f"deferred_paste wrong_target (seq={item.seq_id}, target={_deferred_target_label(item.origin_win, channel)}, "
                                f"retries={min(slot_fin.wrong_target_count, self.MAX_WRONG_TARGET_TITLE_RETRIES)}/{self.MAX_WRONG_TARGET_TITLE_RETRIES}, "
                                f"mode={next_mode}, parked={'true' if parked_reason else 'false'}{reason_sfx})"
                            )
                    elif status == "retry_later" and not inflight_cancelled and not self._closed and still_head and slot_fin is not None and not self._is_expired(item):
                        if deliver_detail and (retry_key := (item.seq_id, deliver_detail)) != slot_fin.last_retry_key:
                            slot_fin.last_retry_key = retry_key
                            retry_log = (
                                f"deferred_paste deferred_retry (seq={item.seq_id}, "
                                f"target={_deferred_target_label(item.origin_win, channel)}, detail={deliver_detail})"
                            )
                    elif status == "retry_backoff" and not inflight_cancelled and not self._closed and still_head and slot_fin is not None and not self._is_expired(item):
                        slot_fin.backoff_until = self._clock_fn() + self._send_input_backoff_sec
                        if deliver_detail and (retry_key := (item.seq_id, deliver_detail)) != slot_fin.last_retry_key:
                            slot_fin.last_retry_key = retry_key
                            retry_log = (
                                f"deferred_paste deferred_retry (seq={item.seq_id}, "
                                f"target={_deferred_target_label(item.origin_win, channel)}, detail={deliver_detail})"
                            )
                    elif status not in ("retry_later", "retry_backoff") or inflight_cancelled or self._closed or self._is_expired(item):
                        self._pop_head_locked(key, item)
                        if (
                            channel == "macos_clipboard"
                            and status == "aborted"
                            and not self._closed
                            and deliver_detail in ("session_conflict", "multi_instance")
                        ):
                            extra_disarmed = self._filter_items_locked(
                                lambda it: any(it is old for old in revoke_candidates),
                                deliver_detail,
                                only_key=key,
                            )[0]
                        if (was_inflight or emit_disarm_reason) and not emit_disarm_reason:
                            emit_disarm_reason = inflight_reason or ("expired" if self._is_expired(item) else "aborted")
            finally:
                if deliver_lock_held:
                    self._deliver_lock.release()

        if wrong_target_log:
            self._log(wrong_target_log)
        if retry_log:
            self._log(retry_log)
        if emit_disarm_reason:
            detail_sfx = f", detail={deliver_detail}" if (emit_disarm_reason == "aborted" and deliver_detail) else ""
            self._log(f"deferred_paste disarmed (seq={item.seq_id}, reason={emit_disarm_reason}{detail_sfx})")
        if extra_disarmed:
            self.emit_disarmed_logs(extra_disarmed)
        if status == "pasted":
            self._log(f"deferred_paste delivered (seq={item.seq_id}, target={_deferred_target_label(item.origin_win, channel)}, elapsed_ms={elapsed_ms})")
            if self._on_pasted_after is not None:
                try: self._on_pasted_after(item.seq_id, item.origin_win)
                except Exception: pass

    def _select_macos_slot_for_probe(
        self,
        probe: DeferredProbeResult,
        mac_slots: list[tuple[TargetKey, _PendingItem, str, str]],
        *,
        slot_wins: dict[TargetKey, tuple[ForegroundWindow, ...]] | None = None,
    ) -> TargetKey | None:
        """Pick at most one ready macOS slot matching ``probe`` (max 1 JXA/tmux resolution per tick)."""
        cur_bundle, ready, leave_keys = probe.bundle_id.lower(), [], []
        for k, head_item, mode, away_title in mac_slots:
            if k[0] == "macos_desktop_clip":
                if (
                    cur_bundle == head_item.origin_win.bundle_id.strip().lower()
                    and probe.hwnd == head_item.origin_win.hwnd
                    and (head_item.origin_win.pid <= 0 or probe.app_pid == head_item.origin_win.pid)
                    and probe.app_instances == 1
                ):
                    ready.append((k, head_item))
                continue
            if cur_bundle != head_item.origin_win.bundle_id.strip().lower() or probe.hwnd != head_item.origin_win.hwnd:
                if mode == "same_window_away":
                    leave_keys.append(k)
            elif mode == "away" or (away_title and (cur_t := normalize_terminal_title_for_drift(probe.title)) and cur_t != away_title):
                ready.append((k, head_item))
        if leave_keys:
            with self._dp_lock:
                for lk in leave_keys:
                    if (s := self._slots.get(lk)) is not None and s.mode == "same_window_away":
                        s.mode, s.away_title = "away", ""
        if not ready:
            return None
        if all(k[0] == "macos_desktop_clip" for k, _ in ready):
            return ready[0][0]
        cur_raw_tok, cur_slot_cli, cur_eff_cli = _title_token_and_cli(probe.title or "")
        if cur_raw_tok:
            cur_slot_tok = _slot_token(cur_raw_tok)
            exact_hits: list[TargetKey] = []
            alias_hits: list[tuple[TargetKey, tuple[str, ...]]] = []
            compatible_ready: list[tuple[TargetKey, _PendingItem]] = []
            for k, h in ready:
                wins = (slot_wins.get(k) if slot_wins is not None else None) or (h.origin_win,)
                tok_triples = [tri for w in wins if (tri := _origin_token_and_cli(w))[0]]
                if not tok_triples:
                    compatible_ready.append((k, h))
                    continue
                if not all(
                    _guard_tokens_and_cli_compatible(t, cur_raw_tok, sc, cur_slot_cli, ec, cur_eff_cli)
                    for t, sc, ec in tok_triples
                ):
                    if k[0] == "macos_tmux":
                        compatible_ready.append((k, h))
                    continue
                compatible_ready.append((k, h))
                if _slot_token(tok_triples[0][0]) == cur_slot_tok:
                    exact_hits.append(k)
                elif k[0] != "macos_tmux":
                    alias_hits.append((k, tuple(t for t, _, _ in tok_triples if _is_uuid_or_trunc_token(t))))
            if exact_hits:
                return exact_hits[0]
            if len(alias_hits) == 1:
                return alias_hits[0][0]
            if len(alias_hits) > 1:
                if len({k[:-1] for k, _ in alias_hits}) < len(alias_hits):
                    return None
                long_uuids = [t for _, toks in alias_hits for t in toks]
                if len(long_uuids) > 1 and any(not session_tokens_match(long_uuids[0], t) for t in long_uuids[1:]):
                    return None
                return alias_hits[0][0]
            if not compatible_ready:
                return None
            ready = compatible_ready
        if len(ready) <= 1:
            return ready[0][0]
        if cur_norm := normalize_terminal_title_for_drift(probe.title or ""):
            hit = next((k for k, h in ready if normalize_terminal_title_for_drift(h.origin_win.raw_ax_title or h.origin_win.title or "") == cur_norm), None)
            if hit is not None:
                return hit
        return ready[0][0]

    def _worker_loop(self) -> None:
        while True:
            expired_logs, shim_id, mac_slots_snap, win_slots_snap, probe_kw = [], 0, [], [], {}
            mac_slot_wins: dict[TargetKey, tuple[ForegroundWindow, ...]] = {}
            probe_items: tuple[_PendingItem, ...] = ()
            with self._dp_lock:
                while not self._closed:
                    expired_logs.extend(self._prune_expired_locked())
                    if self._slots or expired_logs:
                        break
                    self._dp_cv.wait()
                if self._closed:
                    break
                if self._slots:
                    if self._wake_immediate:
                        self._wake_immediate = False
                    elif (min_rem := min((self._remaining_sec(it) for s in self._slots.values() for it in s.items), default=self._poll_interval_sec)) > 0.0:
                        self._dp_cv.wait(timeout=min(self._poll_interval_sec, min_rem))
                    if self._closed:
                        break
                    expired_logs.extend(self._prune_expired_locked())
                    mac_hwnd_counts: dict[int, int] = {}
                    for k, s in self._slots.items():
                        live = self._live_items_locked(s)
                        if not live:
                            continue
                        head = live[0]
                        live_wins = tuple(it.origin_win for it in live)
                        shim_id = shim_id or head.shim_instance_id
                        if s.channel == "win_clipboard":
                            win_slots_snap.append((k, live_wins, s.backoff_until))
                        else:
                            mac_slots_snap.append((k, head, s.mode, s.away_title, s.backoff_until))
                            mac_slot_wins[k] = live_wins
                            if k[0] != "macos_desktop_clip":
                                mac_hwnd_counts[head.origin_win.hwnd] = mac_hwnd_counts.get(head.origin_win.hwnd, 0) + 1
                    if shim_id > 0:
                        probe_items = tuple(
                            it for s in self._slots.values() for it in s.items if it.shim_instance_id == shim_id
                        )
                    probe_kw = self._build_probe_kwargs(
                        bundles=dict.fromkeys(b for _, h, _, _, _ in mac_slots_snap if (b := h.origin_win.bundle_id.strip().lower())),
                        title_hwnds=dict.fromkeys(
                            h.origin_win.hwnd
                            for k, h, m, aw, _ in mac_slots_snap
                            if k[0] != "macos_desktop_clip" and h.origin_win.hwnd > 0 and ((m == "same_window_away" and aw) or mac_hwnd_counts.get(h.origin_win.hwnd, 0) > 1)
                        ),
                        win_hwnds=dict.fromkeys(w_wins[0].hwnd for _, w_wins, _ in win_slots_snap if w_wins[0].hwnd > 0),
                    )
            self.emit_disarmed_logs(expired_logs)
            if shim_id <= 0 or self._is_paused():
                continue
            if (probe := self._safe_probe(shim_id, **probe_kw)) is None:
                self._disarm_where(lambda it: it.shim_instance_id == shim_id and any(it is p for p in probe_items), "probe_failed")
                continue
            if probe.transient_busy:
                continue
            if probe.consumed_fallback_ids:
                self.note_consumed_fallback_ids(probe.consumed_fallback_ids, shim_instance_id=shim_id)
            for k, head, _, _, _ in mac_slots_snap:
                if is_deferred_target_multi_instance(head.origin_win, current_bundle_id=probe.bundle_id, current_app_instances=probe.app_instances):
                    self._disarm_where(lambda it: any(it is p for p in probe_items), "multi_instance", only_key=k)
            if self._is_paused():
                continue
            if not probe.key_count_available or probe.key_down_count is None:
                self._disarm_where(lambda it: it.shim_instance_id == shim_id and any(it is p for p in probe_items), "key_count_unavailable")
                continue
            matched_key: TargetKey | None = None
            if win_slots_snap:
                now_mono = self._clock_fn()
                clear_backoff_keys: list[TargetKey] = []
                win_hits: list[tuple[TargetKey, tuple[ForegroundWindow, ...], float]] = []
                for wk, w_wins, backoff_until in win_slots_snap:
                    if windows_probe_matches_target_key(probe, wk, origin_wins=w_wins):
                        win_hits.append((wk, w_wins, backoff_until))
                    elif backoff_until > 0.0:
                        clear_backoff_keys.append(wk)
                if len(win_hits) == 1 and (win_hits[0][2] <= 0.0 or now_mono >= win_hits[0][2]):
                    matched_key = win_hits[0][0]
                elif len(win_hits) > 1:
                    exact = [
                        (wk, bo) for wk, w_wins, bo in win_hits
                        if _windows_exact_head_match(probe.title, wk, w_wins[0])
                    ]
                    if len(exact) == 1 and (exact[0][1] <= 0.0 or now_mono >= exact[0][1]):
                        matched_key = exact[0][0]
                if clear_backoff_keys:
                    with self._dp_lock:
                        for ck in clear_backoff_keys:
                            if (s := self._slots.get(ck)) is not None:
                                s.backoff_until = 0.0
            if matched_key is None and mac_slots_snap:
                now_mono = self._clock_fn()
                clear_mac_backoff_keys: list[TargetKey] = []
                eligible_mac_slots: list[tuple[TargetKey, _PendingItem, str, str]] = []
                cur_bundle = probe.bundle_id.lower()
                for mk, head, mode, away_title, backoff_until in mac_slots_snap:
                    if mk[0] == "macos_desktop_clip":
                        in_slot_win = (
                            cur_bundle == head.origin_win.bundle_id.strip().lower()
                            and probe.hwnd == head.origin_win.hwnd
                            and (head.origin_win.pid <= 0 or probe.app_pid == head.origin_win.pid)
                            and probe.app_instances == 1
                        )
                    else:
                        in_slot_win = (
                            cur_bundle == head.origin_win.bundle_id.strip().lower()
                            and probe.hwnd == head.origin_win.hwnd
                        )
                    if backoff_until > 0.0:
                        if not in_slot_win:
                            clear_mac_backoff_keys.append(mk)
                            eligible_mac_slots.append((mk, head, mode, away_title))
                        elif now_mono >= backoff_until:
                            eligible_mac_slots.append((mk, head, mode, away_title))
                    else:
                        eligible_mac_slots.append((mk, head, mode, away_title))
                if clear_mac_backoff_keys:
                    with self._dp_lock:
                        for ck in clear_mac_backoff_keys:
                            if (s := self._slots.get(ck)) is not None:
                                s.backoff_until = 0.0
                if eligible_mac_slots:
                    matched_key = self._select_macos_slot_for_probe(
                        probe, eligible_mac_slots, slot_wins=mac_slot_wins
                    )
            if matched_key is not None:
                self._attempt_deliver_slot(matched_key, probe, probe_items)
