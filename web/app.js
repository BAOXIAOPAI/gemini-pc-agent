(() => {
  const STORAGE_KEYS = {
    activeTab: "gpa_active_tab",
    activeSubTabs: "gpa_active_subtabs",
    logFile: "gpa_log_file",
  };

  const state = {
    csrf: "",
    es: null,
    config: null,
    auditEntries: [],
    approvals: [],
    toolsList: [],
    toolsLoaded: false,
    selectedToolCat: "all",
    selectedDrive: null,
    lastDisks: {},
    activeTab: "dashboard",
    sseState: "connecting",
    autostartLabelKey: "lbl_autostart",
    agentPersona: "",
    // Last payload per view, so a language switch can re-render without refetching.
    cache: {},
    activeSubTabs: {},
    logTimer: null,
    logFetching: false,
    lastSysLogText: "",
  };

  const $ = (id) => document.getElementById(id);

  // --- Theme persistence & toggle ---
  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    if (t === "dark") document.documentElement.setAttribute("data-theme", "dark");
    else document.documentElement.removeAttribute("data-theme");
    try { localStorage.setItem("theme", t); } catch {}
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(t === "dark"));
    });
  }

  function initTheme() {
    let saved = "light";
    try { saved = localStorage.getItem("theme") || "light"; } catch {}
    applyTheme(saved);
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const isDark = document.documentElement.getAttribute("data-theme") === "dark";
        applyTheme(isDark ? "light" : "dark");
      });
    });
  }

  // --- 6-box TOTP sync ---
  function clearTotpBoxes() {
    document.querySelectorAll(".totp-box").forEach((b) => { b.value = ""; });
    if ($("totpLoginInput")) $("totpLoginInput").value = "";
  }

  function initTotpBoxes() {
    const boxes = Array.from(document.querySelectorAll(".totp-box"));
    const hidden = $("totpLoginInput");
    if (!boxes.length || !hidden) return;
    const sync = () => { hidden.value = boxes.map((b) => b.value).join(""); };

    boxes.forEach((box, idx) => {
      box.addEventListener("input", () => {
        const digits = box.value.replace(/\D/g, "");
        if (digits.length > 1) {
          digits.slice(0, 6 - idx).split("").forEach((d, off) => {
            if (boxes[idx + off]) boxes[idx + off].value = d;
          });
          const nextIdx = Math.min(boxes.length - 1, idx + digits.length);
          boxes[nextIdx].focus();
        } else {
          box.value = digits;
          if (digits && idx < boxes.length - 1) boxes[idx + 1].focus();
        }
        sync();
      });

      box.addEventListener("keydown", (ev) => {
        if (ev.key === "Backspace" && !box.value && idx > 0) {
          boxes[idx - 1].value = "";
          boxes[idx - 1].focus();
          sync();
        } else if (ev.key === "ArrowLeft" && idx > 0) {
          boxes[idx - 1].focus();
        } else if (ev.key === "ArrowRight" && idx < boxes.length - 1) {
          boxes[idx + 1].focus();
        }
      });

      box.addEventListener("paste", (ev) => {
        const txt = (ev.clipboardData || window.clipboardData).getData("text") || "";
        const digits = txt.replace(/\D/g, "").slice(0, 6);
        if (!digits) return;
        ev.preventDefault();
        boxes.forEach((b, i) => { b.value = digits[i] || ""; });
        boxes[Math.min(digits.length, boxes.length - 1)].focus();
        sync();
      });
    });
  }

  function showToast(msg, ms = 3400) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  // Empty states are built with DOM nodes (not innerHTML) so translated text is never parsed as markup.
  function setEmptyBlock(el, text) {
    el.textContent = "";
    const box = document.createElement("div");
    box.className = "muted";
    box.textContent = text;
    el.appendChild(box);
  }

  function setEmptyRow(tbody, colspan, text) {
    tbody.textContent = "";
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = colspan;
    cell.className = "muted";
    cell.textContent = text;
    row.appendChild(cell);
    tbody.appendChild(row);
  }

  async function api(url, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.method && opts.method !== "GET" && state.csrf) {
      headers["X-CSRF-Token"] = state.csrf;
    }
    const res = await fetch(url, Object.assign({}, opts, { headers }));
    if (res.status === 401) {
      showLogin();
      throw new Error("unauthorized");
    }
    return res;
  }

  async function refreshAuthInfo() {
    try {
      const r = await fetch("/api/auth/info");
      if (r.ok) {
        const d = await r.json();
        $("totpLoginWrap").classList.toggle("hidden", !d.totp_required);
      }
    } catch {}
  }

  function showLogin() {
    if (state.es) {
      state.es.close();
      state.es = null;
    }
    clearTotpBoxes();
    $("appView").classList.add("hidden");
    $("loginView").classList.remove("hidden");
    refreshAuthInfo();
  }

  function showApp() {
    $("loginView").classList.add("hidden");
    $("appView").classList.remove("hidden");
  }

  // --- Sparkline SVG renderer (with 80% threshold line & gradient area) ---
  function renderSparkline(svgEl, values, strokeColor, gradId) {
    const w = 320, h = 72, pad = 6;
    const y80 = h - pad - 0.8 * (h - pad * 2);
    const threshLine = `<line x1="0" y1="${y80.toFixed(1)}" x2="${w}" y2="${y80.toFixed(1)}" stroke="#D96570" stroke-opacity="0.55" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke" />`;

    if (!values || values.length === 0) {
      svgEl.innerHTML = threshLine;
      return;
    }
    const coords = values.map((v, i) => {
      const x = values.length === 1 ? w - 4 : (i / (values.length - 1)) * (w - 4) + 2;
      const y = h - pad - (Math.max(0, Math.min(100, Number(v) || 0)) / 100) * (h - pad * 2);
      return [x, y];
    });
    const pts = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
    const firstX = coords[0][0].toFixed(1);
    const last = coords[coords.length - 1];
    const areaPts = `${firstX},${h} ${pts} ${last[0].toFixed(1)},${h}`;

    svgEl.innerHTML =
      `<defs><linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">` +
      `<stop offset="0%" stop-color="${strokeColor}" stop-opacity="0.28"/>` +
      `<stop offset="100%" stop-color="${strokeColor}" stop-opacity="0.0"/>` +
      `</linearGradient></defs>` +
      threshLine +
      `<polygon fill="url(#${gradId})" points="${areaPts}" />` +
      `<polyline fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke" points="${pts}" />`;
  }

  function setStatusBadge(el, pct) {
    if (!el) return;
    const v = Number(pct) || 0;
    if (v > 80) {
      el.textContent = i18n("status_high");
      el.className = "status-pill high";
    } else if (v >= 60) {
      el.textContent = i18n("status_medium");
      el.className = "status-pill medium";
    } else {
      el.textContent = i18n("status_normal");
      el.className = "status-pill normal";
    }
  }

  // --- Disk Storage Per-Drive Ring renderer ---
  function renderDiskStorage(disks) {
    const diskBox = $("diskList");
    state.lastDisks = disks || {};
    const keys = Object.keys(state.lastDisks);
    if (!keys.length) {
      diskBox.textContent = i18n("disk_none");
      return;
    }
    if (!state.selectedDrive || !state.lastDisks[state.selectedDrive]) {
      state.selectedDrive = keys[0];
    }

    const d = state.lastDisks[state.selectedDrive];
    const usedPct = Math.max(0, Math.min(100, Number(d.used_pct) || 0));
    const freePct = Math.max(0, Math.min(100, 100 - usedPct));
    const totalGb = Number(d.total_gb) || 0;
    const freeGb = Number(d.free_gb) || 0;
    const usedGb = Math.max(0, totalGb - freeGb).toFixed(1);
    const r = 56;
    const circ = 2 * Math.PI * r;
    const offset = circ * (1 - freePct / 100);

    const tabsHtml = keys.map((k) => {
      const label = k.startsWith("/") ? k : i18n("disk_drive_tab", { drive: k });
      return `<button type="button" class="disk-tab-btn${k === state.selectedDrive ? " active" : ""}" data-drive="${k}">${label}</button>`;
    }).join("");

    diskBox.innerHTML =
      `<div class="disk-tabs" role="tablist">${tabsHtml}</div>` +
      `<div class="disk-visual-row">` +
      `<div class="disk-ring-wrap">` +
      `<svg class="disk-ring-svg" viewBox="0 0 144 144">` +
      `<defs><linearGradient id="diskRingGrad" x1="0%" y1="0%" x2="100%" y2="100%">` +
      `<stop offset="0%" stop-color="#4285F4"/><stop offset="55%" stop-color="#6E63F5"/><stop offset="100%" stop-color="#9B72CB"/>` +
      `</linearGradient></defs>` +
      `<circle class="disk-ring-track" cx="72" cy="72" r="${r}"/>` +
      `<circle class="disk-ring-fill" cx="72" cy="72" r="${r}" stroke-dasharray="${circ.toFixed(2)}" stroke-dashoffset="${offset.toFixed(2)}"/>` +
      `</svg>` +
      `<div class="disk-ring-center">` +
      `<div class="disk-ring-subtop">${i18n("disk_free_space")}</div>` +
      `<div class="disk-ring-pct">${Math.round(freePct)}%</div>` +
      `<div class="disk-ring-subbot">${freeGb} / ${totalGb} GB</div>` +
      `</div>` +
      `</div>` +
      `<div class="disk-mobile-info">` +
      `<div class="disk-mob-title">${state.selectedDrive.startsWith("/") ? i18n("disk_mount_title", { path: state.selectedDrive }) : i18n("disk_drive_title", { drive: state.selectedDrive })}</div>` +
      `<div class="disk-mob-sub">${i18n("disk_mob_sub", { free: freeGb, total: totalGb })}</div>` +
      `</div>` +
      `</div>` +
      `<div class="disk-stats-bar">` +
      `<div><div class="disk-stat-k">${i18n("disk_stat_used")}</div><div class="disk-stat-v">${usedGb} GB</div></div>` +
      `<div><div class="disk-stat-k">${i18n("disk_stat_free")}</div><div class="disk-stat-v blue">${freeGb} GB</div></div>` +
      `<div><div class="disk-stat-k">${i18n("disk_stat_total")}</div><div class="disk-stat-v">${totalGb} GB</div></div>` +
      `</div>`;

    diskBox.querySelectorAll(".disk-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedDrive = btn.dataset.drive;
        renderDiskStorage(state.lastDisks);
      });
    });
  }

  function formatAutostartBackend(backend) {
    if (backend === "windows_startup") return i18n("autostart_backend_windows");
    if (backend === "systemd_user") return i18n("autostart_backend_systemd");
    if (backend === "xdg_autostart") return i18n("autostart_backend_xdg");
    if (backend === "launchd") return i18n("autostart_backend_launchd");
    return backend || i18n("autostart_backend_os");
  }

  // --- Localization for dynamically rendered text ---
  // I18N.t() resolves the active language and falls back to its own English dictionary. The English map
  // below is only used when web/i18n.js failed to load, so the dashboard still renders readable text.
  const EN_FALLBACK = {
    autostart_backend_windows: "Windows Startup",
    autostart_backend_systemd: "systemd --user",
    autostart_backend_xdg: "XDG Autostart",
    autostart_backend_launchd: "launchd (macOS login)",
    autostart_backend_os: "OS Autostart",
    doc_title_node: "{name} — Admin Dashboard",
    tip_autostart_backend: "Start automatically on login ({backend})",
    tip_autostart_mac: "Login autostart ({backend}): changes apply next login; active services are not started, stopped or restarted",
    node_meta: "Node: {name} ({platform}) · v{version} · Jobs: {jobs} · {backend} · {caps}",
    cap_uia: "UIA",
    cap_screen: "Screen",
    cap_clipboard: "Clipboard",
    cap_input: "Input",
    cap_windows: "Windows",
    cap_browser: "Browser",
    state_on: "on",
    state_off: "off",
    ph_tsk_cmd_win: "PowerShell command",
    ph_tsk_cmd_unix: "Bash command",
    lbl_autostart: "Autostart",
    lbl_saving: "Saving...",
  };

  function i18n(key, vars) {
    const api = typeof window !== "undefined" && window.I18N;
    if (api && typeof api.t === "function") return api.t(key, vars);
    const raw = EN_FALLBACK[key] || key;
    if (!vars) return raw;
    return raw.replace(/\{(\w+)\}/g, (m, name) =>
      Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : m
    );
  }

  // Returns `fallback` (e.g. a value supplied by the API) when the key has no translation.
  function i18nOr(key, fallback, vars) {
    const text = i18n(key, vars);
    return text === key ? fallback : text;
  }

  function applyNodeUi(node, autostart) {
    if (!node) return;
    if (state.cache) state.cache.nodeUi = { node, autostart };
    const backend = (autostart && autostart.backend) || (node.autostart && node.autostart.backend) || (node.capabilities && node.capabilities.autostart_backend);
    const backendLabel = formatAutostartBackend(backend);
    state.autostartBackendLabel = backendLabel;
    state.nodePlatform = node.platform || "windows";

    if (node.name) {
      document.title = i18n("doc_title_node", { name: node.name });
    }
    if ($("nodeIdentitySub")) {
      $("nodeIdentitySub").textContent = `${node.name || "PC Agent"} · ${node.os_label || node.platform || ""} · v${node.version || "—"}`;
    }
    const autoWrap = $("autostartToggle") && $("autostartToggle").closest("label");
    if (autoWrap) {
      autoWrap.title = i18n("tip_autostart_backend", { backend: backendLabel });
    }
    if ($("nodeMetaBar")) {
      const caps = node.capabilities || {};
      const capItems = [
        ["cap_uia", !!caps.uia],
        ["cap_screen", !!caps.screenshot],
        ["cap_clipboard", !!caps.clipboard],
        ["cap_input", !!caps.mouse_keyboard],
        ["cap_windows", !!caps.window_management],
        ["cap_browser", !!caps.browser],
      ].map(([key, ok]) => `${i18n(key)}:${ok ? i18n("state_on") : i18n("state_off")}`).join(" · ");
      const osLabel = node.os_label || node.platform || "—";
      const dispSrv = node.display_server || "—";
      // On macOS the display server is the OS itself, so avoid "macOS / macos" duplication.
      const platText = dispSrv && dispSrv !== "—" && dispSrv.toLowerCase() !== String(osLabel).toLowerCase()
        ? `${osLabel} / ${dispSrv}`
        : osLabel;
      $("nodeMetaBar").textContent = i18n("node_meta", {
        name: node.name || "—",
        platform: platText,
        version: node.version || "—",
        jobs: node.active_jobs ?? 0,
        backend: backendLabel,
        caps: capItems,
      });
    }

    const isWin = (node.platform || "windows") === "windows";
    const isMac = node.platform === "macos";
    if ($("macosPermissionHint")) {
      $("macosPermissionHint").classList.toggle("hidden", !isMac);
    }
    if (autoWrap && isMac) {
      autoWrap.title = i18n("tip_autostart_mac", { backend: backendLabel });
    }
    if ($("tskCmd")) {
      $("tskCmd").placeholder = isWin ? i18n("ph_tsk_cmd_win") : i18n("ph_tsk_cmd_unix");
    }
    if ($("scopeProjects")) {
      $("scopeProjects").placeholder = isWin
        ? "C:\\Projects\\WebApp\nC:\\Projects\\Notes"
        : isMac ? "/Users/user/projects/webapp\n/Users/user/notes"
          : "/home/user/projects/webapp\n/home/user/notes";
    }
    if ($("secAllowlist")) {
      $("secAllowlist").placeholder = isWin
        ? "C:\\Projects\\MyApp\nC:\\Users\\PC\\Documents"
        : isMac ? "/Users/user/projects/myapp\n/Users/user/Documents"
          : "/home/user/projects/myapp\n/home/user/documents";
    }
  }

  // --- Render status & system ---
  function renderStatus(data) {
    state.cache.status = data;
    const mcpOk = data.mcp_health && data.mcp_health.ok;
    const mcpData = (data.mcp_health && data.mcp_health.data) || {};
    $("statMcp").textContent = mcpOk ? i18n("status_online") : i18n("status_down");
    $("statMcp").className = "card-val " + (mcpOk ? "ok-txt" : "err-txt");
    const vis = mcpData.tools_visible != null ? `${mcpData.tools_visible}/${mcpData.tools}` : (mcpData.tools ?? "—");
    $("statMcpMeta").textContent = i18n("kpi_mcp_meta", {
      port: data.config_summary.server_port,
      active: vis,
      version: mcpData.mcp_version ?? "—",
    });
    const toolCnt = mcpData.tools_visible ?? mcpData.tools ?? "—";
    if ($("statMcpToolsPill")) $("statMcpToolsPill").textContent = i18n("kpi_tools_count", { n: toolCnt });
    applyNodeUi(data.node, data.autostart);

    $("statWatchdog").textContent = data.watchdog_alive ? i18n("status_active") : i18n("status_stale");
    $("statWatchdog").className = "card-val " + (data.watchdog_alive ? "ok-txt" : "err-txt");
    const age = data.heartbeat_age_sec != null ? i18n("time_ago_sec", { n: data.heartbeat_age_sec }) : "—";
    $("statWatchdogMeta").textContent = i18n("kpi_watchdog_meta", {
      pid: (data.state && data.state.watchdog_pid) || "—",
      age,
    });
    if ($("statWdPill")) $("statWdPill").textContent = data.watchdog_alive ? i18n("status_healthy") : i18n("status_check");

    const tunnelMode = data.config_summary.mode || "none";
    const tunnelOff = tunnelMode === "none";
    $("statTunnel").textContent = tunnelOff ? i18n("status_off") : (data.config_summary.expose === "public" ? i18n("status_public") : i18n("status_private"));
    $("statTunnel").className = "card-val " + (tunnelOff ? "muted-txt" : "");
    $("pubUrlText").textContent = tunnelOff ? i18n("tunnel_disabled") : (data.public_url || i18n("value_none"));
    if ($("statTunnelModePill")) $("statTunnelModePill").textContent = tunnelMode;

    const sc = data.config_summary.access_scope || { mode: "full" };
    $("statScope").textContent = i18nOr(`scope_mode_${sc.mode}`, i18n("scope_mode_full"));
    $("statScope").className = "card-val " + (sc.mode === "full" ? "" : "ok-txt");

    if (typeof data.autostart_enabled === "boolean") {
      $("autostartToggle").checked = data.autostart_enabled;
      state.autostartLabelKey = "lbl_autostart";
      $("autostartLabel").textContent = i18n("lbl_autostart");
      if ($("statAutoPill")) $("statAutoPill").textContent = data.autostart_enabled ? i18n("status_auto_on") : i18n("status_auto_off");
    }
  }

  function renderSystem(payload) {
    state.cache.system = payload;
    const cur = payload.current || {};
    const hist = payload.history || [];
    const cpuPct = cur.cpu_pct ?? 0;
    const ramPct = cur.ram_pct ?? 0;

    $("cpuVal").textContent = `${cpuPct}%`;
    $("ramVal").textContent = `${ramPct}%`;
    setStatusBadge($("cpuBadge"), cpuPct);
    setStatusBadge($("ramBadge"), ramPct);

    const cpuVals = hist.map((x) => Number(x.cpu_pct) || 0);
    const avgPct = cpuVals.length
      ? (cpuVals.reduce((a, b) => a + b, 0) / cpuVals.length).toFixed(0)
      : cpuPct;
    const peakPct = cpuVals.length ? Math.max(...cpuVals).toFixed(0) : cpuPct;
    $("cpuStats").textContent = i18n("cpu_stats", { avg: avgPct, peak: peakPct });

    if (cur.ram_total_gb != null && cur.ram_free_gb != null) {
      const usedGb = Math.max(0, Number(cur.ram_total_gb) - Number(cur.ram_free_gb)).toFixed(1);
      $("resSummary").textContent = i18n("ram_summary", { used: usedGb, total: cur.ram_total_gb, free: cur.ram_free_gb });
    } else {
      $("resSummary").textContent = i18n("ram_summary_fallback", { free: cur.ram_free_gb ?? "—", total: cur.ram_total_gb ?? "—" });
    }
    $("sysTime").textContent = cur.ts || "—";

    renderSparkline($("cpuSpark"), cpuVals, "#4285F4", "cpuSparkGrad");
    renderSparkline($("ramSpark"), hist.map((x) => Number(x.ram_pct) || 0), "#9B72CB", "ramSparkGrad");

    renderDiskStorage(cur.disks || {});
  }

  function appendLiveLog(item) {
    const box = $("liveLogBox");
    const row = document.createElement("div");
    row.className = "log-line";
    const tool = document.createElement("span");
    tool.className = "log-tool";
    tool.textContent = item.tool || i18n("log_fallback_tool");
    const ts = document.createElement("span");
    ts.className = "log-ts";
    ts.textContent = item.timestamp || "";
    const det = document.createElement("span");
    det.className = "log-det";
    det.textContent = item.detail || "";
    row.append(tool, ts, det);
    box.appendChild(row);
    while (box.children.length > 150) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  }

  // --- Approvals tab (F-204) ---
  function renderApprovals(payload) {
    state.cache.approvals = payload;
    const items = payload.items || [];
    state.approvals = items;
    const pending = items.filter((i) => i.status === "pending");
    const countStr = String(pending.length);
    const hasPending = pending.length > 0;

    const badge = $("aprNavBadge");
    badge.textContent = countStr;
    badge.classList.toggle("hidden", !hasPending);

    const bellBadge = $("bellBadge");
    if (bellBadge) {
      bellBadge.textContent = countStr;
      bellBadge.classList.toggle("hidden", !hasPending);
    }
    const mobBadge = $("mobAprBadge");
    if (mobBadge) {
      mobBadge.textContent = countStr;
      mobBadge.classList.toggle("hidden", !hasPending);
    }

    const quick = $("mobileQuickApr");
    if (quick) {
      quick.innerHTML = "";
      if (!hasPending) {
        quick.classList.add("hidden");
      } else {
        const top = pending[0];
        quick.classList.remove("hidden");
        const info = document.createElement("div");
        info.className = "quick-apr-info";
        const title = document.createElement("div");
        title.className = "quick-apr-title";
        title.textContent = i18n("apr_quick_title", { n: pending.length, tool: top.tool });
        const sub = document.createElement("div");
        sub.className = "quick-apr-sub";
        sub.textContent = top.impact || i18n("apr_default_impact");
        info.append(title, sub);

        const acts = document.createElement("div");
        acts.className = "controls";
        const okBtn = document.createElement("button");
        okBtn.type = "button";
        okBtn.className = "btn ok";
        okBtn.textContent = i18n("btn_approve");
        okBtn.addEventListener("click", () => decideApproval(top.id, "approve"));
        const noBtn = document.createElement("button");
        noBtn.type = "button";
        noBtn.className = "btn danger";
        noBtn.textContent = i18n("btn_deny");
        noBtn.addEventListener("click", () => decideApproval(top.id, "deny"));
        acts.append(okBtn, noBtn);
        quick.append(info, acts);
      }
    }

    const listEl = $("pendingAprList");
    listEl.innerHTML = "";
    if (!pending.length) {
      setEmptyBlock(listEl, i18n("apr_none_dot"));
    } else {
      const nowSec = Date.now() / 1000;
      for (const it of pending) {
        const card = document.createElement("div");
        card.className = "apr-card";
        const left = Math.max(0, Math.round((it.expires_ts || nowSec) - nowSec));

        const head = document.createElement("div");
        head.className = "apr-head";
        const title = document.createElement("strong");
        title.textContent = `${it.tool} (${it.id})`;
        const meta = document.createElement("span");
        meta.className = "muted";
        meta.textContent = i18n("apr_time_left", { created: it.created_at, left });
        head.append(title, meta);

        const imp = document.createElement("div");
        imp.className = "apr-impact";
        imp.textContent = it.impact || "";

        const pre = document.createElement("pre");
        pre.className = "apr-args";
        pre.textContent = JSON.stringify(it.args || {}, null, 2);

        const btns = document.createElement("div");
        btns.className = "controls";
        const okBtn = document.createElement("button");
        okBtn.className = "btn ok";
        okBtn.textContent = i18n("btn_approve");
        okBtn.addEventListener("click", () => decideApproval(it.id, "approve"));
        const noBtn = document.createElement("button");
        noBtn.className = "btn danger";
        noBtn.textContent = i18n("btn_deny");
        noBtn.addEventListener("click", () => decideApproval(it.id, "deny"));
        btns.append(okBtn, noBtn);

        card.append(head, imp, pre, btns);
        listEl.appendChild(card);
      }
    }

    const histBody = $("aprHistoryBody");
    histBody.innerHTML = "";
    const decided = items.filter((i) => i.status !== "pending").slice(0, 30);
    if (!decided.length) {
      setEmptyRow(histBody, 4, i18n("apr_hist_none"));
    } else {
      for (const it of decided) {
        const tr = document.createElement("tr");
        const td1 = document.createElement("td");
        td1.className = "mono";
        td1.textContent = it.decided_at || it.created_at || "";
        const td2 = document.createElement("td");
        td2.textContent = it.tool;
        const td3 = document.createElement("td");
        const b = document.createElement("span");
        b.className = "badge " + (it.status === "approved" ? "ok-bg" : "err-bg");
        // Keep the backend status value; only translate statuses we know about.
        b.textContent = i18nOr(`apr_status_${it.status}`, String(it.status).toUpperCase());
        td3.appendChild(b);
        const td4 = document.createElement("td");
        td4.textContent = it.impact || "";
        tr.append(td1, td2, td3, td4);
        histBody.appendChild(tr);
      }
    }
  }

  async function loadApprovals() {
    const r = await api("/api/approvals");
    renderApprovals(await r.json());
  }

  async function decideApproval(id, decision) {
    const r = await api(`/api/approvals/${encodeURIComponent(id)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ decision }),
    });
    const d = await r.json();
    if (!r.ok) showToast(i18n("toast_failed", { error: d.error || r.status }));
    else showToast(i18n("toast_approval_decided", { id, decision: i18n(`decision_${decision}`) }));
    await loadApprovals();
  }

  // --- Tools policy tab (F-201) ---
  const CATEGORY_KEYS = {
    "Browser": "cat_browser",
    "Context": "cat_context",
    "File": "cat_file",
    "GUI / UIA": "cat_gui_uia",
    "Git": "cat_git",
    "Keyboard": "cat_keyboard",
    "Mouse": "cat_mouse",
    "Obsidian": "cat_obsidian",
    "Productivity": "cat_productivity",
    "Screen": "cat_screen",
    "Shell": "cat_shell",
    "System": "cat_system",
    "Window": "cat_window",
    "External MCP": "cat_external_mcp",
  };

  // Unknown categories (e.g. from an external MCP server) keep their API value.
  function categoryLabel(cat) {
    const key = CATEGORY_KEYS[cat];
    return key ? i18n(key) : (cat || i18n("cat_other"));
  }

  function renderToolCatPills() {
    const box = $("toolsCatPills");
    if (!box) return;
    const counts = {};
    for (const t of state.toolsList || []) {
      const c = t.category || "Other";
      counts[c] = (counts[c] || 0) + 1;
    }
    const cats = [["all", i18n("cat_all", { n: (state.toolsList || []).length })]];
    Object.keys(counts).sort().forEach((c) => cats.push([c, i18n("cat_named", { name: categoryLabel(c), n: counts[c] })]));
    box.innerHTML = "";
    for (const [val, label] of cats) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `cat-pill${state.selectedToolCat === val ? " active" : ""}`;
      btn.textContent = label;
      btn.addEventListener("click", () => {
        state.selectedToolCat = val;
        renderToolCatPills();
        renderToolsTable();
      });
      box.appendChild(btn);
    }
  }

  function renderToolsTable() {
    const tbody = $("toolsBody");
    const qEl = $("toolsSearch");
    const q = (qEl ? qEl.value : "").trim().toLowerCase();
    const cat = state.selectedToolCat || "all";
    const list = (state.toolsList || []).filter((t) =>
      (cat === "all" || (t.category || "Other") === cat) &&
      (!q || t.name.toLowerCase().includes(q) || (t.category || "").toLowerCase().includes(q))
    );

    tbody.innerHTML = "";
    if (!list.length) {
      setEmptyRow(tbody, 5, i18n("tools_none"));
      return;
    }

    for (const t of list) {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td");
      tdName.className = "mono";
      tdName.textContent = t.name;

      const tdCat = document.createElement("td");
      tdCat.textContent = categoryLabel(t.category);

      const tdType = document.createElement("td");
      const b = document.createElement("span");
      b.className = "badge " + (t.read_only ? "ok-bg" : "warn-bg");
      b.textContent = t.read_only ? i18n("tool_read_only") : i18n("tool_destructive");
      tdType.appendChild(b);
      if (t.available === false) {
        const ub = document.createElement("span");
        ub.className = "badge muted";
        ub.style.marginLeft = "6px";
        ub.textContent = i18n("tool_unavailable");
        ub.title = t.unavailable_reason || i18n("tool_unavailable_default");
        tdType.appendChild(ub);
      }

      const tdCalls = document.createElement("td");
      tdCalls.textContent = String(t.calls_7d ?? 0);

      const tdPol = document.createElement("td");
      const seg = document.createElement("div");
      seg.className = "seg-ctrl";

      for (const opt of ["allow", "ask", "deny"]) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `seg-btn ${opt}${t.policy === opt ? " active" : ""}`;
        btn.textContent = i18n(`policy_${opt}`);
        btn.addEventListener("click", async () => {
          if (t.policy === opt) return;
          const prev = t.policy;
          t.policy = opt;
          seg.querySelectorAll(".seg-btn").forEach((sb, idx) => {
            const p = ["allow", "ask", "deny"][idx];
            sb.classList.toggle("active", p === opt);
          });
          const rr = await api("/api/tools/policy", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ tool: t.name, policy: opt }),
          });
          if (rr.ok) {
            showToast(i18n("toast_policy_set", { tool: t.name, policy: i18n(`policy_${opt}`) }));
          } else {
            t.policy = prev;
            seg.querySelectorAll(".seg-btn").forEach((sb, idx) => {
              const p = ["allow", "ask", "deny"][idx];
              sb.classList.toggle("active", p === prev);
            });
            showToast(i18n("toast_policy_failed"));
          }
        });
        seg.appendChild(btn);
      }

      tdPol.appendChild(seg);
      tr.append(tdName, tdCat, tdType, tdCalls, tdPol);
      tbody.appendChild(tr);
    }
  }

  async function syncToolsDefaultPolicy() {
    const sel = $("toolsDefaultPolicySelect");
    if (!sel) return;
    try {
      const r = await api("/api/config");
      if (!r.ok) return;
      const cfg = await r.json();
      state.config = cfg;
      updateWorkspaceOnboardingBanner(cfg);
      const pol = (cfg.security && cfg.security.default_policy) || "deny";
      sel.value = pol;
    } catch {}
  }

  async function loadTools() {
    const r = await api("/api/tools");
    const data = await r.json();
    state.toolsList = data.tools || [];
    state.toolsLoaded = true;
    renderToolCatPills();
    renderToolsTable();
    await syncToolsDefaultPolicy();
  }

  async function applyPreset(preset) {
    const r = await api("/api/tools/policy", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preset }),
    });
    if (r.ok) {
      showToast(i18n("toast_preset_applied", { preset: i18nOr(`preset_${preset}`, preset) }));
      await loadTools();
    }
  }

  // Built-in profiles are translated by id; custom profiles keep the name/description from the API.
  function profileName(p) {
    return p.builtin ? i18nOr(`profile_${p.id}_name`, p.name) : p.name;
  }

  function profileDescription(p) {
    if (p.builtin) return i18nOr(`profile_${p.id}_desc`, p.description || "");
    // Default text for profiles saved without a description (profiles.py).
    return p.description || i18nOr("profile_custom_default_desc", "");
  }

  function renderProfiles(data) {
    const grid = $("profilesGrid");
    if (!grid) return;
    const active = data.active_profile || "";
    grid.innerHTML = "";

    for (const p of data.profiles || []) {
      const card = document.createElement("div");
      card.className = "scope-opt";
      card.style.cursor = "default";
      if (p.id === active) {
        card.style.borderColor = "var(--primary)";
      }

      const head = document.createElement("div");
      head.className = "row-between";
      const title = document.createElement("strong");
      title.textContent = profileName(p);
      head.appendChild(title);
      if (p.id === active) {
        const b = document.createElement("span");
        b.className = "badge ok-bg";
        b.textContent = i18n("badge_active");
        head.appendChild(b);
      }

      const desc = document.createElement("span");
      desc.textContent = profileDescription(p);

      const actions = document.createElement("div");
      actions.className = "controls";
      actions.style.marginTop = "8px";

      const applyBtn = document.createElement("button");
      applyBtn.type = "button";
      applyBtn.className = p.id === active ? "btn-mini" : "btn primary";
      applyBtn.style.padding = "4px 10px";
      applyBtn.style.fontSize = "0.78rem";
      applyBtn.textContent = i18n("prof_apply_btn");
      applyBtn.addEventListener("click", async () => {
        const res = await api(`/api/profiles/${encodeURIComponent(p.id)}/apply`, { method: "POST" });
        const d = await res.json();
        if (res.ok) {
          showToast(i18n("toast_profile_applied", { name: profileName(p) }));
          await loadSecurityTab();
        } else {
          showToast(i18n("toast_failed", { error: d.error }));
        }
      });
      actions.appendChild(applyBtn);

      if (!p.builtin) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn-mini";
        delBtn.textContent = i18n("btn_delete");
        delBtn.addEventListener("click", async () => {
          if (!confirm(i18n("confirm_delete_profile", { name: p.name }))) return;
          const res = await api(`/api/profiles/${encodeURIComponent(p.id)}`, { method: "DELETE" });
          if (res.ok) {
            showToast(i18n("toast_profile_deleted", { name: p.name }));
            await loadProfiles();
          }
        });
        actions.appendChild(delBtn);
      }

      card.append(head, desc, actions);
      grid.appendChild(card);
    }
  }

  async function loadProfiles() {
    if (!$("profilesGrid")) return;
    const r = await api("/api/profiles");
    if (!r.ok) return;
    const data = await r.json();
    state.cache.profiles = data;
    renderProfiles(data);
  }

  // --- Security & Undo tab ---
  async function loadSecurityTab() {
    await loadProfiles();
    await loadConfig();
    const sec = (state.config && state.config.security) || {};
    const scope = sec.access_scope || { mode: "full", allowed_projects: [], allowed_apps: [], restrict_global_gui: true };
    const radio = document.querySelector(`input[name="scopeMode"][value="${scope.mode || "full"}"]`);
    if (radio) radio.checked = true;
    $("scopeProjects").value = (scope.allowed_projects || []).join("\n");
    $("scopeApps").value = (scope.allowed_apps || []).join("\n");
    $("scopeRestrictGui").checked = scope.restrict_global_gui !== false;

    $("secAllowlist").value = (sec.path_allowlist || []).join("\n");
    $("secDenylist").value = (sec.path_denylist || []).join("\n");
    $("secCmdDeny").value = (sec.command_denylist_regex || []).join("\n");
    const rl = sec.rate_limit || {};
    $("rlMin").value = rl.per_minute ?? 60;
    $("rlHour").value = rl.per_hour ?? 300;
    $("rlDay").value = rl.per_day ?? 2000;
    $("secReqApr").checked = Boolean(sec.require_approval);
    $("secAprTimeout").value = sec.approval_timeout_seconds ?? 300;
    $("secUndoEnabled").checked = Boolean(sec.undo_enabled);
    $("secUndoMax").value = sec.undo_max_snapshots ?? 20;

    const totpOn = Boolean(state.config && state.config.admin && state.config.admin.totp);
    const tb = $("totpStatusBadge");
    tb.textContent = totpOn ? i18n("status_enabled") : i18n("status_disabled");
    tb.className = "badge " + (totpOn ? "ok-bg" : "warn-bg");

    await loadUndo();
  }

  async function saveSecurity(ev) {
    ev.preventDefault();
    const lines = (id) => $(id).value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const payload = structuredClone(state.config || {});
    payload.security = Object.assign({}, payload.security || {}, {
      path_allowlist: lines("secAllowlist"),
      path_denylist: lines("secDenylist"),
      command_denylist_regex: lines("secCmdDeny"),
      rate_limit: {
        per_minute: Number($("rlMin").value || 0),
        per_hour: Number($("rlHour").value || 0),
        per_day: Number($("rlDay").value || 0),
      },
      require_approval: $("secReqApr").checked,
      approval_timeout_seconds: Number($("secAprTimeout").value || 300),
      undo_enabled: $("secUndoEnabled").checked,
      undo_max_snapshots: Number($("secUndoMax").value || 20),
    });
    const r = await api("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) showToast(i18n("toast_guardrails_failed", { error: d.error || r.status }));
    else {
      state.config = d.config;
      showToast(i18n("toast_guardrails_saved"));
    }
  }

  function renderUndo(data) {
    const tbody = $("undoBody");
    tbody.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyRow(tbody, 4, i18n("undo_none"));
      return;
    }
    for (const it of items) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = it.timestamp;
      const td2 = document.createElement("td");
      td2.textContent = it.action;
      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = it.original_path;
      const td4 = document.createElement("td");
      const diffBtn = document.createElement("button");
      diffBtn.className = "btn-mini";
      diffBtn.textContent = i18n("btn_diff");
      diffBtn.style.marginRight = "6px";
      diffBtn.addEventListener("click", async () => {
        const rr = await api(`/api/undo/${encodeURIComponent(it.id)}/diff`);
        const dd = await rr.json();
        const pre = $("undoDiffPre");
        pre.classList.remove("hidden");
        pre.textContent = dd.diff || i18n("undo_no_diff");
      });
      const btn = document.createElement("button");
      btn.className = "btn-mini";
      btn.textContent = it.restored ? i18n("btn_restored") : i18n("btn_restore");
      btn.addEventListener("click", async () => {
        if (!confirm(i18n("confirm_restore", { path: it.original_path, id: it.id }))) return;
        const rr = await api(`/api/undo/${encodeURIComponent(it.id)}`, { method: "POST" });
        const dd = await rr.json();
        showToast(rr.ok ? dd.message : i18n("toast_restore_failed", { error: dd.error }));
        await loadUndo();
      });
      td4.append(diffBtn, btn);
      tr.append(td1, td2, td3, td4);
      tbody.appendChild(tr);
    }
  }

  async function loadUndo() {
    const r = await api("/api/undo");
    const data = await r.json();
    state.cache.undo = data;
    renderUndo(data);
  }

  // --- SSE ---
  // The label/pill are owned by JS (not data-i18n) so a language switch never resets the live state.
  function renderSseState() {
    const s = state.sseState;
    if (s === "live") {
      $("sseDot").className = "dot live";
      $("sseLabel").textContent = i18n("sse_state_live");
      if ($("sseStatusPill")) $("sseStatusPill").textContent = i18n("sse_pill_live");
    } else if (s === "offline") {
      $("sseDot").className = "dot err";
      $("sseLabel").textContent = i18n("sse_state_offline");
      if ($("sseStatusPill")) $("sseStatusPill").textContent = i18n("sse_pill_offline");
    } else {
      $("sseDot").className = "dot";
      $("sseLabel").textContent = i18n("sse_connecting");
      if ($("sseStatusPill")) $("sseStatusPill").textContent = i18n("sse_pill_sync");
    }
  }

  function startSSE() {
    if (state.es) state.es.close();
    const es = new EventSource("/api/events");
    state.es = es;
    state.sseState = "connecting";
    renderSseState();
    es.onopen = () => {
      state.sseState = "live";
      renderSseState();
    };
    es.onerror = () => {
      state.sseState = "offline";
      renderSseState();
    };
    es.addEventListener("status", (ev) => renderStatus(JSON.parse(ev.data)));
    es.addEventListener("system", (ev) => renderSystem(JSON.parse(ev.data)));
    es.addEventListener("log", (ev) => {
      const item = JSON.parse(ev.data);
      appendLiveLog(item);
      prependLiveAuditRow(item);
    });
    es.addEventListener("approvals", (ev) => renderApprovals(JSON.parse(ev.data)));
  }

  // --- Settings tab ---
  function getByPath(obj, path) {
    return path.split(".").reduce((acc, p) => (acc ? acc[p] : undefined), obj);
  }
  function setByPath(obj, path, val) {
    const parts = path.split(".");
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i++) {
      if (!cur[parts[i]] || typeof cur[parts[i]] !== "object") cur[parts[i]] = {};
      cur = cur[parts[i]];
    }
    cur[parts[parts.length - 1]] = val;
  }

  function renderTunnelStatus(d, ok) {
    const box = $("tsPortStatusBox");
    if (!box) return;
    box.textContent = "";
    if (!ok || !d.available) {
      box.textContent = d.reason || d.error || i18n("ts_unavailable");
      return;
    }
    const summary = document.createElement("div");
    summary.textContent = i18n("ts_summary", {
      https: d.desired_https_port,
      expose: d.desired_expose,
      target: d.target_port,
      status: d.port_status,
    });
    box.appendChild(summary);
    if (d.conflict) {
      const warn = document.createElement("div");
      warn.style.color = "var(--danger, #dc2626)";
      warn.textContent = i18n("ts_conflict", { reason: d.conflict_reason });
      box.appendChild(warn);
    }
    if (d.existing_mapping) {
      const ex = document.createElement("div");
      ex.textContent = i18n("ts_existing", {
        key: d.existing_mapping.key,
        backend: d.existing_mapping.backend,
        exposure: d.existing_mapping.exposure,
        owned: d.existing_mapping.owned_by_agent,
      });
      box.appendChild(ex);
    }
    const avail = document.createElement("div");
    avail.textContent = i18n("ts_free_ports", {
      ports: (d.available_ports && d.available_ports.length) ? d.available_ports.join(", ") : i18n("value_none"),
    });
    box.appendChild(avail);
    if (d.public_url) {
      const pub = document.createElement("div");
      pub.textContent = i18n("ts_verified_url", { url: d.public_url });
      box.appendChild(pub);
    }
  }

  async function loadTunnelStatus() {
    const box = $("tsPortStatusBox");
    if (!box) return;
    box.textContent = i18n("ts_inspecting");
    try {
      const r = await api("/api/tunnel/status");
      const d = await r.json();
      state.cache.tunnel = { d, ok: r.ok };
      renderTunnelStatus(d, r.ok);
    } catch (err) {
      box.textContent = i18n("ts_error", { error: err });
    }
  }

  function updateWorkspaceOnboardingBanner(cfg) {
    const banner = $("workspaceOnboardingBanner");
    if (!banner) return;
    const scope = (cfg && cfg.security && cfg.security.access_scope) || {};
    const mode = scope.mode || "project";
    const projects = Array.isArray(scope.allowed_projects) ? scope.allowed_projects : [];
    const needsWorkspace = (mode === "project" || mode === "combined") && projects.length === 0;
    banner.classList.toggle("hidden", !needsWorkspace);
  }

  async function loadConfig() {
    const r = await api("/api/config");
    const cfg = await r.json();
    state.config = cfg;
    updateWorkspaceOnboardingBanner(cfg);
    const form = $("settingsForm");
    form.querySelectorAll("[name]").forEach((el) => {
      const v = getByPath(cfg, el.name);
      if (el.type === "checkbox") el.checked = Boolean(v);
      else if (v !== undefined) el.value = String(v);
    });
  }

  async function saveConfig(ev) {
    ev.preventDefault();
    const form = $("settingsForm");
    const prevOverwrite = Boolean(getByPath(state.config || {}, "tunnel.force_overwrite"));
    const prevExpose = String(getByPath(state.config || {}, "tunnel.expose") || "private");
    const payload = structuredClone(state.config || {});
    form.querySelectorAll("[name]").forEach((el) => {
      let val;
      if (el.type === "checkbox") val = el.checked;
      else if (el.type === "number" || el.name === "tunnel.https_port") val = Number(el.value);
      else val = el.value;
      setByPath(payload, el.name, val);
    });
    const nextExpose = String(getByPath(payload, "tunnel.expose") || "private");
    if (prevExpose !== "public" && nextExpose === "public") {
      const targetPort = getByPath(payload, "tunnel.target_port") || 8767;
      const httpsPort = getByPath(payload, "tunnel.https_port") || 443;
      const ok = confirm(i18n("confirm_public_funnel", { targetPort, httpsPort }));
      if (!ok) return;
    }
    const nextOverwrite = Boolean(getByPath(payload, "tunnel.force_overwrite"));
    if (!prevOverwrite && nextOverwrite) {
      if (!confirm(i18n("confirm_force_overwrite"))) {
        return;
      }
    }
    const r = await api("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await r.json();
    if (!r.ok) {
      showToast(i18n("toast_save_failed", { error: data.error || r.status }));
      return;
    }
    state.config = data.config;
    if (data.restart_required) {
      $("restartBanner").classList.remove("hidden");
      showToast(i18n("toast_settings_saved_restart"));
    } else {
      $("restartBanner").classList.add("hidden");
      showToast(i18n("toast_settings_saved"));
    }
  }

  // --- Audit tab ---
  function renderAudit(data) {
    state.auditEntries = [...(data.entries || [])];

    const sel = $("auditTool");
    const curVal = sel.value;
    sel.textContent = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = i18n("audit_all_tools");
    sel.appendChild(allOpt);
    for (const tool of data.tools || []) {
      const opt = document.createElement("option");
      opt.value = tool;
      opt.textContent = tool;
      sel.appendChild(opt);
    }
    sel.value = curVal;

    const body = $("auditBody");
    body.innerHTML = "";
    if (!state.auditEntries.length) {
      setEmptyRow(body, 3, i18n("audit_none"));
      return;
    }
    for (const item of state.auditEntries) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = item.timestamp;
      const td2 = document.createElement("td");
      const toolSpan = document.createElement("span");
      toolSpan.className = "log-tool";
      toolSpan.textContent = item.tool;
      td2.appendChild(toolSpan);
      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = item.detail;
      tr.append(td1, td2, td3);
      body.appendChild(tr);
    }
  }

  async function loadAudit() {
    const q = encodeURIComponent($("auditQuery").value.trim());
    const tool = encodeURIComponent($("auditTool").value);
    const limit = encodeURIComponent($("auditLimit").value || "200");
    const r = await api(`/api/logs/audit?limit=${limit}&q=${q}&tool=${tool}`);
    const data = await r.json();
    state.cache.audit = data;
    renderAudit(data);
  }

  function prependLiveAuditRow(item) {
    if (state.activeTab !== "logs" || getSavedSubTab("logs") !== "audit") return;
    const liveChk = $("auditLiveToggle");
    if (liveChk && !liveChk.checked) return;
    const body = $("auditBody");
    if (!body) return;
    const toolFilter = ($("auditTool") && $("auditTool").value) || "";
    const queryFilter = (($("auditQuery") && $("auditQuery").value) || "").trim().toLowerCase();
    if (toolFilter && item.tool !== toolFilter) return;
    const hay = `${item.timestamp || ""} ${item.tool || ""} ${item.detail || ""}`.toLowerCase();
    if (queryFilter && !hay.includes(queryFilter)) return;

    if (!state.auditEntries.length) {
      body.innerHTML = "";
    }
    state.auditEntries.unshift(item);
    const tr = document.createElement("tr");
    const td1 = document.createElement("td");
    td1.className = "mono";
    td1.textContent = item.timestamp || "";
    const td2 = document.createElement("td");
    td2.innerHTML = `<span class="log-tool"></span>`;
    td2.firstChild.textContent = item.tool || "";
    const td3 = document.createElement("td");
    td3.className = "mono";
    td3.textContent = item.detail || "";
    tr.append(td1, td2, td3);
    body.prepend(tr);
    const maxRows = Number(($("auditLimit") && $("auditLimit").value) || 200);
    while (body.children.length > maxRows) body.lastElementChild.remove();
    state.auditEntries.length = Math.min(state.auditEntries.length, maxRows);
    state.cache.audit = { ...state.cache.audit, entries: state.auditEntries };
  }

  // --- System logs tab & realtime polling ---
  function syncLogLiveBadge() {
    const badge = $("logLiveBadge");
    const chk = $("logLiveToggle");
    if (!badge) return;
    const active = Boolean(chk && chk.checked && state.activeTab === "logs" && getSavedSubTab("logs") === "system");
    badge.classList.toggle("active", active);
    badge.textContent = active ? i18n("sse_pill_live") : i18n("log_paused");
  }

  async function loadSysLog({ silent = false } = {}) {
    if (state.logFetching) return;
    const sel = $("logFileSelect");
    const pre = $("sysLogPre");
    if (!sel || !pre) return;
    state.logFetching = true;
    try {
      const name = sel.value;
      const lines = ($("logLinesInput") && $("logLinesInput").value) || "150";
      const r = await api(`/api/logs/${encodeURIComponent(name)}?lines=${encodeURIComponent(lines)}`);
      if (!r.ok) return;
      const data = await r.json();
      const text = (data.lines || []).join("\n");
      state.cache.syslog = data;
      if (!silent || text !== state.lastSysLogText) {
        state.lastSysLogText = text;
        pre.textContent = text || i18n("log_empty");
        const autoScroll = $("logAutoScrollToggle");
        if (autoScroll && autoScroll.checked) {
          pre.scrollTop = pre.scrollHeight;
        }
      }
    } catch {
    } finally {
      state.logFetching = false;
    }
  }

  function stopLogLivePolling() {
    if (state.logTimer) {
      clearInterval(state.logTimer);
      state.logTimer = null;
    }
    syncLogLiveBadge();
  }

  function startLogLivePolling() {
    stopLogLivePolling();
    const chk = $("logLiveToggle");
    if (!chk || !chk.checked) {
      syncLogLiveBadge();
      return;
    }
    if (state.activeTab !== "logs" || getSavedSubTab("logs") !== "system") {
      syncLogLiveBadge();
      return;
    }
    state.logTimer = setInterval(() => {
      if (document.hidden) return;
      if (state.activeTab !== "logs" || getSavedSubTab("logs") !== "system") {
        stopLogLivePolling();
        return;
      }
      loadSysLog({ silent: true });
    }, 2000);
    syncLogLiveBadge();
  }

  // --- Control actions ---
  async function runControl(action) {
    if (action === "stop" && !confirm(i18n("confirm_stop_all"))) return;
    const r = await api(`/api/control/${action}`, { method: "POST" });
    const data = await r.json();
    showToast(data.message || i18n("toast_action_sent", { action: i18nOr(`ctrl_${action}`, action) }));
    if (action === "restart") $("restartBanner").classList.add("hidden");
  }

  // --- Gallery, Jobs, Commands, Prompts, Memory, Tasks, External MCP ---
  function renderShots(data) {
    const grid = $("shotsGrid");
    grid.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyBlock(grid, i18n("shots_none"));
      return;
    }
    for (const s of items) {
      const card = document.createElement("div");
      card.className = "shot-card";
      const img = document.createElement("img");
      img.src = s.url;
      img.alt = s.name;
      img.addEventListener("click", () => window.open(s.url, "_blank"));
      const meta = document.createElement("div");
      meta.className = "shot-meta";
      const lbl = document.createElement("span");
      lbl.textContent = i18n("shot_label", { name: s.name, kb: s.size_kb });
      lbl.title = lbl.textContent;
      const del = document.createElement("button");
      del.className = "btn-mini";
      del.textContent = i18n("btn_delete");
      del.addEventListener("click", async () => {
        await api(`/api/shots/${encodeURIComponent(s.name)}`, { method: "DELETE" });
        await loadShots();
      });
      meta.append(lbl, del);
      card.append(img, meta);
      grid.appendChild(card);
    }
  }

  async function loadShots() {
    const r = await api("/api/shots");
    const data = await r.json();
    state.cache.shots = data;
    renderShots(data);
  }

  function renderJobs(data) {
    const tbody = $("jobsBody");
    tbody.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyRow(tbody, 3, i18n("jobs_none"));
      return;
    }
    for (const j of items) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = `${j.id} — ${j.label || ""}`;
      const td2 = document.createElement("td");
      // Unknown statuses keep the API value.
      td2.textContent = i18n("job_status", {
        status: i18nOr(`job_status_${j.status}`, j.status),
        code: j.exit_code ?? "…",
      });
      const td3 = document.createElement("td");
      const vBtn = document.createElement("button");
      vBtn.className = "btn-mini";
      vBtn.textContent = i18n("btn_log");
      vBtn.addEventListener("click", async () => {
        const rr = await api(`/api/jobs/${encodeURIComponent(j.id)}`);
        const d = await rr.json();
        $("jobOutPre").classList.remove("hidden");
        $("jobOutPre").textContent = d.output_tail || i18n("job_no_output");
      });
      td3.appendChild(vBtn);
      if (j.status === "running" || j.status === "queued") {
        const sBtn = document.createElement("button");
        sBtn.className = "btn-mini";
        sBtn.textContent = i18n("btn_stop");
        sBtn.style.marginLeft = "6px";
        sBtn.addEventListener("click", async () => {
          await api(`/api/jobs/${encodeURIComponent(j.id)}/stop`, { method: "POST" });
          await loadJobs();
        });
        td3.appendChild(sBtn);
      }
      tr.append(td1, td2, td3);
      tbody.appendChild(tr);
    }
  }

  async function loadJobs() {
    const r = await api("/api/jobs");
    const data = await r.json();
    state.cache.jobs = data;
    renderJobs(data);
  }

  function renderRecentCommands(data) {
    const tbody = $("cmdsBody");
    tbody.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyRow(tbody, 3, i18n("cmds_none"));
      return;
    }
    for (const c of items) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "mono";
      td1.textContent = c.timestamp;
      const td2 = document.createElement("td");
      td2.className = "mono";
      td2.textContent = c.command;
      const td3 = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "btn-mini";
      btn.textContent = i18n("btn_rerun");
      btn.addEventListener("click", async () => {
        const rr = await api("/api/commands/rerun", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(c),
        });
        const d = await rr.json();
        showToast(rr.ok ? i18n("toast_running_as", { id: d.job.id }) : i18n("toast_failed", { error: d.error }));
        await loadJobs();
      });
      td3.appendChild(btn);
      tr.append(td1, td2, td3);
      tbody.appendChild(tr);
    }
  }

  async function loadRecentCommands() {
    const r = await api("/api/commands/recent");
    const data = await r.json();
    state.cache.commands = data;
    renderRecentCommands(data);
  }

  function renderPrompts(data) {
    const box = $("promptsList");
    box.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyBlock(box, i18n("prm_none"));
      return;
    }
    for (const p of items.slice().reverse()) {
      const card = document.createElement("div");
      card.className = "prompt-card";
      const head = document.createElement("div");
      head.className = "apr-head";
      const title = document.createElement("strong");
      title.textContent = p.title;
      const btns = document.createElement("div");
      btns.className = "controls";
      const cp = document.createElement("button");
      cp.className = "btn-mini";
      cp.textContent = i18n("btn_copy");
      cp.addEventListener("click", () => {
        navigator.clipboard.writeText(p.text);
        showToast(i18n("toast_prompt_copied"));
      });
      const del = document.createElement("button");
      del.className = "btn-mini";
      del.textContent = i18n("btn_delete");
      del.addEventListener("click", async () => {
        await api(`/api/prompts/${encodeURIComponent(p.id)}`, { method: "DELETE" });
        await loadPrompts();
      });
      btns.append(cp, del);
      head.append(title, btns);
      const body = document.createElement("div");
      body.className = "muted";
      body.style.whiteSpace = "pre-wrap";
      body.textContent = p.text;
      card.append(head, body);
      box.appendChild(card);
    }
  }

  async function loadPrompts() {
    const r = await api("/api/prompts");
    const data = await r.json();
    state.cache.prompts = data;
    renderPrompts(data);
  }

  async function loadMemory() {
    const r = await api("/api/memory");
    const d = await r.json();
    $("memoryText").value = d.content || "";
  }

  function personaLabel(persona) {
    return i18nOr(`persona_${persona}`, persona);
  }

  async function loadAgentRules() {
    if (!$("agentRulesText")) return;
    const r = await api("/api/agent-rules");
    if (!r.ok) return;
    const d = await r.json();
    $("agentRulesText").value = d.content || "";
    if (d.persona) state.agentPersona = d.persona;
    if ($("agentPersonaSelect") && d.persona) $("agentPersonaSelect").value = d.persona;
    if ($("agentPersonaBadge") && d.persona) $("agentPersonaBadge").textContent = personaLabel(d.persona);
  }

  function renderTasks(data) {
    const tbody = $("tasksBody");
    tbody.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      setEmptyRow(tbody, 5, i18n("tsk_none"));
      return;
    }
    for (const t of items) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.textContent = t.name;
      const td2 = document.createElement("td");
      td2.textContent = t.schedule_type === "daily"
        ? i18n("tsk_daily", { time: t.daily_time })
        : i18n("tsk_every", { n: t.interval_minutes });
      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = t.command;
      const td4 = document.createElement("td");
      td4.className = "mono";
      td4.textContent = t.last_run_at
        ? i18n("tsk_last_run", { time: t.last_run_at, code: t.last_exit_code })
        : i18n("value_never");
      const td5 = document.createElement("td");
      const runBtn = document.createElement("button");
      runBtn.className = "btn-mini";
      runBtn.textContent = i18n("btn_run");
      runBtn.addEventListener("click", async () => {
        const rr = await api(`/api/tasks/${encodeURIComponent(t.id)}/run`, { method: "POST" });
        const dd = await rr.json();
        showToast(rr.ok ? i18n("toast_task_started", { id: dd.job.id }) : i18n("toast_failed", { error: dd.error }));
      });
      const delBtn = document.createElement("button");
      delBtn.className = "btn-mini";
      delBtn.textContent = i18n("btn_delete");
      delBtn.style.marginLeft = "6px";
      delBtn.addEventListener("click", async () => {
        await api(`/api/tasks/${encodeURIComponent(t.id)}`, { method: "DELETE" });
        await loadTasks();
      });
      td5.append(runBtn, delBtn);
      tr.append(td1, td2, td3, td4, td5);
      tbody.appendChild(tr);
    }
  }

  async function loadTasks() {
    const r = await api("/api/tasks");
    const data = await r.json();
    state.cache.tasks = data;
    renderTasks(data);
  }

  function renderMcpExternal(data) {
    const tbody = $("mcpExtBody");
    tbody.innerHTML = "";
    const servers = data.servers || [];
    if (!servers.length) {
      setEmptyRow(tbody, 5, i18n("ext_none"));
      return;
    }
    for (const s of servers) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      const nameEl = document.createElement("strong");
      nameEl.textContent = s.name;
      const idEl = document.createElement("div");
      idEl.className = "muted mono";
      idEl.textContent = s.id;
      td1.append(nameEl, idEl);

      const td2 = document.createElement("td");
      td2.textContent = s.transport;

      const td3 = document.createElement("td");
      td3.className = "mono";
      td3.textContent = s.transport === "stdio" ? `${s.command} ${(s.args || []).join(" ")}`.trim() : s.url;

      const td4 = document.createElement("td");
      const b = document.createElement("span");
      b.className = "badge " + (s.enabled ? "ok-bg" : "warn-bg");
      b.textContent = s.enabled ? i18n("state_on_badge") : i18n("state_off_badge");
      td4.appendChild(b);

      const td5 = document.createElement("td");
      const togBtn = document.createElement("button");
      togBtn.className = "btn-mini";
      togBtn.textContent = s.enabled ? i18n("btn_disable") : i18n("btn_enable");
      togBtn.addEventListener("click", async () => {
        await api(`/api/mcp-servers/${encodeURIComponent(s.id)}/toggle`, { method: "POST" });
        await loadMcpExternal();
      });
      const testBtn = document.createElement("button");
      testBtn.className = "btn-mini";
      testBtn.textContent = i18n("btn_test");
      testBtn.style.marginLeft = "6px";
      testBtn.addEventListener("click", async () => {
        const pre = $("mcpTestPre");
        pre.classList.remove("hidden");
        pre.textContent = i18n("ext_testing", { id: s.id });
        const rr = await api(`/api/mcp-servers/${encodeURIComponent(s.id)}/test`, { method: "POST" });
        const dd = await rr.json();
        pre.textContent = JSON.stringify(dd, null, 2);
      });
      const delBtn = document.createElement("button");
      delBtn.className = "btn-mini";
      delBtn.textContent = i18n("btn_delete");
      delBtn.style.marginLeft = "6px";
      delBtn.addEventListener("click", async () => {
        if (!confirm(i18n("confirm_delete_ext", { name: s.name }))) return;
        await api(`/api/mcp-servers/${encodeURIComponent(s.id)}`, { method: "DELETE" });
        await loadMcpExternal();
      });
      td5.append(togBtn, testBtn, delBtn);
      tr.append(td1, td2, td3, td4, td5);
      tbody.appendChild(tr);
    }
  }

  async function loadMcpExternal() {
    const r = await api("/api/mcp-servers");
    if (!r.ok) return;
    const data = await r.json();
    state.cache.mcpext = data;
    renderMcpExternal(data);
  }

  // --- Tab routing & persistence ---
  const TAB_META = {
    dashboard: ["Dashboard", "Real-time status, resources & live log"],
    approvals: ["Approval Queue", "Live authorization for tools set to 'ask'"],
    tools: ["Tools & External MCP", "Built-in tool policies & external MCP bridges"],
    security: ["Security & Undo", "Profiles, access scope, guardrails, TOTP & snapshot restore"],
    workspace: ["Workspace", "Prompts, persistent memory, scheduled tasks, gallery & jobs"],
    logs: ["Logs & Audit", "Live system logs and complete tool audit history"],
    settings: ["Settings", "config.json editor (single source of truth)"],
  };

  const LEGACY_TAB_MAP = {
    mcpext: ["tools", "mcpext"],
    audit: ["logs", "audit"],
    gallery: ["workspace", "gallery"],
    prompts: ["workspace", "prompts"],
    tasks: ["workspace", "tasks"],
  };

  const SUBTAB_DEFAULTS = {
    tools: "builtin",
    security: "profiles",
    workspace: "prompts",
    logs: "system",
  };

  try {
    const rawSub = localStorage.getItem(STORAGE_KEYS.activeSubTabs);
    if (rawSub) state.activeSubTabs = JSON.parse(rawSub) || {};
  } catch {
    state.activeSubTabs = {};
  }

  function getSavedSubTab(group) {
    return state.activeSubTabs[group] || SUBTAB_DEFAULTS[group] || "";
  }

  function persistRoute(tab, subtab) {
    try {
      localStorage.setItem(STORAGE_KEYS.activeTab, tab);
      localStorage.setItem(STORAGE_KEYS.activeSubTabs, JSON.stringify(state.activeSubTabs));
    } catch {}
    const hash = subtab ? `#${tab}/${subtab}` : `#${tab}`;
    if (window.location.hash !== hash) {
      try {
        history.replaceState(null, "", hash);
      } catch {
        window.location.hash = hash;
      }
    }
  }

  function renderTabHeader(name) {
    const meta = TAB_META[name] || ["", ""];
    const titleKey = `tab_${name}_title`;
    const subKey = `tab_${name}_sub`;
    $("pageTitle").textContent = i18nOr(titleKey, meta[0]);
    $("pageSub").textContent = i18nOr(subKey, meta[1]);
  }

  function loadSubTabData(group, subtab) {
    if (group === "tools") {
      if (subtab === "builtin") loadTools();
      if (subtab === "mcpext") loadMcpExternal();
    } else if (group === "security") {
      if (subtab === "profiles" || subtab === "guardrails") loadSecurityTab();
      if (subtab === "undo") loadUndo();
    } else if (group === "workspace") {
      if (subtab === "prompts") { loadPrompts(); loadMemory(); loadAgentRules(); }
      if (subtab === "tasks") loadTasks();
      if (subtab === "gallery") { loadShots(); loadJobs(); loadRecentCommands(); }
    } else if (group === "logs") {
      if (subtab === "system") {
        loadSysLog();
        startLogLivePolling();
      } else {
        stopLogLivePolling();
        if (subtab === "audit") loadAudit();
      }
    }
  }

  function switchSubTab(group, subtab, { persist = true } = {}) {
    const panel = document.querySelector(`[data-subtab-group="${group}"]`);
    if (!panel) return;
    const validTarget = panel.querySelector(`.subtab-panel[data-subtab-panel="${subtab}"]`);
    const target = validTarget ? subtab : (SUBTAB_DEFAULTS[group] || "");
    state.activeSubTabs[group] = target;
    panel.querySelectorAll(".subtab-btn").forEach((b) => b.classList.toggle("active", b.dataset.subtab === target));
    panel.querySelectorAll(".subtab-panel").forEach((p) => p.classList.toggle("active", p.dataset.subtabPanel === target));
    if (persist) persistRoute(state.activeTab, target);
    loadSubTabData(group, target);
  }

  function switchTab(name, subtabOverride = null) {
    let targetTab = name;
    let targetSub = subtabOverride;
    if (LEGACY_TAB_MAP[name]) {
      targetTab = LEGACY_TAB_MAP[name][0];
      targetSub = targetSub || LEGACY_TAB_MAP[name][1];
    }
    if (!TAB_META[targetTab]) targetTab = "dashboard";

    state.activeTab = targetTab;
    if (targetTab !== "logs") stopLogLivePolling();
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === targetTab));
    document.querySelectorAll(".mob-nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === targetTab));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${targetTab}`));
    if ($("appView")) $("appView").classList.remove("drawer-open");
    renderTabHeader(targetTab);

    if (SUBTAB_DEFAULTS[targetTab]) {
      const sub = targetSub || getSavedSubTab(targetTab);
      switchSubTab(targetTab, sub);
      return;
    }

    persistRoute(targetTab, null);
    if (targetTab === "approvals") loadApprovals();
    if (targetTab === "settings") { loadConfig(); loadTunnelStatus(); }
  }

  // Re-render JS-owned text from the last payload of each view (no refetch) when the language changes.
  function rerenderOnLangChange() {
    const c = state.cache;
    renderTabHeader(state.activeTab || "dashboard");
    renderSseState();
    if (c.status) renderStatus(c.status);
    if (c.system) renderSystem(c.system);
    if (c.approvals) renderApprovals(c.approvals);
    if (state.toolsLoaded) {
      renderToolCatPills();
      renderToolsTable();
    }
    if (c.profiles) renderProfiles(c.profiles);
    if (c.undo) renderUndo(c.undo);
    if (c.tunnel) renderTunnelStatus(c.tunnel.d, c.tunnel.ok);
    if (c.audit) renderAudit(c.audit);
    syncLogLiveBadge();
    $("sysLogPre").textContent = c.syslog
      ? (c.syslog.lines || []).join("\n") || i18n("log_empty")
      : i18n("state_loading");
    if (c.migrationPreview) renderMigrationPreview(c.migrationPreview);
    if (c.shots) renderShots(c.shots);
    if (c.jobs) renderJobs(c.jobs);
    if (c.commands) renderRecentCommands(c.commands);
    if (c.prompts) renderPrompts(c.prompts);
    if (c.tasks) renderTasks(c.tasks);
    if (c.mcpext) renderMcpExternal(c.mcpext);
    if ($("autostartLabel")) $("autostartLabel").textContent = i18n(state.autostartLabelKey);
    if ($("checkPubBtn")) $("checkPubBtn").textContent = i18n("btn_check_pub");
    if ($("agentPersonaBadge") && state.agentPersona) $("agentPersonaBadge").textContent = personaLabel(state.agentPersona);
    if (state.config && state.config.admin) {
      const totpOn = Boolean(state.config.admin.totp);
      const tb = $("totpStatusBadge");
      if (tb) tb.textContent = totpOn ? i18n("status_enabled") : i18n("status_disabled");
    }
    // Node identity / meta bar / autostart tooltip are JS-owned but built from i18n keys.
    const nodeMeta = $("nodeMetaBar");
    if (nodeMeta && state.cache.nodeUi) applyNodeUi(state.cache.nodeUi.node, state.cache.nodeUi.autostart);
  }

  window.addEventListener("gpa:langchange", rerenderOnLangChange);

  // --- Bind events ---
  $("loginForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    $("loginError").textContent = "";
    const token = $("tokenInput").value.trim();
    const totp_code = $("totpLoginInput").value.trim();
    const remember_minutes = Number(($("rememberDuration") && $("rememberDuration").value) || 10080);
    const r = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, totp_code, remember_minutes }),
    });
    if (r.ok) {
      const data = await r.json();
      state.csrf = data.csrf_token || "";
      $("tokenInput").value = "";
      clearTotpBoxes();
      await bootAuthenticated();
    } else {
      const data = await r.json().catch(() => ({}));
      if (data.totp_required) $("totpLoginWrap").classList.remove("hidden");
      const retryMin = Math.max(1, Math.ceil(Number(data.retry_after_sec || 300) / 60));
      $("loginError").textContent = data.error === "too_many_attempts"
        ? i18n("login_err_rate_limited", { minutes: retryMin })
        : (data.error === "invalid_totp" ? i18n("login_err_totp") : i18n("login_err_token"));
    }
  });

  $("logoutBtn").addEventListener("click", async () => {
    stopLogLivePolling();
    await api("/api/logout", { method: "POST" }).catch(() => {});
    state.csrf = "";
    showLogin();
  });

  document.querySelectorAll(".nav-btn").forEach((btn) =>
    btn.addEventListener("click", () => switchTab(btn.dataset.tab))
  );
  document.querySelectorAll(".mob-nav-btn").forEach((btn) =>
    btn.addEventListener("click", () => switchTab(btn.dataset.tab))
  );
  document.querySelectorAll("[data-subtab-group] .subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const groupEl = btn.closest("[data-subtab-group]");
      if (groupEl) switchSubTab(groupEl.dataset.subtabGroup, btn.dataset.subtab);
    });
  });
  if ($("mobileMenuBtn")) {
    $("mobileMenuBtn").addEventListener("click", () => $("appView").classList.toggle("drawer-open"));
  }
  if ($("drawerBackdrop")) {
    $("drawerBackdrop").addEventListener("click", () => $("appView").classList.remove("drawer-open"));
  }
  if ($("notifBellBtn")) {
    $("notifBellBtn").addEventListener("click", () => switchTab("approvals"));
  }
  if ($("toolsSearch")) {
    $("toolsSearch").addEventListener("input", renderToolsTable);
  }
  if ($("toggleTokenVis")) {
    $("toggleTokenVis").addEventListener("click", () => {
      const inp = $("tokenInput");
      if (inp) inp.type = inp.type === "password" ? "text" : "password";
    });
  }
  if ($("globalSearchInput")) {
    $("globalSearchInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        const q = $("globalSearchInput").value.trim();
        if ($("toolsSearch")) $("toolsSearch").value = q;
        switchTab("tools", "builtin");
      }
    });
  }
  if ($("refreshDashBtn")) {
    $("refreshDashBtn").addEventListener("click", async () => {
      try {
        const [sr, lr] = await Promise.all([api("/api/status"), api("/api/logs/audit?limit=15")]);
        if (sr.ok) renderStatus(await sr.json());
        if (lr.ok) {
          const ld = await lr.json();
          $("liveLogBox").innerHTML = "";
          (ld.entries || []).slice().reverse().forEach(appendLiveLog);
        }
        showToast(i18n("toast_dash_refreshed"));
      } catch {}
    });
  }
  document.querySelectorAll("[data-ctrl]").forEach((btn) =>
    btn.addEventListener("click", () => runControl(btn.dataset.ctrl))
  );
  document.querySelectorAll("[data-preset]").forEach((btn) =>
    btn.addEventListener("click", () => applyPreset(btn.dataset.preset))
  );
  if ($("toolsDefaultPolicySelect")) {
    $("toolsDefaultPolicySelect").addEventListener("change", async () => {
      const val = $("toolsDefaultPolicySelect").value;
      const r = await api("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ security: { default_policy: val } }),
      });
      if (r.ok) {
        showToast(i18n("toast_default_policy_set", { policy: i18n(`policy_${val}`) }));
        await loadTools();
      } else {
        showToast(i18n("toast_default_policy_failed"), "err");
        await syncToolsDefaultPolicy();
      }
    });
  }

  $("emergencyBtn").addEventListener("click", async () => {
    const ok = confirm(i18n("confirm_emergency"));
    if (!ok) return;
    const r = await api("/api/control/emergency", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const d = await r.json();
    showToast(d.message || i18n("toast_emergency"), 6000);
  });

  $("checkPubBtn").addEventListener("click", async () => {
    $("checkPubBtn").textContent = i18n("btn_checking");
    try {
      const r = await api("/api/status?public=1");
      const data = await r.json();
      const ok = data.public_health && data.public_health.ok;
      showToast(ok ? i18n("toast_pub_ok") : i18n("toast_pub_failed"));
    } finally {
      $("checkPubBtn").textContent = i18n("btn_check_pub");
    }
  });

  $("clearLiveBtn").addEventListener("click", () => { $("liveLogBox").innerHTML = ""; });
  $("refreshAprBtn").addEventListener("click", loadApprovals);
  $("refreshUndoBtn").addEventListener("click", loadUndo);
  $("securityForm").addEventListener("submit", saveSecurity);

  if ($("profileSaveForm")) {
    $("profileSaveForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const name = $("profNameInput").value.trim();
      const description = $("profDescInput").value.trim();
      if (!name) return;
      const r = await api("/api/profiles", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, description }),
      });
      const d = await r.json();
      if (r.ok) {
        $("profNameInput").value = "";
        $("profDescInput").value = "";
        showToast(i18n("toast_profile_saved", { name: d.profile.name }));
        await loadProfiles();
      } else {
        showToast(i18n("toast_save_failed", { error: d.error }));
      }
    });
  }

  $("autostartToggle").addEventListener("change", async (ev) => {
    const enabled = ev.target.checked;
    state.autostartLabelKey = "lbl_saving";
    $("autostartLabel").textContent = i18n("lbl_saving");
    try {
      const r = await api("/api/autostart", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      const d = await r.json();
      state.autostartLabelKey = "lbl_autostart";
      $("autostartLabel").textContent = i18n("lbl_autostart");
      if (!r.ok) {
        ev.target.checked = !enabled;
        showToast(i18n("toast_autostart_failed", { error: d.error || r.status }));
      } else {
        if ($("statAutoPill")) $("statAutoPill").textContent = d.enabled ? i18n("status_auto_on") : i18n("status_auto_off");
        const backendLbl = state.autostartBackendLabel || formatAutostartBackend(d.backend);
        showToast(i18n(d.enabled ? "toast_autostart_enabled" : "toast_autostart_disabled", { backend: backendLbl }));
      }
    } catch {
      ev.target.checked = !enabled;
      state.autostartLabelKey = "lbl_autostart";
      $("autostartLabel").textContent = i18n("lbl_autostart");
    }
  });

  $("scopeForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const lines = (id) => $(id).value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const modeEl = document.querySelector('input[name="scopeMode"]:checked');
    const mode = modeEl ? modeEl.value : "full";
    const allowed_projects = lines("scopeProjects");
    const allowed_apps = lines("scopeApps");
    if ((mode === "project" || mode === "combined") && !allowed_projects.length) {
      showToast(i18n("toast_scope_need_projects"));
      return;
    }
    if ((mode === "app" || mode === "combined") && !allowed_apps.length) {
      showToast(i18n("toast_scope_need_apps"));
      return;
    }
    const payload = structuredClone(state.config || {});
    payload.security = Object.assign({}, payload.security || {}, {
      access_scope: {
        mode,
        allowed_projects,
        allowed_apps,
        restrict_global_gui: $("scopeRestrictGui").checked,
      },
    });
    const r = await api("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) showToast(i18n("toast_scope_failed", { error: d.error || r.status }));
    else {
      state.config = d.config;
      showToast(i18n("toast_scope_active", { mode: i18nOr(`scope_mode_${mode}`, mode.toUpperCase()) }));
      updateWorkspaceOnboardingBanner(d.config);
      showToast(`Access scope '${mode.toUpperCase()}' active (hot-reload).`);
    }
  });

  $("detectAppsBtn").addEventListener("click", async () => {
    const r = await api("/api/apps/open");
    const d = await r.json();
    const wrap = $("openAppsChips");
    wrap.innerHTML = "";
    for (const appName of d.apps || []) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn";
      btn.textContent = `+ ${appName}`;
      btn.addEventListener("click", () => {
        const cur = $("scopeApps").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        if (!cur.some((x) => x.toLowerCase() === appName.toLowerCase())) {
          cur.push(appName);
          $("scopeApps").value = cur.join("\n");
        }
      });
      wrap.appendChild(btn);
    }
  });

  $("totpSetupBtn").addEventListener("click", async () => {
    const r = await api("/api/totp/setup", { method: "POST" });
    const d = await r.json();
    if (r.ok) {
      $("totpSecretVal").textContent = d.secret;
      $("totpUriVal").textContent = d.uri;
      $("totpSetupBox").classList.remove("hidden");
    }
  });
  $("totpEnableBtn").addEventListener("click", async () => {
    const code = $("totpVerifyInput").value.trim();
    const r = await api("/api/totp/enable", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    const d = await r.json();
    if (r.ok) {
      $("totpSetupBox").classList.add("hidden");
      $("totpVerifyInput").value = "";
      showToast(i18n("toast_totp_enabled"));
      await loadSecurityTab();
    } else {
      showToast(i18n("toast_totp_verify_failed", { error: d.error }));
    }
  });
  $("totpDisableBtn").addEventListener("click", async () => {
    if (!confirm(i18n("confirm_totp_disable"))) return;
    const r = await api("/api/totp/disable", { method: "POST" });
    if (r.ok) {
      showToast(i18n("toast_totp_disabled"));
      await loadSecurityTab();
    }
  });

  $("settingsForm").addEventListener("submit", saveConfig);
  if ($("refreshTsStatusBtn")) $("refreshTsStatusBtn").addEventListener("click", loadTunnelStatus);
  $("resetCfgBtn").addEventListener("click", async () => {
    if (!confirm(i18n("confirm_reset_settings"))) return;
    const r = await api("/api/config/reset", { method: "POST" });
    const data = await r.json();
    state.config = data.config;
    await loadConfig();
    await loadTunnelStatus();
    showToast(i18n("toast_settings_reset"));
  });

  $("auditSearchBtn").addEventListener("click", loadAudit);
  $("exportJsonBtn").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(state.auditEntries, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "actions-audit.json";
    a.click();
  });
  $("exportCsvBtn").addEventListener("click", () => {
    const q = encodeURIComponent($("auditQuery").value.trim());
    const tool = encodeURIComponent($("auditTool").value);
    const limit = encodeURIComponent($("auditLimit").value || "200");
    window.location.href = `/api/logs/audit?limit=${limit}&q=${q}&tool=${tool}&format=csv`;
  });

  $("logRefreshBtn").addEventListener("click", () => loadSysLog());
  $("logFileSelect").addEventListener("change", () => {
    try { localStorage.setItem(STORAGE_KEYS.logFile, $("logFileSelect").value); } catch {}
    state.lastSysLogText = "";
    loadSysLog();
  });
  if ($("logLiveToggle")) {
    $("logLiveToggle").addEventListener("change", () => {
      if ($("logLiveToggle").checked) {
        loadSysLog();
        startLogLivePolling();
      } else {
        stopLogLivePolling();
      }
    });
  }

  $("refreshShotsBtn").addEventListener("click", loadShots);
  $("refreshJobsBtn").addEventListener("click", loadJobs);
  $("refreshCmdsBtn").addEventListener("click", loadRecentCommands);
  $("refreshTasksBtn").addEventListener("click", loadTasks);
  $("refreshMcpExtBtn").addEventListener("click", loadMcpExternal);

  $("mcpExtForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const payload = {
      id: $("extId").value.trim(),
      name: $("extName").value.trim(),
      transport: $("extTransport").value,
      command: $("extCmd").value.trim(),
      args: $("extArgs").value.trim(),
      url: $("extUrl").value.trim(),
      enabled: true,
    };
    const r = await api("/api/mcp-servers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (r.ok) {
      $("extId").value = "";
      $("extName").value = "";
      $("extCmd").value = "";
      $("extArgs").value = "";
      $("extUrl").value = "";
      showToast(i18n("toast_ext_saved", { id: d.server.id }));
      await loadMcpExternal();
    } else {
      showToast(i18n("toast_ext_failed", { error: d.error }));
    }
  });

  $("promptForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const tags = $("prmTags").value.split(",").map((s) => s.trim()).filter(Boolean);
    const r = await api("/api/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: $("prmTitle").value.trim(), text: $("prmText").value.trim(), tags }),
    });
    if (r.ok) {
      $("prmTitle").value = "";
      $("prmTags").value = "";
      $("prmText").value = "";
      showToast(i18n("toast_prompt_saved"));
      await loadPrompts();
    }
  });

  $("saveMemoryBtn").addEventListener("click", async () => {
    const r = await api("/api/memory", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: $("memoryText").value }),
    });
    if (r.ok) showToast(i18n("toast_memory_saved"));
  });
  $("reloadMemoryBtn").addEventListener("click", loadMemory);

  if ($("applyPersonaBtn")) {
    $("applyPersonaBtn").addEventListener("click", async () => {
      const persona = $("agentPersonaSelect").value;
      const r = await api("/api/agent-rules/preset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ persona }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok) {
        const applied = d.persona || persona;
        state.agentPersona = applied;
        $("agentRulesText").value = d.content || "";
        if ($("agentPersonaBadge")) $("agentPersonaBadge").textContent = personaLabel(applied);
        showToast(i18n("toast_persona_applied", { persona: personaLabel(applied) }));
      } else {
        showToast(i18n("toast_failed", { error: d.error || r.status }));
      }
    });
  }
  if ($("saveRulesBtn")) {
    $("saveRulesBtn").addEventListener("click", async () => {
      const persona = $("agentPersonaSelect") ? $("agentPersonaSelect").value : "custom";
      const r = await api("/api/agent-rules", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: $("agentRulesText").value, persona }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok) {
        const saved = d.persona || persona;
        state.agentPersona = saved;
        if ($("agentPersonaBadge")) $("agentPersonaBadge").textContent = personaLabel(saved);
        showToast(i18n("toast_rules_saved"));
      } else {
        showToast(i18n("toast_failed", { error: d.error || r.status }));
      }
    });
  }
  if ($("reloadRulesBtn")) {
    $("reloadRulesBtn").addEventListener("click", loadAgentRules);
  }

  $("exportObsidianBtn").addEventListener("click", async () => {
    const r = await api("/api/export/obsidian", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit: 100 }),
    });
    const d = await r.json();
    showToast(r.ok ? i18n("toast_exported", { n: d.count }) : i18n("toast_export_failed", { error: d.error }));
  });

  $("taskForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const stype = $("tskType").value;
    const val = $("tskVal").value.trim();
    const payload = {
      name: $("tskName").value.trim(),
      command: $("tskCmd").value.trim(),
      schedule_type: stype,
      interval_minutes: stype === "interval" ? Number(val || 60) : 60,
      daily_time: stype === "daily" ? val : "09:00",
    };
    const r = await api("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (r.ok) {
      $("tskName").value = "";
      $("tskCmd").value = "";
      showToast(i18n("toast_task_added"));
      await loadTasks();
    } else {
      showToast(i18n("toast_failed", { error: d.error }));
    }
  });

  async function checkForUpdates(force = false) {
    try {
      const r = await api("/api/update/check" + (force ? "?force=1" : ""));
      if (!r.ok) return;
      const d = await r.json();
      const banner = $("updateBanner");
      if (!banner) return;
      if (d.update_available && d.latest && localStorage.getItem("gpa_dismiss_ver") !== d.latest) {
        $("updateBannerText").textContent = i18n("upd_available", { latest: d.latest, current: d.current || "" });
        if (d.release_url) $("updateReleaseLink").href = d.release_url;
        banner.dataset.latest = d.latest;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }
    } catch {}
  }

  if ($("dismissUpdateBtn")) {
    $("dismissUpdateBtn").addEventListener("click", () => {
      const banner = $("updateBanner");
      if (banner) {
        if (banner.dataset.latest) localStorage.setItem("gpa_dismiss_ver", banner.dataset.latest);
        banner.classList.add("hidden");
      }
    });
  }

  function renderMigrationPreview(preview) {
    const box = $("migrationPreviewBox");
    if (!box) return;
    box.innerHTML = "";
    state.cache.migrationPreview = preview;
    if (!preview) return;
    const summary = document.createElement("div");
    summary.textContent = i18n("mig_preview_summary", {
      from: preview.from_version, to: preview.to_version,
      changed: (preview.changed || []).length, added: (preview.added || []).length,
      preserved: (preview.preserved || []).length,
    });
    box.appendChild(summary);
    if (Array.isArray(preview.security_impact) && preview.security_impact.length) {
      const sec = document.createElement("div");
      sec.style.marginTop = "4px";
      sec.textContent = i18n("mig_preview_security", { details: preview.security_impact.join(" ") });
      box.appendChild(sec);
    }
    if (Array.isArray(preview.changed) && preview.changed.length) {
      const ch = document.createElement("div");
      ch.style.marginTop = "4px";
      const items = preview.changed.slice(0, 6).map((c) => `${c.field}: ${JSON.stringify(c.old)} -> ${JSON.stringify(c.new)}`);
      ch.textContent = i18n("mig_preview_changes", { changes: items.join("; ") });
      box.appendChild(ch);
    }
    if (preview.backup_info) {
      const bk = document.createElement("div");
      bk.style.marginTop = "4px";
      bk.textContent = preview.backup_info;
      box.appendChild(bk);
    }
  }

  async function checkMigrationStatus() {
    try {
      const r = await api("/api/config/migration/status");
      if (!r.ok) return;
      const d = await r.json();
      const banner = $("migrationBanner");
      if (!banner) return;
      if (d.migration_pending) {
        banner.dataset.fingerprint = (d.preview && d.preview.source_fingerprint) || "";
        renderMigrationPreview(d.preview || null);
        banner.classList.remove("hidden");
      } else {
        banner.dataset.fingerprint = "";
        renderMigrationPreview(null);
        banner.classList.add("hidden");
      }
    } catch {}
  }

  async function submitMigrationDecision(action) {
    try {
      const banner = $("migrationBanner");
      const preview_fingerprint = (banner && banner.dataset.fingerprint) || "";
      const r = await api("/api/config/migration/consent", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, preview_fingerprint }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.status === 409 && d.error === "stale_preview") {
        showToast(d.message || "Preview expired. Refreshing...", "warn");
        await checkMigrationStatus();
        return;
      }
      if (r.ok && d.ok) {
        if (banner) banner.classList.add("hidden");
        showToast(d.message || i18n("toast_config_updated"));
        if (typeof refreshStatus === "function") refreshStatus().catch(() => {});
        if (typeof loadTools === "function") loadTools().catch(() => {});
      } else {
        showToast(d.error || i18n("toast_migration_failed"));
      }
    } catch {
      showToast(i18n("toast_migration_failed"));
    }
  }

  if ($("btnMigrationAccept")) {
    $("btnMigrationAccept").addEventListener("click", () => submitMigrationDecision("accept"));
  }
  if ($("btnMigrationDecline")) {
    $("btnMigrationDecline").addEventListener("click", () => submitMigrationDecision("decline"));
  }

  function restoreSavedRoute() {
    try {
      const savedLog = localStorage.getItem(STORAGE_KEYS.logFile);
      const logSel = $("logFileSelect");
      if (savedLog && logSel && Array.from(logSel.options).some((o) => o.value === savedLog)) {
        logSel.value = savedLog;
      }
    } catch {}

    const rawHash = (window.location.hash || "").replace(/^#/, "").trim();
    if (rawHash) {
      const [tabPart, subPart] = rawHash.split("/");
      if (tabPart) {
        switchTab(tabPart, subPart || null);
        return;
      }
    }

    let savedTab = "dashboard";
    try { savedTab = localStorage.getItem(STORAGE_KEYS.activeTab) || "dashboard"; } catch {}
    switchTab(savedTab);
  }

  if ($("btnOpenWorkspaceScope")) {
    $("btnOpenWorkspaceScope").addEventListener("click", () => switchTab("security", "profiles"));
  }

  async function bootAuthenticated() {
    showApp();
    startSSE();
    restoreSavedRoute();
    checkForUpdates(false).catch(() => {});
    checkMigrationStatus().catch(() => {});
    api("/api/config").then((r) => (r.ok ? r.json() : null)).then((cfg) => {
      if (cfg) {
        state.config = cfg;
        updateWorkspaceOnboardingBanner(cfg);
      }
    }).catch(() => {});
    const r = await api("/api/logs/audit?limit=15");
    const data = await r.json();
    $("liveLogBox").innerHTML = "";
    (data.entries || []).slice().reverse().forEach(appendLiveLog);
  }

  // Initial setup & session check
  initTheme();
  initTotpBoxes();
  (async () => {
    try {
      const r = await fetch("/api/me");
      if (r.ok) {
        const data = await r.json();
        state.csrf = data.csrf_token || "";
        await bootAuthenticated();
      } else {
        showLogin();
      }
    } catch {
      showLogin();
    }
  })();
})();
