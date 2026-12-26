"""Offline unit tests for ``scripts/check_package.py``."""
from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "check_package.py"

_SPEC = importlib.util.spec_from_file_location("check_package", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
check_package = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_package)


def _create_minimal_repo(
    root: Path,
    *,
    pyproject_ver: str = "0.18.0",
    init_ver: str = "0.18.0",
    changelog: str | None = None,
    win_shim_bytes: bytes = b"# pure ascii\n",
    win_cs_bytes: bytes = b"namespace Avi {}\n",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "agent-voice-input"\nversion = "{pyproject_ver}"\n',
        encoding="utf-8",
    )
    if changelog is None:
        changelog = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            f"## [{pyproject_ver}] - 2026-11-27\n\n"
            "### Fixed\n- Hardened publish checks.\n\n"
            "## [0.17.0] - 2026-11-20\n\n- Previous release.\n"
        )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    for rel in (
        "LICENSE",
        "AGENTS.md",
        "ROADMAP.md",
        "README.md",
        "README.zh-CN.md",
        "SECURITY.md",
        "install.sh",
        "install.ps1",
        "uninstall.ps1",
        "config.example.toml",
        "config.example.env",
        "bin/agent-voice-input",
        "docs/architecture/context-routing.md",
        "scripts/check_coverage.py",
        "scripts/check_package.py",
        "tests/_win_test_helpers.py",
        "tests/fixtures/title_contract_vectors.json",
        "integrations/powershell/session-hook.ps1",
        "integrations/powershell/voice-prompt.ps1",
        "integrations/remote/remote-title-hook.sh",
        ".github/workflows/ci.yml",
        ".github/workflows/publish.yml",
    ):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"placeholder {rel}\n", encoding="utf-8")

    pkg = root / "src" / "agent_voice_input"
    (pkg / "win_shim").mkdir(parents=True, exist_ok=True)
    (pkg / "mac_shim").mkdir(parents=True, exist_ok=True)
    for mod in (
        "_entry.py",
        "cli.py",
        "daemon.py",
        "prompts.py",
        "app_scope.py",
        "http_transport.py",
        "llm_common.py",
        "platform_common.py",
        "platform_windows.py",
        "workspace_ctx.py",
        "_remote_probe.py",
        "remote_ssh.py",
    ):
        (pkg / mod).write_text("# mod\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(f'__version__ = "{init_ver}"\n', encoding="utf-8")
    (pkg / "win_shim.ps1").write_bytes(win_shim_bytes)
    (pkg / "win_shim" / "NativeBridge.cs").write_bytes(win_cs_bytes)
    (pkg / "mac_shim" / "BridgeMain.swift").write_text("// swift\n", encoding="utf-8")


def _build_fake_dists(
    repo: Path,
    dist_dir: Path,
    *,
    version: str = "0.18.0",
    wheel_version: str | None = None,
    sdist_version: str | None = None,
    wheel_metadata: str | None = None,
    extra_wheel_files: dict[str, bytes] | None = None,
    extra_sdist_files: dict[str, bytes] | None = None,
    omit_wheel_files: set[str] | None = None,
    omit_sdist_files: set[str] | None = None,
) -> None:
    dist_dir.mkdir(parents=True, exist_ok=True)
    w_ver = wheel_version or version
    s_ver = sdist_version or version
    omit_w = omit_wheel_files or set()
    omit_s = omit_sdist_files or set()

    pkg = repo / "src" / "agent_voice_input"
    whl_path = dist_dir / f"agent_voice_input-{w_ver}-py3-none-any.whl"
    with zipfile.ZipFile(whl_path, "w") as zf:
        for p in sorted(pkg.rglob("*")):
            if not p.is_file():
                continue
            arc = f"agent_voice_input/{p.relative_to(pkg).as_posix()}"
            if arc in omit_w:
                continue
            zf.writestr(arc, p.read_bytes())
        dist_info = f"agent_voice_input-{w_ver}.dist-info"
        meta_text = (
            wheel_metadata
            if wheel_metadata is not None
            else (
                "Metadata-Version: 2.1\n"
                "Name: agent-voice-input\n"
                f"Version: {w_ver}\n"
                "Requires-Python: >=3.10\n"
            )
        )
        zf.writestr(f"{dist_info}/METADATA", meta_text)
        zf.writestr(
            f"{dist_info}/entry_points.txt",
            "[console_scripts]\nagent-voice-input = agent_voice_input._entry:main\n",
        )
        main_license_arc = f"{dist_info}/licenses/LICENSE"
        if main_license_arc not in omit_w:
            zf.writestr(main_license_arc, "Apache-2.0\n")
        for arc, data in (extra_wheel_files or {}).items():
            zf.writestr(arc, data)

    sdist_path = dist_dir / f"agent_voice_input-{s_ver}.tar.gz"
    top = f"agent_voice_input-{s_ver}"
    with tarfile.open(sdist_path, "w:gz") as tf:
        def _add_bytes(rel: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name=f"{top}/{rel.lstrip('/')}")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

        for p in sorted(repo.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(repo).as_posix()
            if rel.startswith("dist/") or f"/{rel}" in omit_s or rel in omit_s:
                continue
            _add_bytes(rel, p.read_bytes())
        _add_bytes("PKG-INFO", f"Metadata-Version: 2.1\nName: agent-voice-input\nVersion: {s_ver}\n".encode("utf-8"))
        for rel, data in (extra_sdist_files or {}).items():
            _add_bytes(rel, data)


class CheckPackageTests(unittest.TestCase):
    def test_real_repo_version_sync_and_ascii_pass(self) -> None:
        ver = check_package.check_version_sync(_REPO_ROOT)
        self.assertTrue(ver)
        with mock.patch.object(check_package, "tomllib", None):
            self.assertEqual(
                check_package.parse_pyproject_version(_REPO_ROOT / "pyproject.toml"),
                ver,
            )
        checked = check_package.check_source_win_shim_ascii(_REPO_ROOT)
        self.assertIn("src/agent_voice_input/win_shim.ps1", checked)
        self.assertIn("install.ps1", checked)
        self.assertIn("uninstall.ps1", checked)
        self.assertIn("integrations/powershell/voice-prompt.ps1", checked)
        self.assertTrue(any(p.endswith(".cs") for p in checked))

    def test_release_tag_validation_and_notes_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _create_minimal_repo(repo, pyproject_ver="0.18.0", init_ver="0.18.0")
            notes_out = repo / "out" / "notes.md"
            ver, notes = check_package.check_release_tag(
                repo, "v0.18.0", write_notes=notes_out
            )
            self.assertEqual(ver, "0.18.0")
            self.assertIn("Hardened publish checks.", notes)
            self.assertNotIn("Previous release.", notes)
            self.assertEqual(notes_out.read_text(encoding="utf-8"), notes)

    def test_release_tag_mismatch_and_changelog_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _create_minimal_repo(repo, pyproject_ver="0.18.0", init_ver="0.18.0")

            # Missing leading 'v' and non-strict SemVer tags (2-part, leading zero, prerelease suffix)
            for bad_tag in ("0.18.0", "v0.18", "v0.018.0", "v0.18.0rc1", "v0.18.0-beta.1"):
                with self.subTest(bad_tag=bad_tag), self.assertRaisesRegex(
                    check_package.PackageCheckError, r"strict SemVer 'vX\.Y\.Z'"
                ):
                    check_package.check_release_tag(repo, bad_tag)

            # Tag does not match pyproject.toml / __init__.py
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_release_tag(repo, "v0.19.0")

            # pyproject.toml vs __init__.py drift
            (repo / "src" / "agent_voice_input" / "__init__.py").write_text(
                '__version__ = "0.17.0"\n', encoding="utf-8"
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_version_sync(repo)
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_release_tag(repo, "v0.18.0")

            # Restore __version__, break CHANGELOG (missing section and empty section)
            (repo / "src" / "agent_voice_input" / "__init__.py").write_text(
                '__version__ = "0.18.0"\n', encoding="utf-8"
            )
            (repo / "CHANGELOG.md").write_text(
                "# Changelog\n\n## [Unreleased]\n\n## [0.17.0]\n- Old\n",
                encoding="utf-8",
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_release_tag(repo, "v0.18.0")

            (repo / "CHANGELOG.md").write_text(
                "# Changelog\n\n## [0.18.0] - 2026-11-27\n\n## [0.17.0]\n- Old\n",
                encoding="utf-8",
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_release_tag(repo, "v0.18.0")

    def test_win_shim_ascii_rejects_bom_and_non_ascii(self) -> None:
        with self.assertRaises(check_package.PackageCheckError):
            check_package.validate_ascii_bytes(b"\xef\xbb\xbfascii", "win_shim.ps1")
        with self.assertRaises(check_package.PackageCheckError):
            check_package.validate_ascii_bytes("中文".encode("utf-8"), "NativeBridge.cs")
        check_package.validate_ascii_bytes(b"pure 7-bit ascii\r\n", "ok.cs")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _create_minimal_repo(repo)
            (repo / "install.ps1").write_bytes(b"\xef\xbb\xbf# bom\n")
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_source_win_shim_ascii(repo)
            (repo / "install.ps1").write_bytes(b"# ascii\n")
            (repo / "uninstall.ps1").write_bytes("# 中文\n".encode("utf-8"))
            with self.assertRaises(check_package.PackageCheckError):
                check_package.check_source_win_shim_ascii(repo)

    def test_verify_distributions_valid_and_negative_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo, pyproject_ver="0.18.0", init_ver="0.18.0")
            _build_fake_dists(repo, dist, version="0.18.0")

            summary = check_package.verify_distributions(
                repo, dist, expected_version="0.18.0"
            )
            self.assertEqual(summary["wheel_version"], "0.18.0")
            self.assertEqual(summary["sdist_version"], "0.18.0")

            # CLI exit 0 on happy path
            rc = check_package.main(
                [
                    "--repo-root",
                    str(repo),
                    "--dist-dir",
                    str(dist),
                    "--check-release-tag",
                    "v0.18.0",
                ]
            )
            self.assertEqual(rc, 0)

        # Reject sdist missing shared title contract test vectors
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                omit_sdist_files={"tests/fixtures/title_contract_vectors.json"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("tests/fixtures/title_contract_vectors.json", str(ctx.exception))

        # Reject scripts/check_package.py leaked into wheel
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_wheel_files={"scripts/check_package.py": b"print(1)\n"},
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")

        # Reject .agents/ leaked into sdist
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_sdist_files={".agents/memory/MEMORY.md": b"private\n"},
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")

        # Reject gitignored docs/benchmarks/ leaked into sdist (or wheel),
        # while allowing a clean sdist when docs/benchmarks/ exists locally in repo_root
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_sdist_files={"docs/benchmarks/foo.md": b"# local bench\n"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("docs/benchmarks/foo.md", str(ctx.exception))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_wheel_files={"docs/benchmarks/foo.md": b"# local bench\n"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("docs/benchmarks/foo.md", str(ctx.exception))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            bench_dir = repo / "docs" / "benchmarks"
            bench_dir.mkdir(parents=True, exist_ok=True)
            (bench_dir / "local-note.md").write_text("# local only\n", encoding="utf-8")
            (repo / "docs" / "benchmarks-summary.md").write_text("# public doc\n", encoding="utf-8")
            _build_fake_dists(
                repo,
                dist,
                omit_sdist_files={"docs/benchmarks/local-note.md"},
            )
            summary = check_package.verify_distributions(
                repo, dist, expected_version="0.18.0"
            )
            self.assertEqual(summary["sdist_version"], "0.18.0")

        # Reject promotional media assets under docs/ leaked into sdist or wheel,
        # while allowing clean builds when docs/assets/ exists locally in repo_root
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_sdist_files={"docs/assets/hero.png": b"\x89PNG\r\n"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("docs/assets/hero.png", str(ctx.exception))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                extra_sdist_files={"docs/demo.mp4": b"ftypmp42"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("docs/demo.mp4", str(ctx.exception))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            assets_dir = repo / "docs" / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            (assets_dir / "hero.png").write_bytes(b"\x89PNG\r\n")
            (assets_dir / "README.md").write_text("# media notes\n", encoding="utf-8")
            _build_fake_dists(
                repo,
                dist,
                omit_sdist_files={"docs/assets/hero.png", "docs/assets/README.md"},
            )
            summary = check_package.verify_distributions(
                repo, dist, expected_version="0.18.0"
            )
            self.assertEqual(summary["sdist_version"], "0.18.0")

        # Reject non-ASCII inside wheel win_shim.ps1
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo)
            _build_fake_dists(
                repo,
                dist,
                omit_wheel_files={"agent_voice_input/win_shim.ps1"},
                extra_wheel_files={"agent_voice_input/win_shim.ps1": "# \xe4\xb8\xad\n".encode("latin1")},
            )
            with self.assertRaises(check_package.PackageCheckError):
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")

        # Reject wheel missing main project .dist-info/licenses/LICENSE even when vendored LICENSE files exist
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo, pyproject_ver="0.18.0", init_ver="0.18.0")
            vendor_pkg = repo / "src" / "agent_voice_input" / "_vendor" / "py_zerokit"
            (vendor_pkg / "_tomli").mkdir(parents=True, exist_ok=True)
            (vendor_pkg / "LICENSE").write_text("MIT\n", encoding="utf-8")
            (vendor_pkg / "_tomli" / "LICENSE").write_text("MIT\n", encoding="utf-8")
            _build_fake_dists(
                repo,
                dist,
                version="0.18.0",
                omit_wheel_files={"agent_voice_input-0.18.0.dist-info/licenses/LICENSE"},
            )
            with self.assertRaises(check_package.PackageCheckError) as ctx:
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")
            self.assertIn("LICENSE", str(ctx.exception))

        # Reject wheel version mismatch
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            dist = Path(td) / "dist"
            _create_minimal_repo(repo, pyproject_ver="0.18.0", init_ver="0.18.0")
            _build_fake_dists(repo, dist, version="0.18.0", wheel_version="0.17.0")
            with self.assertRaises(check_package.PackageCheckError):
                check_package.verify_distributions(repo, dist, expected_version="0.18.0")

        # Reject invalid wheel METADATA (wrong Name, missing/wrong Requires-Python, third-party Requires-Dist)
        for label, bad_meta, needle in (
            (
                "wrong-name",
                "Metadata-Version: 2.1\nName: wrong-pkg\nVersion: 0.18.0\nRequires-Python: >=3.10\n",
                "Name",
            ),
            (
                "missing-requires-python",
                "Metadata-Version: 2.1\nName: agent-voice-input\nVersion: 0.18.0\n",
                "Requires-Python",
            ),
            (
                "wrong-requires-python",
                "Metadata-Version: 2.1\nName: agent-voice-input\nVersion: 0.18.0\nRequires-Python: >=3.12\n",
                "Requires-Python",
            ),
            (
                "third-party-dep",
                "Metadata-Version: 2.1\nName: agent-voice-input\nVersion: 0.18.0\nRequires-Python: >=3.10\nRequires-Dist: requests>=2.0\n",
                "Requires-Dist",
            ),
            (
                "folded-third-party-dep",
                "Metadata-Version: 2.1\nName: agent-voice-input\nVersion: 0.18.0\nRequires-Python: >=3.10\nRequires-Dist:\n requests>=2.0\n",
                "Requires-Dist",
            ),
            (
                "duplicate-name",
                "Metadata-Version: 2.1\nName: agent-voice-input\nName: other-pkg\nVersion: 0.18.0\nRequires-Python: >=3.10\n",
                "Name",
            ),
        ):
            with self.subTest(meta_case=label), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                dist = Path(td) / "dist"
                _create_minimal_repo(repo)
                _build_fake_dists(repo, dist, wheel_metadata=bad_meta)
                with self.assertRaises(check_package.PackageCheckError) as ctx:
                    check_package.verify_distributions(repo, dist, expected_version="0.18.0")
                self.assertIn(needle, str(ctx.exception))

        # Reject .jsonl and .log runtime artifacts in wheel or sdist
        for bad_rel in ("agent_voice_input/diag.jsonl", "agent_voice_input/daemon.log"):
            with self.subTest(wheel_junk=bad_rel), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                dist = Path(td) / "dist"
                _create_minimal_repo(repo)
                _build_fake_dists(repo, dist, extra_wheel_files={bad_rel: b"leak\n"})
                with self.assertRaises(check_package.PackageCheckError) as ctx:
                    check_package.verify_distributions(repo, dist, expected_version="0.18.0")
                self.assertIn(bad_rel, str(ctx.exception))
        for bad_rel in ("diag.jsonl", "daemon.log"):
            with self.subTest(sdist_junk=bad_rel), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                dist = Path(td) / "dist"
                _create_minimal_repo(repo)
                _build_fake_dists(repo, dist, extra_sdist_files={bad_rel: b"leak\n"})
                with self.assertRaises(check_package.PackageCheckError) as ctx:
                    check_package.verify_distributions(repo, dist, expected_version="0.18.0")
                self.assertIn(bad_rel, str(ctx.exception))

    def test_run_twine_check_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td)
            (dist / "a.whl").write_bytes(b"whl")
            (dist / "a.tar.gz").write_bytes(b"tar")
            ok_proc = mock.Mock(returncode=0, stdout="Checking dist: PASSED\n", stderr="")
            with mock.patch.object(check_package.subprocess, "run", return_value=ok_proc) as m_run:
                out = check_package.run_twine_check(dist)
            self.assertIn("PASSED", out)
            cmd = m_run.call_args.args[0]
            self.assertEqual(cmd[1:4], ["-m", "twine", "check"])

            bad_proc = mock.Mock(returncode=1, stdout="", stderr="README syntax error")
            with mock.patch.object(check_package.subprocess, "run", return_value=bad_proc):
                with self.assertRaises(check_package.PackageCheckError):
                    check_package.run_twine_check(dist)


class TestWindowsCiRunnerPerModuleGate(unittest.TestCase):
    @staticmethod
    def _load_runner_module():
        import sys

        script = _REPO_ROOT / "scripts" / "run_windows_ci_tests.py"
        mod_name = "run_windows_ci_tests_under_test"
        spec = importlib.util.spec_from_file_location(mod_name, script)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        prev = sys.modules.get(mod_name)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        finally:
            if prev is None:
                sys.modules.pop(mod_name, None)
            else:
                sys.modules[mod_name] = prev
        return mod

    def test_per_module_zero_exec_and_failure_gates(self) -> None:
        import sys
        import types

        runner_mod = self._load_runner_module()
        mods = runner_mod.WINDOWS_CI_TEST_MODULES
        self.assertGreater(len(mods), 0)
        self.assertEqual(len(set(mods)), len(mods))
        for m in mods:
            self.assertTrue(m.startswith("tests."), m)
            mod_file = _REPO_ROOT / "tests" / f"{m.split('.', 1)[1]}.py"
            self.assertTrue(mod_file.is_file(), f"missing Windows CI test module file: {mod_file}")
        win_test_mods = {
            f"tests.{p.stem}"
            for p in sorted((_REPO_ROOT / "tests").glob("test_windows_*.py"))
            if p.is_file()
        }
        self.assertTrue(win_test_mods, "expected at least one tests/test_windows_*.py module")
        self.assertTrue(
            win_test_mods.issubset(set(mods)),
            f"tests/test_windows_*.py missing from WINDOWS_CI_TEST_MODULES: {sorted(win_test_mods - set(mods))}",
        )

        class _OkCase(unittest.TestCase):
            def test_pass(self) -> None:
                self.assertTrue(True)

        class _AllSkippedDecoCase(unittest.TestCase):
            @unittest.skip("all skipped via decorator")
            def test_skipped(self) -> None:
                self.fail("unreachable")

        class _AllSkippedSetupClassCase(unittest.TestCase):
            @classmethod
            def setUpClass(cls) -> None:
                raise unittest.SkipTest("all skipped via setUpClass")

            def test_one(self) -> None:
                self.fail("unreachable")

            def test_two(self) -> None:
                self.fail("unreachable")

        class _AllSkippedSetupModuleCase(unittest.TestCase):
            def test_mod_skip(self) -> None:
                self.fail("unreachable")

        class _SubtestAllSkippedCase(unittest.TestCase):
            def test_subtests_all_skip(self) -> None:
                for i in (1, 2):
                    with self.subTest(i=i):
                        self.skipTest(f"skip {i}")

        class _SubtestMixedPassSkipCase(unittest.TestCase):
            def test_subtest_mixed(self) -> None:
                with self.subTest(case="pass"):
                    self.assertTrue(True)
                with self.subTest(case="skip"):
                    self.skipTest("partial skip")

        class _SubtestFailCase(unittest.TestCase):
            def test_subtest_fail(self) -> None:
                with self.subTest(case="fail"):
                    self.fail("subtest boom")

        class _SubtestErrCase(unittest.TestCase):
            def test_subtest_err(self) -> None:
                with self.subTest(case="err"):
                    raise RuntimeError("subtest runtime boom")

        class _FailAndTearDownErrCase(unittest.TestCase):
            def tearDown(self) -> None:
                raise RuntimeError("teardown boom")

            def test_fail_then_teardown_err(self) -> None:
                self.fail("body boom")

        class _FailCase(unittest.TestCase):
            def test_boom(self) -> None:
                self.fail("expected failure")

        class _MixedPassAndTwoSkipsCase(unittest.TestCase):
            def test_ok(self) -> None:
                self.assertTrue(True)

            @unittest.skip("skip one")
            def test_skip_one(self) -> None:
                self.fail("unreachable")

            @unittest.skip("skip two")
            def test_skip_two(self) -> None:
                self.fail("unreachable")

        class _WholeClassSkippedWithMultiTests(unittest.TestCase):
            @classmethod
            def setUpClass(cls) -> None:
                raise unittest.SkipTest("whole class skipped via setUpClass")

            def test_skipped_a(self) -> None:
                self.fail("unreachable")

            def test_skipped_b(self) -> None:
                self.fail("unreachable")

            def test_skipped_c(self) -> None:
                self.fail("unreachable")

            def test_skipped_d(self) -> None:
                self.fail("unreachable")

        fake_mods: dict[str, types.ModuleType] = {}
        for name, cls in (
            ("_avi_fake_win_ci_ok", _OkCase),
            ("_avi_fake_win_ci_skip_deco", _AllSkippedDecoCase),
            ("_avi_fake_win_ci_skip_cls", _AllSkippedSetupClassCase),
            ("_avi_fake_win_ci_skip_mod", _AllSkippedSetupModuleCase),
            ("_avi_fake_win_ci_sub_all_skip", _SubtestAllSkippedCase),
            ("_avi_fake_win_ci_sub_mixed", _SubtestMixedPassSkipCase),
            ("_avi_fake_win_ci_sub_fail", _SubtestFailCase),
            ("_avi_fake_win_ci_sub_err", _SubtestErrCase),
            ("_avi_fake_win_ci_fail_td", _FailAndTearDownErrCase),
            ("_avi_fake_win_ci_empty", None),
            ("_avi_fake_win_ci_fail", _FailCase),
            ("_avi_fake_win_ci_two_skips", _MixedPassAndTwoSkipsCase),
        ):
            m = types.ModuleType(name)
            if cls is not None:
                if name == "_avi_fake_win_ci_skip_mod":
                    cls = type(
                        cls.__name__,
                        (cls,),
                        {"__module__": name},
                    )
                setattr(m, cls.__name__, cls)
            if name == "_avi_fake_win_ci_skip_mod":
                def _skip_module() -> None:
                    raise unittest.SkipTest("all skipped via setUpModule")

                setattr(m, "setUpModule", _skip_module)
            fake_mods[name] = m

        # Multi-class module: one normal passing class + one class skipped wholesale in setUpClass (4 tests)
        m_partial_cls = types.ModuleType("_avi_fake_win_ci_partial_setupclass_skip")
        setattr(m_partial_cls, "_OkCase", _OkCase)
        setattr(m_partial_cls, "_WholeClassSkippedWithMultiTests", _WholeClassSkippedWithMultiTests)
        fake_mods["_avi_fake_win_ci_partial_setupclass_skip"] = m_partial_cls

        with mock.patch.dict(sys.modules, fake_mods):
            # 1. Passing module -> rc=0, [OK]
            out_ok, err_ok, runner_ok = io.StringIO(), io.StringIO(), io.StringIO()
            rc_ok, reps_ok = runner_mod.run_modules(
                ["_avi_fake_win_ci_ok"], verbosity=0, stream=runner_ok, out=out_ok, err=err_ok
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual([r.status for r in reps_ok], ["OK"])
            self.assertIn(
                "[OK] _avi_fake_win_ci_ok: discovered=1 ran=1 executed=1 skipped=0 effective_skipped=0",
                out_ok.getvalue(),
            )

            # 2. Full-module skip (decorator, setUpClass, setUpModule, all-skipped subTests, or empty) -> rc=2, executed=0, [ZERO-EXEC]
            for bad_name in (
                "_avi_fake_win_ci_skip_deco",
                "_avi_fake_win_ci_skip_cls",
                "_avi_fake_win_ci_skip_mod",
                "_avi_fake_win_ci_sub_all_skip",
                "_avi_fake_win_ci_empty",
            ):
                out_z, err_z, runner_z = io.StringIO(), io.StringIO(), io.StringIO()
                rc_z, reps_z = runner_mod.run_modules(
                    ["_avi_fake_win_ci_ok", bad_name], verbosity=0, stream=runner_z, out=out_z, err=err_z
                )
                self.assertEqual(rc_z, 2, (bad_name, out_z.getvalue(), err_z.getvalue()))
                self.assertEqual([r.status for r in reps_z], ["OK", "ZERO-EXEC"], bad_name)
                self.assertEqual(reps_z[1].executed, 0, bad_name)
                self.assertIn(f"[ZERO-EXEC] {bad_name}:", out_z.getvalue())
                self.assertIn(bad_name, err_z.getvalue())

            # 3. Partial subTest (1 pass + 1 skip) within explicit cap -> rc=0, executed=1, [OK] (no false ZERO-EXEC)
            out_m, err_m, runner_m = io.StringIO(), io.StringIO(), io.StringIO()
            rc_m, reps_m = runner_mod.run_modules(
                ["_avi_fake_win_ci_sub_mixed"],
                verbosity=0,
                stream=runner_m,
                out=out_m,
                err=err_m,
                max_skipped_by_module={"_avi_fake_win_ci_sub_mixed": 1},
            )
            self.assertEqual(rc_m, 0, (out_m.getvalue(), err_m.getvalue()))
            self.assertEqual([r.status for r in reps_m], ["OK"])
            self.assertEqual(reps_m[0].executed, 1)
            self.assertEqual(reps_m[0].skipped, 1)
            self.assertEqual(reps_m[0].effective_skipped, 1)

            # 3b. Per-module skip ceiling exceeded (default cap 0 or explicit non-zero cap exceeded) -> rc=3, [SKIP-EXCEEDED]
            out_se0, err_se0, runner_se0 = io.StringIO(), io.StringIO(), io.StringIO()
            rc_se0, reps_se0 = runner_mod.run_modules(
                ["_avi_fake_win_ci_sub_mixed"],
                verbosity=0,
                stream=runner_se0,
                out=out_se0,
                err=err_se0,
            )
            self.assertEqual(rc_se0, 3, (out_se0.getvalue(), err_se0.getvalue()))
            self.assertEqual([r.status for r in reps_se0], ["SKIP-EXCEEDED"])
            self.assertEqual(reps_se0[0].executed, 1)
            self.assertEqual(reps_se0[0].skipped, 1)
            self.assertEqual(reps_se0[0].effective_skipped, 1)
            self.assertEqual(reps_se0[0].max_skipped, 0)
            self.assertIn("[SKIP-EXCEEDED] _avi_fake_win_ci_sub_mixed:", out_se0.getvalue())
            self.assertIn("skip ceiling exceeded", err_se0.getvalue())
            self.assertIn("_avi_fake_win_ci_sub_mixed (1 > 0)", err_se0.getvalue())

            out_se1, err_se1, runner_se1 = io.StringIO(), io.StringIO(), io.StringIO()
            rc_se1, reps_se1 = runner_mod.run_modules(
                ["_avi_fake_win_ci_two_skips"],
                verbosity=0,
                stream=runner_se1,
                out=out_se1,
                err=err_se1,
                max_skipped_by_module={"_avi_fake_win_ci_two_skips": 1},
            )
            self.assertEqual(rc_se1, 3, (out_se1.getvalue(), err_se1.getvalue()))
            self.assertEqual([r.status for r in reps_se1], ["SKIP-EXCEEDED"])
            self.assertEqual(reps_se1[0].discovered, 3)
            self.assertEqual(reps_se1[0].ran, 3)
            self.assertEqual(reps_se1[0].executed, 1)
            self.assertEqual(reps_se1[0].skipped, 2)
            self.assertEqual(reps_se1[0].effective_skipped, 2)
            self.assertIn("_avi_fake_win_ci_two_skips (2 > 1)", err_se1.getvalue())

            # 3c. Multi-class module where one class passes and another skips wholesale in setUpClass:
            # raw result.skipped is only 1, while ran=1 < discovered=5 and effective_skipped=4.
            # MUST fail with rc=3 [SKIP-EXCEEDED] even when cap >= raw skipped (2) or cap >= effective_skipped (10).
            for cap in (2, 10):
                with self.subTest(partial_setupclass_cap=cap):
                    out_ps, err_ps, runner_ps = io.StringIO(), io.StringIO(), io.StringIO()
                    rc_ps, reps_ps = runner_mod.run_modules(
                        ["_avi_fake_win_ci_partial_setupclass_skip"],
                        verbosity=0,
                        stream=runner_ps,
                        out=out_ps,
                        err=err_ps,
                        max_skipped_by_module={"_avi_fake_win_ci_partial_setupclass_skip": cap},
                    )
                    self.assertEqual(rc_ps, 3, (out_ps.getvalue(), err_ps.getvalue()))
                    self.assertEqual([r.status for r in reps_ps], ["SKIP-EXCEEDED"])
                    self.assertEqual(reps_ps[0].discovered, 5)
                    self.assertEqual(reps_ps[0].ran, 1)
                    self.assertEqual(reps_ps[0].executed, 1)
                    self.assertEqual(reps_ps[0].skipped, 1)
                    self.assertEqual(reps_ps[0].effective_skipped, 4)
                    self.assertIn(
                        "[SKIP-EXCEEDED] _avi_fake_win_ci_partial_setupclass_skip: "
                        f"discovered=5 ran=1 executed=1 skipped=1 effective_skipped=4 max_skipped={cap}",
                        out_ps.getvalue(),
                    )
                    self.assertIn("ran=1 < discovered=5", err_ps.getvalue())

            # 4. subTest assertion failure -> rc=1, executed=1, failures=1, [FAIL]
            out_sf, err_sf, runner_sf = io.StringIO(), io.StringIO(), io.StringIO()
            rc_sf, reps_sf = runner_mod.run_modules(
                ["_avi_fake_win_ci_sub_fail"], verbosity=0, stream=runner_sf, out=out_sf, err=err_sf
            )
            self.assertEqual(rc_sf, 1)
            self.assertEqual([r.status for r in reps_sf], ["FAIL"])
            self.assertEqual(reps_sf[0].executed, 1)
            self.assertEqual(reps_sf[0].failures, 1)

            # 4b. subTest runtime exception -> rc=1, executed=1, errors=1, [FAIL]
            out_se, err_se, runner_se = io.StringIO(), io.StringIO(), io.StringIO()
            rc_se, reps_se = runner_mod.run_modules(
                ["_avi_fake_win_ci_sub_err"], verbosity=0, stream=runner_se, out=out_se, err=err_se
            )
            self.assertEqual(rc_se, 1)
            self.assertEqual([r.status for r in reps_se], ["FAIL"])
            self.assertEqual(reps_se[0].executed, 1)
            self.assertEqual(reps_se[0].errors, 1)

            # 5. Test failure + tearDown error -> rc=1, executed=1 (deduplicated, never 2), failures=1, errors=1
            out_td, err_td, runner_td = io.StringIO(), io.StringIO(), io.StringIO()
            rc_td, reps_td = runner_mod.run_modules(
                ["_avi_fake_win_ci_fail_td"], verbosity=0, stream=runner_td, out=out_td, err=err_td
            )
            self.assertEqual(rc_td, 1)
            self.assertEqual([r.status for r in reps_td], ["FAIL"])
            self.assertEqual(reps_td[0].executed, 1)
            self.assertEqual(reps_td[0].failures, 1)
            self.assertEqual(reps_td[0].errors, 1)

            # 6. Regular failing module -> rc=1, [FAIL]
            out_f, err_f, runner_f = io.StringIO(), io.StringIO(), io.StringIO()
            rc_f, reps_f = runner_mod.run_modules(
                ["_avi_fake_win_ci_fail"], verbosity=0, stream=runner_f, out=out_f, err=err_f
            )
            self.assertEqual(rc_f, 1)
            self.assertEqual([r.status for r in reps_f], ["FAIL"])
            self.assertIn("[FAIL] _avi_fake_win_ci_fail:", out_f.getvalue())


if __name__ == "__main__":
    unittest.main()
