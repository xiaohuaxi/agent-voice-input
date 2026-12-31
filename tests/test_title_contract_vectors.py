"""Cross-platform shared window-title contract vector tests (Python / PowerShell / Swift / Ghostty JXA).

Single source of truth: ``tests/fixtures/title_contract_vectors.json``.
- Always runs on every platform against Python (``session_model``, ``remote_foreground``,
  ``platform_common``, and ``_remote_probe``).
- On Windows / WSL2 (when ``powershell.exe`` is available), runs a single batched PowerShell
  differential check against the real functions extracted from ``src/agent_voice_input/win_shim.ps1``.
- On macOS (when ``swiftc`` is available), compiles a tiny test driver once with the real
  ``src/agent_voice_input/mac_shim/WindowProbe.swift`` and diffs every vector.
- On macOS (when ``osascript`` is available), runs a single batched JXA differential check against
  the real helper functions extracted from ``platform_macos._GHOSTTY_INPUT_SCRIPT``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Mapping
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
PKG_DIR = SRC_ROOT / "agent_voice_input"
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "title_contract_vectors.json"
WIN_SHIM_PS1_PATH = PKG_DIR / "win_shim.ps1"
SWIFT_WINDOW_PROBE_PATH = PKG_DIR / "mac_shim" / "WindowProbe.swift"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _remote_probe  # noqa: E402
from agent_voice_input import platform_common  # noqa: E402
from agent_voice_input import platform_macos  # noqa: E402
from agent_voice_input import platform_windows  # noqa: E402
from agent_voice_input import platform_wsl  # noqa: E402
from agent_voice_input import remote_foreground  # noqa: E402
from agent_voice_input import session_model  # noqa: E402

_PS_REQUIRED_FUNCTIONS: tuple[str, ...] = (
    "Remove-TitleLeadPrefixes",
    "Test-ExplicitWindowsShellTitle",
    "Get-TitleHostTag",
    "Test-SessionTokensMatch",
    "Test-Strict8Hex",
    "Test-Rfc4122UuidV4OrTrunc",
    "Test-UuidV4ShortPair",
    "Test-SessionTokensEquivalent",
    "Test-WinPasteTargetMatch",
    "Get-NormalizedWindowsShellTitle",
    "Remove-TitleHostTags",
    "Get-TitleSessionToken",
    "Get-TitleSessionCli",
    "Get-NormalizedTerminalTitle",
)


_CI_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})


def _is_ci() -> bool:
    """Return True in CI environments where missing native differential tools must fail fast."""
    return any(
        os.environ.get(var, "").strip().lower() in _CI_TRUTHY_VALUES
        for var in ("CI", "GITHUB_ACTIONS", "AGENT_VOICE_INPUT_CI_NO_SKIP")
    )


def _load_fixture() -> dict:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("vectors"):
        raise AssertionError("title_contract_vectors.json must contain non-empty vectors")
    return data


def _find_powershell_exe(env: Mapping[str, str] | None = None) -> str | None:
    """Delegate PowerShell 5.1 discovery to production Windows / WSL resolvers."""
    if os.name == "nt":
        return platform_windows.resolve_windows_powershell_exe(env)
    if platform_wsl.is_wsl(env):
        return platform_wsl.resolve_powershell_exe(env)
    return None


def _to_windows_path(path: Path) -> str:
    """Delegate Windows path conversion to production Windows / WSL helpers."""
    if os.name == "nt":
        return platform_windows.to_native_windows_path(path)
    return platform_wsl.to_windows_path(path, timeout=10.0)


def _run_swiftc_in_process_group(cmd: list[str], *, timeout: float = 60.0) -> tuple[int, str, str]:
    """Run ``swiftc`` in its own POSIX session and SIGKILL the entire process group on timeout."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        out_s, err_s = proc.communicate(timeout=timeout)
        return int(proc.returncode or 0), out_s, err_s
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        raise


def _extract_ps_function(source: str, func_name: str) -> str:
    """Extract a top-level PowerShell function definition verbatim from ``win_shim.ps1``."""
    m = re.search(rf"(?m)^function\s+{re.escape(func_name)}\b", source)
    if m is None:
        raise AssertionError(f"PowerShell function {func_name!r} not found in win_shim.ps1")
    start = m.start()
    brace_start = source.find("{", m.end())
    if brace_start < 0:
        raise AssertionError(f"Opening brace not found for PowerShell function {func_name!r}")
    depth = 0
    in_single = False
    in_double = False
    i = brace_start
    n = len(source)
    while i < n:
        ch = source[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and source[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "#":
                nl = source.find("\n", i)
                if nl < 0:
                    break
                i = nl + 1
                continue
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return source[start : i + 1]
        i += 1
    raise AssertionError(f"Unclosed brace while extracting PowerShell function {func_name!r}")


def _build_ps_harness_script(ps_source: str) -> str:
    extracted = "\n\n".join(_extract_ps_function(ps_source, fn) for fn in _PS_REQUIRED_FUNCTIONS)
    driver = r"""
param(
    [Parameter(Mandatory = $true)][string]$FixturePath,
    [Parameter(Mandatory = $true)][string]$OutPath
)
$ErrorActionPreference = "Stop"

$raw = [System.IO.File]::ReadAllText($FixturePath, [System.Text.Encoding]::UTF8)
$fixture = $raw | ConvertFrom-Json

$vecResults = New-Object 'System.Collections.Generic.List[object]'
foreach ($v in $fixture.vectors) {
    $t = [string]$v.title
    $vecResults.Add([ordered]@{
        id = [string]$v.id
        token = [string](Get-TitleSessionToken $t)
        cli = [string](Get-TitleSessionCli $t)
        host_tag = [string](Get-TitleHostTag $t)
        stripped_host_tags = [string](Remove-TitleHostTags $t)
        normalized_drift = [string](Get-NormalizedTerminalTitle $t)
        normalized_win_shell = [string](Get-NormalizedWindowsShellTitle $t)
    })
}

$pairResults = New-Object 'System.Collections.Generic.List[object]'
foreach ($p in $fixture.token_match_pairs) {
    $pairResults.Add([ordered]@{
        id = [string]$p.id
        match = [bool](Test-SessionTokensMatch ([string]$p.a) ([string]$p.b))
    })
}

$equivResults = New-Object 'System.Collections.Generic.List[object]'
foreach ($p in $fixture.token_equivalence_pairs) {
    $equivResults.Add([ordered]@{
        id = [string]$p.id
        equivalent = [bool](Test-SessionTokensEquivalent ([string]$p.a) ([string]$p.b))
    })
}

$scAllowed = @("windowsterminal")
$winGuardChecks = [ordered]@{
    bare_uuid_cli_no_default = [string](Get-TitleSessionCli "f1beb941-1111-4222-8333-444444444444" -NoUuidDefault)
    agy_uuid_cli_no_default = [string](Get-TitleSessionCli "agy --conversation=f1beb941-1111-4222-8333-444444444444" -NoUuidDefault)
    codex_uuid_cli_no_default = [string](Get-TitleSessionCli "codex f1beb941-1111-4222-8333-444444444444" -NoUuidDefault)
    agy_to_agy_uuidv4 = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "agy --conversation=f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")
    agy_to_bare_uuidv4 = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")
    agy_to_codex_uuidv4 = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")
    agy_to_claude_uuidv4 = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "claude --resume f1beb941-1111-4222-8333-444444444444" 100L 42 "windowsterminal" $true "f1beb941" $true "" "" "" "" $scAllowed $true "agy")
    codex_to_uuidv7 = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "codex 0196abcd-1111-7222-8333-444444444444" 100L 42 "windowsterminal" $true "0196abcd" $true "" "" "" "" $scAllowed $true "codex")
    bare_uuidv4_to_agy = [bool](Test-WinPasteTargetMatch 100L 42 "WindowsTerminal" "agy [#f1beb941] - repo" 100L 42 "windowsterminal" $true "f1beb941-1111-4222-8333-444444444444" $true "" "" "" "" $scAllowed $false "")
}

$outObj = [ordered]@{
    vectors = $vecResults
    token_match_pairs = $pairResults
    token_equivalence_pairs = $equivResults
    win_guard_checks = $winGuardChecks
}
$jsonOut = $outObj | ConvertTo-Json -Depth 6
$utf8NoBom = New-Object 'System.Text.UTF8Encoding' $false
[System.IO.File]::WriteAllText($OutPath, $jsonOut, $utf8NoBom)
"""
    return driver.split("$ErrorActionPreference = \"Stop\"\n", 1)[0] + "$ErrorActionPreference = \"Stop\"\n\n" + extracted + "\n" + driver.split("$ErrorActionPreference = \"Stop\"\n", 1)[1]


_SWIFT_DRIVER_SOURCE = """\
import Foundation

func monotonicMs() -> UInt64 { 0 }

let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("missing fixture path\\n", stderr)
    exit(2)
}
let data = try Data(contentsOf: URL(fileURLWithPath: args[1]))
guard let root = try JSONSerialization.jsonObject(with: data) as? [String: Any],
      let vectors = root["vectors"] as? [[String: Any]],
      let pairs = root["token_match_pairs"] as? [[String: Any]],
      let equivPairs = root["token_equivalence_pairs"] as? [[String: Any]] else {
    fputs("invalid fixture json\\n", stderr)
    exit(2)
}
var vecOut: [[String: Any]] = []
for v in vectors {
    let vid = (v["id"] as? String) ?? ""
    let title = (v["title"] as? String) ?? ""
    vecOut.append([
        "id": vid,
        "token": extractTitleSessionToken(title),
        "is_windows_shell": isExplicitWindowsShellTitle(title),
        "stripped_host_tags": stripHostTagsFromTitle(title),
        "normalized_drift": normalizeTerminalTitleForDrift(title),
    ])
}
var pairOut: [[String: Any]] = []
for p in pairs {
    let pid = (p["id"] as? String) ?? ""
    let a = (p["a"] as? String) ?? ""
    let b = (p["b"] as? String) ?? ""
    pairOut.append([
        "id": pid,
        "match": sessionTokensMatch(a, b),
    ])
}
var equivOut: [[String: Any]] = []
for p in equivPairs {
    let pid = (p["id"] as? String) ?? ""
    let a = (p["a"] as? String) ?? ""
    let b = (p["b"] as? String) ?? ""
    equivOut.append([
        "id": pid,
        "equivalent": sessionTokensEquivalentForGuard(a, b),
    ])
}
let outData = try JSONSerialization.data(
    withJSONObject: ["vectors": vecOut, "token_match_pairs": pairOut, "token_equivalence_pairs": equivOut],
    options: []
)
FileHandle.standardOutput.write(outData)
"""


def _build_jxa_harness_script(ghostty_script: str) -> str:
    marker = "function run(argv)"
    idx = ghostty_script.find(marker)
    if idx < 0:
        raise AssertionError("function run(argv) not found in _GHOSTTY_INPUT_SCRIPT")
    prefix = ghostty_script[:idx]
    for fn in (
        "function stripHostTags(",
        "function extractTitleSessionToken(",
        "function sessionTokensMatch(",
        "function sessionTokensEquivalentForGuard(",
    ):
        if fn not in prefix:
            raise AssertionError(f"Expected {fn!r} in _GHOSTTY_INPUT_SCRIPT")
    harness_run = """
function run(argv) {
    var fixturePath = (argv && argv.length > 0) ? String(argv[0]) : "";
    var err = Ref();
    var nsStr = $.NSString.stringWithContentsOfFileEncodingError(fixturePath, $.NSUTF8StringEncoding, err);
    if (!nsStr || (typeof nsStr.isNil === "function" && nsStr.isNil())) {
        throw new Error("failed to read fixture: " + fixturePath);
    }
    var fixture = JSON.parse(ObjC.unwrap(nsStr));
    var vecOut = [];
    for (var i = 0; i < fixture.vectors.length; i++) {
        var v = fixture.vectors[i];
        vecOut.push({
            id: v.id,
            token: extractTitleSessionToken(v.title),
            stripped_host_tags: stripHostTags(v.title)
        });
    }
    var pairOut = [];
    for (var j = 0; j < fixture.token_match_pairs.length; j++) {
        var p = fixture.token_match_pairs[j];
        pairOut.push({
            id: p.id,
            match: Boolean(sessionTokensMatch(p.a, p.b))
        });
    }
    var equivOut = [];
    for (var k = 0; k < fixture.token_equivalence_pairs.length; k++) {
        var ep = fixture.token_equivalence_pairs[k];
        equivOut.push({
            id: ep.id,
            equivalent: Boolean(sessionTokensEquivalentForGuard(ep.a, ep.b))
        });
    }
    return JSON.stringify({ vectors: vecOut, token_match_pairs: pairOut, token_equivalence_pairs: equivOut });
}
"""
    return prefix + harness_run


class TestTitleContractVectors(unittest.TestCase):
    """Single-source-of-truth title parsing & drift normalization parity across all implementations."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.fixture = _load_fixture()
        cls.vectors: list[dict] = cls.fixture["vectors"]
        cls.pairs: list[dict] = cls.fixture["token_match_pairs"]
        cls.equiv_pairs: list[dict] = cls.fixture["token_equivalence_pairs"]

    def test_fixture_integrity_and_unique_ids(self) -> None:
        self.assertGreaterEqual(len(self.vectors), 45)
        self.assertLessEqual(len(self.vectors), 60)
        vec_ids = [v["id"] for v in self.vectors]
        self.assertEqual(len(vec_ids), len(set(vec_ids)), "duplicate vector ids in fixture")
        pair_ids = [p["id"] for p in self.pairs]
        self.assertEqual(len(pair_ids), len(set(pair_ids)), "duplicate token_match_pairs ids in fixture")
        self.assertGreaterEqual(len(self.pairs), 12)
        equiv_ids = [p["id"] for p in self.equiv_pairs]
        self.assertEqual(len(equiv_ids), len(set(equiv_ids)), "duplicate token_equivalence_pairs ids in fixture")
        self.assertGreaterEqual(len(self.equiv_pairs), 12)
        for v in self.vectors:
            scope = v.get("remote_probe_scope")
            if scope is not None:
                self.assertEqual(scope, "local_windows_shell_na", f"unexpected remote_probe_scope in {v['id']!r}")
            is_win_shell = bool(v["is_windows_shell"])
            self.assertEqual(
                scope == "local_windows_shell_na",
                is_win_shell,
                f"{v['id']!r}: is_windows_shell must be biconditional with remote_probe_scope='local_windows_shell_na'",
            )
            if is_win_shell or scope == "local_windows_shell_na":
                self.assertNotIn(
                    "remote_probe",
                    v,
                    f"{v['id']!r} must not solidify unfiltered remote_probe output for Windows shell titles",
                )

    def test_powershell_resolution_delegates_to_production_resolvers(self) -> None:
        # 1. WSL2 custom automount.root = / with appendWindowsPath disabled (PATH empty)
        root_mount_ps = platform_wsl._POWERSHELL_EXE_ROOT_MOUNT
        with (
            mock.patch.object(os, "name", "posix"),
            mock.patch.object(platform_wsl, "is_wsl", return_value=True),
            mock.patch.object(platform_wsl.shutil, "which", return_value=None),
            mock.patch.object(
                platform_wsl.os.path,
                "isfile",
                side_effect=lambda p: str(p) == root_mount_ps,
            ),
        ):
            self.assertEqual(_find_powershell_exe({"PATH": ""}), root_mount_ps)

        # 2. Native Windows resolves system PowerShell 5.1 via platform_windows (never arbitrary PATH)
        expected_win_ps = os.path.join(
            r"D:\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        with (
            mock.patch.object(os, "name", "nt"),
            mock.patch.object(
                platform_windows.os.path,
                "isfile",
                side_effect=lambda p: str(p) == expected_win_ps,
            ),
        ):
            self.assertEqual(_find_powershell_exe({"SystemRoot": r"D:\Windows"}), expected_win_ps)

    def test_python_title_contract_vectors(self) -> None:
        # Lock duplicated title-prefix stripping regexes between remote_foreground.py and
        # self-contained _remote_probe.py so edits to one cannot silently drift from the other.
        self.assertEqual(
            remote_foreground._TAB_PREFIX_RE.pattern,
            _remote_probe._TAB_PREFIX_RE.pattern,
        )
        self.assertEqual(
            remote_foreground._TAB_PREFIX_RE.flags,
            _remote_probe._TAB_PREFIX_RE.flags,
        )
        self.assertEqual(
            remote_foreground._ELEVATION_PREFIX_RE.pattern,
            _remote_probe._ELEVATION_PREFIX_RE.pattern,
        )
        self.assertEqual(
            remote_foreground._ELEVATION_PREFIX_RE.flags,
            _remote_probe._ELEVATION_PREFIX_RE.flags,
        )
        for v in self.vectors:
            vid = v["id"]
            title = v["title"]
            with self.subTest(vector=vid):
                self.assertEqual(
                    remote_foreground.is_explicit_windows_shell_title(title),
                    v["is_windows_shell"],
                )
                self.assertEqual(
                    remote_foreground.strip_window_title_prefixes(title),
                    v["stripped_prefixes"],
                )
                self.assertEqual(
                    _remote_probe._strip_title_prefixes(title),
                    v["stripped_prefixes"],
                )
                self.assertEqual(
                    remote_foreground.strip_host_tags_from_title(title),
                    v["stripped_host_tags"],
                )
                self.assertEqual(
                    remote_foreground.parse_window_host_tag(title),
                    (v["host_tag"], v["host_tag_ambiguous"], v["host_tag_malformed"]),
                )
                self.assertEqual(
                    platform_common.normalize_terminal_title_for_drift(title),
                    v["normalized_drift"],
                )

                hint = session_model.parse_window_title_hint(title)
                if not v["expected_session_tag"]:
                    self.assertIsNone(hint, f"expected None TitleHint for {title!r}, got {hint!r}")
                else:
                    self.assertIsNotNone(hint, f"expected TitleHint for {title!r}")
                    assert hint is not None
                    self.assertEqual(hint.session_token, v["expected_session_tag"])
                    self.assertEqual(hint.is_full_uuid, v["is_full_uuid"])
                    self.assertEqual(hint.is_truncated_uuid, v["is_truncated_uuid"])
                    self.assertEqual(hint.cli, v["cli"])
                    self.assertEqual(hint.explicit_cli, v["explicit_cli"])
                    self.assertEqual(hint.structured_cli_prefix, v["structured_cli_prefix"])
                    self.assertEqual(hint.host_tag, v["host_tag"])
                    self.assertEqual(
                        hint.host_tag_ambiguous,
                        bool(v["host_tag_ambiguous"] or v["host_tag_malformed"]),
                    )

                # Confirmed single-user desktop boundary: remote POSIX _remote_probe.py
                # intentionally does not duplicate local Windows shell prompt veto (avoiding
                # cascading patches into _resolve_remote_session); revisit uniformly only if
                # real Windows OpenSSH remote targets are added.
                if v.get("remote_probe_scope") != "local_windows_shell_na":
                    rp_exp = v.get("remote_probe")
                    exp_rp_tok = rp_exp["expected_session_tag"] if rp_exp is not None else v["expected_session_tag"]
                    exp_rp_full = rp_exp["is_full_uuid"] if rp_exp is not None else v["is_full_uuid"]
                    exp_rp_cli = rp_exp["cli"] if rp_exp is not None else v["cli"]
                    exp_rp_explicit = rp_exp["explicit_cli"] if rp_exp is not None else v["explicit_cli"]
                    self.assertEqual(
                        _remote_probe._parse_title_hint(title),
                        (exp_rp_tok, exp_rp_full, exp_rp_cli, exp_rp_explicit),
                    )

        for p in self.pairs:
            with self.subTest(pair=p["id"]):
                self.assertEqual(
                    platform_common.session_tokens_match(p["a"], p["b"]),
                    p["match"],
                )

        for p in self.equiv_pairs:
            with self.subTest(equiv_pair=p["id"]):
                self.assertEqual(
                    platform_common.session_tokens_equivalent_for_guard(p["a"], p["b"]),
                    p["equivalent"],
                )

    def test_powershell_harness_extracts_all_required_functions(self) -> None:
        ps_src = WIN_SHIM_PS1_PATH.read_text(encoding="utf-8")
        script_text = _build_ps_harness_script(ps_src)
        self.assertTrue(script_text.isascii(), "PowerShell harness must remain 7-bit ASCII for PS 5.1")
        self.assertIn('$ErrorActionPreference = "Stop"', script_text)
        for fn in _PS_REQUIRED_FUNCTIONS:
            self.assertIn(f"function {fn}", script_text)

    def test_windows_powershell_win_shim_differential(self) -> None:
        ps_exe = _find_powershell_exe()
        if not ps_exe:
            if sys.platform == "win32" and _is_ci():
                self.fail("powershell.exe must be available on native Windows CI (silent skip forbidden)")
            self.skipTest("powershell.exe not available on this host")
        ps_src = WIN_SHIM_PS1_PATH.read_text(encoding="utf-8")
        script_text = _build_ps_harness_script(ps_src)

        with tempfile.TemporaryDirectory(prefix="avi-ps-vec-") as td:
            td_path = Path(td)
            ps1_path = td_path / "run_vectors.ps1"
            out_path = td_path / "out.json"
            ps1_path.write_text(script_text, encoding="utf-8")
            cmd = [
                ps_exe,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                _to_windows_path(ps1_path),
                "-FixturePath",
                _to_windows_path(FIXTURE_PATH),
                "-OutPath",
                _to_windows_path(out_path),
            ]
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"PowerShell differential harness failed (rc={proc.returncode}): stderr={proc.stderr!r} stdout={proc.stdout!r}",
            )
            actual = json.loads(out_path.read_text(encoding="utf-8"))

        vec_by_id = {item["id"]: item for item in actual["vectors"]}
        self.assertEqual(len(vec_by_id), len(self.vectors))
        for v in self.vectors:
            vid = v["id"]
            got = vec_by_id[vid]
            exp_host = (
                "__ambiguous__"
                if (v["host_tag_ambiguous"] or v["host_tag_malformed"])
                else (v["host_tag"] or "")
            )
            exp_win_shell = (
                v["normalized_drift"].replace("\\", "/").lower() if v["is_windows_shell"] else ""
            )
            with self.subTest(ps_vector=vid):
                self.assertEqual(got["token"], v["expected_session_tag"])
                self.assertEqual(got["cli"], v["cli"] or "")
                self.assertEqual(got["host_tag"], exp_host)
                self.assertEqual(got["stripped_host_tags"], v["stripped_host_tags"])
                self.assertEqual(got["normalized_drift"], v["normalized_drift"])
                self.assertEqual(got["normalized_win_shell"], exp_win_shell)

        pair_by_id = {item["id"]: item for item in actual["token_match_pairs"]}
        self.assertEqual(len(pair_by_id), len(self.pairs))
        for p in self.pairs:
            with self.subTest(ps_pair=p["id"]):
                self.assertEqual(pair_by_id[p["id"]]["match"], p["match"])

        equiv_by_id = {item["id"]: item for item in actual["token_equivalence_pairs"]}
        self.assertEqual(len(equiv_by_id), len(self.equiv_pairs))
        for p in self.equiv_pairs:
            with self.subTest(ps_equiv_pair=p["id"]):
                self.assertEqual(equiv_by_id[p["id"]]["equivalent"], p["equivalent"])

        wgc = actual["win_guard_checks"]
        self.assertEqual(wgc["bare_uuid_cli_no_default"], "")
        self.assertEqual(wgc["agy_uuid_cli_no_default"], "agy")
        self.assertEqual(wgc["codex_uuid_cli_no_default"], "codex")
        self.assertTrue(wgc["agy_to_agy_uuidv4"])
        self.assertTrue(wgc["agy_to_bare_uuidv4"])
        self.assertFalse(wgc["agy_to_codex_uuidv4"])
        self.assertFalse(wgc["agy_to_claude_uuidv4"])
        self.assertFalse(wgc["codex_to_uuidv7"])
        self.assertTrue(wgc["bare_uuidv4_to_agy"])

    def test_macos_swift_window_probe_differential(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS Swift WindowProbe differential runs on darwin only")
        swiftc = shutil.which("swiftc")
        if not swiftc:
            if _is_ci():
                self.fail("swiftc must be available on macOS CI (silent skip forbidden)")
            self.skipTest("swiftc not available on this macOS host")

        with tempfile.TemporaryDirectory(prefix="avi-swift-vec-") as td:
            td_path = Path(td)
            driver_path = td_path / "main.swift"
            bin_path = td_path / "title_vectors_driver"
            mod_cache = td_path / "swift-module-cache"
            mod_cache.mkdir()
            driver_path.write_text(_SWIFT_DRIVER_SOURCE, encoding="utf-8")

            comp_rc, _comp_out, comp_err = _run_swiftc_in_process_group(
                [
                    swiftc,
                    "-Onone",
                    "-module-cache-path",
                    str(mod_cache),
                    str(SWIFT_WINDOW_PROBE_PATH),
                    str(driver_path),
                    "-o",
                    str(bin_path),
                ],
                timeout=60.0,
            )
            self.assertEqual(
                comp_rc,
                0,
                f"swiftc compile failed (rc={comp_rc}): stderr={comp_err!r}",
            )

            run_proc = subprocess.run(
                [str(bin_path), str(FIXTURE_PATH)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
            self.assertEqual(
                run_proc.returncode,
                0,
                f"Swift driver failed (rc={run_proc.returncode}): stderr={run_proc.stderr!r}",
            )
            actual = json.loads(run_proc.stdout)

        vec_by_id = {item["id"]: item for item in actual["vectors"]}
        self.assertEqual(len(vec_by_id), len(self.vectors))
        for v in self.vectors:
            vid = v["id"]
            got = vec_by_id[vid]
            with self.subTest(swift_vector=vid):
                self.assertEqual(got["token"], v["expected_session_tag"])
                self.assertEqual(got["is_windows_shell"], v["is_windows_shell"])
                self.assertEqual(got["stripped_host_tags"], v["stripped_host_tags"])
                self.assertEqual(got["normalized_drift"], v["normalized_drift"])

        pair_by_id = {item["id"]: item for item in actual["token_match_pairs"]}
        self.assertEqual(len(pair_by_id), len(self.pairs))
        for p in self.pairs:
            with self.subTest(swift_pair=p["id"]):
                self.assertEqual(pair_by_id[p["id"]]["match"], p["match"])

        equiv_by_id = {item["id"]: item for item in actual["token_equivalence_pairs"]}
        self.assertEqual(len(equiv_by_id), len(self.equiv_pairs))
        for p in self.equiv_pairs:
            with self.subTest(swift_equiv_pair=p["id"]):
                self.assertEqual(equiv_by_id[p["id"]]["equivalent"], p["equivalent"])

    def test_macos_ghostty_jxa_differential(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS Ghostty JXA differential runs on darwin only")
        osascript = shutil.which("osascript")
        if not osascript:
            if _is_ci():
                self.fail("osascript must be available on macOS CI (silent skip forbidden)")
            self.skipTest("osascript not available on this macOS host")

        jxa_script = _build_jxa_harness_script(platform_macos._GHOSTTY_INPUT_SCRIPT)
        with tempfile.TemporaryDirectory(prefix="avi-jxa-vec-") as td:
            jxa_path = Path(td) / "run_vectors.js"
            jxa_path.write_text(jxa_script, encoding="utf-8")
            proc = subprocess.run(
                [osascript, "-l", "JavaScript", str(jxa_path), str(FIXTURE_PATH)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Ghostty JXA differential failed (rc={proc.returncode}): stderr={proc.stderr!r}",
            )
            actual = json.loads(proc.stdout)

        vec_by_id = {item["id"]: item for item in actual["vectors"]}
        self.assertEqual(len(vec_by_id), len(self.vectors))
        for v in self.vectors:
            vid = v["id"]
            got = vec_by_id[vid]
            with self.subTest(jxa_vector=vid):
                self.assertEqual(got["token"], v["expected_session_tag"])
                self.assertEqual(got["stripped_host_tags"], v["stripped_host_tags"])

        pair_by_id = {item["id"]: item for item in actual["token_match_pairs"]}
        self.assertEqual(len(pair_by_id), len(self.pairs))
        for p in self.pairs:
            with self.subTest(jxa_pair=p["id"]):
                self.assertEqual(pair_by_id[p["id"]]["match"], p["match"])

        equiv_by_id = {item["id"]: item for item in actual["token_equivalence_pairs"]}
        self.assertEqual(len(equiv_by_id), len(self.equiv_pairs))
        for p in self.equiv_pairs:
            with self.subTest(jxa_equiv_pair=p["id"]):
                self.assertEqual(equiv_by_id[p["id"]]["equivalent"], p["equivalent"])

    def test_ci_forbids_silent_skip_when_windows_powershell_missing(self) -> None:
        for ci_env in (
            {"CI": "true", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
            {"CI": "false", "GITHUB_ACTIONS": "true", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
            {"CI": "", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": "1"},
        ):
            with self.subTest(ci_env=ci_env):
                with (
                    mock.patch.object(sys, "platform", "win32"),
                    mock.patch.dict(os.environ, ci_env, clear=False),
                    mock.patch(f"{__name__}._find_powershell_exe", return_value=None),
                ):
                    with self.assertRaisesRegex(AssertionError, "powershell.exe"):
                        self.test_windows_powershell_win_shim_differential()

        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.dict(
                os.environ,
                {"CI": "", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
                clear=False,
            ),
            mock.patch(f"{__name__}._find_powershell_exe", return_value=None),
        ):
            with self.assertRaises(unittest.SkipTest):
                self.test_windows_powershell_win_shim_differential()

    def test_ci_forbids_silent_skip_when_macos_swiftc_or_osascript_missing(self) -> None:
        for ci_env in (
            {"CI": "true", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
            {"CI": "false", "GITHUB_ACTIONS": "true", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
            {"CI": "", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": "yes"},
        ):
            with self.subTest(ci_env=ci_env):
                with (
                    mock.patch.object(sys, "platform", "darwin"),
                    mock.patch.dict(os.environ, ci_env, clear=False),
                    mock.patch.object(shutil, "which", return_value=None),
                ):
                    with self.assertRaisesRegex(AssertionError, "swiftc"):
                        self.test_macos_swift_window_probe_differential()
                    with self.assertRaisesRegex(AssertionError, "osascript"):
                        self.test_macos_ghostty_jxa_differential()

        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.dict(
                os.environ,
                {"CI": "", "GITHUB_ACTIONS": "", "AGENT_VOICE_INPUT_CI_NO_SKIP": ""},
                clear=False,
            ),
            mock.patch.object(shutil, "which", return_value=None),
        ):
            with self.assertRaises(unittest.SkipTest):
                self.test_macos_swift_window_probe_differential()
            with self.assertRaises(unittest.SkipTest):
                self.test_macos_ghostty_jxa_differential()


if __name__ == "__main__":
    unittest.main()
