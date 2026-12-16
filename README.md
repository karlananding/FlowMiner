# FlowMiner

FlowMiner is an offline workflow miner for Windows. It runs in the system tray with no server, logs your OS, desktop-app and Chrome activity into a local SQLite database that keeps the last 14 days, and pauses itself while games are running. Every Monday it opens a desktop dashboard that uses the highest-reasoning Gemini model available (`gemini-4-carbon` with high thinking, when your key has it), with Google Search grounding, to find the workflows you repeat across both weeks and suggest how to automate them. It can also generate a starter script for any of them.

This README is the single source of truth for the project. If code and README disagree, the README is wrong and must be fixed in the same commit.

---

## Table of contents

1. [Architecture](#architecture)
2. [Repository layout](#repository-layout)
3. [Data flow](#data-flow)
4. [Privacy and security rules](#privacy-and-security-rules)
5. [Anti-cheat safety and game guard](#anti-cheat-safety-and-game-guard)
6. [Monday 8:00 AM trigger logic](#monday-800-am-trigger-logic)
7. [Gemini analysis](#gemini-analysis)
8. [Dashboard](#dashboard)
9. [Setup (development)](#setup-development)
10. [Chrome extension installation](#chrome-extension-installation)
11. [Build and autostart (PowerShell)](#build-and-autostart-powershell)
12. [Testing](#testing)
13. [Troubleshooting](#troubleshooting)

---

## Architecture

```
┌────────────────────────── FlowMinerDaemon.exe (tray, no windows) ──────────────────────────┐
│                                                                                            │
│  GameGuard (psutil, 3 s) ──► is_paused() ◄── manual "Pause / Resume Logging"               │
│                                   │                                                        │
│  WinEventWatcher  SetWinEventHook(FOREGROUND, OBJECT_FOCUS, OBJECT_INVOKED, out-of-context) │
│        └─► UIA worker thread (uiautomation/comtypes): element name, control type, IsPassword│
│  ClipboardWatcher AddClipboardFormatListener on a hidden message-only window               │
│  FileWatcher      watchdog: Downloads / Desktop / Documents (configurable)                 │
│  IngestServer     http://127.0.0.1:18923/event  ◄── Chrome MV3 extension                    │
│                                   │                                                        │
│                     sink(event) ──► privacy.sanitize_event ──► db.Database (SQLite, WAL)    │
│                                                                                            │
│  Scheduler (60 s): wake detection · 24 h purge/VACUUM · Monday 08:00 weekly trigger ───────┼──► FlowMinerDashboard.exe --auto-analyze
└────────────────────────────────────────────────────────────────────────────────────────────┘

FlowMinerDashboard.exe (PySide6)
  compressor.build_digest (14 days → ~15k–45k tokens)
  analyzer.run_analysis → client.models.list() → gemini-4 carbon > neon > hydrogen/newest pro → generate_content(tools=[google_search], thinking=high on carbon)
  → data/reports/report_<ISO_WEEK>.json → KPI cards, filterable table, detail panel
  codegen.generate_code → ready-to-run Python / PowerShell / Chrome-extension script
```

| Module | Role |
|---|---|
| `src/daemon.py` | Tray app (`pystray`) with the menu items **Pause / Resume Logging**, **Open Dashboard**, **Analyze Now (Past 14 Days)** and **Exit**. It also starts the collectors, the HTTP server and the scheduler, and holds a single-instance mutex. |
| `src/collectors.py` | `WinEventWatcher` (foreground and UIA), `ClipboardWatcher`, `FileWatcher`. |
| `src/local_server.py` | Ingestion server for the Chrome extension. It binds to loopback only. |
| `src/game_guard.py` | Process blacklist watcher that pauses all collection. |
| `src/privacy.py` | Sensitive-data guard (whole-event and inline redaction). |
| `src/db.py` | SQLite schema, guarded inserts, 14-day purge, VACUUM, KPI stats. |
| `src/compressor.py` | Sessionizer and cross-week digest builder. |
| `src/analyzer.py` | Weekly trigger rule, model auto-selection, grounded Gemini call, report parsing and saving. |
| `src/codegen.py` | On-demand starter-script generator. |
| `src/dashboard.py` | PySide6 desktop dashboard and Settings tab. |
| `src/singleton.py` | Single-instance dashboard: named mutex, finding and focusing the existing window, request hand-off. |
| `src/appconfig.py` | Paths, `state.json`, `blacklist.json`, `config.json`, `.env`, local auth token and its `config.js` mirror. |
| `src/hardening.py` | NTFS permission hardening (`icacls`) for `.env`, the database, the token, the reports folder and `config.js`. |
| `chrome_extension/` | Manifest V3 extension (`manifest.json`, `background.js`, `content.js`, generated `config.js`). It has no popup and no UI. |

## Repository layout

```
FlowMiner/
├─ README.md                  ← this file (single source of truth)
├─ requirements.txt           ← runtime deps
├─ requirements-dev.txt       ← + pytest, pyinstaller
├─ .env.example               ← GEMINI_API_KEY=
├─ src/
│  ├─ appconfig.py  privacy.py  db.py  compressor.py  analyzer.py  codegen.py
│  ├─ collectors.py  game_guard.py  local_server.py  hardening.py  singleton.py
│  ├─ daemon.py               → FlowMinerDaemon.exe
│  └─ dashboard.py            → FlowMinerDashboard.exe
├─ chrome_extension/
│  ├─ manifest.json  background.js  content.js
│  ├─ config.example.js       ← template
│  └─ config.js               ← generated by the daemon, holds the token (git-ignored)
├─ scripts/
│  ├─ build.ps1               ← PyInstaller --noconsole --onefile → dist/
│  ├─ install_autostart.ps1   ← hardens permissions, then Task Scheduler "At log on", hidden, restart on failure
│  ├─ harden_permissions.ps1  ← icacls: current user + SYSTEM only
│  └─ uninstall_autostart.ps1
├─ tests/
│  ├─ seed_mock_logs.py       ← realistic 14-day multi-week mock data
│  ├─ conftest.py  test_db.py  test_compressor.py  test_local_server.py  test_analyzer.py  test_security.py  test_singleton.py
└─ data/                      ← runtime data (git-ignored except defaults)
   ├─ activity_logs.db        ← SQLite, 14-day rolling
   ├─ auth_token.txt          ← local endpoint secret, secrets.token_hex(32)
   ├─ state.json              ← last_weekly_analysis_week, last_auto_launch
   ├─ blacklist.json          ← {"processes": [...]}
   ├─ config.json             ← tracked_folders, model_override
   ├─ daemon.log              ← rotating log (1 MB × 3)
   ├─ reports/report_<ISO_WEEK>.json
   └─ scripts/                ← default save location for generated code
```

All paths resolve from **FLOWMINER_HOME**. By default this is the repo root (`D:\App_Portforlios\FlowMiner`). For the built exes it is the folder that contains `dist\`. Tests override it with the `FLOWMINER_HOME` environment variable.

## Data flow

1. **Capture.** Each collector builds an event dict (`source`, `event_type`, `app_name`, `window_title`, `url`, `control_type`, `element_name`, `text`, `detail`) and calls `sink()`. Nothing is captured while `is_paused()` is true.

   | Source | Event types |
   |---|---|
   | `os` | `FOCUS_CHANGE` |
   | `uia` | `UI_CLICK` (invoked element), `UI_FOCUS` (Edit, Document or ComboBox that gets focus) |
   | `clipboard` | `CLIPBOARD_COPY` (full text, source app, foreground title, last Chrome URL) |
   | `fs` | `FILE_CREATED`, `FILE_RENAMED`, `FILE_MOVED` |
   | `chrome` | `CHROME_TAB_ACTIVATED`, `CHROME_NAVIGATE`, `CHROME_CLICK`, `CHROME_COPY`, `CHROME_FORM_SUBMIT` |

2. **Guard.** `db.Database.insert_event` always passes the event through `privacy.sanitize_event` before writing it (see the privacy section below).
3. **Store.** The event goes into the SQLite `events` table (WAL mode), indexed on `timestamp`. Each text field is capped at 20,000 characters.
4. **Retain.** When the daemon starts, and every 24 hours after that, it deletes rows where `timestamp < now - 14 days`. It runs `VACUUM` when the last VACUUM is 7 or more days old.
5. **Compress.** `compressor.build_digest` does the following:
   - collapses consecutive duplicate events
   - splits sessions at 10-minute idle gaps
   - tags each session `Week 1 (Days 1-7)` or `Week 2 (Days 8-14)`
   - renders numbered step chains with text previews
   - adds cross-week aggregates (time by app, top web locations, app switches, recurring 3-step chains with per-week counts)
   - shrinks previews and steps until the digest is under 45k tokens
6. **Analyze.** `analyzer.run_analysis` sends one Gemini call with Google Search grounding and saves the result to `data/reports/report_<ISO_WEEK>.json`.
7. **Act.** The dashboard shows the report. **Generate Ready-to-Run Code** calls `codegen.generate_code`.

## Privacy and security rules

- **Local only.** The only network traffic is (a) the Chrome extension posting to `127.0.0.1:18923` and (b) the dashboard calling the Gemini API when you run an analysis or generate code. The daemon never talks to the internet.
- **Loopback server hardening** (`src/local_server.py`):
  - **Auth token.** On first start the daemon creates `data/auth_token.txt` with `secrets.token_hex(32)` and mirrors it into `chrome_extension/config.js`. Every GET and POST must send it as `X-FlowMiner-Token`, and the server compares it in constant time. Requests without a valid token get **403** and nothing is stored. This stops local malware or scripts from injecting poisoned events (prompt injection) into the log that Gemini later reads. To rotate the token, delete `data/auth_token.txt`, restart the daemon and reload the extension.
  - It binds to `127.0.0.1` only. Asking it to bind to any other host raises an error, and because it never listens on an external interface, Windows Firewall does not prompt.
  - It accepts requests with no `Origin` or with a `chrome-extension://` origin. Requests from web-page origins get **403**.
  - The custom token header also forces a CORS pre-flight, so web pages cannot send blind "simple" POSTs.
  - The `Host` header must be `127.0.0.1:18923` or `localhost:18923`, which blocks DNS rebinding.
  - Bodies are limited to 256 KB of JSON, with at most 200 events per batch, and only whitelisted `event_type`s are accepted.
- **Whole-event redaction.** For the cases below, every text field becomes `[REDACTED_SENSITIVE]`. URLs keep only `scheme://host/`.
  - password controls: UIA `IsPassword`, `input[type="password"]`, and forms that contain a password field
  - password managers: 1Password, Bitwarden, KeePass/KeePassXC, LastPass, Dashlane, NordPass, RoboForm, Enpass, Proton Pass
  - secret windows: any window title containing `.env`, `credential`, `secret` or `keychain` (for example `.env - Visual Studio Code`, `credentials.json - Notepad`, Keychain Access)
  - clipboard content flagged by Windows with `ExcludeClipboardContentFromMonitorProcessing` or `CanIncludeInClipboardHistory=0`
  - sensitive domains: banks (including KB, Shinhan, Woori, Hana, IBK, NongHyup and KakaoBank), payments, crypto, identity providers, tax and government sites, any host label containing `bank`, and login, OAuth, MFA or password paths
- **Inline redaction** of the following patterns in every other event:
  - credit-card numbers (Luhn-checked)
  - US SSNs and Korean resident registration numbers
  - API keys: OpenAI/Anthropic `sk-`, Google `AIza`, GitHub `ghp_`/`github_pat_`, AWS `AKIA`, Slack `xox`, Stripe keys
  - `Bearer` tokens, JWTs (`eyJ…​.eyJ…`, with or without a signature) and PEM private keys
  - `password=` / `api_key:` / `token=`-style pairs
  - secret-looking URL query or fragment parameters (`token`, `key`, `code`, `session`, `sig`, …)
- Chrome form submits record field **names** only, never values. The content script never records keystrokes.
- Redacted rows have `redacted = 1`.
- **NTFS permissions.** `.env`, `data/activity_logs.db` (and its `-wal`/`-shm` files), `data/auth_token.txt`, `data/reports/` and `chrome_extension/config.js` are limited to the current Windows user and SYSTEM. Inheritance is removed with `icacls /inheritance:r /grant:r "<DOMAIN\user>:(F)" "*S-1-5-18:(F)"`; S-1-5-18 is SYSTEM's SID, which works on any Windows display language. The daemon applies this on every start (`src/hardening.py`), the dashboard applies it after saving the API key, and `scripts/install_autostart.ps1` runs `scripts/harden_permissions.ps1` first. Other non-admin accounts on the PC cannot read the key or the logs.
- **Git hygiene.** `.env`, `data/*.db`, `data/auth_token.txt`, `chrome_extension/config.js`, `data/state.json`, `data/config.json`, logs, `data/reports/*`, `dist/`, `build/`, `*.spec` and `*.exe` are all git-ignored.

## Anti-cheat safety and game guard

- **Strict ban:** FlowMiner never installs `WH_KEYBOARD_LL` or `WH_MOUSE_LL` hooks. Input context comes only from accessibility events (`SetWinEventHook` with `WINEVENT_OUTOFCONTEXT`), UI Automation, the clipboard listener, file-system notifications and the Chrome extension.
- `GameGuard` checks running processes every 3 seconds against `data/blacklist.json` (reloaded every 30 seconds). The default blacklist is:
  ```json
  {"processes": ["League of Legends.exe", "LeagueClient.exe", "VALORANT-Win64-Shipping.exe"]}
  ```
- While any blacklisted process runs, **all** collection pauses: foreground, UI Automation, clipboard, file events and HTTP ingestion. The HTTP server answers `202 {"paused": true}`. Collection resumes automatically when the process exits, and the tray icon turns grey while paused.
- `vgtray.exe` (the Riot Vanguard tray app) is **deliberately not** on the default blacklist. It runs all the time once Vanguard is installed, so listing it would pause logging permanently. The game executables above cover actual play sessions, and FlowMiner installs no input hooks for Vanguard to conflict with. You can still add it in **Settings → Game / app blacklist** if you want logging to stop whenever Vanguard is loaded.

## Monday 8:00 AM trigger logic

The daemon checks the following when it starts, after a wake from sleep (a scheduler tick that arrives more than 150 seconds late), and every 60 seconds:

```python
monday_8am = this ISO week's Monday at 08:00 (local time)
due = now >= monday_8am and state["last_weekly_analysis_week"] != "<ISO_YEAR>-W<ISO_WEEK>"
```

- If the condition is true, the daemon launches `FlowMinerDashboard.exe --auto-analyze` (in dev mode, `pythonw src/dashboard.py --auto-analyze`). This also covers a first boot on Tuesday or Wednesday, because the check is "has Monday 08:00 passed", not "is it Monday 08:00".
- The dashboard writes `last_weekly_analysis_week` to `data/state.json` only after the analysis **completes successfully**.
- If the analysis fails (for example, no API key or no network), the daemon relaunches it at most once every 6 hours for that week (`state["last_auto_launch"]`).
- The ISO year rollover is handled, for example `2026-W53` → `2027-W01`.

## Gemini analysis

- **SDK:** the official `google-genai` (`from google import genai`).
- **Model auto-selection** (`analyzer.select_model`, also used by `codegen`) favours maximum reasoning over speed. It picks the first tier that `client.models.list()` offers:
  1. a Settings override, if set;
  2. **`gemini-4-carbon`**, or any newer Gemini 4+ carbon model (for example `gemini-4.5-carbon`);
  3. **`gemini-4-neon`** (Gemini 4+);
  4. **`gemini-4-hydrogen`** or the newest `gemini-*-pro`, whichever has the higher version;
  5. the fallback `gemini-2.5-pro`.

  `gemini-3.1-pro-preview` is therefore never chosen while a carbon or neon model is available.
  - Only models that support `generateContent` are considered.
  - Names must match `gemini-<version>-<carbon|neon|hydrogen|pro>[-suffix]`. Carbon, neon and hydrogen count only from version 4. Variants for TTS, image, embedding, audio, live, computer-use and `customtools` are excluded.
  - Within a tier, the higher version wins. For the same version, stable beats preview, and a newer date suffix wins.
- **Thinking:** carbon models run with `thinking_config=ThinkingConfig(thinking_level="high")`, both for the weekly analysis and for code generation. The report records this as `"thinking_level": "high"`. Other models use their defaults.
- **Grounding:** `GenerateContentConfig(tools=[Tool(google_search=GoogleSearch())])`. The prompt tells Gemini to check reviews, benchmarks and releases from the **past 30 days**. It also tells it to prefer **free, local-first** tools for this Windows stack (Python, PowerShell, Chrome extensions, Excel/Google Sheets, Power Automate Desktop/Copilot Studio, AutoHotkey, local LLMs) before paid SaaS.
- **Cross-week filter:** a workflow is kept only if it appears in both weeks, or at least 3 times in total.
- **Report** `data/reports/report_<ISO_WEEK>.json`:
  ```json
  {
    "iso_week": "2026-W51", "generated_at": "…", "model": "gemini-4-carbon", "thinking_level": "high", "summary": "…",
    "workflows": [{
      "priority_rank": 1,
      "workflow_name": "LinkedIn job → Google Sheets tracker",
      "observed_pattern": ["Chrome: linkedin.com/jobs/view/{id}", "copy title", "Sheets: click A42", "…"],
      "frequency_14d": "Total 20 times (Week 1: 8, Week 2: 12)",
      "weekly_time_saved_mins": 45,
      "automation_level": "Full Automation",
      "automation_rationale": "…",
      "recommended_tools": [{"name": "…", "cost": "Free / Local", "why": "…", "recent_review_insight": "…", "source_url": "…"}],
      "implementation_summary": "…"
    }],
    "grounding_sources": [{"title": "…", "uri": "…"}], "search_queries": ["…"],
    "digest_stats": {…}, "digest_tokens_est": 13010
  }
  ```
- The model returns JSON inside its text. `analyzer.extract_json` tolerates code fences and surrounding prose, and `normalize_report` coerces the field types.

## Dashboard

`python src/dashboard.py [--analyze-now | --auto-analyze]` or `dist\FlowMinerDashboard.exe`.

- **Single instance** (`src/singleton.py`). Only one dashboard window ever exists:
  - The dashboard takes the named mutex `Local\FlowMinerDashboardSingleton` at startup.
  - If a second launch finds it taken (`ERROR_ALREADY_EXISTS`, 183), it writes its request (`show`, `analyze-now` or `auto-analyze`) to `data/dashboard_request.json`, restores the existing window (`SW_RESTORE`), brings it to the foreground, and exits with code 0.
  - The running window checks for requests every 0.7 s. It raises itself, and `--auto-analyze` / `--analyze-now` start an analysis there. If an analysis is already running, a new one is not started, but an `auto-analyze` request still marks the week as done when it finishes.
  - The daemon's tray items (**Open Dashboard**, **Analyze Now**) and the weekly trigger check for an existing dashboard window or process first, and focus or signal it instead of spawning a new one.

- **Insights tab**
  - KPI cards: **14-Day Logged Hours** (gaps between events, each capped at 5 minutes), **Active Apps Tracked**, **Recurring Workflows Found** and **Est. Weekly Time Reclaimable**.
  - A filterable recommendations table (**All**, **Full Automation**, **Half Automation**).
  - A detail panel that shows the observed chain, the reason for Full or Half automation, tool review insights with source links, and the implementation summary.
  - **Generate Ready-to-Run Code** asks the report's model (with high thinking on carbon) for a complete Python, PowerShell or Chrome-extension starter script. The dialog has **Copy to Clipboard** and **Save Script to Disk** (default folder `data/scripts/`).
- **Settings tab**
  - `GEMINI_API_KEY`, saved to `.env`.
  - The auto-selected model (with **Detect best model**) and an optional override.
  - A `blacklist.json` editor.
  - Tracked folders, saved to `data/config.json`. Restart the daemon to apply them.

## Setup (development)

Requirements: Windows 10/11, Python 3.12 (64-bit), Google Chrome.

```powershell
cd D:\App_Portforlios\FlowMiner
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env    # then put your key in .env, or use Dashboard > Settings
```

Run in dev mode:

```powershell
.\.venv\Scripts\pythonw.exe src\daemon.py          # tray daemon (pythonw = no console)
.\.venv\Scripts\python.exe src\dashboard.py         # dashboard
.\.venv\Scripts\python.exe src\analyzer.py --dry-run      # print the 14-day digest, no API call
.\.venv\Scripts\python.exe src\analyzer.py --list-models  # print the auto-selected Gemini model
.\.venv\Scripts\python.exe src\analyzer.py                # full analysis from the CLI
```

## Chrome extension installation

1. Start the daemon once (tray app or scheduled task). It writes `chrome_extension\config.js` with the local auth token.
2. Open `chrome://extensions` in Chrome.
3. Turn on **Developer mode** (top-right toggle).
4. Click **Load unpacked** and select `D:\App_Portforlios\FlowMiner\chrome_extension`.
5. The extension, **FlowMiner Local Bridge**, has no popup or icon UI. It needs the `tabs` permission and host access only to `http://127.0.0.1:18923/*`. It runs on `http(s)` pages, and incognito is not allowed.
6. Check that it works. Opening `http://127.0.0.1:18923/health` in a browser tab returns **403**, because the tab sends no token, and that is expected. To check with the token:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:18923/health -Headers @{ 'X-FlowMiner-Token' = (Get-Content data\auth_token.txt) }
   ```
   Browse for a minute, then run `python src/analyzer.py --dry-run` and look for `Chrome open …` lines.

The extension batches events every 1.5 seconds. If the daemon is offline or paused, or `config.js` has no token, it drops them silently. After you edit the extension files, or after the token changes, click **Reload** on the extension card.

## Build and autostart (PowerShell)

```powershell
# 1) Build both exes into dist\ (PyInstaller --noconsole --onefile)
powershell -ExecutionPolicy Bypass -File scripts\build.ps1          # add -Clean for a fresh build

# 2) Harden file permissions, register FlowMinerDaemon.exe in Task Scheduler (At log on, hidden,
#    restart on failure every 1 min) and start it now
#    (harden_permissions.ps1 can also be run on its own)
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
#    or, without building: run the venv's pythonw src\daemon.py at log on
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -DevMode

# 3) Remove autostart (data is kept)
powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
```

`FlowMinerDaemon.exe` and `FlowMinerDashboard.exe` must stay side by side in `dist\`. The daemon launches the dashboard from its own folder, and both store data in `..\data`.

## Testing

```powershell
.\.venv\Scripts\python.exe tests\seed_mock_logs.py --reset   # 14 days of realistic multi-week mock data
.\.venv\Scripts\python.exe -m pytest -q                       # unit + integration tests
```

`seed_mock_logs.py` generates these recurring patterns, which appear in both weeks:

1. Coursera transcript → Gemini → Notepad notes, on weekday evenings.
2. LinkedIn job details → Google Sheets job tracker.
3. Downloads invoice PDF → rename → move to `Documents\Invoices`.
4. Daily standup: Slack → Jira → VS Code.

It also adds one-off noise and sensitive events (a bank login page, a card number, a 1Password copy, an API key) that must be redacted.

Test coverage:

| File | Covers |
|---|---|
| `test_db.py` | insert/fetch; password-control, password-manager and sensitive-domain redaction; inline patterns (card, SSN, RRN, API keys, JWT, Bearer, `password=`); URL query scrubbing; **14-day purge**; VACUUM schedule; KPI stats |
| `test_compressor.py` | duplicate collapsing, sessionizing, week tagging, URL id normalization, cross-week digest on mock data, token budget |
| `test_local_server.py` | real HTTP against `127.0.0.1`: batch ingest, redaction via the endpoint, web-origin rejection, token required on every request, DNS-rebinding Host check, bad JSON or type, pause handling, size limit, loopback-only bind |
| `test_analyzer.py` | Monday 08:00 trigger (including Wednesday first boot and ISO-year rollover), state recording, model priority (carbon > neon > hydrogen/newest pro, fallback), high thinking on carbon for analysis and codegen, JSON extraction and normalization, end-to-end analysis with a mocked Gemini client (grounding tool, report file, sources), codegen parsing, game guard pause/resume, default blacklist (Vanguard's `vgtray.exe` does not pause logging) |
| `test_security.py` | auth token creation and reuse, `config.js` mirror, `.gitignore` entries, `icacls` arguments, real NTFS ACL check (only the current user and SYSTEM, no inherited entries), `harden_all` coverage, secret-window redaction (`.env`, credentials, secret, keychain), expanded JWT/PAT/`sk-ant`/`AIza` patterns |
| `test_singleton.py` | second mutex reports already-running; request hand-off (consumed once, stale or invalid requests ignored); focus-instead-of-spawn decision, including a dashboard that is still starting; the daemon never spawns when a dashboard exists; a real minimized Win32 window is found and restored |

`test_local_server.py` also covers the token: requests with no token, a wrong token or only the old `X-FlowMiner` header get 403 and nothing is stored, and a valid token gets 200.

The tests never touch the real `data/` folder, because each test gets its own `FLOWMINER_HOME`, and they never call the real Gemini API.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Nothing is logged and the tray icon is grey | A blacklisted process is running (see the game guard section above), or logging was paused manually. Check the first tray menu line and `data/daemon.log`. |
| Chrome events are missing | Make sure the daemon is running and `/health` answers 200 with the token (see the Chrome extension section), `chrome_extension\config.js` exists, the extension was reloaded after the token was created, and nothing else uses port 18923 (`Get-NetTCPConnection -LocalPort 18923`). |
| 403 from `127.0.0.1:18923` | Expected for any request without `X-FlowMiner-Token`. If the extension gets 403, the token changed: reload the extension. |
| "GEMINI_API_KEY is not set" | Go to Dashboard → Settings → Gemini API key → Save. The key is stored in `.env`. |
| Wrong or unavailable model | Set an override in Settings, for example `gemini-2.5-pro`. |
| Two daemons running | Not possible: a named mutex `Local\FlowMinerDaemon` makes the second instance exit. |
