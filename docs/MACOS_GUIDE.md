# Gemini PC Agent — macOS 使用指南

> 本说明适用于本仓库的 macOS 适配分支（支持 Apple Silicon 与 Intel Mac，兼容系统自带 Bash 3.2）。原仓库英文总览请见 [README.md](../README.md)。

## 1. 这是什么？

它是一个运行在你 Mac 本机的 **MCP Server + 本地 Web 管理后台**：
- **MCP 服务**（`127.0.0.1:8767`）：暴露 60 个 macOS 可用本机工具（Shell `zsh`/`bash`、文件读写、截图、窗口与键鼠控制、Playwright 浏览器、Git、Obsidian、音量/电量/防休眠/锁屏、外接 MCP 桥接等），由 `watchdog.py` 守护。
- **本地管理后台**（`http://127.0.0.1:8768`）：仅限本机浏览器访问，用于管理权限、审批高危操作、撤销文件修改、查看实时监控与审计日志。
- **公网隧道（按需）**：通过 Tailscale Funnel 或 Cloudflare Tunnel 将本机 MCP 安全暴露给云端的 **Gemini 网页版（`gemini.google.com`）**。

---

## 2. 环境准备与首次初始化

### 前置依赖
- **Python 3.11 – 3.14**（推荐 Homebrew：`brew install python`，不使用系统旧版 Python）
- **可选隧道工具**：
  - 临时公网地址：`brew install cloudflared`
  - 固定永久地址：安装 [Tailscale for macOS](https://tailscale.com/download/mac) 并登录（脚本会自动识别 `/Applications/Tailscale.app/Contents/MacOS/Tailscale`）

### 首次初始化
```bash
git clone https://github.com/BAOXIAOPAI/gemini-pc-agent.git
cd gemini-pc-agent
chmod +x setup.sh start.sh new-token.sh install-autostart.sh
./setup.sh
```
`setup.sh` 会自动创建隔离的 `.venv`、安装固定版本依赖（`mcp==1.30.0`），并生成权限为 `0600` 的：
- `config.json`（运行配置）
- `secret-token.txt`（旧版静态令牌模式的 MCP 密钥；默认 OAuth 模式不将它放入连接 URL）
- `admin-token.txt`（本地管理后台登录密钥）

---

## 3. 启动、查看状态与停止

```bash
# 仅本地运行（先熟悉后台、配置权限，不暴露公网）
./start.sh --mode none

# 临时公网链接（需安装 cloudflared，快速接入 Gemini Web 体验）
./start.sh --mode cloudflare

# Tailscale 默认仅限 tailnet；需让 Gemini 网页版接入时才显式启用公网 Funnel
./start.sh --mode tailscale
# 已配置 MagicDNS、HTTPS 和 Funnel，并确认要公开 MCP 端点时：
# ./start.sh --mode tailscale --expose public

# 常用运维命令
./start.sh --status          # 查看 Watchdog / MCP / 后台 / 公网健康状态
./start.sh --doctor          # 只读环境体检与 macOS 权限提示
./start.sh --stop            # 干净停止所有进程
```

---

## 4. 登录后台并开启工具（解决首次 `0 Tools`）

1. 浏览器打开 **`http://127.0.0.1:8768`**；
2. 复制项目根目录 `admin-token.txt` 中的 token 登录；
3. **首次启动显示 `0 Tools` 是安全默认行为**（默认全拒绝 + 未配置允许目录）。按需开启两项即可立即生效（热加载，无需重启）：
   - 在 **安全 → 配置文件与访问范围** 中添加允许访问的项目目录（`allowed_projects`）；
   - 在同一页选用 `read_only` 或 `safe_coding` 预设，应用后确认允许目录仍正确；也可在 **工具 → 内置工具** 逐个设置 `allow` / `ask` / `deny`。

---

## 5. 接入 Gemini 网页版

1. 使用 Cloudflare 或已显式开启的 Tailscale Funnel 启动后，从 `public-url.txt` 取得 MCP URL（也会自动通过 `pbcopy` 复制到剪贴板）。Tailscale Serve 默认仅供 tailnet 使用，Gemini 网页版无法直接访问。
2. 打开 `gemini.google.com` → **Settings** → **Connected Apps** → **Custom apps** → **Add a custom app**；
3. 默认 OAuth 2.1 模式使用 `https://<你的域名>/mcp`，按提示登录并授权。只有在 `auth.mode` 为 `token` 时才使用 `https://<你的域名>/<SECRET_TOKEN>/mcp`；**不要分享包含密钥的链接**；
4. *(推荐)* 将 [gemini-web-skill/SKILL.md](../gemini-web-skill/SKILL.md) 导入 Gemini 的 Gem / Skill 指令，以获得更稳定的上下文引导。

---

## 6. macOS 系统权限（TCC）

仅执行 Shell、读写文件或无头浏览器时无需图形权限。若使用截图、键鼠或窗口控制，请在 **系统设置 → 隐私与安全性** 中为启动服务的**终端应用 / `.venv` Python** 授权：
- **屏幕录制**（Screen Recording）：用于 `take_screenshot`
- **辅助功能**（Accessibility）：用于键鼠模拟与窗口控制
- **自动化 → System Events**：首次执行窗口操作时按系统弹窗允许

授权后请重启终端并重新运行 `./start.sh`。

---

## 7. 开机登录自启（可选，非破坏性）

```bash
./install-autostart.sh --status   # 查看 launchd LaunchAgent 状态
./install-autostart.sh --enable   # 写入 ~/Library/LaunchAgents/com.gemini-pc-agent.watchdog.plist
./install-autostart.sh --disable  # 移除 plist（不会中断当前运行的服务）
```
也可以在管理后台右上角直接切换 **Autostart** 开关；变更在下次登录生效。

---

## 8. 与上游仓库保持同步

本 Fork 配置的远端约定：
- `origin`：`https://github.com/BAOXIAOPAI/gemini-pc-agent.git`（个人 Fork）
- `upstream`：`https://github.com/AmajinXLab/gemini-pc-agent.git`（原作者上游）

查看上游更新（不会直接覆盖本地改动）：
```bash
git fetch upstream --tags
git log HEAD..upstream/main --oneline
```
