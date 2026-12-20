#!/usr/bin/env python3
"""Cross-platform installed-wheel CLI & two-stage loopback smoke test (stdlib only)."""
from __future__ import annotations

import argparse, json, math, os, stat, struct, subprocess, sys, tempfile, threading, venv, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_SECRET = "sk-smoke-secret-value-9876543210abcdef"
_RAW_DRAFT = f"raw draft smoke {_SECRET}"
_REFINED_TEXT = f"Refined smoke output {_SECRET}."
_STRIP_KEYS = frozenset(("PYTHONPATH", "PYTHONOPTIMIZE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "OPENAI_BASE_URL", "OPENAI_API_BASE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))


def _chmod_tree(root: Path, *, writable: bool) -> None:
    if os.name != "posix" or not root.exists():
        return
    for cur, _dirs, files in os.walk(root, topdown=writable):
        cur_p = Path(cur)
        if writable:
            cur_p.chmod(cur_p.stat().st_mode | stat.S_IWUSR)
        for name in files:
            p = cur_p / name
            if not p.is_symlink():
                p.chmod((p.stat().st_mode | stat.S_IWUSR) if writable else (p.stat().st_mode & ~0o222))
        if not writable:
            cur_p.chmod(cur_p.stat().st_mode & ~0o222)


def _write_pcm16_wav(path: Path, *, seconds: float = 0.8, rate: int = 16000) -> None:
    n = int(rate * seconds)
    pcm = struct.pack(f"<{n}h", *(int(6000 * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(n)))
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, rate, n, "NONE", "not compressed"))
        wf.writeframes(pcm)


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str], ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    p = subprocess.run(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, check=False)
    if p.returncode not in ok_codes:
        raise AssertionError(f"cmd failed rc={p.returncode}: {cmd}\nstdout={p.stdout!r}\nstderr={p.stderr!r}")
    return p


def _start_fake_server() -> tuple[ThreadingHTTPServer, threading.Thread, list[str]]:
    hits: list[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            if self.headers.get("Authorization") != f"Bearer {_SECRET}":
                self.send_response(401); self.end_headers(); return
            if self.path.endswith("/audio/transcriptions"):
                hits.append("asr"); body = json.dumps({"text": _RAW_DRAFT}).encode("utf-8")
            elif self.path.endswith("/chat/completions"):
                hits.append("refiner"); body = json.dumps({"choices": [{"message": {"content": _REFINED_TEXT}}], "usage": {"prompt_tokens": 120, "prompt_tokens_details": {"cached_tokens": 96}}}).encode("utf-8")
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, hits


def smoke_wheel(whl_path: Path, *, venv_dir: Path | None = None) -> None:
    if not __debug__:
        raise RuntimeError("smoke_wheel.py must run without Python optimization (-O / PYTHONOPTIMIZE)")
    with tempfile.TemporaryDirectory(prefix="avi-wheel-smoke-") as td:
        work = Path(td).resolve()
        eff_venv = venv_dir.resolve() if venv_dir is not None else (work / "venv")
        venv.EnvBuilder(with_pip=True).create(eff_venv)
        is_win = sys.platform == "win32"
        venv_py = eff_venv / ("Scripts/python.exe" if is_win else "bin/python")
        venv_cli = eff_venv / ("Scripts/agent-voice-input.exe" if is_win else "bin/agent-voice-input")

        env = {k: v for k, v in os.environ.items() if k.upper() not in _STRIP_KEYS and not k.upper().startswith(("AGENT_VOICE_INPUT_", "PIP_", "API_KEY_", "APP_ID_")) and not k.upper().endswith(("_API_KEY", "_APP_ID"))}
        home_dir, cfg_dir, cache_dir, rt_dir = work / "home", work / "config", work / "cache", work / "run"
        avi_home = work / ("avi_home" if is_win else "中文家目录")
        for d in (home_dir, cfg_dir, cache_dir, rt_dir):
            d.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            rt_dir.chmod(0o700)
        env.update({"HOME": str(home_dir), "AGENT_VOICE_INPUT_HOME": str(avi_home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir), "XDG_CONFIG_HOME": str(cfg_dir), "XDG_CACHE_HOME": str(cache_dir), "XDG_RUNTIME_DIR": str(rt_dir), "PIP_DISABLE_PIP_VERSION_CHECK": "1", "OPENAI_API_KEY": _SECRET, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        if is_win:
            env.update({"USERPROFILE": str(home_dir), "LOCALAPPDATA": str(cache_dir)})

        _run([str(venv_py), "-m", "pip", "install", "--no-index", "--no-deps", "--force-reinstall", str(whl_path)], cwd=work, env=env)
        info = json.loads(_run([str(venv_py), "-c", "import agent_voice_input as a, json, pathlib; print(json.dumps({'pkg': str(pathlib.Path(a.__file__).resolve().parent), 'ver': a.__version__}))"], cwd=work, env=env).stdout)
        pkg_dir, pkg_ver = Path(info["pkg"]).resolve(), str(info["ver"])
        assert eff_venv in pkg_dir.parents, f"package not installed in venv: {pkg_dir}"
        try:
            _chmod_tree(pkg_dir, writable=False)
            assert not (os.name == "posix" and os.geteuid() != 0 and os.access(pkg_dir, os.W_OK)), f"expected read-only site-packages: {pkg_dir}"
            import_check = "import importlib, pathlib, pkgutil, sys, agent_voice_input as a\nv = pathlib.Path(sys.argv[1]).resolve()\np = pathlib.Path(a.__file__).resolve().parent\nmods = ['agent_voice_input'] + sorted(m.name for m in pkgutil.walk_packages(a.__path__, 'agent_voice_input.'))\nfor n in mods:\n  f = getattr(importlib.import_module(n), '__file__', None)\n  assert f and v in pathlib.Path(f).resolve().parents, (n, f)\nassert (p / 'win_shim.ps1').is_file() and list((p / 'win_shim').glob('*.cs')) and list((p / 'mac_shim').glob('*.swift'))\nprint(len(mods))"
            mod_count = int(_run([str(venv_py), "-c", import_check, str(eff_venv)], cwd=work, env=env).stdout.strip())
            _run([str(venv_cli), "--help"], cwd=work, env=env)
            assert pkg_ver in _run([str(venv_cli), "--version"], cwd=work, env=env).stdout
            _run([str(venv_cli), "init"], cwd=work, env=env)
            assert (avi_home / "config.toml").is_file(), f"init did not create isolated config under {avi_home}"
            assert json.loads(_run([str(venv_cli), "hotwords", "path", "--json"], cwd=work, env=env).stdout)["path"].endswith("personal.txt")
            _run([str(venv_cli), "hotwords", "add", "Codex", "--pin"], cwd=work, env=env)
            hw = json.loads(_run([str(venv_cli), "hotwords", "list", "--json"], cwd=work, env=env).stdout)
            assert "Codex" in hw["terms"] and any(e["term"] == "Codex" and e["pinned"] for e in hw["entries"])
            assert json.loads(_run([str(venv_cli), "status", "--json"], cwd=work, env=env, ok_codes=(0, 1)).stdout)["state"] == "stopped"
            srv, th, hits = _start_fake_server()
            try:
                wav_path, cfg_path = work / "smoke.wav", work / "smoke.toml"
                _write_pcm16_wav(wav_path)
                base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
                cfg_path.write_text(f'[asr]\nprovider = "openai"\nmodel = "gpt-transcribe"\nbase_url = "{base_url}"\n\n[refiner]\nprovider = "openai"\nmodel = "gpt-4o-mini"\napi = "chat-completions"\nbase_url = "{base_url}"\n\n[archive]\nsave_transcripts = true\n', encoding="utf-8")
                once_p = _run([str(venv_cli), "once", "--file", str(wav_path), "--dry-run", "--title", "smoke-test", "--config", str(cfg_path)], cwd=work, env=env)
            finally:
                srv.shutdown(); srv.server_close(); th.join(timeout=2.0)
            assert hits == ["asr", "refiner"], f"expected two-stage loopback hits, got {hits!r}"
            assert "Refined smoke output" in once_p.stdout and "raw draft smoke" not in once_p.stdout, once_p.stdout
            diag_raw = (rt_dir / "diag.jsonl").read_text(encoding="utf-8")
            diag_rec = json.loads([ln for ln in diag_raw.splitlines() if ln.strip()][-1])
            assert diag_rec["ok"] is True and diag_rec["refiner_provider"] == "openai" and not diag_rec.get("refiner_fallback") and diag_rec.get("dry_run") is True, diag_rec
            assert all(tok not in diag_raw for tok in (_SECRET, "raw draft smoke", "Refined smoke output")), "privacy leak in diag.jsonl"
            tr_raw = sorted((avi_home / "transcripts").glob("*.jsonl"))[-1].read_text(encoding="utf-8")
            tr_rec = json.loads([ln for ln in tr_raw.splitlines() if ln.strip()][-1])
            assert _SECRET not in tr_raw and "raw draft smoke" in tr_rec["draft"] and "Refined smoke output" in tr_rec["final"] and not tr_rec["refiner_fallback"] and len(tr_rec) == 16, tr_rec
            diag_cmd = _run([str(venv_cli), "diagnose", "--json", "--config", str(cfg_path)], cwd=work, env=env).stdout
            diag_json = json.loads(diag_cmd)
            recent = diag_json.get("recent_results") or []
            assert diag_json.get("version") == pkg_ver and "daemon" in diag_json and recent and recent[-1].get("id") == diag_rec.get("id") and recent[-1].get("refiner_provider") == "openai" and recent[-1].get("dry_run") is True, diag_json
            assert all(tok not in diag_cmd for tok in (_SECRET, "raw draft smoke", "Refined smoke output")), "privacy leak in diagnose --json"
            print(f"[ok] wheel smoke passed: version={pkg_ver} modules={mod_count} hits={hits} readonly_pkg={os.name == 'posix'}")
        finally:
            _chmod_tree(pkg_dir, writable=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Out-of-tree installed-wheel smoke test.")
    ap.add_argument("--wheel", type=Path, default=None); ap.add_argument("--dist-dir", type=Path, default=Path("dist")); ap.add_argument("--venv-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    whls = [args.wheel] if args.wheel is not None else sorted(args.dist_dir.glob("*.whl"))
    if len(whls) != 1 or not whls[0].is_file():
        raise SystemExit(f"error: expected 1 .whl, got {whls}")
    smoke_wheel(whls[0].resolve(), venv_dir=args.venv_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
