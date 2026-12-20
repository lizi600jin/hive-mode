<div align="center">

[简体中文](./README.md) | **English**

# 🐝 Hive Mode — Multi-Agent `/swarm` for Doubao CLI

**Zero-dependency local multi-agent orchestrator for ByteDance Doubao CLI & Doubao Desktop**

*One `hive mode` prompt spawns an isolated parallel AI team · 85%+ turns at 0.01x credits · Native on Windows, macOS & Linux — no tmux or Orca required*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Dependencies: 0](https://img.shields.io/badge/Dependencies-Zero-brightgreen.svg)](#quickstart)
[![Platform](https://img.shields.io/badge/OS-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#quickstart)
[![Cost](https://img.shields.io/badge/Worker%20Cost-0.01x%20Credits-10b981.svg)](#tiered-model-routing)

</div>

## Why Hive Mode?

- **0.01x Parallel Workers + Frontier Audit**: 85%+ of coding, exploration, and first-pass verification runs on `DeepSeek V4.1 Flash 1214 (0.01x)`, while escalated rework and cross-module final sign-off route to `Kimi K3.1 Pro (0.95x)`.
- **Zero Dependencies, No tmux / Orca**: Pure Python 3.10+ standard library. Works natively on Windows Doubao Desktop, macOS Doubao Desktop, and standalone Doubao CLI across multiple concurrent project windows (auto-incrementing ports + `/api/health` project-root verification).
- **Interactive Web Dashboard + Model-Routing Drawer**: Live member roster, task strip, Markdown board stream, SVG topology replay, human `@mention` intervention, and a slide-out **Model Routing Sidebar** to swap presets or pin models per role globally (`~/.hive-mode/config.json`).

## Quickstart

Install the Doubao desktop app (or standalone Doubao CLI) with Python 3.10+ available (the Windows installer falls back to the desktop-bundled Python runtime) and open the directory containing `SKILL.md`. The desktop app is supported: when no Doubao CLI is detected, `hive doctor --fix` or `hive run` reuses the desktop-bundled Node.js 18+ (with npm) to auto-install the official `@bytedance/doubao-cli` package, followed by a one-time QR login; other commands never trigger a network install. Worktrees require Git and a repository with an initial commit.

### macOS / Linux / WSL
```bash
./install.sh
```

### Windows (PowerShell, No Admin Required)
Maps NTFS junctions into the `.user_skills` folders of the Windows Doubao desktop app and standalone Doubao CLI, adds `hive.cmd` to the user PATH, and falls back to the desktop-bundled Python runtime when no system Python is found:
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Run the installer after the first workspace has been created. Restart the desktop app and terminal, then run `hive doctor -p .`. On Unix add `~/.local/bin` to PATH or set `HIVE_BIN_DIR` before installing. On Windows use `-BinDir`. Set `HIVE_SKILL_DIR` for a custom `.user_skills` directory and `DOUBAO_BIN` / `DOUBAO_EXE` / `HIVE_DOUBAO_BIN` for a custom CLI executable.

### Zero-config on Doubao Desktop
The desktop app loads the skill, but its GUI exposes no headless model endpoint for parallel workers. Hive therefore provisions the official CLI as its dispatch backend: `hive doctor -p . [--fix] [--login] [--json] [--timeout 300]` reports the desktop app, bundled Python/Node runtimes, CLI and login state. Exit codes: `0` ready, `1` CLI missing, `2` not logged in (or `--login` incomplete), `3` login state unknown (timeout/error — do not treat as logged out), `4` an explicitly configured CLI path env var is invalid. With `--json --login`, prompts and `QR_IMAGE=` lines go to stderr and stdout contains only the final JSON. `hive doctor --fix` installs the pinned official `@bytedance/doubao-cli@2.41.1` via the desktop-bundled Node.js 18+, using only the official npm registry unless `HIVE_NPM_REGISTRY` is explicitly set to a valid `https://` URL (no `-` prefix, no embedded credentials, no default third-party mirror); the npm subprocess runs with a minimal environment allowlist that strips desktop credentials such as `DOUBAO_OFFICE_USER_ACCESS_TOKEN` and any variable whose name contains `TOKEN`/`SECRET`/`KEY`/`COOKIE`. `hive login` prints `HIVE_LOGIN_QR=<png path>` / `QR_IMAGE=<png path>` for the one-time scan (the last `HIVE_LOGIN_QR=` line wins after auto-refresh). `hive run` performs the same bootstrap automatically; an explicitly set but unusable `HIVE_DOUBAO_BIN` / `DOUBAO_BIN` / `DOUBAO_EXE` is reported as an error and never triggers auto-install.

The dashboard saves settings for the next run in `.hive/config.json` and updates the existing `.hive/plan.json`. Saving global defaults is optional. The built-in model catalog is a fallback when local model discovery fails.

### Run Your First Swarm
```text
hive mode Refactor the authentication module, add edge-case unit tests, and summarize the diff
```

## Tiered Model Routing

| Preset | Parallel Workers | Fast Verifier (`@verifier`) | Escalated Rework & Final Audit |
| :--- | :--- | :--- | :--- |
| **`balanced` (default)** | DeepSeek V4.1 Flash 1214 (`0.01x`, `high`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | **Kimi K3.1 Pro** (`0.95x`, `high`) |
| **`eco`** | DeepSeek V4.1 Flash 1214 (`0.01x`, `high`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | DeepSeek V4.1 Flash 1214 (`0.01x`, `max`) |
| **`max`** | DeepSeek V4.1 Flash 1214 (`0.01x`, `xhigh`) | **Qwen 4 Max** (`0.47x`, `high`) | **Kimi K3.1 Pro** (`0.95x`, `max`) |

## Lightweight steps

Enable **轻量分步** in the dashboard, set `"light_steps": true` in the plan, or pass `--light-steps` to `run` or `resume`. It defaults to off and works with any preset. Put shared requirements in `instructions` and ordered actions in a task’s `steps` array. Each step uses a fresh session in the same worktree, receives a short handoff and has its own budget check and billing entry. Tasks without steps get one compact request. Verification runs on the combined delivery. More calls may cost more, and fee waivers depend on the actual bill.

Resume restores spawned tasks and completed steps. Merge requires a completed real run, an explicit JSON PASS from the final reviewer, successful cross-checks when enabled, and unchanged reviewed branch commits. Run `hive resume -p .` to review legacy or changed branches.

## Billing and cross-checks

Only confirmed debits count toward the dashboard total. The current CLI results lack per-call charges. After the run stops, open the billing panel, match each entry to the provider statement, and record the charge. Enter zero for a waived charge or clear the field to undo confirmation. Resume keeps the ledger. A fresh run starts a new one. The budget guard uses confirmed debits plus estimates for pending calls and reserves for concurrent calls. Actual charges may exceed the guard.

For cross-checks, confirm the option in the dashboard or set `"cross_verify": true`, `"cross_verify_ack": true` and `"lane_count": 3` in the plan. Choose two to four lanes. Gold paths show dispatch and dashed violet paths show cross-checks. If the runner dies, reopening the board detects the released project lock and pauses the interrupted run. Check the workspace and statement before resuming.

## Privacy & License
No telemetry, no cloud relay. The dashboard binds strictly to `127.0.0.1` and keeps all state locally under `.hive/`. Licensed under [MIT](./LICENSE).

## Star History

<a href="https://www.star-history.com/#lizi600jin/hive-mode&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=lizi600jin/hive-mode&type=Date" />
 </picture>
</a>
