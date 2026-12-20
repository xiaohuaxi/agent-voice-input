# Verification, Coverage & CI Policy

Offline unit tests, tiered coverage gates, mock boundaries, cross-platform live verification, and GitHub Actions workflows for `agent-voice-input` contributors and coding agents.

> Note: `.agents/skills/voice-eval/` scripts referenced below exist only in a repository development checkout and are excluded from published source distributions.

## 1. Offline Unit Tests

- **Targeted debugging run** (fast feedback with strict `ResourceWarning`):
  ```bash
  PYTHONPATH=src python3 -W error::ResourceWarning -m unittest tests/test_<name>.py -v
  ```
- **Pre-commit full parallel gate** (required even for small edits):
  ```bash
  python3 scripts/check_coverage.py --require-branch
  ```
  - Typical wall time: `~40–50s` with default parallelism (`-j min(CPU, 4)`), running the full offline suite under `-W error::ResourceWarning` while validating tiered statement and branch coverage.
  - Do not run a full `unittest discover` immediately before `scripts/check_coverage.py` (avoids duplicating the entire suite).
- **Environments without `coverage` installed**:
  - Pure stdlib parallel test run (no coverage measurement, `~40s`): `python3 scripts/check_coverage.py --no-coverage`
  - Stdlib line-coverage quick check (statement only, no branch gate): `python3 scripts/check_coverage.py --stdlib-trace`
- **Serial reproduction for debugging**: append `-j 1` to any `check_coverage.py` invocation.
- **Test isolation**: `tests/` must remain offline and re-entrant—no external network access (local loopback test servers are allowed), and no reads/writes to real host user directories (`~/.agent-voice-input`, `~/.cache`, `$XDG_RUNTIME_DIR`, etc.).

## 2. Tiered Coverage Gate & Mock Policy

Authoritative module tiers, default worker count (`DEFAULT_JOBS = min(CPU, 4)`), and exact numeric thresholds live in `scripts/check_coverage.py` (`TIER_1_MODULES`, `TIER_2_MODULES`, `TIER_3_MODULES`). Adding, renaming, or deleting any `src/agent_voice_input/*.py` module requires updating the tier table in `scripts/check_coverage.py` (and syncing the Tier 1 list in `AGENTS.md`, enforced by `tests/test_architecture_contracts.py`).

### Thresholds (`--require-branch` computes independent pure statement & pure branch metrics)

| Tier | Scope | Pure Statement | Pure Branch |
| --- | --- | ---: | ---: |
| Tier 1 (pure deterministic core) | Each module individually AND Tier 1 aggregate | `>= 95%` | `>= 90%` |
| Tier 2 (concurrency & local I/O) | Tier 2 aggregate | `>= 85%` | `>= 74%` |
| Package total (incl. Tier 3 bridges & cloud providers) | Full package aggregate | `>= 85%` | `>= 74%` |

Tier 3 modules have no standalone per-module minimum; they contribute to the package total.

### Scenario Tests, Valuable Mocks & Coverage Exclusions

- **Primary paths**: cover real workflows with real business inputs, temporary directories, and local loopback HTTP servers.
- **Valuable mocks (write normally)**:
  - Isolating cross-OS native bridges or external host subprocesses.
  - Fault injection that verifies real state transitions, fallback recovery, `failed/` audio staging, or atomic writes leaving existing files intact—for example simulated disk-full `ENOSPC`, subprocess timeouts, permission denied errors, or malformed/failing upstream responses.
- **Low-value mocks to avoid**:
  - Do not write contrived mocks solely to pad coverage percentages.
  - Pure cleanup error swallowing that does not affect business state or subsequent behavior (such as `except OSError: pass` when removing temporary files) does not need artificial patching just to cover the line.
- **Explicit exclusions**: cross-interpreter version imports or physically unreachable defensive branches that genuinely require exclusion must carry an inline reason on the same line: `# pragma: no cover - <reason>` (format enforced by `scripts/check_coverage.py`).

## 3. Live System Self-Check, Cross-Platform & macOS Verification

Offline unit tests cannot prove real LLM adherence to refiner prompts/chunking, live prefix-cache hit rates, or real host audio/`tmux`/native-shim behavior.

### When to Run Live Verification

After passing the local offline gate, proactively run targeted isolated live checks whenever changes touch:
- ASR providers, refiner prompts/chunking/caching (including live prefix-cache hit rate), or cloud provider transports;
- Daemon queueing, cancellation, host audio capture, `tmux` cooperation, or terminal delivery;
- Cross-platform session routing, native bridges, or compatibility configuration.

Routine local logic fixes already deterministically covered by offline unit tests are exempt. If the current environment lacks cloud credentials, network access, or required host binaries, run all available offline gates and report the unverified items and reasons.

### Minimum Live Scope by Change Type

| Change Type | Local Host (`voice-eval`) | Peer Host (macOS / WSL2) | Native Linux (e.g. Lima `avi-ubuntu22`) |
| --- | --- | --- | --- |
| Pure ASR / refiner prompts, chunking, caching, or cloud transport | **Required** (`bench_refiner.py`; plus `eval_recordings.py` / `e2e_system.py` as affected) | Optional (skip redundant cloud reruns unless platform-specific transport/auth differs) | Optional (required if touching Python 3.10 compat or Linux-only paths) |
| Daemon queueing, cancel, audio capture, `tmux`, or archive/recovery | **Required** (`e2e_system.py`; plus `regress_matrix.py --live-daemon` if routing touched) | **Required** if capture / shim / delivery path changed (isolated temp dir) | **Required** if touching Linux capture / `tmux` / Python 3.10 compat |
| Cross-platform session routing, native bridges (`mac_shim`/`win_shim`), or compat config | **Required** (`regress_matrix.py`; plus GUI delivery if desktop binding changed) | **Required** on the affected peer OS (isolated temp dir, `mac_shim --self-check` / `win_shim.ps1`) | **Required** if Linux routing, hotkeys, or compat paths changed (clean up & stop VM after) |

### Verification Surfaces

1. **Repo-local live eval & diagnostics** (`.agents/skills/voice-eval/SKILL.md`, isolated temp dirs):
   - `scripts/bench_refiner.py`: real long-session or synthetic cold/warm refiner benchmark.
   - `scripts/e2e_system.py`: zero-disruption end-to-end pipeline + isolated `tmux` + audio archive/fault-recovery self-check.
   - `scripts/eval_recordings.py`: timestamp-aligned A/B replay over archived recordings.
   - `scripts/regress_matrix.py`: cross-platform macOS/WSL2 routing regression matrix + optional live daemon / desktop delivery check.
   - `scripts/diagnose_live.py`: read-only local diagnostic for live dictation latency, fallbacks, or cache misses.
2. **macOS bridge & desktop binding verification**:
   - Real-mic daemons must start or restart in an authorized local GUI terminal (e.g. Ghostty) because macOS attributes microphone TCC to the responsible process (`sshd`-launched daemons silently receive all-zero PCM frames). SSH sessions may still run unit tests, `swiftc` builds, and headless self-checks.
   - When an accessible macOS test host is available, prefer running unit tests and `mac_shim --self-check` in a clean temporary working directory with an isolated temporary `cache_dir` (`AGENT_VOICE_INPUT_CACHE_DIR` / `cache_dir=<tmp>`) on that host before pushing to remote CI (never pollute the target host's main checkout or live `~/Library/Caches/agent-voice-input`); otherwise rely on GitHub Actions `macos-15`.
   - When local GUI control (e.g. a Computer Use capable agent) is available for research, development, debugging, or system testing involving window switching, reproduction, probing, or live text delivery, prefer delegating to a GUI-capable agent end-to-end while respecting system permissions and local input-interruption protection, avoiding concurrent workspace edits, reading `.agents/skills/voice-eval/SKILL.md` before live delivery, and verifying the foreground target app before injecting text.
3. **Peer host & native Linux verification**:
   - Peer host (macOS or WSL2): verify in an isolated temporary directory without polluting the main checkout.
   - Native Linux + Python 3.10: verify on an available native Linux VM (such as a local Lima instance like `avi-ubuntu22`), cleaning up temporary files and stopping the VM when finished.
4. **Post-gate local daemon restart**: after passing local gates, prefer restarting the running local host daemon to load the new code (never pass `--force` to bypass recording deferral) and verify `status --json` reports the updated `build_id`, `code_drift=false`, `shim_ok=true`, `pipeline.asr.ready=true`, and `pipeline.refiner.ready=true`.
5. **Hard privacy redline**: never commit real sessions, audio samples, runtime logs (`diag.jsonl` / `daemon.log`), or unredacted credentials into the repository.

## 4. Packaging, Secret Scanning & GitHub Actions CI

- **Packaging & 7-bit ASCII PowerShell/shim check**: `python3 scripts/check_package.py` (verifies sdist/wheel contents and strict 7-bit ASCII without BOM for `win_shim.ps1`, `win_shim/*.cs`, `install.ps1`, and `uninstall.ps1`).
- **Pre-commit secret scan** (always redact output before bringing summaries into agent context):
  ```bash
  gitleaks protect --staged -v --redact
  gitleaks detect --source . -v --redact
  ```
- **CI workflows**:
  - `.github/workflows/ci.yml` (triggered on push to `main`, PRs targeting `main`, manual `workflow_dispatch`, or reusable `workflow_call` from `publish.yml`):
    - **Full matrix** (code/config/script changes, `workflow_dispatch`, `workflow_call`, or when a non-empty changed-file list cannot be resolved):
      - `package-check`: builds the single `sdist`/`.whl` via `python -m build`, runs `scripts/check_package.py` (including wheel `METADATA` `Name` / `Requires-Python: >=3.10` / zero third-party `Requires-Dist`, forbidden `.jsonl`/`.log`, and optional `--check-release-tag`) + `twine check`, and uploads `python-package-distributions` for downstream wheel smoke and release publishing.
      - `test`: Ubuntu Python 3.10–3.14 + `macos-15` Python 3.12. `--require-branch` coverage gate and strict `LC_ALL=C` / minimal `PATH` checks run on **Linux Python 3.12** only; other Linux Python versions and `macos-15` run `--no-coverage`. Out-of-tree wheel business smoke (`scripts/smoke_wheel.py`, read-only `site-packages`, all-module import, CLI fast paths, and offline 16 kHz WAV two-stage loopback) runs on **Linux and `macos-15` Python 3.12** against the single artifact from `package-check`, and `macos-15` additionally runs read-only `mac_shim` compile/bridge lightweight RPC smoke plus `install.sh` cold-start smoke (skipped when `run_external_installers=false`).
      - Other jobs: `linux-desktop-integration` (Ubuntu 22.04/24.04 headless E2E with strict `executed > 0 && skipped == 0` enforcement), `windows-tests` (Windows Python 3.12 curated native offline unit tests via `scripts/run_windows_ci_tests.py` covering M1–M3 plus `win_shim.ps1 -Mode self-check`, `check_package.py --skip-dist`, and `install.ps1` / `uninstall.ps1` safety checks), `win-shim` (Windows shared `scripts/smoke_wheel.py` on the single wheel artifact + ASCII + real `Win32ClipStore` + stdio 4 MiB/RPC + live `WindowsPlatform` production TCP bridge with Job Object), `install-sh-native` (Ubuntu 22.04/24.04; optional `macos-26` via `workflow_dispatch`), and `install-sh-containers` (Debian/Fedora; both external-installer jobs are skipped when `run_external_installers=false`).
    - **`docs_only` fast path** (on `push` / `pull_request` only; disabled on `workflow_call`, when a non-empty changed-file set is resolved and every path matches the explicit allowlist in `.github/workflows/ci.yml`: `README.md`, `README.zh-CN.md`, `CHANGELOG.md`, `ROADMAP.md`, `SECURITY.md`, `AGENTS.md`, `LICENSE`, `integrations/README.md`, `integrations/README.zh-CN.md`, `docs/*.md`, `docs/*/*.md`, and `docs/*.{png,jpg,jpeg,webp,svg,gif,mp4,mov,webm}`): `test` narrows to `ubuntu-latest` Python `3.12` (still running `check_coverage.py --require-branch`, including `test_architecture_contracts.py`, plus edge locale/PATH and wheel smoke), `package-check` still runs, and `linux-desktop-integration`, `windows-tests`, `win-shim`, `install-sh-native`, and `install-sh-containers` are skipped.
  - `.github/workflows/publish.yml` (triggered on `v*` tags or manual `workflow_dispatch`): reuses `.github/workflows/ci.yml` via `workflow_call` with `reusable_call: true`, `run_external_installers: false`, `upload_dist_artifact: true`, and `check_release_tag` on `v*` tags; **`publish` (the only job holding OIDC `id-token: write`) and `github-release` run only on pushed `v*` tags (`github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')`)** so manual `workflow_dispatch` runs (even against a `v*` tag) execute full verification without publishing or creating a release, and tag pushes publish/attach the exact verified `python-package-distributions` artifact.
- **CI follow-up**: after pushing changes that trigger a workflow, monitor the run via `gh run list` / `gh run watch` until green (do not wait on ordinary non-triggering branches); fix failures promptly while respecting the convergence/circuit-breaker rule.
