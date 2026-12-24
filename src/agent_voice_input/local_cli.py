"""Local CLI binary discovery, Windows npm cmd-shim unpacking, and Store Codex detection.

Centralizes safe shell-free resolution and anti-BatBadBut validation for local
CLI executables (``codex``, ``agy``), including Windows npm/pnpm/yarn ``.cmd``
shim static unpacking and read-only Microsoft Store AppModel package discovery.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Callable, Mapping, Sequence

from . import _os_compat

PathLike = _os_compat.PathLike


_WIN_CMD_SHIM_MAX_BYTES = 8192
_WIN_PKG_JSON_MAX_BYTES = 65536
_WIN_JS_EXTS = frozenset({".js", ".cjs", ".mjs"})
_WIN_NATIVE_EXE_EXTS = frozenset({".exe", ".com"})
_WIN_SHELL_META_CHARS = frozenset('"%&|^<>!;`\'$()\r\n\x00')
_NPM_CMD_SHIM_RE = re.compile(
    r'(?:^|[&\s])(?:"%_prog%"|"%~?dp0%?\\node\.exe"|node(?:\.exe)?)\s+'
    r'"%(?:~dp0|dp0%)\\(node_modules\\[^"%\r\n&|^<>!;`\'$()]+?\.(?:js|cjs|mjs))"\s+%\*\s*$',
    re.IGNORECASE | re.MULTILINE,
)


def _split_windows_path_dirs(raw_path: str) -> list[str]:
    dirs: list[str] = []
    for seg in (raw_path or "").split(";"):
        clean = seg.strip()
        if len(clean) >= 2 and clean[0] == '"' and clean[-1] == '"':
            clean = clean[1:-1].strip()
        if not clean or "\x00" in clean or _os_compat._is_unc_or_device_path_str(clean):
            continue
        if not _os_compat._is_abs_path_str(clean):
            continue
        dirs.append(clean)
    return dirs


def _is_windows_node_exe_file(cand: Path) -> bool:
    try:
        st = os.stat(cand)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISREG(st.st_mode)


def _find_windows_node_exe(
    dp0: Path,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> str | None:
    sibling = dp0 / "node.exe"
    if not _os_compat._is_unc_or_device_path_str(str(sibling)):
        try:
            if _is_windows_node_exe_file(sibling):
                real_sib = os.path.realpath(str(sibling))
                if not _os_compat._is_unc_or_device_path_str(real_sib):
                    return os.path.abspath(str(sibling))
        except OSError as exc:
            raise ValueError(
                f"unable to verify Windows node.exe ({exc.strerror or type(exc).__name__})"
            ) from None

    first_os_err: OSError | None = None
    src_env = os.environ if env is None else env
    raw_path = _os_compat.env_lookup_ci(src_env, "PATH")
    if raw_path:
        for d in _split_windows_path_dirs(raw_path):
            cand = Path(d) / "node.exe"
            try:
                if _is_windows_node_exe_file(cand):
                    real_c = os.path.realpath(str(cand))
                    if not _os_compat._is_unc_or_device_path_str(real_c):
                        return os.path.abspath(str(cand))
            except OSError as exc:
                if first_os_err is None:
                    first_os_err = exc
                continue
        if which_fn is not shutil.which:
            try:
                found = which_fn("node.exe", path=raw_path)
                if (
                    found
                    and found.lower().endswith(".exe")
                    and not _os_compat._is_unc_or_device_path_str(found)
                    and not _os_compat._is_unc_or_device_path_str(os.path.realpath(found))
                ):
                    return os.path.abspath(found)
            except OSError as exc:
                if first_os_err is None:
                    first_os_err = exc
    elif raw_path is None and env is None:
        try:
            found = which_fn("node.exe")
            if (
                found
                and found.lower().endswith(".exe")
                and not _os_compat._is_unc_or_device_path_str(found)
                and not _os_compat._is_unc_or_device_path_str(os.path.realpath(found))
            ):
                return os.path.abspath(found)
        except OSError as exc:
            if first_os_err is None:
                first_os_err = exc
    if first_os_err is not None:
        raise ValueError(
            f"unable to verify Windows node.exe ({first_os_err.strerror or type(first_os_err).__name__})"
        ) from None
    return None


def _safe_windows_realpath(path: str, label: str) -> str:
    try:
        real = os.path.realpath(path)
    except OSError as exc:
        raise ValueError(
            f"cannot resolve {label} ({exc.strerror or type(exc).__name__})"
        ) from None
    if not real or _os_compat._is_unc_or_device_path_str(real):
        raise ValueError(f"refusing UNC/device {label}")
    return real


def _verify_windows_local_cli_dir(dir_path: Path) -> str:
    """Verify a Windows CLI parent directory resolves to an existing local non-UNC directory."""
    raw = str(dir_path).strip()
    if not raw or "\x00" in raw or "\r" in raw or "\n" in raw or _os_compat._is_unc_or_device_path_str(raw):
        raise ValueError("refusing unsafe Windows CLI directory")
    abs_dir = os.path.abspath(raw)
    if not _is_local_abs_windows_cli_path(abs_dir) or ".." in Path(abs_dir).parts:
        raise ValueError("refusing unsafe Windows CLI directory")
    # Single-user desktop boundary: allow local directory junctions (nvm-windows/scoop/fnm/pnpm);
    # realpath still enforces local non-UNC containment.
    real_dir = _safe_windows_realpath(abs_dir, "Windows CLI directory")
    if not _is_local_abs_windows_cli_path(real_dir):
        raise ValueError("refusing non-local Windows CLI directory")
    try:
        st = os.stat(real_dir)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(
            f"cannot stat Windows CLI directory ({exc.strerror or type(exc).__name__})"
        ) from None
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("refusing non-directory Windows CLI directory")
    return real_dir


def _verify_windows_npm_shim_entry(base_dir: Path, rel_parts: Sequence[str]) -> str:
    """Verify ``base_dir / rel_parts`` resolves to a regular local file inside ``node_modules``."""
    if not rel_parts:
        raise ValueError("empty relative JS entry path")
    real_base = _verify_windows_local_cli_dir(base_dir)
    cur = base_dir
    for idx, part in enumerate(rel_parts):
        if not part or part in (".", "..") or any(ch in _WIN_SHELL_META_CHARS for ch in part):
            raise ValueError("unsafe path segment in npm shim")
        if ":" in part:
            raise ValueError("drive/stream specifier forbidden in npm shim")
        cur = cur / part
        try:
            st = os.stat(cur)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError("npm shim target component missing") from None
        except OSError as exc:
            raise ValueError(
                f"cannot access npm shim target ({exc.strerror or type(exc).__name__})"
            ) from None
        is_last = idx == len(rel_parts) - 1
        if is_last:
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("npm shim target is not a regular file")
        elif not stat.S_ISDIR(st.st_mode):
            raise ValueError("npm shim intermediate component is not a directory")
    # Literal containment check under <dp0>/node_modules/ and resolved realpath non-UNC containment.
    nm_norm = _os_compat._norm_win_path_key(str(base_dir / "node_modules"))
    target_norm = _os_compat._norm_win_path_key(str(cur))
    if not (target_norm.startswith(nm_norm + "\\") or target_norm.startswith(nm_norm + "/")):
        raise ValueError("npm shim target escapes node_modules")
    real_target = _safe_windows_realpath(str(cur), "npm shim target")
    if not _is_local_abs_windows_cli_path(real_target):
        raise ValueError("refusing non-local npm shim target")
    real_nm_norm = _os_compat._norm_win_path_key(os.path.join(real_base, "node_modules"))
    real_target_norm = _os_compat._norm_win_path_key(real_target)
    if not (
        real_target_norm.startswith(real_nm_norm + "\\")
        or real_target_norm.startswith(real_nm_norm + "/")
    ):
        raise ValueError("npm shim realpath escapes node_modules")
    return os.path.abspath(str(cur))


def _resolve_codex_fixed_package_entry(dp0: Path) -> str | None:
    """Fallback for ``codex.cmd`` via fixed sibling ``node_modules/@openai/codex/package.json``."""
    pkg_parts = ("node_modules", "@openai", "codex", "package.json")
    try:
        pkg_json_path = _verify_windows_npm_shim_entry(dp0, pkg_parts)
    except ValueError:
        return None
    try:
        st = os.stat(pkg_json_path)
        if st.st_size <= 0 or st.st_size > _WIN_PKG_JSON_MAX_BYTES:
            return None
        data = json.loads(Path(pkg_json_path).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, Mapping) or data.get("name") != "@openai/codex":
        return None
    raw_bin = data.get("bin")
    if isinstance(raw_bin, str):
        bin_rel = raw_bin.strip()
    elif isinstance(raw_bin, Mapping) and isinstance(raw_bin.get("codex"), str):
        bin_rel = raw_bin["codex"].strip()
    else:
        return None
    if not bin_rel or bin_rel.startswith(("/", "\\")) or ":" in bin_rel:
        return None
    if any(ch in _WIN_SHELL_META_CHARS for ch in bin_rel):
        return None
    raw_segs = [seg for seg in re.split(r"[\\/]+", bin_rel) if seg and seg != "."]
    if not raw_segs or any(seg == ".." for seg in raw_segs):
        return None
    if Path(raw_segs[-1]).suffix.lower() not in _WIN_JS_EXTS:
        return None
    try:
        return _verify_windows_npm_shim_entry(dp0, ("node_modules", "@openai", "codex", *raw_segs))
    except ValueError:
        return None


def _unpack_windows_npm_cmd_shim(
    cmd_path: str,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> list[str]:
    """Statically unpack a standard npm/pnpm/yarn ``.cmd`` shim into ``[node.exe, entry.js]``.

    Never executes ``cmd.exe`` or the ``.cmd`` file itself; fails closed on any non-standard
    or unsafe wrapper.
    """
    if _os_compat._is_unc_or_device_path_str(cmd_path):
        raise ValueError("refusing UNC/device .cmd shim")
    abs_cmd = os.path.abspath(cmd_path)
    dp0 = Path(os.path.dirname(abs_cmd))
    _verify_windows_local_cli_dir(dp0)
    try:
        st = os.lstat(cmd_path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(
            f"cannot stat Windows .cmd shim ({exc.strerror or type(exc).__name__})"
        ) from None
    if _os_compat._is_any_reparse_point(st) or not stat.S_ISREG(st.st_mode):
        raise ValueError("refusing non-regular or reparse .cmd shim")
    _safe_windows_realpath(abs_cmd, ".cmd shim target")
    if st.st_size <= 0 or st.st_size > _WIN_CMD_SHIM_MAX_BYTES:
        raise ValueError(f"refusing oversized or empty .cmd shim ({st.st_size} bytes)")
    try:
        raw_bytes = Path(cmd_path).read_bytes()
    except OSError as exc:
        raise ValueError(
            f"cannot read .cmd shim ({exc.strerror or type(exc).__name__})"
        ) from None
    if len(raw_bytes) > _WIN_CMD_SHIM_MAX_BYTES or b"\x00" in raw_bytes:
        raise ValueError("refusing invalid binary .cmd shim")
    try:
        text = raw_bytes.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("refusing non-ASCII .cmd shim") from None
    matches = _NPM_CMD_SHIM_RE.findall(text)
    entry_js: str | None = None
    if matches:
        norm_targets: set[str] = set()
        chosen_parts: list[str] = []
        for raw_rel in matches:
            if any(ch in _WIN_SHELL_META_CHARS for ch in raw_rel):
                raise ValueError("refusing .cmd shim with shell metacharacters in target")
            parts = [seg for seg in re.split(r"[\\/]+", raw_rel)]
            if not parts or parts[0].lower() != "node_modules" or any(
                not seg or seg in (".", "..") for seg in parts
            ):
                raise ValueError("refusing unsafe relative path in .cmd shim")
            norm_key = "/".join(parts).lower()
            norm_targets.add(norm_key)
            chosen_parts = parts
        if len(norm_targets) != 1:
            raise ValueError("refusing .cmd shim with conflicting target entries")
        entry_js = _verify_windows_npm_shim_entry(dp0, chosen_parts)
    else:
        low_text = text.lower()
        if (
            Path(cmd_path).name.lower() == "codex.cmd"
            and "node_modules" in low_text
            and ("@openai\\codex" in low_text or "@openai/codex" in low_text)
        ):
            entry_js = _resolve_codex_fixed_package_entry(dp0)
        if entry_js is None:
            raise ValueError(
                "refusing non-standard Windows .cmd wrapper (BatBadBut protection)"
            )

    node_exe = _find_windows_node_exe(dp0, env=env, which_fn=which_fn)
    if not node_exe:
        raise ValueError("Windows npm shim requires node.exe (not found in dp0 or PATH)")
    return [node_exe, entry_js]


def _is_local_abs_windows_cli_path(raw: str) -> bool:
    """Return True iff ``raw`` is an absolute non-UNC local path for Windows CLI execution.

    On real Windows (``os.name == 'nt'``), requires a drive-letter absolute path (``C:\\...`` or
    ``C:/...``), rejecting relative, drive-relative (``C:foo``), and root-relative (``\\foo``/``/foo``)
    paths. On POSIX hosts with ``is_windows()`` mocked in tests, also allows single-slash POSIX
    absolute paths (``/...``) so temp-dir fixtures remain cross-platform testable.
    """
    s = (raw or "").strip()
    if not s or _os_compat._is_unc_or_device_path_str(s):
        return False
    if len(s) >= 3 and s[0].isalpha() and s[1] == ":" and s[2] in ("\\", "/"):
        return True
    return os.name != "nt" and s.startswith("/")


def _probe_windows_extensionless_cli(
    raw: str,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None],
) -> tuple[str, list[str]]:
    """Probe ``raw`` + (``.exe``, ``.com``, ``.cmd``), failing closed on the first existing or inaccessible match."""
    try:
        os.lstat(raw)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise ValueError(
            f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"
        ) from None
    else:
        raise ValueError("refusing extensionless Windows CLI file (BatBadBut protection)")

    for suf in (".exe", ".com", ".cmd"):
        cand = raw + suf
        try:
            st = os.stat(cand)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise ValueError(
                f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Windows CLI path is not a regular executable")
        argv = resolve_local_cli_command(cand, env=env, which_fn=which_fn, allow_js_entry=False)
        return os.path.abspath(cand), argv
    raise FileNotFoundError(errno.ENOENT, "local CLI executable not found", raw)


def resolve_local_cli_command(
    target: str,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> list[str]:
    """Resolve a local CLI binary path into a shell-free argv prefix.

    - POSIX: returns ``[target]`` directly.
    - Windows: requires an absolute non-UNC local path, accepts native ``.exe``/``.com`` directly,
      statically unpacks standard npm/pnpm/yarn ``.cmd`` shims into ``[node.exe, entry.js]``
      (never invoking ``cmd.exe``), optionally allows explicit ``.js``/``.cjs``/``.mjs`` entries
      when ``allow_js_entry=True``, and fails closed on relative paths or arbitrary
      ``.cmd``/``.bat``/``.ps1``/extensionless wrappers.
    """
    raw = (target or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("empty or invalid local CLI target")
    if not _os_compat.is_windows():
        return [raw]

    if _os_compat._is_unc_or_device_path_str(raw) or "\r" in raw or "\n" in raw:
        raise ValueError("refusing unsafe Windows CLI path")
    if not _is_local_abs_windows_cli_path(raw):
        raise ValueError(
            "refusing non-absolute Windows CLI path (must be an absolute local path)"
        )

    p = Path(raw)
    ext = p.suffix.lower()

    if ext in _WIN_NATIVE_EXE_EXTS:
        abs_exe = os.path.abspath(raw)
        if _os_compat._is_unc_or_device_path_str(abs_exe):
            raise ValueError("refusing UNC/device executable target")
        try:
            st = os.stat(raw)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"cannot access Windows CLI executable ({exc.strerror or type(exc).__name__})"
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Windows CLI path is not a regular executable")
        real = _safe_windows_realpath(raw, "executable target")
        if not _is_local_abs_windows_cli_path(real):
            raise ValueError("refusing non-local executable target")
        return [abs_exe]

    if ext == ".cmd":
        return _unpack_windows_npm_cmd_shim(raw, env=env, which_fn=which_fn)

    if ext in _WIN_JS_EXTS:
        if not allow_js_entry:
            raise ValueError("refusing direct JS entry without explicit *_BIN override")
        abs_js = os.path.abspath(raw)
        if _os_compat._is_unc_or_device_path_str(abs_js):
            raise ValueError("refusing UNC/device JS CLI entry")
        _verify_windows_local_cli_dir(Path(abs_js).parent)
        try:
            st = os.lstat(raw)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"cannot stat JS CLI entry ({exc.strerror or type(exc).__name__})"
            ) from None
        if _os_compat._is_any_reparse_point(st) or not stat.S_ISREG(st.st_mode):
            raise ValueError("refusing non-regular or reparse JS CLI entry")
        real_js = _safe_windows_realpath(abs_js, "JS CLI entry")
        if not _is_local_abs_windows_cli_path(real_js):
            raise ValueError("refusing non-local JS CLI entry")
        node_exe = _find_windows_node_exe(Path(abs_js).parent, env=env, which_fn=which_fn)
        if not node_exe:
            raise ValueError("JS CLI entry requires node.exe (not found in directory or PATH)")
        return [node_exe, abs_js]

    if ext == "":
        _, argv = _probe_windows_extensionless_cli(raw, env=env, which_fn=which_fn)
        return argv

    raise ValueError(
        "refusing unsupported Windows CLI wrapper extension (BatBadBut protection)"
    )


def inspect_local_cli_candidate(
    path: PathLike,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> tuple[str | None, str | None]:
    """Inspect an auto-discovered local CLI candidate, returning ``(resolved_path, broken_reason)``.

    Missing candidates and inaccessible unrelated PATH directories return ``(None, None)``.
    Existing Windows candidates that fail safety or npm shim verification return ``(None, reason)``
    without echoing raw paths so callers can fail closed when no valid installation is found.
    """
    raw = os.fspath(path)
    if not raw:
        return None, None
    if not _os_compat.is_windows():
        if os.path.isfile(raw) and os.access(raw, os.X_OK):
            return os.path.abspath(raw), None
        return None, None
    try:
        os.lstat(raw)
    except (OSError, ValueError):
        return None, None
    try:
        resolve_local_cli_command(
            raw, env=env, which_fn=which_fn, allow_js_entry=allow_js_entry
        )
        return os.path.abspath(raw), None
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"


def is_launchable_local_cli(
    path: PathLike,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> bool:
    """Return True iff ``path`` can be safely launched without a shell."""
    raw = os.fspath(path)
    if not raw:
        return False
    if not _os_compat.is_windows():
        return os.path.isfile(raw) and os.access(raw, os.X_OK)
    try:
        resolve_local_cli_command(
            raw, env=env, which_fn=which_fn, allow_js_entry=allow_js_entry
        )
        return True
    except (OSError, ValueError):
        return False


def expand_explicit_local_cli_path(
    raw_bin: str,
    *,
    env: Mapping[str, str],
    explicit: bool,
    hermetic: bool,
    eff_home: str,
    expand_fn: Callable[..., Path],
) -> tuple[Path | None, str | None]:
    """Expand explicit ``*_BIN`` honoring Windows fail-closed tilde, absolute-path, and hermetic checks.

    Returns ``(expanded_path, explicit_error)``:
    - ``(Path, None)``: ready for ``inspect_explicit_local_cli_bin``.
    - ``(None, error)``: Windows fail-closed rejection (unsafe/relative/unexpandable path).
    - ``(None, None)``: POSIX explicit unexpandable tilde (legacy missing_cli behavior).
    """
    raw_stripped = (raw_bin or "").strip()
    if _os_compat.is_windows():
        if (
            not raw_stripped
            or "\x00" in raw_stripped
            or "\r" in raw_stripped
            or "\n" in raw_stripped
            or _os_compat._is_unc_or_device_path_str(raw_stripped)
        ):
            return None, "refusing unsafe Windows CLI path"
    if raw_stripped.startswith("~"):
        if _os_compat.is_windows() and _os_compat._is_other_user_tilde_str(raw_stripped):
            return None, "refusing unexpandable Windows CLI path"
        if explicit and (not eff_home or _os_compat._is_other_user_tilde_str(raw_stripped)):
            if _os_compat.is_windows():
                return (
                    None,
                    "refusing unexpandable Windows CLI path without isolated home",
                )
            return None, None
        if hermetic and eff_home:
            expanded = expand_fn(raw_stripped, home_dir=eff_home)
        else:
            expanded = expand_fn(raw_stripped, env=env)
    else:
        expanded = expand_fn(raw_stripped, env=env)
    if _os_compat.is_windows():
        exp_str = str(expanded).strip()
        if (
            not exp_str
            or "\x00" in exp_str
            or "\r" in exp_str
            or "\n" in exp_str
            or _os_compat._is_unc_or_device_path_str(exp_str)
        ):
            return None, "refusing unsafe Windows CLI path"
        if not _is_local_abs_windows_cli_path(exp_str):
            return (
                None,
                "refusing non-absolute Windows CLI path (must be an absolute local path)",
            )
    return expanded, None


def inspect_explicit_local_cli_bin(
    bin_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> tuple[str | None, str | None]:
    """Validate an explicit ``*_BIN`` path, returning ``(resolved_path, unsafe_error)``.

    - POSIX: uses ``os.stat`` so missing paths return ``(None, None)`` (preserving fallback),
      non-missing ``OSError`` (e.g. ``PermissionError``) fails closed with ``(None, error)``,
      and regular executable files return ``(abspath, None)``.
    - Windows: rejects literal UNC/device and non-absolute paths purely by string before touching the
      filesystem, returns ``(abspath, None)`` for safe ``.exe``/``.com``/``.cmd``/``.js`` targets,
      ``(None, None)`` only when an absolute local target does not exist, and ``(None, error_reason)``
      when an explicit path fails safety/unpacking validation (callers MUST fail closed without falling back).
    """
    raw = str(bin_path)
    if not _os_compat.is_windows():
        try:
            st = os.stat(raw)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
            return None, f"cannot access local CLI path ({detail})"
        if stat.S_ISREG(st.st_mode) and os.access(raw, os.X_OK):
            return os.path.abspath(raw), None
        return None, None

    stripped = raw.strip()
    if not stripped or "\x00" in stripped or "\r" in stripped or "\n" in stripped or _os_compat._is_unc_or_device_path_str(stripped):
        return None, "refusing unsafe Windows CLI path"
    if not _is_local_abs_windows_cli_path(stripped):
        return (
            None,
            "refusing non-absolute Windows CLI path (must be an absolute local path)",
        )

    if not bin_path.suffix:
        try:
            resolved_cand, _ = _probe_windows_extensionless_cli(
                stripped, env=env, which_fn=which_fn
            )
            return resolved_cand, None
        except FileNotFoundError:
            return None, None
        except ValueError as exc:
            return None, str(exc)

    try:
        resolve_local_cli_command(stripped, env=env, which_fn=which_fn, allow_js_entry=True)
        return os.path.abspath(stripped), None
    except FileNotFoundError:
        return None, None
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"


def _host_windows_cli_install_dir_keys(
    host_env: Mapping[str, str] | None = None,
) -> set[str]:
    """Return normalized Windows path keys for host default CLI install directories."""
    host = os.environ if host_env is None else host_env
    keys: set[str] = set()

    def _add(p: Path) -> None:
        k = _os_compat._norm_win_path_key(str(p))
        if k:
            keys.add(k)

    for raw_home in (_os_compat._env_get_ci(host, "USERPROFILE"), _os_compat._env_get_ci(host, "HOME")):
        if raw_home and not _os_compat._is_unc_or_device_path_str(raw_home):
            hp = Path(raw_home)
            _add(hp / ".local" / "bin")
            _add(hp / "AppData" / "Local" / "agy" / "bin")
            _add(hp / "AppData" / "Roaming" / "npm")
    local_appdata = _os_compat._env_get_ci(host, "LOCALAPPDATA")
    if local_appdata and not _os_compat._is_unc_or_device_path_str(local_appdata):
        _add(Path(local_appdata) / "agy" / "bin")
    appdata = _os_compat._env_get_ci(host, "APPDATA")
    if appdata and not _os_compat._is_unc_or_device_path_str(appdata):
        _add(Path(appdata) / "npm")
    return keys


def inspect_local_cli_in_path(
    name: str,
    *,
    raw_path: str | None,
    hermetic: bool,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> tuple[str | None, str | None]:
    """Find ``name`` in ``PATH``, returning ``(resolved_path, first_broken_reason)``."""
    if not _os_compat.is_windows():
        if raw_path is not None:
            found = which_fn(name, path=raw_path) if raw_path else None
        elif not hermetic:
            found = which_fn(name)
        else:
            found = None
        return (os.path.abspath(found), None) if found else (None, None)

    if raw_path is not None:
        search_path = raw_path
    elif not hermetic:
        search_path = _os_compat.env_lookup_ci(os.environ, "PATH") or ""
    else:
        search_path = ""
    if not search_path:
        return None, None

    dirs = _split_windows_path_dirs(search_path)
    if hermetic:
        excluded_dirs = _host_windows_cli_install_dir_keys()
        if excluded_dirs:
            dirs = [d for d in dirs if _os_compat._norm_win_path_key(d) not in excluded_dirs]
    first_err: str | None = None
    for ext in (".exe", ".com", ".cmd"):
        for d in dirs:
            cand = Path(d) / f"{name}{ext}"
            resolved, err = inspect_local_cli_candidate(
                cand, env=env, which_fn=which_fn, allow_js_entry=False
            )
            if resolved:
                return resolved, None
            if err and first_err is None:
                first_err = err
    return None, first_err


def find_local_cli_in_path(
    name: str,
    *,
    raw_path: str | None,
    hermetic: bool,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> str | None:
    """Find ``name`` in ``PATH`` (POSIX ``which``; Windows native ``.exe``/``.com`` first, then safe ``.cmd``)."""
    return inspect_local_cli_in_path(
        name, raw_path=raw_path, hermetic=hermetic, env=env, which_fn=which_fn
    )[0]


_WIN_STORE_PACKAGES_REG_PATH = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows"
    r"\CurrentVersion\AppModel\Repository\Packages"
)
_WIN_STORE_CODEX_PKG_RE = re.compile(
    r"^(?:openai\.codex|openai\.chatgpt-desktop)_"
    r"(\d+(?:\.\d+){1,3})_[a-z0-9]+_[a-z0-9.-]*_2p2nqsd0c76g0$",
    re.IGNORECASE,
)


def _discover_windows_store_codex_candidates(
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return Microsoft Store official OpenAI desktop bundled ``codex.exe`` paths, newest version first."""
    if not _os_compat.is_windows():
        return []
    src_env = os.environ if env is None else env
    if (_os_compat.env_lookup_ci(src_env, "CODEX_BIN") or "").strip():
        return []
    try:
        import winreg
    except ImportError:
        return []
    matches: list[tuple[tuple[int, ...], str, Path]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_STORE_PACKAGES_REG_PATH) as root_key:
            idx = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(root_key, idx)
                except OSError:
                    break
                idx += 1
                m = _WIN_STORE_CODEX_PKG_RE.match(subkey_name)
                if not m:
                    continue
                try:
                    with winreg.OpenKey(root_key, subkey_name) as pkg_key:
                        pkg_root, reg_type = winreg.QueryValueEx(pkg_key, "PackageRootFolder")
                except OSError:
                    continue
                if reg_type != winreg.REG_SZ or not isinstance(pkg_root, str):
                    continue
                root_str = pkg_root.strip()
                if not root_str or not _is_local_abs_windows_cli_path(root_str):
                    continue
                ver_parts = [int(seg) for seg in m.group(1).split(".")]
                ver_tuple = tuple((ver_parts + [0, 0, 0, 0])[:4])
                matches.append(
                    (ver_tuple, subkey_name.lower(), Path(os.path.join(root_str, "app", "resources", "codex.exe")))
                )
    except OSError:
        return []
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in matches]


def local_cli_fallback_candidates(
    name: str,
    *,
    home: Path,
    env: Mapping[str, str],
    hermetic: bool,
) -> list[Path]:
    """Return ordered fallback candidate paths for local CLI ``name``."""
    if not _os_compat.is_windows():
        cands: list[Path] = [home / ".local" / "bin" / name]
        if not hermetic:
            cands.extend(
                (
                    Path(f"/opt/homebrew/bin/{name}"),
                    Path(f"/usr/local/bin/{name}"),
                    Path(f"/opt/local/bin/{name}"),
                )
            )
        return cands

    dirs: list[Path] = [home / ".local" / "bin"]
    if not hermetic:
        if name.lower() == "agy":
            local_appdata = _os_compat._env_get_ci(env, "LOCALAPPDATA")
            if local_appdata and not _os_compat._is_unc_or_device_path_str(local_appdata) and _os_compat._is_abs_path_str(local_appdata):
                dirs.append(Path(local_appdata) / "agy" / "bin")
        appdata = _os_compat._env_get_ci(env, "APPDATA")
        if appdata and not _os_compat._is_unc_or_device_path_str(appdata) and _os_compat._is_abs_path_str(appdata):
            dirs.append(Path(appdata) / "npm")

    cands_win: list[Path] = []
    for ext in (".exe", ".com"):
        for d in dirs:
            cands_win.append(d / f"{name}{ext}")
    for d in dirs:
        cands_win.append(d / f"{name}.cmd")
    if not hermetic and name.lower() == "codex":
        cands_win.extend(_discover_windows_store_codex_candidates(env))
    return cands_win


__all__ = [
    "expand_explicit_local_cli_path",
    "find_local_cli_in_path",
    "inspect_explicit_local_cli_bin",
    "inspect_local_cli_candidate",
    "inspect_local_cli_in_path",
    "is_launchable_local_cli",
    "local_cli_fallback_candidates",
    "resolve_local_cli_command",
]
