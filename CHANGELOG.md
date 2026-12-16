# Changelog

All notable changes to **Disk CleanUp** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.8.0] - 2026-12-16

### Added
- **AI & Brain 7-Signal Analyzer (`agent_analyzer.py`)**: Two-track discovery across Antigravity (AGY), OpenAI Codex, Claude Code, GitHub Copilot CLI, Kiro CLI, Qoder, Orca, Grok CLI, Devin CLI, Headroom Proxy, 9Router, Zed External Agents, Cursor, Windsurf, Cline/Roo, VS Code AI, and MCP caches, plus structural workspace/JSONL heuristic scanning. Surgically separates machine-generated bloat (`.system_generated`, logs, superseded semantic versions, leftover `*.exe*.old` updater backups, `.bak*` DB copies) from curated `.md`/plans/configs while enforcing `Guard` + live lock re-verification.
- **Dynamic AI Brain Advisor (`ai_advisor.py`)**: Auto-detects local **9Router** (`launcher.pid`, read-only SQLite `combos` and healthy `usageHistory` models, live `/v1/models`, `cx/*` `/v1/responses` routing, and provider-prefix failover), supports **Orca-style flexible custom providers** (`openai_chat`, `openai_responses`, `anthropic`, `ollama`) with per-provider model persistence and RAM-only API keys, plus 13 installed Agent CLIs.
- **2-Stage 1-Click `Agent Auto-Clean` & Permanent Delete Mode**: Instant deterministic sweep for pure machine-generated idle caches/logs paired with progressive AI Agent inspection (6 items/chunk, up to 60 HTTP items per run, mid-flight cancel, backend AI `keep` veto, durable History receipts, and physical `hard` deletion so disk space increases immediately instead of sitting in `$Recycle.Bin`).
- **Live Volume Bloat Diagnosis (`culprits.py`, Explorer → Bloat Diagnosis)**: Under-2-second diagnosis showing Top 12 space-consuming hotspots with direct `AI & Brain` / `Clean` / `Reveal` actions and Top recently grown files (`>= 10 MB` within 6h / 24h / 72h).
- **Anti-0MB Disk Guard (`automation.py`)**: Continuous low-overhead volume pressure Watchdog + optional Windows Task Scheduler / `HKCU\...\Run` persistence, cooldown anti-thrashing, and tiered SAFE + safe AI-bloat emergency rescue (`--guard-once`, `--guard-dry-run`, `--guard-daemon`, `--data-dir`).
- **88 Curated Cleanup Targets**: Extended catalogue from 54 → 88 targets (`0` new `DANGEROUS` rows), adding `npm_npx_cache` (`_npx`), `puccinialin_cache`, `zed_agent_cache`, `grok_cli_cache`, `ai_router_logs`, expanded `orca_cache` and `gpu_shader_caches` (`AppData\LocalLow\Intel\ShaderCache`), and broad non-AI dev/browser/comms/system caches.

### Changed
- **Kernel & Scan Performance**: Added thread-safe Win32 `FindFirstFileExW` walker (`FindExInfoBasic` + `FIND_FIRST_EX_LARGE_FETCH`), SQLite WAL + in-memory `ScanCache`, parallel `cleaner.plan()` dry-runs, and O(1) skip for empty measurable `ToolCommand` caches.
- **Thorough Dev Cache Reclamation**: Switched `uv_cache` to `uv cache clean --force` and added `ToolQuery.subpath` to split `npm_cache` (`_cacache`) from `npm_npx_cache` (`_npx`).
- **Compact Minimalist UI**: Standardized all 8 views (`overview`, `clean`, `explorer`, `projects`, `schedule`, `history`, `settings`, `vss`), removed verbose descriptions/subtitles, de-lagged tables with `DocumentFragment` batching and debounced filtering, and preserved 100% VI/EN parity and WCAG AA contrast.

### Fixed
- **`RecycleDelete` Whole-Child Lock Fallback**: When one locked file blocks recycling a child folder, falls back to recycling all unlocked sibling files inside that subtree instead of abandoning the whole directory.
- **Elevation Data-Dir Continuity**: `admin_relaunch` now forwards `--data-dir` when `ADC_DATA_DIR` is active so elevated sessions retain portable config, logs, and reports.
- **History & Security Hardening**: Fixed integer `r.targets` rendering in `views/history.js`, protected active & recent Antigravity sessions (`AgySessionDelete`), and eliminated all remaining repo-wide Ruff/Mypy warnings (`1,073` passing tests).

---

## [2.7.0] - 2026-10-18

### 🧠 Deep Cleaning: AI Agent Sessions & Dev Sweeper Expansion
- **Antigravity CLI (agy) Sweeper**: Safely purges accumulated `transcript.jsonl`, `transcript_full.jsonl`, task logs, and old SQLite sessions older than 48 hours to the Recycle Bin while protecting the active session.
- **AI Coding Caches**: Added dedicated clean targets for Kiro-Cli semantic cache (`kas`), GitHub Copilot runtime packages, and Orca updates & daemon cache.
- **Docker Builder Cache**: Integrated `docker builder prune -f` target for purging dangling build cache and unused container layers.
- **Non-blocking uv cache prune**: Added `--force` and multi-exit-code tolerance to prevent `uv cache prune` from hanging indefinitely on running background agent processes.
- **54 Curated Cleanup Targets**: Extended catalogue from 49 to 54 targets across all developer and AI workflows.
- **UI & Build Hardening**: Fixed history view column stretching, mandatory confirm overlay z-index, and added fallback directory handling in `build.ps1`.

---

## [2.0.0] - 2026-09-11

### 🚀 Major Architectural Rewrite
- **Native Desktop Shell**: Removed the legacy v1 localhost HTTP server (`http://127.0.0.1:8342`). Replaced with an in-process native desktop application powered by `pywebview` 5.4 and Microsoft Edge WebView2.
- **Zero-Network Architecture**: The application opens zero network sockets and binds to no listening ports, completely neutralizing the following vulnerabilities identified in the v1 security audit:
  - `SEC-01`: Unauthenticated CORS wildcard `/api/*` endpoint.
  - `SEC-02`: Arbitrary path execution via shell launch.
  - `SEC-03`: Localhost DNS rebinding attack surface.
- **Strict Content Security Policy**: Embedded HTML/JS environment operates under `connect-src 'none'`, `font-src 'none'`, and disables inline script execution.
- **Opaque Handle Safety**: Destructive APIs accept randomized opaque `node_id` tokens rather than raw filesystem paths, guarded by canonical path fence verifications (`guard.py`).
- **Two-Stage Plan/Execute Handshake**: Deletions strictly require redeeming a single-use preview token (`plan_token`) with a 600-second TTL.

### ✨ Added Features
- **49 Curated Cleanup Targets**: Expanded catalogue from v1's 14 targets to 49 comprehensive system, developer, and application cache targets across 4 risk tiers (`SAFE`, `REBUILDABLE`, `CAUTION`, `DANGEROUS`).
- **Project Sweeper**: Deep scans arbitrary user-selected roots (e.g. `E:\PROJECT`) for abandoned `node_modules`, `.venv`, and build artifacts (`dist`, `build`, `target`, `out`) older than a configurable idle threshold. Active projects modified within the threshold are strictly protected.
- **Multi-Volume Disk Explorer**: Real-time visual disk analyzer with interactive SVG treemaps and breadcrumb drill-down for any mounted partition (C:, D:, E:...).
- **VSS Restore Point Manager**: Dedicated management interface for Windows Volume Shadow Copies. Allows viewing snapshots, purging stale backups, and applying storage ceiling caps (e.g. 2 GB or 10%).
- **Docker / WSL2 VHDX Compaction**: Programmatic automation for shutting down WSL2 and executing `diskpart` compact commands on dynamic virtual hard disks.
- **Google Chrome AI Weights Blocker**: Permanent directory lock with `+s +h +r` system attributes preventing automatic 4 GB downloads of Gemini Nano `weights.bin`.
- **Bilingual Interface**: Seamless runtime switching between Vietnamese (`VI`) and English (`EN`) with 100% dictionary key symmetry and zero page reload.
- **High-DPI & Elevation Handoff**: Embedded Windows application manifest supporting `PerMonitorV2` High-DPI and seamless UAC elevation handoff.

### 📦 Packaging & Distribution
- **Standalone Portable Bundle**: PyInstaller 6.11 onedir distribution (`dist/DiskCleanUp/`) with a total footprint of only 31.49 MB (well under the 60 MB budget).
- **Windows Installer**: Inno Setup 6 installer (`dist/DiskCleanUp-Setup-2.0.0-x64.exe`, 12.7 MB) with WebView2 runtime detection and clean uninstaller support.
- **Automated Build Pipeline**: Single-command PowerShell build script (`build.ps1`) executing environment checks, pytest quality gate, PyInstaller bundle compilation, and Inno Setup installer generation with SHA256 checksums.


### 🧪 Quality & Reliability
- **Automated Test Suite**: 959 passing tests across 22 test modules running in under 18 seconds.
- **Static Analysis**: Clean `ruff` linting and strict `mypy` type checking across all 21 source engine and shell modules.
- **UI Asset Integrity**: Automated verification ensuring 0 missing i18n keys, 0 dead keys, 0 orphan CSS classes, and 0 dead stylesheet rules.

---

## [1.0.0] - 2026-07-26
- Initial v1 prototype using a local Python HTTP server and single-page web dashboard.
