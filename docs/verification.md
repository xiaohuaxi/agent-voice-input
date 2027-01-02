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

### Anti-Flaky Timing & Concurrency Conventions

Prefer deterministic synchronization primitives (`threading.Event`, `Condition`, gate files, or injectable `clock_fn`) whenever lightweight and non-invasive to `src/`; never add production-only test hooks just to eliminate a `sleep` or timeout. When a test genuinely requires real timeouts or short `sleep` delays (subprocess cold start, real socket/pipe timeouts, or OS-level waits), enforce strict scope isolation and generous upper bounds instead of blanket static AST bans:

1. **Synchronization primitives first, post-state-publish hooks, zero production intrusion**: coordinate background threads or subprocesses with `Event`, `Condition`, gate files, or injectable `clock_fn` rather than guessing completion with bare `time.sleep(...)`; when lightweight gating is unavailable, poll state in a bounded loop with an ample deadline. **Hard invariant**: an event hook must fire *after* the target observable state has been published (e.g. after `active_turn_id` is assigned or a lock/wait is entered), never before, so the woken thread cannot race ahead of state publication.
2. **Isolate tight timeouts to the exact failing call**: fixtures, reusable instances, and all normal paths should use generous timeouts (default reference starting points: `5–10s` for local CLI/subprocesses, `>= 3s` for local sockets/IPC). Tighten a timeout only around the single step exercising timeout behavior via `mock.patch.object` or a `try`/`finally` override (see `tests/test_refiner_codex_cli.py`).
3. **Decouple real subprocess cold start from timeout targets**: when verifying that a subprocess starts, logs/spawns grandchildren, and is reaped on timeout, keep the timeout budget well above cross-platform cold-start latency (default reference starting points: `>= 1.5s` on POSIX, `>= 2.0s` for Windows `.cmd`/nested Python) or gate on a startup event before starting the timer, and set the blocked child sleep well above the timeout budget (typically `3–5x` as a default reference).
4. **Prevent short TTL / backoff / debounce from leaking into prerequisite steps**: when testing `idle_ttl_sec`, backoff, or debounce, prefer `clock_fn` or complete prerequisite setup and capture handles (such as `pid`) under a wide TTL before tightening only for the target phase; never dereference fields that a background reaper may clear while a short real TTL is active. **Hard invariant**: before manually shortening TTL and re-arming an idle timer, first assert that the target worker is alive with the expected PID and that the production path already created and started `_idle_timer` (`is not None and is_alive()`), preserving regression coverage for automatic timer arming.
5. **Enforce strict ordering between failure bounds, simulated blocks, and protective timeouts**: real `monotonic()` / `perf_counter()` upper-bound assertions should leave ample headroom for 4-worker CPU contention and `sys.settrace` branch tracing (default reference starting points: `1.5–2.0s` for non-blocking checks or ReDoS / `O(N^2)` guards, paired with `>= 5s` blocked baselines when simulating stalls). **Hard invariant**: for non-blocking or fast-fail assertions, the assertion upper bound must be *strictly smaller* than both the effective remaining simulated block duration (accounting for time already elapsed in the same block window) and any protective timeout that auto-releases the blocker; prefer explicit release gates and completion-order assertions over wall-clock checks alone.
6. **Give normal-path setup/teardown waits ample headroom**: non-timeout completion, readiness, and teardown waits (`Event.wait` / `Thread.join` / polling deadlines) should use generous deadlines as default reference starting points (`>= 3.0s` for in-process threads, `>= 5.0s` for real subprocesses, local ports, or `tmux`/SSH/GUI teardown—adding zero latency on the happy path), while keeping them distinct from non-blocking failure upper bounds and longer protective blocker timeouts in rule 5.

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

| Change Type | Local Host (`voice-eval`) | Peer Host (macOS / WSL2) | Native Linux (e.g. a local Lima Ubuntu 22.04 VM) |
| --- | --- | --- | --- |
| Pure ASR / refiner prompts, chunking, caching, or cloud transport | **Required** (`bench_refiner.py`; plus `eval_recordings.py` / `e2e_system.py` as affected) | Optional (skip redundant cloud reruns unless platform-specific transport/auth differs) | Optional (required if touching Python 3.10 compat or Linux-only paths) |
| Daemon queueing, cancel, audio capture, `tmux`, or archive/recovery | **Required** (`e2e_system.py`; plus `regress_matrix.py --live-daemon` if routing touched) | **Required** if capture / shim / delivery path changed (isolated temp dir) | **Required** if touching Linux capture / `tmux` / Python 3.10 compat |
| Cross-platform session routing, native bridges (`mac_shim`/`win_shim`), or compat config | **Required** (`regress_matrix.py`; plus GUI delivery if desktop binding changed) | **Required** on the affected peer OS (isolated temp dir, `mac_shim --self-check` / `win_shim.ps1`) | **Required** if Linux routing, hotkeys, or compat paths changed (clean up & stop VM after) |

### Verification Surfaces

1. **Repo-local live eval & diagnostics** (`.agents/skills/voice-eval/SKILL.md`, isolated temp dirs):
   - `scripts/bench_refiner.py`: real long-session or synthetic cold/warm refiner benchmark.
   - `scripts/e2e_system.py`: zero-disruption end-to-end pipeline + isolated `tmux` + audio archive/fault-recovery self-check.
   - `scripts/eval_recordings.py`: timestamp-aligned A/B replay over archived recordings.
   - `scripts/regress_matrix.py`: cross-platform macOS/WSL2 routing regression matrix + optional live daemon / desktop delivery check. Layer B (`B3_selftest_wav` / `B3_deliver_live`) automatically rejects silent Stage 2 fallbacks (`summary.refiner_fallback` non-empty and not `single_hop_passthrough`) and empty-output ASR draft backfills (`draft_backfilled=true`), and `--expect-refiner <provider>` additionally enforces exact refiner channel matching (including full provider alias normalization) while preventing `SKIP`/`WARN` results from reporting `ok=true`.
   - `scripts/diagnose_live.py`: read-only local diagnostic for live dictation latency, fallbacks, or cache misses.
   - **Upstream local-CLI liveness probes (`doctor --ping`)**: probes the currently active configured provider by reusing the production `CodexCliRefiner.probe_ping()` and `AgyRefiner.probe_ping()` handshakes rather than ad-hoc scripts:
     - `agent-voice-input doctor --ping --no-infer`: fast zero-token probe verifying the active CLI handshake (`codex app-server` 4-step handshake + advertised model list, or `agy acp` initialization handshake) without executing a model turn.
     - `agent-voice-input doctor --ping` (omitting `--no-infer`): additionally executes a minimal real inference turn on the active CLI refiner (`codex-cli` or `agy`) to confirm model/`thought_level` switching and live response handling end-to-end.
2. **macOS bridge & desktop binding verification**:
   - Real-mic daemons must start or restart in an authorized local GUI terminal (e.g. Ghostty) because macOS attributes microphone TCC to the responsible process (`sshd`-launched daemons silently receive all-zero PCM frames). SSH sessions may still run unit tests, `swiftc` builds, and headless self-checks.
   - When an accessible macOS test host is available, prefer running unit tests and `mac_shim --self-check` in a clean temporary working directory with an isolated temporary `cache_dir` (`AGENT_VOICE_INPUT_CACHE_DIR` / `cache_dir=<tmp>`) on that host before pushing to remote CI (never pollute the target host's main checkout or live `~/Library/Caches/agent-voice-input`); otherwise rely on GitHub Actions `macos-15`.
   - When local GUI control (e.g. a Computer Use capable agent) is available for research, development, debugging, or system testing involving window switching, reproduction, probing, or live text delivery, prefer delegating to a GUI-capable agent end-to-end while respecting system permissions and local input-interruption protection, avoiding concurrent workspace edits, reading `.agents/skills/voice-eval/SKILL.md` before live delivery, and verifying the foreground target app before injecting text.
3. **Peer host & native Linux verification**:
   - Peer host (macOS or WSL2): verify in an isolated temporary directory without polluting the main checkout.
   - Native Linux + Python 3.10: verify on an available native Linux VM (such as a local Lima Ubuntu 22.04 VM), cleaning up temporary files and stopping the VM when finished.
4. **Post-gate local daemon restart**: after passing local gates, prefer restarting the running local host daemon to load the new code (never pass `--force` to bypass recording deferral) and verify `status --json` reports the updated `build_id`, `code_drift=false`, `shim_ok=true`, `pipeline.asr.ready=true`, and `pipeline.refiner.ready=true`.
5. **Hard privacy redline**: never commit real sessions, audio samples, runtime logs (`diag.jsonl` / `daemon.log`), or unredacted credentials into the repository.

## 4. Packaging, Secret Scanning & GitHub Actions CI

- **Packaging & 7-bit ASCII PowerShell/shim check**: run `python3 -m build && python3 scripts/check_package.py` on a clean checkout (or `python3 scripts/check_package.py --skip-dist` for source-only checks without `dist/`) to verify sdist/wheel contents and strict 7-bit ASCII without BOM for `win_shim.ps1`, `win_shim/*.cs`, `install.ps1`, `uninstall.ps1`, `integrations/powershell/session-hook.ps1`, and `integrations/powershell/voice-prompt.ps1`.
- **Pre-commit secret scan** (always redact output before bringing summaries into agent context):
  ```bash
  gitleaks protect --staged -v --redact
  gitleaks detect --source . -v --redact
  ```
- **CI workflows**:
  - `.github/workflows/ci.yml` (triggered on push to `main`, PRs targeting `main`, manual `workflow_dispatch`, or reusable `workflow_call` from `publish.yml`):
    - **Full matrix** (code/config/script changes, `workflow_dispatch`, `workflow_call`, or when a non-empty changed-file list cannot be resolved):
      - `package-check`: builds the single `sdist`/`.whl` via `python -m build`, runs `scripts/check_package.py` (including wheel `METADATA` `Name` / `Requires-Python: >=3.10` / zero third-party `Requires-Dist`, sdist required files including `tests/fixtures/title_contract_vectors.json` and `tests/_win_test_helpers.py`, forbidden `.jsonl`/`.log`, and optional `--check-release-tag`) + `twine check`, and uploads `python-package-distributions` for downstream wheel smoke and release publishing.
      - `test`: Ubuntu Python 3.10–3.14 + `macos-15` Python 3.12. `--require-branch` coverage gate and strict `LC_ALL=C` / minimal `PATH` checks run on **Linux Python 3.12** only; other Linux Python versions and `macos-15` run `--no-coverage`. Out-of-tree wheel business smoke (`scripts/smoke_wheel.py`, read-only `site-packages`, all-module import, CLI fast paths, and offline 16 kHz WAV two-stage loopback) runs on **Linux and `macos-15` Python 3.12** against the single artifact from `package-check`, and `macos-15` additionally runs read-only `mac_shim` compile/`--self-check` (including `paste_guard_checks` for focus/title rejection and Swift normalization/token parity) and bridge lightweight RPC smoke plus `install.sh` cold-start smoke (skipped when `run_external_installers=false`).
      - Other jobs: `linux-desktop-integration` (Ubuntu 22.04/24.04 headless Xvfb/Wayland E2E—including X11 same-XID tab-switch/empty-title/spinner/token regression—with strict `executed > 0 && skipped == 0` enforcement), `windows-tests` (Windows Python 3.12 curated native offline unit tests via `scripts/run_windows_ci_tests.py`, the authoritative matrix source of truth currently covering `80/89` test modules—M1–M3, `tests/test_arch_boundaries.py` complementary architecture gate plus AST redlines requiring explicit `encoding=` on `subprocess` text-mode calls and forbidding unguarded `os.killpg`/`os.getuid`/`os.geteuid` in cross-platform core modules, `tests/test_delivery_focus_drift_matrix.py`, 58 cross-4-platform title contract vectors in `tests/test_title_contract_vectors.py` with CI fail-fast when `powershell.exe` on Windows CI or `swiftc`/`osascript` on macOS CI is missing, real PowerShell 5.1/Win32 `ctypes`/CIM/title-differential checks, and restart busy-guard—with per-module `MAX_SKIPPED_BY_MODULE` skip ceilings and `ran < discovered` anti-silent-skip enforcement, plus `win_shim.ps1 -Mode self-check`, `check_package.py --skip-dist`, and `install.ps1` / `uninstall.ps1` safety checks), `win-shim` (Windows shared `scripts/smoke_wheel.py` on the single wheel artifact + ASCII + real `Win32ClipStore` + stdio 4 MiB/RPC + live `WindowsPlatform` production TCP bridge with Job Object + pre-staged `uv` offline local-wheel `install.ps1`/`uninstall.ps1` round-trip when `run_external_installers` is enabled), `install-sh-native` (Ubuntu 22.04/24.04 + POSIX `shellcheck` covering `install.sh`, `integrations/remote/remote-title-hook.sh`, and `integrations/claude/voice-title.sh`; optional `macos-26` via `workflow_dispatch`), and `install-sh-containers` (Debian/Fedora; both external-installer jobs are skipped when `run_external_installers=false`).
    - **`docs_only` fast path** (on `push` / `pull_request` only; disabled on `workflow_call`, when a non-empty changed-file set is resolved and every path matches the explicit allowlist in `.github/workflows/ci.yml`: `README.md`, `README.zh-CN.md`, `CHANGELOG.md`, `ROADMAP.md`, `SECURITY.md`, `AGENTS.md`, `LICENSE`, `integrations/README.md`, `integrations/README.zh-CN.md`, `docs/*.md`, `docs/*/*.md`, and `docs/*.{png,jpg,jpeg,webp,svg,gif,mp4,mov,webm}`): `test` narrows to `ubuntu-latest` Python `3.12` (still running `check_coverage.py --require-branch`, including `test_architecture_contracts.py`, plus edge locale/PATH and wheel smoke), `package-check` still runs, and `linux-desktop-integration`, `windows-tests`, `win-shim`, `install-sh-native`, and `install-sh-containers` are skipped.
  - `.github/workflows/publish.yml` (triggered on `v*` tags or manual `workflow_dispatch`): reuses `.github/workflows/ci.yml` via `workflow_call` with `reusable_call: true`, `run_external_installers: false`, `upload_dist_artifact: true`, and `check_release_tag` on `v*` tags; **`publish` (the only job holding OIDC `id-token: write`) and `github-release` run only on pushed `v*` tags (`github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') && !cancelled() && !failure() && needs.<upstream>.result == 'success'`)** so manual `workflow_dispatch` runs (even against a `v*` tag) execute full verification without publishing or creating a release, and tag pushes publish/attach the exact verified `python-package-distributions` artifact without being skipped by optional skipped jobs inside the reusable CI workflow. A parallel non-blocking `post-publish-verify` job (`continue-on-error: true`, `needs: publish`, `permissions: contents: read`) polls the PyPI JSON API (~90s polling budget) to confirm published `.whl` and `.tar.gz` SHA-256 digests match the uploaded artifact without ever blocking `github-release`.
- **CI follow-up**: after pushing changes that trigger a workflow, monitor the run via `gh run list` / `gh run watch` until green (do not wait on ordinary non-triggering branches); fix failures promptly while respecting the convergence/circuit-breaker rule.

## 5. Release Sign-off Criteria (Automated Gates vs. Category C Manual Boundary)

- **Automated gate coverage (sufficient for routine patch releases)**:
  - Local pre-commit gates green: `python3 scripts/check_coverage.py --require-branch`, `python3 -m build && python3 scripts/check_package.py` (or `--skip-dist` for source-only checks without `dist/`), `gitleaks protect --staged -v --redact`, and `gitleaks detect --source . -v --redact`.
  - GitHub Actions `publish.yml` full deterministic multi-OS matrix green: Python 3.10–3.14 Linux + `macos-15` + `windows-latest` unit tests, real `tmux`, real loopback `sshd` + remote `tmux`, headless Linux X11/Wayland E2E, macOS system-dictionary AppleScript `osacompile` + `mac_shim --self-check`/bridge RPC, native Windows PowerShell/Win32 `ctypes`/CIM/`win_shim` TCP bridge, and single-artifact three-platform `scripts/smoke_wheel.py` verified prior to PyPI OIDC upload (with non-blocking post-publish PyPI SHA-256 confirmation).
- **Category C manual spot-check boundary (targeted verification only when modifying the affected subsystem, plus maintainer sign-off for major changes / unattended batches per `AGENTS.md`)**:
  - Physical Bluetooth/HFP microphone switchover deadzones and real host audio hardware;
  - macOS TCC permission chains (Accessibility / Input Monitoring / Automation `-1743` / mic responsible-process attribution) and physical lock-screen / sleep-wake recovery;
  - Windows UIPI (elevated target windows), real ConPTY `CONOUT$`→`GetWindowText` loop, and WSL2 cross-kernel interop;
  - Third-party closed-source desktop app GUI changes, slow Electron/IME clipboard timing, multi-monitor HUD visual inspection, and subjective cloud LLM polish quality (`voice-eval` + `doctor --ping`).
