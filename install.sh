#!/bin/sh
# Minimal, auditable installer for agent-voice-input (macOS & Linux/WSL2).
# Uses uv for an isolated Python >= 3.10 install; never runs sudo or edits shell rc.
set -eu

PKG="agent-voice-input"
SPEC="${AVI_FROM:-$PKG}"
DRY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --from)    [ $# -ge 2 ] || { echo "error: --from needs a value" >&2; exit 2; }; SPEC="$2"; shift 2 ;;
    --version) [ $# -ge 2 ] || { echo "error: --version needs a value" >&2; exit 2; }; SPEC="${PKG}==$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) printf 'Usage: install.sh [--version VER] [--from PATH_OR_SPEC] [--dry-run]\n'; exit 0 ;;
    *) printf 'error: unknown option: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ -n "${AVI_VERSION:-}" ] && [ "$SPEC" = "$PKG" ] && SPEC="${PKG}==${AVI_VERSION}"

OS="$(uname -s 2>/dev/null || printf unknown)"
IS_WSL=0
[ "$OS" = "Linux" ] && [ -r /proc/version ] && grep -qiE 'microsoft|wsl' /proc/version 2>/dev/null && IS_WSL=1
if [ "$OS" != "Darwin" ] && [ "$OS" != "Linux" ]; then
  printf 'error: unsupported OS (%s). Supports macOS, Linux (Ubuntu 22.04/24.04), and Windows + WSL2.\n' "$OS" >&2; exit 1
fi

TMP_UV=""
cleanup() {
  if [ -n "${TMP_UV:-}" ]; then
    rm -f "$TMP_UV"
    TMP_UV=""
  fi
}
trap cleanup EXIT
trap 'cleanup; exit 129' HUP
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

find_uv() {
  _u="$(command -v uv 2>/dev/null || true)"
  if [ -n "$_u" ] && [ -x "$_u" ]; then
    printf '%s\n' "$_u"
    return 0
  fi
  _uv_dir_bin=""
  [ -n "${UV_INSTALL_DIR:-}" ] && _uv_dir_bin="${UV_INSTALL_DIR%/}/uv"
  _xdg_bin=""
  [ -n "${XDG_BIN_HOME:-}" ] && _xdg_bin="${XDG_BIN_HOME%/}/uv"
  _xdg_data_bin=""
  if [ -n "${XDG_DATA_HOME:-}" ]; then
    _xdg_data_bin="${XDG_DATA_HOME%/}/../bin/uv"
    [ -x "$_xdg_data_bin" ] || _xdg_data_bin="$(dirname "$XDG_DATA_HOME")/bin/uv"
  fi
  for _c in \
    "$_uv_dir_bin" \
    "$_xdg_bin" \
    "$_xdg_data_bin" \
    "$HOME/.local/bin/uv" \
    "$HOME/.cargo/bin/uv" \
    /opt/homebrew/bin/uv \
    /usr/local/bin/uv; do
    if [ -n "$_c" ] && [ -x "$_c" ]; then
      printf '%s\n' "$_c"
      return 0
    fi
  done
  return 1
}

UV_BIN="$(find_uv || true)"

if [ -z "$UV_BIN" ]; then
  printf 'uv not found; installing uv via official user-level installer (no sudo, no shell rc edits)...\n'
  if [ "$DRY" -eq 1 ]; then
    printf "[dry-run] tmp=\$(mktemp) && curl -fsSL https://astral.sh/uv/install.sh -o \"\$tmp\" && env UV_NO_MODIFY_PATH=1 sh \"\$tmp\" && rm -f \"\$tmp\"\n"
    UV_BIN="uv"
  else
    TMP_UV="$(mktemp)"
    if command -v curl >/dev/null 2>&1; then
      if ! curl -fsSL https://astral.sh/uv/install.sh -o "$TMP_UV"; then
        printf 'error: failed to download uv installer. Check your network/proxy (e.g. export HTTPS_PROXY=http://127.0.0.1:<port>) and retry.\n' >&2
        exit 1
      fi
    elif command -v wget >/dev/null 2>&1; then
      if ! wget -qO "$TMP_UV" https://astral.sh/uv/install.sh; then
        printf 'error: failed to download uv installer. Check your network/proxy (e.g. export HTTPS_PROXY=http://127.0.0.1:<port>) and retry.\n' >&2
        exit 1
      fi
    else
      printf 'error: curl or wget is required to install uv\n' >&2; exit 1
    fi
    if ! env UV_NO_MODIFY_PATH=1 sh "$TMP_UV"; then
      printf 'error: uv installation failed. Check your network/proxy (e.g. export HTTPS_PROXY=http://127.0.0.1:<port>) and retry.\n' >&2
      exit 1
    fi
    rm -f "$TMP_UV"
    TMP_UV=""
    UV_BIN="$(find_uv || true)"
    if [ -z "$UV_BIN" ] || [ ! -x "$UV_BIN" ]; then
      printf 'error: uv binary not found after install\n' >&2
      exit 1
    fi
  fi
fi

sh_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

RUN="$PKG"
printf 'Installing %s via %s (Python >= 3.10)...\n' "$SPEC" "$UV_BIN"
if [ "$DRY" -eq 1 ]; then
  printf "[dry-run] %s tool install --upgrade --python '>=3.10' %s\n" "$UV_BIN" "$SPEC"
else
  if ! "$UV_BIN" tool install --upgrade --python '>=3.10' "$SPEC"; then
    printf 'error: failed to install %s via uv. If PyPI or GitHub is slow/blocked, set HTTPS_PROXY (or UV_DEFAULT_INDEX / UV_PYTHON_INSTALL_MIRROR) and retry.\n' "$SPEC" >&2
    exit 1
  fi
  BIN_DIR="$("$UV_BIN" tool dir --bin 2>/dev/null || printf '%s/.local/bin' "$HOME")"
  AVI_BIN="$BIN_DIR/$PKG"
  [ -x "$AVI_BIN" ] || { printf 'error: %s not found after install\n' "$AVI_BIN" >&2; exit 1; }
  version="$("$AVI_BIN" --version)"
  printf 'Installed: %s (%s)\n' "$AVI_BIN" "$version"
  PATH_BIN="$(command -v "$PKG" 2>/dev/null || true)"
  if [ -z "$PATH_BIN" ]; then
    UV_CMD="uv"
    command -v uv >/dev/null 2>&1 || UV_CMD="$(sh_quote "$UV_BIN")"
    printf '\nPATH note: add %s to your PATH for this shell:\n  export PATH="%s:%s"\n' "$BIN_DIR" "$BIN_DIR" "\$PATH"
    if [ "$OS" = "Darwin" ]; then
      printf 'To persist across new terminals, append that line to ~/.zshrc (or run: %s tool update-shell) and open a new terminal.\n' "$UV_CMD"
    else
      printf 'To persist across new terminals, append that line to ~/.bashrc or ~/.zshrc (or run: %s tool update-shell) and open a new terminal.\n' "$UV_CMD"
    fi
    RUN="$(sh_quote "$AVI_BIN")"
  elif [ "$PATH_BIN" != "$AVI_BIN" ]; then
    printf '\nPATH note: current PATH resolves %s before %s\n' "$PATH_BIN" "$AVI_BIN"
    RUN="$(sh_quote "$AVI_BIN")"
  fi
fi

MISSING=0
LINUX_SESS=""
if [ "$OS" = "Linux" ] && [ "$IS_WSL" -eq 0 ]; then
  if [ -n "${SSH_CONNECTION:-}" ] || [ -n "${SSH_TTY:-}" ]; then
    LINUX_SESS="ssh"
  elif [ -n "${WAYLAND_DISPLAY:-}" ] && [ "${XDG_SESSION_TYPE:-}" != "x11" ] && [ "${XDG_SESSION_TYPE:-}" != "tty" ]; then
    LINUX_SESS="wayland"
  elif [ -n "${DISPLAY:-}" ]; then
    LINUX_SESS="x11"
  else
    LINUX_SESS="headless"
  fi
fi

if [ "$OS" = "Linux" ] && [ "$IS_WSL" -eq 0 ] && { [ "$LINUX_SESS" = "wayland" ] || [ "$LINUX_SESS" = "x11" ]; }; then
  IS_KDE=0
  case "${XDG_CURRENT_DESKTOP:-}:${XDG_SESSION_DESKTOP:-}" in
    *[Gg][Nn][Oo][Mm][Ee]*) IS_KDE=0 ;;
    *[Kk][Dd][Ee]*|*[Pp][Ll][Aa][Ss][Mm][Aa]*) IS_KDE=1 ;;
  esac
  APT_PKGS=""
  command -v ffmpeg >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} ffmpeg"
  if [ "$LINUX_SESS" = "wayland" ]; then
    command -v pactl >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} pulseaudio-utils"
    command -v wl-copy >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} wl-clipboard"
    if [ "$IS_KDE" -eq 1 ]; then
      command -v gdbus >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} libglib2.0-bin"
    elif ! command -v gdbus >/dev/null 2>&1 || ! command -v gsettings >/dev/null 2>&1; then
      APT_PKGS="${APT_PKGS} libglib2.0-bin"
    fi
  elif [ "$LINUX_SESS" = "x11" ]; then
    command -v pactl >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} pulseaudio-utils"
    command -v xprop >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} x11-utils"
    command -v xclip >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} xclip"
    command -v xdotool >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} xdotool"
    if [ "$IS_KDE" -eq 1 ]; then
      command -v gdbus >/dev/null 2>&1 || APT_PKGS="${APT_PKGS} libglib2.0-bin"
    elif ! command -v gdbus >/dev/null 2>&1 || ! command -v gsettings >/dev/null 2>&1; then
      APT_PKGS="${APT_PKGS} libglib2.0-bin"
    fi
  fi
  APT_PKGS="${APT_PKGS# }"
  if [ -n "$APT_PKGS" ]; then
    MISSING=1
    if command -v apt-get >/dev/null 2>&1; then
      printf '\nMissing host dependencies (%s). Install with:\n  sudo apt update && sudo apt install -y %s\n' "$LINUX_SESS" "$APT_PKGS"
    elif command -v dnf >/dev/null 2>&1; then
      printf '\nMissing host dependencies (%s). Install equivalents via dnf (missing Debian pkg names: %s).\n' "$LINUX_SESS" "$APT_PKGS"
    elif command -v pacman >/dev/null 2>&1; then
      printf '\nMissing host dependencies (%s). Install equivalents via pacman (missing Debian pkg names: %s).\n' "$LINUX_SESS" "$APT_PKGS"
    else
      printf '\nMissing host dependencies (%s): %s. Please install via your system package manager.\n' "$LINUX_SESS" "$APT_PKGS"
    fi
  else
    printf '\nHost dependencies (%s): ready\n' "$LINUX_SESS"
  fi
  if ! command -v tmux >/dev/null 2>&1; then
    printf 'Optional: install tmux (sudo apt install -y tmux) for exact CLI pane context & direct paste on Wayland.\n'
  fi
else
  HAS_FFMPEG=0
  if command -v ffmpeg >/dev/null 2>&1 || [ -x /usr/local/bin/ffmpeg ]; then
    HAS_FFMPEG=1
  elif [ "$OS" = "Darwin" ] && [ -x /opt/homebrew/bin/ffmpeg ]; then
    HAS_FFMPEG=1
  fi
  if [ "$HAS_FFMPEG" -eq 0 ]; then
    MISSING=1
    if [ "$OS" = "Darwin" ]; then
      if command -v brew >/dev/null 2>&1 || [ -x /opt/homebrew/bin/brew ] || [ -x /usr/local/bin/brew ]; then
        printf '\nMissing ffmpeg. Install with:\n  brew install ffmpeg\n'
      else
        printf '\nMissing ffmpeg (Homebrew not found). Install Homebrew first (https://brew.sh), then run:\n  brew install ffmpeg\n'
      fi
    elif command -v apt-get >/dev/null 2>&1; then
      printf '\nMissing ffmpeg. Install with:\n  sudo apt update && sudo apt install -y ffmpeg\n'
    elif command -v dnf >/dev/null 2>&1; then
      printf '\nMissing ffmpeg. Install with:\n  sudo dnf install -y ffmpeg\n'
    elif command -v pacman >/dev/null 2>&1; then
      printf '\nMissing ffmpeg. Install with:\n  sudo pacman -S ffmpeg\n'
    else
      printf '\nMissing ffmpeg. Please install ffmpeg via your system package manager.\n'
    fi
  fi
  if [ "$OS" = "Darwin" ]; then
    if ! xcode-select -p >/dev/null 2>&1 || ! xcrun --find swiftc >/dev/null 2>&1; then
      MISSING=1
      printf '\nMissing Xcode Command Line Tools (swiftc). Install with:\n  xcode-select --install\n'
    fi
  fi
fi

AVI_HOME="${AGENT_VOICE_INPUT_HOME:-$HOME/.agent-voice-input}"
if [ -f "$AVI_HOME/config.toml" ]; then
  printf '\nNext steps (existing config detected in %s):\n' "$AVI_HOME"
  if [ "$OS" = "Darwin" ]; then
    printf '  1. In a local GUI terminal (not SSH): %s restart\n' "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependency above before running restart.)\n'
  elif [ "$IS_WSL" -eq 1 ]; then
    printf '  1. Restart daemon to load the new version: %s restart\n' "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependency above before running restart.)\n'
  else
    printf '  1. In a local desktop terminal (not SSH): %s restart\n' "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependencies above before running restart.)\n'
  fi
else
  printf '\nNext steps:\n'
  printf '  1. %s init\n' "$RUN"
  if [ -n "${AGENT_VOICE_INPUT_HOME:-}" ]; then
    printf '  2. Edit %s/.env: uncomment (remove leading #) and add 1 ASR API key\n' "$AVI_HOME"
  else
    printf '  2. Edit ~/.agent-voice-input/.env: uncomment (remove leading #) and add 1 ASR API key\n'
  fi
  if [ "$OS" = "Darwin" ]; then
    printf '  3. In a local GUI terminal (not SSH): %s doctor --ping && %s start\n' "$RUN" "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependency above before running doctor/start.)\n'
  elif [ "$IS_WSL" -eq 1 ]; then
    printf '  3. WSL detected — confirm this distro uses WSL2 (not WSL1), then run: %s doctor --ping && %s start\n' "$RUN" "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependency above before running doctor/start.)\n'
  else
    printf '  3. In a local desktop terminal (not SSH): %s doctor --ping && %s start\n' "$RUN" "$RUN"
    printf '  (On GNOME / KDE Plasma, '\''%s init'\'' or '\''%s hotkey setup'\'' registers the global shortcut F9.)\n' "$RUN" "$RUN"
    [ "$MISSING" -eq 0 ] || printf '  (Install the missing host dependencies above before running doctor/start.)\n'
  fi
fi
