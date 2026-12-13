# Current State — Gemini PC Agent

- **Last Updated:** 2026-12-12
- **Active Workspace & Branch:** `D:\jalal\Project Program\Gemini-PC-Agent` (Windows) / `/media/jalaludinamd/7207-C16B/Project Program/Gemini-PC-Agent` (Linux shared drive) on `main` (`VERSION`: `1.7.0`, tag `v1.7.0`)
- **Linux Production Node:** `linux-jalaludinamd` (`~/gemini-pc-agent`) manually updated by user with local `watchdog.py` token-preservation patch active & verified (`tools_visible=60`)
- **Completed Milestones:** `M0`–`M6`, `M-INV` (`v1.5.0`), Batch `B-001` (`v1.5.1`), Batch `B-002` (`v1.5.2`), `M7` (`v1.6.0`), Batch `B-003` (`v1.6.1`), **`v1.7.0`** (OAuth 2.1 + PKCE `S256` `#4`/`#5` with legacy token upgrade compatibility, PowerShell backtick guard `#6`/`#7`, watchdog `tunnel.expose` hot-reload `#8`, and Windows subprocess stability)
- **Next Active Phase:** **Optional Maintenance & Feature Cycle** (local housekeeping or future enhancements such as Issue `#2` compact-output mode)
- **Revision Queue Summary:** `0 Queued`, `0 Planned`, `5 Done` (`REV-001`–`REV-005`, see [docs/REVISIONS.md](REVISIONS.md))
- **Latest Verification Status (`v1.7.0`):**
  - `Cross-Platform CI` (`#48991813981` on `main` `3f318d3`): **PASS** (`8/8` jobs across Windows & Ubuntu Python `3.11`–`3.13`, including `Browser SSRF`).
  - Issues `#4`, `#6`, `#8` and PRs `#5`, `#7`: **MERGED / CLOSED**.
  - `Windows Relocation & .venv Rebuild (2026-12-10)` at `D:\jalal\Project Program\Gemini-PC-Agent`: `.venv` (`Python 3.12.10`, `mcp==1.30.0`) and `.\start.ps1 -Doctor` verified (`Overall: WARN`, `PASS=18, WARN=1, FAIL=0`; only `WARN` is `tailscale_tunnel` `owned_match` on port 443 while `public_tunnel_health` returns `HTTP 200`).
  - Cross-platform Syncthing setup complete (`D:\jalal\Project Program\.stignore-shared`, `.stignore`, and `SYNC-RULES.md`).
- **Active Blockers:** None.
- **Pending User Decisions:**
  - Whether to clean up any leftover M7 worktree (`D:\jalal\Gemini-PC-Agent-wt-m7-p1`), nested `Gemini-PC-Agent\Gemini-PC-Agent` folder, or stage/ignore `docs/gemini-pc-agent-mobile-light.jpg` and `promo-video/`.
