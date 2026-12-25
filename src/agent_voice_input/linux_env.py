"""Pure deterministic Linux desktop environment, audio source, GNOME gsettings, and X11 xprop parsers.

Tier 1 pure stdlib-only module (zero intra-package imports, zero subprocess/network I/O).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import posixpath
import re
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

LinuxSessionKind = Literal["wayland", "x11", "ssh", "headless", "inconsistent"]
LinuxDesktopKind = Literal["gnome", "kde", "other"]

GNOME_MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
GNOME_CUSTOM_KEYBINDING_SCHEMA = (
    "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
)
GNOME_CUSTOM_KEYBINDING_BASE = (
    "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
)
AVI_GNOME_TOGGLE_PATH = f"{GNOME_CUSTOM_KEYBINDING_BASE}agent-voice-input-toggle/"
AVI_GNOME_CANCEL_PATH = f"{GNOME_CUSTOM_KEYBINDING_BASE}agent-voice-input-cancel/"
DEFAULT_GNOME_TOGGLE_BINDING = "F9"
DEFAULT_GNOME_CANCEL_BINDING = "<Shift>F9"

KDE_TOGGLE_COMPONENT = "agent-voice-input-toggle.desktop"
KDE_CANCEL_COMPONENT = "agent-voice-input-cancel.desktop"
KDE_TOGGLE_FRIENDLY_NAME = "Agent Voice Input (Toggle)"
KDE_CANCEL_FRIENDLY_NAME = "Agent Voice Input (Cancel)"
KDE_MANAGED_DESKTOP_KEY = "X-AgentVoiceInput-Managed"
KDE_MANAGED_DESKTOP_MARKER = f"{KDE_MANAGED_DESKTOP_KEY}=1"
DEFAULT_KDE_TOGGLE_BINDING = "F9"
DEFAULT_KDE_CANCEL_BINDING = "Shift+F9"
# Ordered free-key suggestions avoiding Klipper (Meta+V, Ctrl+Alt+V), KWin (Ctrl+F9, Meta+F9), and Yakuake (F12).
KDE_FALLBACK_BINDING_CANDIDATES: tuple[str, ...] = (
    "Meta+Shift+V",
    "Meta+Alt+V",
    "Ctrl+Alt+Shift+V",
    "Meta+Shift+F9",
    "Ctrl+Alt+F9",
    "F10",
    "F8",
)

QT_SHIFT_MOD = 0x02000000
QT_CTRL_MOD = 0x04000000
QT_ALT_MOD = 0x08000000
QT_META_MOD = 0x10000000
QT_MODIFIER_MASK = QT_SHIFT_MOD | QT_CTRL_MOD | QT_ALT_MOD | QT_META_MOD
_QT_F1_KEY = 0x01000030
_QT_F24_KEY = _QT_F1_KEY + 23

_KDE_KEYSEQ_TUPLE_RE = re.compile(r"\(\s*\[([^\[\]]*)\]\s*,?\s*\)")
_KDE_EXEC_FORBIDDEN_CHARS: frozenset[str] = frozenset("%\\\"`$")
_KDE_EXEC_QUOTE_CHARS: frozenset[str] = frozenset(" \t'<>~|&;*?#()")

_KDE_MOD_ALIASES: dict[str, tuple[str, int]] = {
    "meta": ("Meta", QT_META_MOD),
    "super": ("Meta", QT_META_MOD),
    "mod4": ("Meta", QT_META_MOD),
    "win": ("Meta", QT_META_MOD),
    "ctrl": ("Ctrl", QT_CTRL_MOD),
    "control": ("Ctrl", QT_CTRL_MOD),
    "primary": ("Ctrl", QT_CTRL_MOD),
    "alt": ("Alt", QT_ALT_MOD),
    "mod1": ("Alt", QT_ALT_MOD),
    "shift": ("Shift", QT_SHIFT_MOD),
}
_QT_NAMED_KEYS: dict[str, tuple[str, int]] = {
    "esc": ("Escape", 0x01000000),
    "escape": ("Escape", 0x01000000),
    "tab": ("Tab", 0x01000001),
    "backspace": ("Backspace", 0x01000003),
    "return": ("Return", 0x01000004),
    "enter": ("Return", 0x01000004),
    "insert": ("Insert", 0x01000006),
    "ins": ("Insert", 0x01000006),
    "delete": ("Delete", 0x01000007),
    "del": ("Delete", 0x01000007),
    "pause": ("Pause", 0x01000008),
    "print": ("Print", 0x01000009),
    "home": ("Home", 0x01000010),
    "end": ("End", 0x01000011),
    "left": ("Left", 0x01000012),
    "up": ("Up", 0x01000013),
    "right": ("Right", 0x01000014),
    "down": ("Down", 0x01000015),
    "page_up": ("PgUp", 0x01000016),
    "pageup": ("PgUp", 0x01000016),
    "pgup": ("PgUp", 0x01000016),
    "prior": ("PgUp", 0x01000016),
    "page_down": ("PgDown", 0x01000017),
    "pagedown": ("PgDown", 0x01000017),
    "pgdown": ("PgDown", 0x01000017),
    "next": ("PgDown", 0x01000017),
    "space": ("Space", 0x20),
}
_QT_SYMBOL_KEYS: dict[str, tuple[str, int]] = {
    "-": ("-", ord("-")),
    "minus": ("-", ord("-")),
    "=": ("=", ord("=")),
    "equal": ("=", ord("=")),
    "+": ("+", ord("+")),
    "plus": ("+", ord("+")),
    "[": ("[", ord("[")),
    "bracketleft": ("[", ord("[")),
    "]": ("]", ord("]")),
    "bracketright": ("]", ord("]")),
    "\\": ("\\", ord("\\")),
    "backslash": ("\\", ord("\\")),
    ";": (";", ord(";")),
    "semicolon": (";", ord(";")),
    "'": ("'", ord("'")),
    "apostrophe": ("'", ord("'")),
    ",": (",", ord(",")),
    "comma": (",", ord(",")),
    ".": (".", ord(".")),
    "period": (".", ord(".")),
    "/": ("/", ord("/")),
    "slash": ("/", ord("/")),
    "`": ("`", ord("`")),
    "grave": ("`", ord("`")),
    "quoteleft": ("`", ord("`")),
}
_QT_CODE_TO_DISPLAY: dict[int, str] = {
    code: label for label, code in (*_QT_NAMED_KEYS.values(), *_QT_SYMBOL_KEYS.values())
}

# X11 KeyButMask constants (intentionally excluding LockMask=0x02 CapsLock and Mod2Mask=0x10 NumLock).
X11_SHIFT_MASK = 1 << 0
X11_CONTROL_MASK = 1 << 2
X11_MOD1_MASK = 1 << 3
X11_MOD4_MASK = 1 << 6
X11_HELD_MODIFIER_MASK = (
    X11_SHIFT_MASK | X11_CONTROL_MASK | X11_MOD1_MASK | X11_MOD4_MASK
)

_LOCAL_X11_DISPLAY_RE = re.compile(r"^(?:unix)?:([0-9]+)(?:\.[0-9]+)?$")
_GDBUS_UINT32_RE = re.compile(r"\(\s*uint32\s+(\d+)\s*,?\s*\)")
_XPROP_HEX_ID_RE = re.compile(r"0x[0-9a-fA-F]+")
_XPROP_PROP_RE = re.compile(r"^([A-Za-z0-9_]+)(?:\([^)]*\))?\s*=\s*(.*)$")
_GNOME_ACCEL_MOD_RE = re.compile(r"<([^<>]*)>")
_PACTL_SOURCE_HDR_RE = re.compile(r"^Source\s+#\d+\b")

_GNOME_MOD_ALIASES: dict[str, str] = {
    "primary": "<Control>",
    "control": "<Control>",
    "ctrl": "<Control>",
    "alt": "<Alt>",
    "mod1": "<Alt>",
    "shift": "<Shift>",
    "super": "<Super>",
    "meta": "<Super>",
    "mod4": "<Super>",
    "win": "<Super>",
    "hyper": "<Hyper>",
}
_GNOME_MOD_ORDER: dict[str, int] = {
    "<Control>": 0,
    "<Alt>": 1,
    "<Shift>": 2,
    "<Super>": 3,
    "<Hyper>": 4,
}
_GNOME_MOD_DISPLAY: dict[str, str] = {
    "<Control>": "Ctrl",
    "<Alt>": "Alt",
    "<Shift>": "Shift",
    "<Super>": "Super",
    "<Hyper>": "Hyper",
}
_GNOME_KEY_ALIASES: dict[str, str] = {
    "esc": "Escape",
    "escape": "Escape",
    "return": "Return",
    "enter": "Return",
    "space": "space",
    "tab": "Tab",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "page_up": "Page_Up",
    "pageup": "Page_Up",
    "prior": "Page_Up",
    "page_down": "Page_Down",
    "pagedown": "Page_Down",
    "next": "Page_Down",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
}
_PULSE_STATE_PRIORITY: dict[str, int] = {
    "RUNNING": 0,
    "IDLE": 1,
    "SUSPENDED": 2,
}


# ---------------------------------------------------------------------------
# 1. Linux desktop session detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LinuxSession:
    kind: LinuxSessionKind
    desktop: LinuxDesktopKind
    reason: str
    wayland_display: str = ""
    x11_display: str = ""


def detect_linux_desktop(env: Mapping[str, str] | None = None) -> LinuxDesktopKind:
    """Classify desktop environment from ``XDG_CURRENT_DESKTOP`` (fallback ``XDG_SESSION_DESKTOP``)."""
    src = os.environ if env is None else env
    raw = (src.get("XDG_CURRENT_DESKTOP") or "").strip()
    tokens = [tok.strip().lower() for tok in raw.split(":") if tok.strip()]
    if not tokens:
        sess_desk = (src.get("XDG_SESSION_DESKTOP") or "").strip().lower()
        if sess_desk:
            tokens = [sess_desk]
    for tok in tokens:
        if tok == "gnome" or tok.endswith("-gnome") or tok.startswith("gnome-"):
            return "gnome"
    for tok in tokens:
        if tok in ("kde", "plasma") or tok.startswith("plasma"):
            return "kde"
    return "other"


def is_local_x11_display(display: str) -> bool:
    """Return True only for local X11 display endpoints (``:0``, ``:1.0``, ``unix:0``)."""
    return bool(_LOCAL_X11_DISPLAY_RE.match((display or "").strip()))


def resolve_x11_socket_path(display: str) -> str:
    """Resolve a local X11 ``DISPLAY`` (e.g. ``:0``, ``unix:1.0``) to ``/tmp/.X11-unix/X<num>``."""
    m = _LOCAL_X11_DISPLAY_RE.match((display or "").strip())
    if m is None:
        return ""
    return f"/tmp/.X11-unix/X{m.group(1)}"


def resolve_wayland_socket_path(wayland_display: str, xdg_runtime_dir: str = "") -> str:
    """Resolve ``WAYLAND_DISPLAY`` to an absolute socket path (empty if relative without runtime dir)."""
    wd = (wayland_display or "").strip()
    if not wd:
        return ""
    if posixpath.isabs(wd):
        return wd
    rt = (xdg_runtime_dir or "").strip()
    if not rt:
        return ""
    return posixpath.join(rt, wd)


def detect_linux_session(
    env: Mapping[str, str] | None = None,
    *,
    path_exists: Callable[[str], bool] = os.path.exists,
    check_x11_socket: bool = False,
) -> LinuxSession:
    """Classify a native Linux session as wayland, x11, ssh, headless, or inconsistent."""
    src = os.environ if env is None else env
    desktop = detect_linux_desktop(src)
    wayland_display = (src.get("WAYLAND_DISPLAY") or "").strip()
    x11_display = (src.get("DISPLAY") or "").strip()
    session_type = (src.get("XDG_SESSION_TYPE") or "").strip().lower()
    xdg_runtime_dir = (src.get("XDG_RUNTIME_DIR") or "").strip()

    # Priority 1: SSH session (including ssh -X) never launches a local desktop daemon.
    if (src.get("SSH_CONNECTION") or "").strip() or (src.get("SSH_TTY") or "").strip():
        return LinuxSession(
            kind="ssh",
            desktop=desktop,
            reason="ssh_session",
            wayland_display=wayland_display,
            x11_display=x11_display,
        )

    # Priority 2: No graphical display endpoint at all.
    if not wayland_display and not x11_display:
        return LinuxSession(kind="headless", desktop=desktop, reason="no_display")

    # Priority 3: Wayland checked BEFORE X11 so XWayland DISPLAY is never mistaken for X11.
    if wayland_display:
        if session_type in ("x11", "tty"):
            return LinuxSession(
                kind="inconsistent",
                desktop=desktop,
                reason=f"wayland_display_conflicts_with_session_type:{session_type}",
                wayland_display=wayland_display,
                x11_display=x11_display,
            )
        sock_path = resolve_wayland_socket_path(wayland_display, xdg_runtime_dir)
        if sock_path and path_exists(sock_path):
            return LinuxSession(
                kind="wayland",
                desktop=desktop,
                reason="wayland_socket",
                wayland_display=wayland_display,
                x11_display=x11_display,
            )
        return LinuxSession(
            kind="inconsistent",
            desktop=desktop,
            reason="wayland_socket_missing",
            wayland_display=wayland_display,
            x11_display=x11_display,
        )

    # Priority 4: Local X11 display when WAYLAND_DISPLAY is absent and session type does not conflict.
    if session_type == "wayland":
        return LinuxSession(
            kind="inconsistent",
            desktop=desktop,
            reason="x11_display_conflicts_with_session_type:wayland",
            x11_display=x11_display,
        )
    if is_local_x11_display(x11_display):
        if check_x11_socket:
            x11_sock = resolve_x11_socket_path(x11_display)
            if not (x11_sock and path_exists(x11_sock)):
                return LinuxSession(
                    kind="inconsistent",
                    desktop=desktop,
                    reason="x11_socket_missing",
                    x11_display=x11_display,
                )
        return LinuxSession(
            kind="x11",
            desktop=desktop,
            reason="local_x11_display",
            x11_display=x11_display,
        )

    # Priority 5: Non-local DISPLAY (e.g. localhost:10.0) or malformed display string.
    return LinuxSession(
        kind="inconsistent",
        desktop=desktop,
        reason="non_local_x11_display",
        x11_display=x11_display,
    )


# ---------------------------------------------------------------------------
# 2. PulseAudio / PipeWire-Pulse pactl parsers (LC_ALL=C)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PulseSourceInfo:
    name: str
    state: str = ""
    description: str = ""
    monitor_of_sink: str = ""
    is_monitor: bool = False
    is_bluetooth: bool = False


def is_bluetooth_source(name: str) -> bool:
    """Return True for PulseAudio (``bluez_source.*``) and PipeWire (``bluez_input.*``) BT sources."""
    return (name or "").strip().lower().startswith("bluez_")


def is_monitor_source_name(name: str) -> bool:
    """Return True when a PulseAudio/PipeWire source name ends with ``.monitor``."""
    return (name or "").strip().lower().endswith(".monitor")


def _clean_pactl_value(raw: str) -> str:
    val = (raw or "").strip()
    if val.lower() in ("", "n/a", "(none)", "none", "@default_source@"):
        return ""
    return val


def parse_pactl_default_source(output: str) -> str:
    """Parse ``pactl get-default-source`` or ``pactl info`` output to extract the default source name."""
    if not output:
        return ""
    non_empty_lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    if not non_empty_lines:
        return ""
    for ln in non_empty_lines:
        if ln.lower().startswith("default source:"):
            return _clean_pactl_value(ln.split(":", 1)[1])
    if len(non_empty_lines) == 1 and ":" not in non_empty_lines[0]:
        return _clean_pactl_value(non_empty_lines[0])
    return ""


def parse_pactl_sources(output: str) -> tuple[PulseSourceInfo, ...]:
    """Parse ``LC_ALL=C pactl list sources`` output into ``PulseSourceInfo`` entries."""
    if not output:
        return ()
    sources: list[PulseSourceInfo] = []
    cur_name = ""
    cur_state = ""
    cur_desc = ""
    cur_mon = ""
    in_block = False

    def _flush() -> None:
        if cur_name:
            sources.append(
                PulseSourceInfo(
                    name=cur_name,
                    state=cur_state,
                    description=cur_desc,
                    monitor_of_sink=cur_mon,
                    is_monitor=is_monitor_source_name(cur_name) or bool(cur_mon),
                    is_bluetooth=is_bluetooth_source(cur_name),
                )
            )

    for raw_ln in output.splitlines():
        stripped = raw_ln.strip()
        if _PACTL_SOURCE_HDR_RE.match(stripped):
            _flush()
            cur_name = cur_state = cur_desc = cur_mon = ""
            in_block = True
            continue
        if not in_block or ":" not in stripped:
            continue
        # Only parse top-level source fields (1 tab or <=4 leading spaces), skipping nested Properties/Ports.
        indent = len(raw_ln) - len(raw_ln.lstrip(" \t"))
        if raw_ln.startswith("\t\t") or indent > 4:
            continue
        key, val = stripped.split(":", 1)
        k_low = key.strip().lower()
        v_clean = val.strip()
        if k_low == "name":
            cur_name = v_clean
        elif k_low == "state":
            cur_state = v_clean.upper()
        elif k_low == "description":
            cur_desc = v_clean
        elif k_low == "monitor of sink":
            cur_mon = _clean_pactl_value(v_clean)

    _flush()
    return tuple(sources)


def parse_pactl_short_sources(output: str) -> tuple[PulseSourceInfo, ...]:
    """Parse ``LC_ALL=C pactl list short sources`` output into ``PulseSourceInfo`` entries."""
    if not output:
        return ()
    sources: list[PulseSourceInfo] = []
    for raw_ln in output.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        parts = ln.split("\t") if "\t" in ln else ln.split()
        if len(parts) < 2:
            continue
        name = parts[1].strip()
        if not name:
            continue
        state = parts[4].strip().upper() if len(parts) >= 5 else ""
        sources.append(
            PulseSourceInfo(
                name=name,
                state=state,
                is_monitor=is_monitor_source_name(name),
                is_bluetooth=is_bluetooth_source(name),
            )
        )
    return tuple(sources)


def filter_non_monitor_sources(
    sources: Sequence[PulseSourceInfo],
) -> tuple[PulseSourceInfo, ...]:
    """Return only physical/non-monitor PulseAudio/PipeWire input sources."""
    return tuple(s for s in sources if not s.is_monitor)


def select_pulse_input_source(
    sources: Sequence[PulseSourceInfo],
    *,
    default_source: str = "",
    configured_source: str = "default",
    allow_monitor: bool = False,
) -> tuple[PulseSourceInfo | None, str]:
    """Select an effective input source, strictly rejecting monitor loopback unless explicitly allowed."""
    cfg_src = (configured_source or "default").strip()
    by_name = {s.name: s for s in sources}

    if cfg_src and cfg_src.lower() != "default":
        hit = by_name.get(cfg_src)
        if hit is not None:
            return hit, "configured"
        return None, "configured_not_found"

    def_src = (default_source or "").strip()
    if def_src:
        hit = by_name.get(def_src)
        if hit is not None:
            if hit.is_monitor and not allow_monitor:
                return None, "default_is_monitor"
            return hit, "default"
        if is_monitor_source_name(def_src) and not allow_monitor:
            return None, "default_is_monitor"

    eligible = [s for s in sources if allow_monitor or not s.is_monitor]
    if not eligible:
        return None, "no_non_monitor_source"
    eligible.sort(key=lambda s: _PULSE_STATE_PRIORITY.get(s.state.upper(), 9))
    return eligible[0], "fallback_non_monitor"


# ---------------------------------------------------------------------------
# 3. GNOME gsettings, GVariant escaping, accelerator normalization & gdbus
# ---------------------------------------------------------------------------


def escape_gvariant_string(text: str) -> str:
    """Encode ``text`` as a safe single-quoted GVariant string literal (stripping NUL/control chars)."""
    out: list[str] = ["'"]
    for ch in text:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == "'":
            out.append("\\'")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            continue
        else:
            out.append(ch)
    out.append("'")
    return "".join(out)


def format_gvariant_hints_dict(hints: Mapping[str, Any]) -> str:
    """Format a Python mapping as a GVariant ``a{sv}`` dict literal for ``gdbus call ... Notify``."""
    if not hints:
        return "@a{sv} {}"
    entries: list[str] = []
    for k, v in hints.items():
        key_lit = escape_gvariant_string(str(k))
        if isinstance(v, bool):
            val_lit = "<true>" if v else "<false>"
        elif (
            isinstance(v, tuple)
            and len(v) == 2
            and v[0] in ("byte", "int32", "uint32")
            and isinstance(v[1], int)
            and not isinstance(v[1], bool)
        ):
            val_lit = f"<{v[0]} {v[1]}>"
        elif isinstance(v, int):
            val_lit = f"<int32 {v}>"
        else:
            val_lit = f"<{escape_gvariant_string(str(v))}>"
        entries.append(f"{key_lit}: {val_lit}")
    return "{" + ", ".join(entries) + "}"


def parse_gdbus_notify_id(output: str) -> int | None:
    """Extract the ``uint32`` notification ID from ``gdbus call ... Notify`` output ``(uint32 N,)``."""
    if not output:
        return None
    m = _GDBUS_UINT32_RE.search(output)
    return int(m.group(1)) if m else None


def parse_gsettings_str_list(raw: str) -> list[str]:
    """Parse GVariant string list output from ``gsettings get`` (handles ``@as []`` and escapes)."""
    s = (raw or "").strip()
    if s.startswith("@as"):
        s = s[3:].strip()
    if not (s.startswith("[") and s.endswith("]")):
        return []
    inner = s[1:-1].strip()
    if not inner:
        return []

    items: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        while i < n and inner[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        quote = inner[i]
        if quote not in ("'", '"'):
            return []
        i += 1
        buf: list[str] = []
        closed = False
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt == "n":
                    buf.append("\n")
                elif nxt == "r":
                    buf.append("\r")
                elif nxt == "t":
                    buf.append("\t")
                else:
                    buf.append(nxt)
                i += 2
                continue
            if ch == quote:
                closed = True
                i += 1
                break
            buf.append(ch)
            i += 1
        if not closed:
            return []
        items.append("".join(buf))
    return items


def format_gsettings_str_list(items: Sequence[str]) -> str:
    """Serialize a sequence of strings into a ``gsettings set`` GVariant ``as`` literal."""
    if not items:
        return "@as []"
    return "[" + ", ".join(escape_gvariant_string(x) for x in items) + "]"


def _norm_keybinding_path(path: str) -> str:
    p = (path or "").strip()
    if not p:
        return ""
    return p if p.endswith("/") else (p + "/")


def merge_gnome_custom_keybinding_paths(
    existing: Sequence[str], owned_paths: Sequence[str]
) -> list[str]:
    """Idempotently ensure ``owned_paths`` are present while preserving existing custom paths."""
    out: list[str] = []
    seen: set[str] = set()
    for raw_p in existing:
        p = _norm_keybinding_path(raw_p)
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    for raw_p in owned_paths:
        p = _norm_keybinding_path(raw_p)
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def remove_gnome_custom_keybinding_paths(
    existing: Sequence[str], owned_paths: Sequence[str]
) -> list[str]:
    """Idempotently remove ``owned_paths`` while keeping all other user custom paths intact."""
    drop = {_norm_keybinding_path(p) for p in owned_paths if _norm_keybinding_path(p)}
    out: list[str] = []
    seen: set[str] = set()
    for raw_p in existing:
        p = _norm_keybinding_path(raw_p)
        if p and p not in drop and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _parse_gnome_accel(accel: str) -> tuple[list[str], str] | None:
    """Parse a GNOME/GTK accelerator into ``(ordered_canonical_mods, canonical_key)`` or None."""
    s = (accel or "").strip()
    if not s or s.lower() == "disabled":
        return None
    mods: list[str] = []
    seen_mods: set[str] = set()
    pos = 0
    while pos < len(s) and s[pos] == "<":
        m = _GNOME_ACCEL_MOD_RE.match(s, pos)
        if m is None:
            return None
        raw_mod = m.group(1).strip()
        if not raw_mod:
            return None
        canon_mod = _GNOME_MOD_ALIASES.get(raw_mod.lower(), f"<{raw_mod}>")
        if canon_mod not in seen_mods:
            seen_mods.add(canon_mod)
            mods.append(canon_mod)
        pos = m.end()
    key = s[pos:].strip()
    if not key or "<" in key or ">" in key:
        return None
    key_low = key.lower()
    if len(key) == 1 and key.isascii() and key.isalpha():
        canon_key = key_low
    elif key_low in _GNOME_KEY_ALIASES:
        canon_key = _GNOME_KEY_ALIASES[key_low]
    elif key_low.startswith("f") and key_low[1:].isascii() and key_low[1:].isdigit() and 1 <= int(key_low[1:]) <= 24:
        canon_key = f"F{int(key_low[1:])}"
    else:
        canon_key = key_low
    return mods, canon_key


def normalize_gnome_accel(accel: str) -> str:
    """Normalize a GNOME/GTK accelerator string (modifier aliases, order, key case) for comparison."""
    parsed = _parse_gnome_accel(accel)
    if parsed is None:
        return ""
    mods, canon_key = parsed
    mods.sort(key=lambda m_tok: (_GNOME_MOD_ORDER.get(m_tok, 99), m_tok.lower()))
    return "".join(mods) + canon_key


def format_gnome_accel_for_display(accel: str) -> str:
    """Format a GNOME/GTK accelerator string (e.g. ``'<Super>z'`` -> ``'Super+Z'``) for HUD display."""
    parsed = _parse_gnome_accel(accel)
    if parsed is None:
        return ""
    mods, canon_key = parsed
    parts = [_GNOME_MOD_DISPLAY.get(m_tok, m_tok[1:-1]) for m_tok in mods]
    if len(canon_key) == 1 and canon_key.isascii() and canon_key.isalpha():
        disp_key = canon_key.upper()
    elif canon_key == "space":
        disp_key = "Space"
    else:
        disp_key = canon_key
    parts.append(disp_key)
    return "+".join(parts)


def find_gnome_binding_conflicts(
    target_binding: str,
    existing_bindings: Mapping[str, Sequence[str]],
) -> list[tuple[str, str]]:
    """Return ``[(source_name, raw_binding), ...]`` for every binding conflicting with ``target_binding``."""
    target_norm = normalize_gnome_accel(target_binding)
    if not target_norm:
        return []
    conflicts: list[tuple[str, str]] = []
    for source_name, bindings in existing_bindings.items():
        for raw_b in bindings:
            if normalize_gnome_accel(raw_b) == target_norm:
                conflicts.append((source_name, raw_b))
    return conflicts


# ---------------------------------------------------------------------------
# 4. X11 xprop & modifier state parsers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class X11WindowProps:
    xid: int = 0
    pid: int = 0
    wm_class_instance: str = ""
    wm_class: str = ""
    title: str = ""
    net_wm_name: str = ""
    wm_name: str = ""


def parse_xprop_active_window(output: str) -> int:
    """Parse ``xprop -root _NET_ACTIVE_WINDOW`` output into an XID (0 when absent or 0x0)."""
    if not output:
        return 0
    m = _XPROP_HEX_ID_RE.search(output)
    if m is None:
        return 0
    val = int(m.group(0), 16)
    return val if val > 0 else 0


def _parse_xprop_quoted_strings(rhs: str) -> list[str]:
    """Parse comma-separated C-style double-quoted strings from an ``xprop`` value RHS."""
    items: list[str] = []
    i = 0
    n = len(rhs)
    while i < n:
        while i < n and rhs[i] in " \t,":
            i += 1
        if i >= n or rhs[i] != '"':
            break
        i += 1
        buf: list[str] = []
        while i < n:
            ch = rhs[i]
            if ch == "\\" and i + 1 < n:
                nxt = rhs[i + 1]
                if nxt == "n":
                    buf.append("\n")
                elif nxt == "t":
                    buf.append("\t")
                else:
                    buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                i += 1
                break
            buf.append(ch)
            i += 1
        items.append("".join(buf))
    return items


def parse_xprop_window_props(output: str, *, xid: int = 0) -> X11WindowProps:
    """Parse ``xprop -id <xid> _NET_WM_PID WM_CLASS _NET_WM_NAME WM_NAME`` output.

    Prefers ``_NET_WM_NAME`` (UTF-8) and falls back to ICCCM ``WM_NAME`` when absent/empty.
    """
    pid = 0
    wm_inst = ""
    wm_cls = ""
    net_wm_name = ""
    wm_name = ""

    for raw_ln in (output or "").splitlines():
        m = _XPROP_PROP_RE.match(raw_ln.strip())
        if m is None:
            continue
        prop, rhs = m.group(1), m.group(2).strip()
        if prop == "_NET_WM_PID":
            if rhs.isdigit():
                pid = int(rhs)
        elif prop == "WM_CLASS":
            vals = _parse_xprop_quoted_strings(rhs)
            if len(vals) >= 2:
                wm_inst, wm_cls = vals[0], vals[1]
            elif len(vals) == 1:
                wm_inst = wm_cls = vals[0]
        elif prop == "_NET_WM_NAME":
            vals = _parse_xprop_quoted_strings(rhs)
            if vals:
                net_wm_name = vals[0]
        elif prop == "WM_NAME":
            vals = _parse_xprop_quoted_strings(rhs)
            if vals:
                wm_name = vals[0]

    return X11WindowProps(
        xid=xid,
        pid=pid,
        wm_class_instance=wm_inst,
        wm_class=wm_cls,
        title=net_wm_name or wm_name,
        net_wm_name=net_wm_name,
        wm_name=wm_name,
    )


def is_x11_modifier_held(state_mask: int) -> bool:
    """Return True if Shift/Control/Alt(Mod1)/Super(Mod4) is set in an X11 ``KeyButMask``."""
    return bool(int(state_mask) & X11_HELD_MODIFIER_MASK)


def parse_x11_keymap_held_modifiers(
    keymap: bytes | bytearray | memoryview,
    modifier_keycodes: Mapping[str, Iterable[int]],
) -> frozenset[str]:
    """Extract held modifier names from a 32-byte X11 ``XQueryKeymap`` bitvector."""
    if len(keymap) < 32:
        return frozenset()
    held: set[str] = set()
    for mod_name, keycodes in modifier_keycodes.items():
        for kc in keycodes:
            if 0 <= kc < 256 and (keymap[kc >> 3] & (1 << (kc & 7))):
                held.add(mod_name)
                break
    return frozenset(held)


# ---------------------------------------------------------------------------
# 5. KDE Plasma kglobalaccel & XDG .desktop pure parsers / formatters
# ---------------------------------------------------------------------------


def _split_kde_plus_tokens(rest: str) -> list[str] | None:
    """Split a Qt-style ``Mod+Mod+Key`` tail while allowing a trailing literal ``+`` key."""
    if not rest:
        return None
    if rest == "+":
        return ["+"]
    if rest.endswith("++"):
        head = rest[:-2]
        if not head or head.endswith("+"):
            return None
        parts = [p.strip() for p in head.split("+")]
        if any(not p for p in parts):
            return None
        parts.append("+")
        return parts
    if rest.startswith("+") or rest.endswith("+"):
        return None
    parts = [p.strip() for p in rest.split("+")]
    if any(not p for p in parts):
        return None
    return parts


def parse_accel_to_qt_key(accel: str) -> int | None:
    """Parse a GTK (``<Shift>F9``) or Qt/KDE (``Shift+F9``) accelerator into a Qt key code."""
    s = (accel or "").strip()
    if not s or s.lower() in ("disabled", "none"):
        return None

    mod_bits = 0
    pos = 0
    while pos < len(s) and s[pos] == "<":
        m = _GNOME_ACCEL_MOD_RE.match(s, pos)
        if m is None:
            return None
        raw_mod = m.group(1).strip().lower()
        mod_entry = _KDE_MOD_ALIASES.get(raw_mod)
        if mod_entry is None:
            return None
        mod_bits |= mod_entry[1]
        pos = m.end()

    rest = s[pos:].strip()
    if not rest or "<" in rest or ">" in rest:
        return None

    parts = _split_kde_plus_tokens(rest)
    if not parts:
        return None
    for raw_mod in parts[:-1]:
        mod_entry = _KDE_MOD_ALIASES.get(raw_mod.lower())
        if mod_entry is None:
            return None
        mod_bits |= mod_entry[1]

    key_tok = parts[-1]
    key_low = key_tok.lower()
    if len(key_tok) == 1 and key_tok.isascii() and key_tok.isalpha():
        base_code = ord(key_tok.upper())
    elif len(key_tok) == 1 and key_tok.isascii() and key_tok.isdigit():
        base_code = ord(key_tok)
    elif key_low.startswith("f") and key_low[1:].isascii() and key_low[1:].isdigit():
        fn = int(key_low[1:])
        if not (1 <= fn <= 24):
            return None
        base_code = _QT_F1_KEY + (fn - 1)
    elif key_low in _QT_NAMED_KEYS:
        base_code = _QT_NAMED_KEYS[key_low][1]
    elif key_low in _QT_SYMBOL_KEYS:
        base_code = _QT_SYMBOL_KEYS[key_low][1]
    else:
        return None

    return base_code | mod_bits


def format_kde_key_sequence_tuple(seq: Sequence[int]) -> str:
    """Serialize a 1..4 stroke Qt key sequence as a 4-element ``(ai)`` tuple ``([k0, k1, k2, k3],)``.

    REDLINE: Always emits 4 elements; 1-element arrays crash KF5 ``kglobalaccel5`` / KWin.
    """
    strokes = list(seq)
    if not (1 <= len(strokes) <= 4):
        raise ValueError(f"invalid Qt key sequence length: {len(strokes)}")
    padded = [0, 0, 0, 0]
    for idx, k in enumerate(strokes):
        if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
            raise ValueError(f"invalid Qt key code: {k!r}")
        padded[idx] = k
    return f"([{padded[0]}, {padded[1]}, {padded[2]}, {padded[3]}],)"


def format_kde_key_tuple(qt_key: int) -> str:
    """Serialize a Qt key code as a 4-element ``(ai)`` QKeySequence tuple ``([qt_key, 0, 0, 0],)``.

    REDLINE: Always emits 4 elements; 1-element arrays crash KF5 ``kglobalaccel5`` / KWin.
    """
    return format_kde_key_sequence_tuple((qt_key,))


def qt_key_to_display_label(qt_key: int, *, fallback_hex: bool = False) -> str:
    """Convert a Qt key code (e.g. ``16777272`` -> ``'F9'``, ``50331704`` -> ``'Shift+F9'``) to a label."""
    if isinstance(qt_key, bool) or not isinstance(qt_key, int) or qt_key <= 0:
        return ""
    base = qt_key & ~QT_MODIFIER_MASK
    if _QT_F1_KEY <= base <= _QT_F24_KEY:
        key_label = f"F{base - _QT_F1_KEY + 1}"
    elif (0x41 <= base <= 0x5A) or (0x30 <= base <= 0x39):
        key_label = chr(base)
    elif base in _QT_CODE_TO_DISPLAY:
        key_label = _QT_CODE_TO_DISPLAY[base]
    elif fallback_hex:
        if base == 0:
            return f"0x{qt_key:x}"
        key_label = f"0x{base:x}"
    else:
        return ""

    parts: list[str] = []
    if qt_key & QT_META_MOD:
        parts.append("Meta")
    if qt_key & QT_CTRL_MOD:
        parts.append("Ctrl")
    if qt_key & QT_ALT_MOD:
        parts.append("Alt")
    if qt_key & QT_SHIFT_MOD:
        parts.append("Shift")
    parts.append(key_label)
    return "+".join(parts)


def qt_key_sequence_to_display_label(seq: Sequence[int]) -> str:
    """Format a 1..4 stroke Qt key sequence (preserving multi-chord & hex fallback for unmapped keys)."""
    labels = [lbl for k in seq if (lbl := qt_key_to_display_label(k, fallback_hex=True))]
    return ", ".join(labels)


def normalize_kde_accel(accel: str) -> str:
    """Normalize a GTK or Qt/KDE accelerator string into canonical KDE display form."""
    qt_key = parse_accel_to_qt_key(accel)
    return qt_key_to_display_label(qt_key) if qt_key is not None else ""


def format_kde_accel_for_display(accel: str) -> str:
    """Format a GTK or Qt/KDE accelerator string for KDE HUD and CLI display."""
    return normalize_kde_accel(accel)


def format_kde_exec_line(argv: Sequence[str]) -> str:
    """Serialize ``argv`` as an XDG ``.desktop`` ``Exec=`` line with fail-fast char validation."""
    if not argv:
        raise ValueError("KDE Exec argv must not be empty")
    parts: list[str] = []
    for raw_arg in argv:
        arg = str(raw_arg)
        if not arg:
            raise ValueError("KDE Exec argv must not contain empty arguments")
        for ch in arg:
            code = ord(ch)
            if code < 0x20 or code == 0x7F or ch in _KDE_EXEC_FORBIDDEN_CHARS:
                raise ValueError(
                    f"KDE Exec argument contains unsupported character {ch!r}: {arg!r}"
                )
        if any(ch in _KDE_EXEC_QUOTE_CHARS for ch in arg):
            parts.append(f'"{arg}"')
        else:
            parts.append(arg)
    return " ".join(parts)


def format_kde_desktop_entry(*, name: str, exec_line: str) -> str:
    """Render a managed KDE ``kglobalaccel`` ``.desktop`` file (never writes ``X-KDE-Shortcuts``)."""
    clean_name = (name or "").strip()
    clean_exec = (exec_line or "").strip()
    if not clean_name or any(ch in clean_name for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"invalid KDE desktop entry Name: {name!r}")
    if not clean_exec or any(ch in clean_exec for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"invalid KDE desktop entry Exec: {exec_line!r}")
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={clean_name}",
        f"Exec={clean_exec}",
        "Icon=audio-input-microphone",
        "NoDisplay=true",
        "StartupNotify=false",
        "Terminal=false",
        "X-KDE-GlobalAccel-CommandShortcut=true",
        KDE_MANAGED_DESKTOP_MARKER,
    ]
    return "\n".join(lines) + "\n"


def _parse_desktop_entry_kv(content: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    in_entry = False
    for raw_ln in (content or "").splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("[") and ln.endswith("]"):
            if ln == "[Desktop Entry]":
                in_entry = True
                continue
            if in_entry:
                break
            continue
        if not in_entry or "=" not in ln:
            continue
        key, val = ln.split("=", 1)
        kv[key.strip()] = val.strip()
    return kv


def is_managed_kde_desktop_entry(content: str) -> bool:
    """Return True when ``content`` is an ``agent-voice-input`` managed ``.desktop`` entry."""
    return _parse_desktop_entry_kv(content).get(KDE_MANAGED_DESKTOP_KEY) == "1"


def parse_desktop_exec_line(content: str) -> str:
    """Extract the ``Exec=`` value from the ``[Desktop Entry]`` section of a ``.desktop`` file."""
    return _parse_desktop_entry_kv(content).get("Exec", "")


def parse_kde_action_list(output: str) -> tuple[str, str, str, str] | None:
    """Parse ``gdbus call ... org.kde.KGlobalAccel.actionList`` output into a 4-tuple or None."""
    s = (output or "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
        if s.endswith(","):
            s = s[:-1].strip()
    items = parse_gsettings_str_list(s)
    if len(items) < 4 or not items[0]:
        return None
    return (items[0], items[1], items[2], items[3])


def parse_kde_shortcut_sequences(output: str) -> list[tuple[int, ...]]:
    """Parse ``gdbus call ... org.kde.KGlobalAccel.shortcutKeys`` into positive 1..4 stroke sequences."""
    seqs: list[tuple[int, ...]] = []
    for m in _KDE_KEYSEQ_TUPLE_RE.finditer(output or ""):
        inner = m.group(1).strip()
        if not inner:
            continue
        raw_parts = [p.strip() for p in inner.split(",")]
        try:
            nums = [int(p) for p in raw_parts if p]
        except ValueError:
            continue
        if not nums or nums[0] <= 0:
            continue
        strokes: list[int] = []
        for n in nums[:4]:
            if n <= 0:
                break
            strokes.append(n)
        seqs.append(tuple(strokes))
    return seqs


def parse_kde_shortcut_keys(output: str) -> list[int]:
    """Parse ``gdbus call ... org.kde.KGlobalAccel.shortcutKeys`` output, filtering ``key <= 0``."""
    return [seq[0] for seq in parse_kde_shortcut_sequences(output)]


def is_kde_no_such_component_error(stderr: str) -> bool:
    """Return True when ``gdbus`` stderr reports ``org.kde.kglobalaccel.NoSuchComponent``."""
    return "nosuchcomponent" in (stderr or "").lower()


def is_kde_notification_throttled_error(stderr: str) -> bool:
    """Return True when Plasma rejects duplicate rapid notifications with ``ExcessNotificationGeneration``."""
    return "excessnotificationgeneration" in (stderr or "").lower()


__all__ = [
    "AVI_GNOME_CANCEL_PATH",
    "AVI_GNOME_TOGGLE_PATH",
    "DEFAULT_GNOME_CANCEL_BINDING",
    "DEFAULT_GNOME_TOGGLE_BINDING",
    "DEFAULT_KDE_CANCEL_BINDING",
    "DEFAULT_KDE_TOGGLE_BINDING",
    "GNOME_CUSTOM_KEYBINDING_BASE",
    "GNOME_CUSTOM_KEYBINDING_SCHEMA",
    "GNOME_MEDIA_KEYS_SCHEMA",
    "KDE_CANCEL_COMPONENT",
    "KDE_CANCEL_FRIENDLY_NAME",
    "KDE_FALLBACK_BINDING_CANDIDATES",
    "KDE_MANAGED_DESKTOP_KEY",
    "KDE_MANAGED_DESKTOP_MARKER",
    "KDE_TOGGLE_COMPONENT",
    "KDE_TOGGLE_FRIENDLY_NAME",
    "LinuxDesktopKind",
    "LinuxSession",
    "LinuxSessionKind",
    "PulseSourceInfo",
    "QT_ALT_MOD",
    "QT_CTRL_MOD",
    "QT_META_MOD",
    "QT_MODIFIER_MASK",
    "QT_SHIFT_MOD",
    "X11WindowProps",
    "X11_CONTROL_MASK",
    "X11_HELD_MODIFIER_MASK",
    "X11_MOD1_MASK",
    "X11_MOD4_MASK",
    "X11_SHIFT_MASK",
    "detect_linux_desktop",
    "detect_linux_session",
    "escape_gvariant_string",
    "filter_non_monitor_sources",
    "find_gnome_binding_conflicts",
    "format_gnome_accel_for_display",
    "format_gsettings_str_list",
    "format_gvariant_hints_dict",
    "format_kde_accel_for_display",
    "format_kde_desktop_entry",
    "format_kde_exec_line",
    "format_kde_key_sequence_tuple",
    "format_kde_key_tuple",
    "is_bluetooth_source",
    "is_kde_no_such_component_error",
    "is_kde_notification_throttled_error",
    "is_local_x11_display",
    "is_managed_kde_desktop_entry",
    "is_monitor_source_name",
    "is_x11_modifier_held",
    "merge_gnome_custom_keybinding_paths",
    "normalize_gnome_accel",
    "normalize_kde_accel",
    "parse_accel_to_qt_key",
    "parse_desktop_exec_line",
    "parse_gdbus_notify_id",
    "parse_gsettings_str_list",
    "parse_kde_action_list",
    "parse_kde_shortcut_keys",
    "parse_kde_shortcut_sequences",
    "parse_pactl_default_source",
    "parse_pactl_short_sources",
    "parse_pactl_sources",
    "parse_x11_keymap_held_modifiers",
    "parse_xprop_active_window",
    "parse_xprop_window_props",
    "qt_key_sequence_to_display_label",
    "qt_key_to_display_label",
    "remove_gnome_custom_keybinding_paths",
    "resolve_wayland_socket_path",
    "resolve_x11_socket_path",
    "select_pulse_input_source",
]
