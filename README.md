<p align="center">
  <img src="assets/banner.jpg" alt="Gemini PC Agent Banner" width="100%" />
</p>

# Gemini Web → PC Agent (Windows, Linux & macOS)

> **中文用户**：macOS 完整安装、后台配置与接入指南请见 [docs/MACOS_GUIDE.md](docs/MACOS_GUIDE.md)。

An **MCP (Model Context Protocol) server + offline-first Local Admin Dashboard** that lets **Gemini Web** (`gemini.google.com`) safely control your Windows PC, Linux machine, or Mac: run shell commands, edit files, inspect UI, automate browsers, manage Git repositories, and bridge external MCP servers — all protected by granular security guardrails.

```
Gemini Web (gemini.google.com)                 Your Browser (localhost ONLY)
        │  HTTPS + Shared Secret                       │  http://127.0.0.1:8768
        ▼                                              ▼
Tailscale Funnel / Serve (or Cloudflare)       Local Admin Dashboard (admin.py)
        │  → http://127.0.0.1:8767                     │  (admin-token.txt + CSRF + TOTP)
        ▼                                              │
OS-named PC Agent (server.py — 61 tools) ◄── config.json ──► watchdog.py
        │                                                       (auto-restart + scheduler)
        ▼
Windows 10/11, Linux Desktop/Headless, macOS + External MCP Hub (mcp_servers.json)
```

---

## Key Features

- **61 Built-in MCP Tools + 4 Resources + 3 Prompts**:
  - **Shell & Background Jobs**: `run_command` (PowerShell/cmd on Windows; `zsh`/`bash`/`sh` on macOS; `bash`/`sh` on Linux), `start_job`, `get_job_output`, `list_jobs`, `stop_job`
  - **Files & Images**: `read_file` (line ranges + mtime cache), `edit_file` (partial patch), `write_file`, `read_image`, `list_directory`, `search_files`, `delete_path`, `move_path`
  - **Screen & UI Automation**: `take_screenshot` (multi-monitor, region, window, coordinate grid overlay, JPEG/resize), `get_screen_info`, `inspect_ui` *(Windows-only)*, `click_element` *(Windows-only)*
  - **Mouse, Keyboard & Window Control**: `mouse_*`, `type_text`, `press_key`, `clipboard`, `clipboard_history`, `clipboard_image`, `list_windows`, `focus_window`, `close_window`, `wait_for_window`, `sleep_seconds`, `resize_move_window`, `set_window_state`
  - **Browser Automation (Playwright)**: `browser_open`, `browser_click`, `browser_type`, `browser_read`, `browser_screenshot`, `browser_close`
  - **Git & System Power**: `git_status`, `git_diff`, `git_branch`, `git_commit`, `get_system_info`, `list_processes`, `kill_process`, `open_application`, `prevent_sleep`, `get_battery_info`, `set_volume`, `lock_screen`
  - **Obsidian Vault (Native)**: `obsidian_list`, `obsidian_search`, `obsidian_read`, `obsidian_write` (strict vault confinement + Undo snapshots)
  - **Context & Prompt Library**: `agent_bootstrap` (loads `AGENT_RULES.md`, `memory.md` summary, live OS/arch/display runtime info & `prompts.json` catalog metadata via MCP tool result), `prompt_list`, `prompt_get`
  - **Productivity**: `notify_user` (Windows Toast / Linux notify-send / macOS osascript / ntfy), `memory_read`, `memory_write`
  - **MCP Resources**: `pc://system/summary`, `pc://memory`, `pc://logs/recent`, `pc://agent/rules`
  - **MCP Prompts**: `daily_health_check`, `safe_workspace_cleanup`, `agent_bootstrap`
- **Agentic Brain (`AGENT_RULES.md`)**: Choose from 4 persona presets (`coding`, `assistant`, `obsidian`, `custom`) or write custom instructions editable in the Dashboard, delivered to Gemini Web on `agent_bootstrap` calls (and exposed via `pc://agent/rules` & MCP instructions for clients that support them).
- **Multi-App External MCP Hub**: Connect other MCP servers (`stdio`, `http`, or `sse` — e.g., Obsidian, Notion, Blender, SQLite) from the Dashboard and expose them through the same Gemini endpoint (`<server_id>__<tool>`).
- **Granular Security & Control**:
  - **Multi-Profile Security Presets**: 1-click switch between `safe_coding`, `read_only`, and `full_control` or create custom profiles (`profiles.json`).
  - **Access Scope Modes**: `Full Access`, `Project Folders Only`, `Apps Only`, or `Project + Apps` (hot-reload).
  - **Per-Tool Policies**: `allow` / `ask` / `deny` (denied tools are dynamically hidden from `list_tools`).
  - **Live Approval Queue**: Tools set to `ask` pause and show an impact card in the Dashboard for 1-click Approve/Deny.
  - **Undo Stack + Diff Viewer**: Automatic snapshots before `write_file`/`edit_file`/`delete_path`/`move_path` with 1-click restore.
  - **Hardening**: Separate MCP & Admin tokens, constant-time verification, CSRF protection, optional TOTP 2FA, sliding-window rate limiter, command regex denylist, shared secret & API-key pattern redaction/write-blocking across `memory_*`, `agent_bootstrap`, `prompt_*`, and shell stdout, plus **Emergency Kill**.
- **Offline-First Local Admin Dashboard (`http://127.0.0.1:8768`)**: Zero npm/CDN dependencies, **Update Notification Banner** (`GET /api/update/check`), **Dark & Light theme toggle**, **5-language switcher** (`English`, `Bahasa Indonesia`, full Simplified Chinese `中文` localization, `日本語`, `Español`), configurable persistent login duration (`2h`–`30d`), SSE live status & audit log stream, CPU/RAM/Disk sparklines, OS login autostart ON/OFF toggle (Windows Startup / Linux systemd or XDG / macOS launchd), screenshot gallery, prompt library, persistent `memory.md` & `AGENT_RULES.md` editors, and local scheduled tasks.

---

## Dashboard Preview

<p align="center">
  <img src="docs/gemini-pc-agent-dashboard-light.jpg" alt="Gemini PC Agent Local Admin Dashboard (Light Mode)" width="100%" />
</p>

---

## Quick Start (Windows 10/11)

### Prerequisites
- **Windows 10/11** (interactive logged-in desktop session required for GUI tools)
- **Python 3.11 – 3.14**
- **Tailscale** (recommended — gives a free, permanent `https://<your-host>.ts.net` URL) or **cloudflared** (temporary URL)

### 1. Tailscale One-Time Setup (Recommended for Permanent URL)
If you want a permanent HTTPS URL that never changes across restarts:
1. **Install & Sign In**: Download Tailscale for Windows from https://tailscale.com/download/windows and sign in from the system tray icon.
2. **Enable MagicDNS & HTTPS Certificates**: Open the [Tailscale Admin Console → DNS](https://login.tailscale.com/admin/dns), ensure **MagicDNS** is **ON**, then scroll down and click **Enable HTTPS**.
3. **Enable Funnel (one-time)**: Run once in PowerShell:
   ```powershell
   tailscale funnel --bg 8767
   ```
   If Funnel is not enabled on your tailnet yet, Tailscale will print an approval link — open it in your browser and click **Enable Funnel**.
   > Want private tailnet-only access instead of public Funnel? Switch `tunnel.expose` to `"private"` in the Dashboard **Settings** tab (uses `tailscale serve`).

### 2. 1-Line Installer or Manual Setup
Fastest — install or update with one PowerShell command:
```powershell
irm https://raw.githubusercontent.com/AmajinXLab/gemini-pc-agent/main/install.ps1 | iex
```
Or clone and run manually:
```powershell
git clone https://github.com/AmajinXLab/gemini-pc-agent.git
cd gemini-pc-agent
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
`setup.ps1` automatically creates an isolated `.venv` (pinning `mcp==1.30.0`), installs all dependencies, copies `config.example.json` → `config.json`, and generates `secret-token.txt` & `admin-token.txt` with user-only ACLs.

### 3. Start the Agent
```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1 -Mode tailscale
```
Other modes:
```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1 -Mode cloudflare  # temporary trycloudflare URL
powershell -ExecutionPolicy Bypass -File .\start.ps1 -Mode none        # local only (127.0.0.1:8767)
```
Your full MCP URL (`https://<your-host>.ts.net/<TOKEN>/mcp`) is saved to `public-url.txt` and copied to your clipboard automatically.

### 4. Open Local Admin Dashboard
Open **`http://127.0.0.1:8768`** in your browser and log in with the token in `admin-token.txt`.
From here you can toggle **Windows Autostart (ON/OFF)**, set **Access Scope** (`Full` / `Project Folders` / `Apps Only` / `Project + Apps`), configure tool policies, approve `ask` requests, connect external MCP apps, and monitor live logs.

### 5. Connect to Gemini Web
1. Open `gemini.google.com` → **Settings** → **Connected Apps** → **Custom apps** → **Add a custom app**.
2. Paste your MCP URL: `https://<your-host>.ts.net/<TOKEN>/mcp`
3. Approve the connection — Gemini can now see and invoke your enabled PC tools.
4. *(Recommended)* Import [gemini-web-skill/SKILL.md](gemini-web-skill/SKILL.md) into your Gemini Web Skill / Gem instructions so Gemini calls `agent_bootstrap` at session startup and uses `prompt_list` / `prompt_get` / `memory_*` reliably (see [gemini-web-verification.md](gemini-web-skill/references/gemini-web-verification.md)).

---

## Quick Start (Linux — Ubuntu / Debian / Mint / Fedora / Arch)

Works on **Linux Desktop (X11 & Wayland)** and **Headless / VPS servers** using the exact same repository.

### 1. 1-Line Installer or Manual Setup
Fastest — install or update with one command:
```bash
curl -fsSL https://raw.githubusercontent.com/AmajinXLab/gemini-pc-agent/main/install.sh | bash
```
Or clone and run manually:
```bash
git clone https://github.com/AmajinXLab/gemini-pc-agent.git
cd gemini-pc-agent
chmod +x setup.sh start.sh new-token.sh
./setup.sh
```
> On Ubuntu/Debian/Linux Mint, ensure `python3-venv` is installed (`sudo apt install -y python3-venv`).
> For Linux **Desktop** GUI/window/screenshot tools, optionally install:
> - **X11**: `sudo apt install -y wmctrl xdotool scrot xclip libnotify-bin`
> - **Wayland**: `sudo apt install -y grim wl-clipboard libnotify-bin`

### 2. Start & Check the Agent
```bash
./start.sh --mode tailscale    # permanent Tailscale Funnel URL
./start.sh --mode cloudflare   # temporary trycloudflare URL
./start.sh --mode none         # local only (127.0.0.1:8767)
./start.sh --status            # health check
./start.sh --stop              # stop all processes cleanly
```

### 3. Open Local Admin Dashboard (Local or via SSH Tunnel)
- **Desktop machine**: open **`http://127.0.0.1:8768`** and sign in with `admin-token.txt`.
- **Headless / remote server**: forward the localhost port safely over SSH:
  ```bash
  ssh -L 18768:127.0.0.1:8768 user@your-linux-host
  ```
  Then open **`http://127.0.0.1:18768`** in your local browser.

---

## Quick Start (macOS — Apple Silicon / Intel)

> 中文详细教程请见 [docs/MACOS_GUIDE.md](docs/MACOS_GUIDE.md)。

### 1. Prerequisites & Setup

- **Python 3.11 – 3.14**, including `venv` and `ensurepip`, from [python.org](https://www.python.org/downloads/macos/) or Homebrew (`brew install python`). The setup uses an isolated `.venv`, not Apple's system Python.
- **Tailscale** for a permanent URL, **cloudflared** for a temporary URL (`brew install cloudflared`), or neither for local-only mode.
- A **logged-in macOS desktop session** for GUI tools. Shell/files/headless browser operations do not need GUI permissions.

Install/update using the same shell installer as Linux:
```bash
curl -fsSL https://raw.githubusercontent.com/AmajinXLab/gemini-pc-agent/main/install.sh | bash
```
Or set up manually:
```bash
git clone https://github.com/AmajinXLab/gemini-pc-agent.git
cd gemini-pc-agent
chmod +x setup.sh start.sh new-token.sh install-autostart.sh
./setup.sh
```
The scripts work with macOS's bundled **Bash 3.2**. Setup checks the native `screencapture`, `pbcopy`/`pbpaste`, `osascript`, and `caffeinate` tools plus optional Tailscale/cloudflared; it does not install system services.

For Tailscale, [install the macOS app](https://tailscale.com/download/mac), open it, and sign in. Enable MagicDNS, HTTPS certificates, and Funnel in your tailnet for public mode (or use `tunnel.expose: "private"` for tailnet-only Serve). If `tailscale` is not on `PATH`, the startup scripts and diagnostics also find **`/Applications/Tailscale.app/Contents/MacOS/Tailscale`**.

### 2. Start, Diagnose & Connect

```bash
./start.sh --mode tailscale    # permanent Tailscale Funnel URL
./start.sh --mode cloudflare   # temporary trycloudflare URL
./start.sh --mode none         # local only
./start.sh --status
./start.sh --doctor            # read-only checks, including macOS tool/TCC guidance
./start.sh --doctor --json
```
Open **`http://127.0.0.1:8768`**, log in with `admin-token.txt`, configure at least one allowed project folder and a security preset (e.g. `read_only` or `safe_coding` — fresh installs default to deny-all `0 Tools` for safety), and connect Gemini Web using the MCP URL in `public-url.txt` (also copied using `pbcopy` when a tunnel URL is available). The default node name is **`MacOSPCAgent`**; override `server.name` in Settings if desired.

### 3. Grant macOS GUI Permissions (TCC)

In **System Settings → Privacy & Security**, allow the launching **Terminal app and/or Python executable** as requested by macOS:
- **Screen Recording** (called **Screen & System Audio Recording** on some releases) for screenshots.
- **Accessibility** for mouse/keyboard injection and window control.
- **Automation → System Events** if prompted by AppleScript window operations.

Quit and reopen the launching app or restart the agent after granting access. A launchd-started Python may need its own approval even if Terminal is already approved. Tool detection does **not** verify TCC permission; `--doctor` does not capture the screen, inject input, or trigger consent prompts. Native window operations are best-effort and app-dependent; Windows UIA tools remain Windows-only. A remote SSH session is not a substitute for an unlocked desktop session.

### 4. Login Autostart (Optional, Non-Destructive)

```bash
./install-autostart.sh --status
./install-autostart.sh --enable
./install-autostart.sh --disable
```
The Dashboard's autostart toggle and this script delegate to the same `platform_os` backend, which generates a per-user **launchd LaunchAgent** in `~/Library/LaunchAgents`. Enabling installs the entry for **future logins**; it does not start or restart the running agent. Disabling only removes the login entry: it does **not** stop active services, remove tokens/config/logs, or reset Tailscale. Use `./start.sh --stop` separately when you actually want to stop the agent.

---

## Platform Support Matrix

| Feature Category | Windows 10/11 | macOS | Linux X11 | Linux Wayland | Linux Headless / VPS |
|---|---|---|---|---|---|
| Shell, Background Jobs & Scheduler | PowerShell / cmd | `zsh` (default) / `bash` / `sh` | `bash` / `sh` | `bash` / `sh` | `bash` / `sh` |
| Files, Git & External MCP Hub | Full | Full | Full | Full | Full |
| Admin Dashboard & Guardrails | Full | Full | Full | Full | Full (via SSH tunnel) |
| Browser Automation (Playwright) | Full | Full (browser install required) | Full | Full | Headless Chromium |
| Screenshot & Clipboard | Full | `screencapture` / `pbcopy` / `pbpaste` (Screen Recording permission) | `scrot` / `xclip` | `grim` / `wl-paste` | Not applicable (no display) |
| Window Control / UI Automation | Win32 + .NET UIA | AppleScript/System Events; Accessibility/Automation permission; no Windows UIA | `wmctrl` / `xdotool` | Limited by compositor | Not applicable (no display) |
| Login Autostart Toggle | Startup Folder | Per-user launchd LaunchAgent (future logins) | `systemd --user` / `.desktop` | `systemd --user` / `.desktop` | `systemd --user` |
| Power, Volume, Battery & Lock | Native Win32 | `caffeinate` / `pmset` / `osascript` / `CGSession` | `systemd-inhibit` / `wpctl` | `systemd-inhibit` / `wpctl` | `systemd-inhibit` |

> macOS `set_window_state("maximize")` uses native fullscreen and therefore requires the target app to support fullscreen; `restore` exits fullscreen and unminimizes. `lock_screen` uses a real session lock (`CGSession -suspend`, or the Control-Command-Q Lock Screen shortcut as fallback); display sleep is never treated as a lock.

---

## Useful Commands

| Windows (`PowerShell`) | Linux / macOS (`bash`) | Description |
|---|---|---|
| `.\start.ps1` | `./start.sh` | Start / restart agent using `config.json` |
| `.\start.ps1 -Status` | `./start.sh --status` | Check Watchdog, MCP, Admin & Public health |
| `.\start.ps1 -Stop` | `./start.sh --stop` | Stop MCP server, Admin Dashboard, Watchdog & tunnel |
| `.\new-token.ps1 -Force` | `./new-token.sh --force` | Rotate MCP `secret-token.txt` |
| `.\new-token.ps1 -Admin -Force` | `./new-token.sh --admin --force` | Rotate Dashboard `admin-token.txt` |
| `.\install-shortcuts.ps1` | — | Create Windows Desktop & Start Menu shortcuts |

## Verification Tests

```powershell
.\.venv\Scripts\python.exe .\tests\test_auth.py https://<your-host>.ts.net (Get-Content .\secret-token.txt -Raw).Trim()
.\.venv\Scripts\python.exe .\tests\test_tools.py (Get-Content .\public-url.txt -Raw).Trim()
.\.venv\Scripts\python.exe .\tests\test_guardrails.py
.\.venv\Scripts\python.exe .\tests\test_phase3.py
.\.venv\Scripts\python.exe .\tests\test_phase4.py
.\.venv\Scripts\python.exe .\tests\test_phase5.py
.\.venv\Scripts\python.exe .\tests\test_phase6a.py
.\.venv\Scripts\python.exe .\tests\test_phase6b.py
.\.venv\Scripts\python.exe .\tests\test_phase7.py
.\.venv\Scripts\python.exe .\tests\test_phase8_context.py
```

## Troubleshooting: Frequent Disconnects

If Gemini Web occasionally drops the MCP connection even in Tailscale mode:
1. **Use `stateless_http: true` & `keep_alive_timeout: 120` (default since `v1.2.1+`)**: Avoids server-side session-expiry `404` errors (`mcp-session-id` mismatch) and helps survive brief Tailscale DERP network blips. **Note on restarts (`INC-008`):** restarting the agent during an active Gemini Web session can still trigger temporary upstream connector backoff (~20s timeouts or hidden tools until Gemini Web re-polls); avoid full restarts mid-session, or use the Dashboard MCP-only graceful restart (`POST /api/control/restart_mcp`) instead of full teardown/re-apply cycles.
2. **Prevent PC Sleep / Wi-Fi Power Saving**: On laptops, disable automatic Sleep while plugged in and disable Wi-Fi adapter power-saving mode (or invoke `prevent_sleep(enabled=True)` during long tasks).
3. **Check Conflicting VPNs**: Other active VPN clients (e.g., Cloudflare WARP, corporate VPNs) can interrupt Tailscale routing; pause them when using Tailscale Funnel.

## Security Notice

Read [SECURITY.md](SECURITY.md) before exposing your endpoint. Never commit `secret-token.txt`, `admin-token.txt`, `admin-totp.txt`, `public-url.txt`, or `config.json`.

## License

MIT — see [LICENSE](LICENSE).
